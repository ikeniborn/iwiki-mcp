"""Unit, fake-DB, and CLI tests for staging quota visibility, cleanup, and --abort-resume."""
from __future__ import annotations

from contextlib import contextmanager
import datetime
from io import StringIO
import json
import logging
from types import SimpleNamespace

import psycopg
import pytest

from iwiki_mcp import admin
from iwiki_mcp.codegraph import application
from iwiki_mcp.codegraph.canonical import canonical_bytes_sha256, canonical_json_bytes
from iwiki_mcp.codegraph.mcp_adapter import McpSnapshotPublisher, RemoteMcpTransport
from iwiki_mcp.codegraph.publication import (
    PublicationSession,
    SnapshotBatch,
    SnapshotHeader,
)
from iwiki_mcp.postgres.codegraph import PostgresCodeGraphStore
from iwiki_mcp.postgres.config import HostedCodeGraphConfig
from iwiki_mcp.postgres.publication_admin import (
    cleanup_publication_staging_admin,
    inspect_publication_status,
    sync_publication_policy,
)
from tests.codegraph.synthetic_wiki import create_sqlite_project


NOW = datetime.datetime(2026, 12, 8, 8, 35, 0, tzinfo=datetime.timezone.utc)
ENV = {
    "IWIKI_CODE_GRAPH_MCP_URL": "https://fixture.invalid/mcp",
    "IWIKI_CODE_GRAPH_MCP_TOKEN": "token-secret-value",
}


class _FakeQuotaError(psycopg.Error):
    def __init__(self, sqlstate: str, message: str = "quota exceeded") -> None:
        self._sqlstate = sqlstate
        super().__init__(message)

    @property
    def sqlstate(self) -> str:
        return self._sqlstate


class _FakeAdminDB:
    """In-memory PostgreSQL emulator for publication_admin queries and mutations."""

    def __init__(self) -> None:
        self.now = NOW
        self.policy = {
            "limits": [64, 8, 2147483648, 268435456],
            "staging_retention_seconds": 86400,
            "superseded_retention_seconds": 86400,
            "session_ttl_seconds": 900,
            "staging_cleanup_limit": 100,
        }
        self.domains = [
            ("personal", 1, "aioperator"),
            ("personal", 2, "iwiki-mcp"),
            ("other", 3, "docs"),
        ]
        self.sessions = [
            {
                "iwiki_id": "personal",
                "domain_id": 1,
                "domain": "aioperator",
                "session_id": "sess-live",
                "snapshot_id": "snap-live",
                "owner_kind": "hosted",
                "quota_owner": "tok-aiop",
                "state": "staging",
                "is_staging": True,
                "expires_at": NOW + datetime.timedelta(minutes=20),
                "lease_expires_at": NOW + datetime.timedelta(minutes=20),
                "recovery_deadline": NOW + datetime.timedelta(hours=23),
                "updated_at": NOW - datetime.timedelta(minutes=2),
                "charged_bytes": 93_227_215,
                "batch_count": 29,
            },
            {
                "iwiki_id": "personal",
                "domain_id": 1,
                "domain": "aioperator",
                "session_id": "sess-expired-retained",
                "snapshot_id": "snap-expired-retained",
                "owner_kind": "hosted",
                "quota_owner": "tok-aiop",
                "state": "staging",
                "is_staging": True,
                "expires_at": NOW - datetime.timedelta(hours=11),
                "lease_expires_at": NOW - datetime.timedelta(hours=11),
                "recovery_deadline": NOW + datetime.timedelta(hours=12),
                "updated_at": NOW - datetime.timedelta(hours=12),
                "charged_bytes": 174_523_305,
                "batch_count": 54,
            },
            {
                "iwiki_id": "other",
                "domain_id": 3,
                "domain": "docs",
                "session_id": "sess-past-retention",
                "snapshot_id": "snap-past-retention",
                "owner_kind": "hosted",
                "quota_owner": "tok-other",
                "state": "staging",
                "is_staging": True,
                "expires_at": NOW - datetime.timedelta(hours=30),
                "lease_expires_at": NOW - datetime.timedelta(hours=30),
                "recovery_deadline": NOW - datetime.timedelta(hours=10),
                "updated_at": NOW - datetime.timedelta(hours=31),
                "charged_bytes": 5_000_000,
                "batch_count": 5,
            },
        ]
        self.expired_attempts = [
            {
                "iwiki_id": "other",
                "domain_id": 3,
                "domain": "docs",
                "session_id": "sess-past-retention",
                "recovery_deadline": NOW - datetime.timedelta(hours=10),
            }
        ]
        self.terminal_batches = [
            {
                "iwiki_id": "personal",
                "domain_id": 2,
                "domain": "iwiki-mcp",
                "session_id": "sess-old-ready",
                "kind": "files",
                "ordinal": 0,
                "byte_count": 1024,
                "updated_at": NOW - datetime.timedelta(hours=40),
            }
        ]
        self.executed: list[str] = []
        self.advisory_locks: list[int] = []
        self.cleanup_calls: list[tuple] = []

    def connection_factory(self):
        db = self

        class _Cursor:
            def __init__(self) -> None:
                self._rows: list[tuple] = []

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def execute(self, query: str, params=None):
                db.executed.append(query)
                self._rows = db._handle(query, params)

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            @contextmanager
            def transaction(self):
                yield

            def cursor(self):
                return _Cursor()

        return _Conn()

    def _filter_match(self, row: dict, query: str, params) -> bool:
        iwiki_filter = None
        domain_filter = None
        values = list(params or [])
        if "iwiki_id = %s" in query and values:
            for idx, part in enumerate(query.split("= %s")[:-1]):
                if part.rstrip().endswith("iwiki_id"):
                    iwiki_filter = values[idx]
                elif part.rstrip().endswith("slug"):
                    domain_filter = values[idx]
        if iwiki_filter is not None and row["iwiki_id"] != iwiki_filter:
            return False
        if domain_filter is not None and row["domain"] != domain_filter:
            return False
        return True

    def _handle(self, query: str, params):
        if query.startswith("SET TRANSACTION") or query.startswith("SELECT set_config"):
            return []
        if query == "SELECT iwiki.publication_now()":
            return [(self.now,)]
        if "FROM iwiki.publication_policy WHERE singleton" in query:
            return [
                (
                    list(self.policy["limits"]),
                    self.policy["staging_retention_seconds"],
                    self.policy["superseded_retention_seconds"],
                    self.policy["session_ttl_seconds"],
                    self.policy["staging_cleanup_limit"],
                )
            ]
        if "FROM iwiki.publication_usage" in query and "mismatches" in query:
            total = sum(s["charged_bytes"] for s in self.sessions) + sum(
                b["byte_count"] for b in self.terminal_batches
            )
            return [(total, total, 0)]
        if "FROM iwiki.publication_usage u" in query and "ORDER BY u.expires_at" in query:
            rows = [
                (
                    s["iwiki_id"],
                    s["domain"],
                    s["session_id"],
                    s["owner_kind"],
                    s["quota_owner"],
                    s["state"],
                    s["is_staging"],
                    s["expires_at"],
                    s["lease_expires_at"],
                    s["recovery_deadline"],
                    s["updated_at"],
                    s["charged_bytes"],
                    s["batch_count"],
                )
                for s in self.sessions
                if s["is_staging"] or s["charged_bytes"] > 0
            ]
            for b in self.terminal_batches:
                rows.append(
                    (
                        b["iwiki_id"],
                        b["domain"],
                        b["session_id"],
                        "legacy",
                        "old-owner",
                        "ready",
                        False,
                        b["updated_at"],
                        b["updated_at"],
                        None,
                        b["updated_at"],
                        b["byte_count"],
                        1,
                    )
                )
            return rows
        if "SELECT count(*)::bigint FROM iwiki.code_graph_publication_attempts" in query:
            return [(len(self.expired_attempts),)]
        if "FROM iwiki.domains" in query and "SELECT iwiki_id, domain_id, slug" in query:
            result = []
            for iwiki_id, domain_id, slug in self.domains:
                row = {"iwiki_id": iwiki_id, "domain": slug}
                if self._filter_match(row, query, params):
                    result.append((iwiki_id, domain_id, slug))
            return result
        if "SELECT iwiki.cleanup_publication_staging(" in query:
            tenant, domain_id, retention, limit = params
            self.cleanup_calls.append((tenant, domain_id, retention, limit))
            cutoff = self.now - datetime.timedelta(
                seconds=max(retention, self.policy["staging_retention_seconds"])
            )
            kept = []
            removed = 0
            for s in self.sessions:
                if (
                    s["iwiki_id"] == tenant
                    and s["domain_id"] == domain_id
                    and s["state"] == "staging"
                    and s["lease_expires_at"] <= cutoff
                    and removed < limit
                ):
                    removed += 1
                else:
                    kept.append(s)
            self.sessions = kept
            self.expired_attempts = [
                a
                for a in self.expired_attempts
                if not (a["iwiki_id"] == tenant and a["domain_id"] == domain_id)
            ]
            self.terminal_batches = [
                b
                for b in self.terminal_batches
                if not (
                    b["iwiki_id"] == tenant
                    and b["domain_id"] == domain_id
                    and b["updated_at"] <= cutoff
                )
            ]
            return [(removed,)]
        if "FROM iwiki.code_graph_publication_attempts a" in query and "SELECT count" in query:
            return [
                (sum(1 for a in self.expired_attempts if self._filter_match(a, query, params)),)
            ]
        if (
            "FROM iwiki.code_graph_publication_sessions s" in query
            and "coalesce(sum(charged_bytes)" in query
        ):
            expiry_param = params[0]
            matched = [
                s
                for s in self.sessions
                if s["state"] == "staging"
                and (
                    min(s["lease_expires_at"], s["recovery_deadline"]) <= expiry_param
                    if "LEAST(" in query
                    else s["lease_expires_at"] <= expiry_param
                )
                and self._filter_match(s, query, params)
            ]
            return [
                (
                    len(matched),
                    sum(s["batch_count"] for s in matched),
                    sum(s["charged_bytes"] for s in matched),
                )
            ]
        if "SELECT count(*)::bigint, coalesce(sum(byte_count)" in query:
            matched = [
                b
                for b in self.terminal_batches
                if self._filter_match(b, query, params)
                and ("updated_at <=" not in query or b["updated_at"] <= params[0])
            ]
            return [(len(matched), sum(b["byte_count"] for b in matched))]
        if query.startswith("DELETE FROM iwiki.code_graph_publication_attempts target"):
            kept = []
            removed = []
            for a in self.expired_attempts:
                if a["recovery_deadline"] <= params[0] and self._filter_match(a, query, params):
                    removed.append((a["session_id"],))
                else:
                    kept.append(a)
            self.expired_attempts = kept
            return removed
        if "FOR UPDATE OF s SKIP LOCKED" in query and "u.charged_bytes" in query:
            matched = [
                (
                    s["iwiki_id"],
                    s["domain_id"],
                    s["session_id"],
                    s["snapshot_id"],
                    s["charged_bytes"],
                    s["batch_count"],
                )
                for s in self.sessions
                if s["state"] == "staging"
                and min(s["lease_expires_at"], s["recovery_deadline"]) <= self.now
                and self._filter_match(s, query, params)
            ]
            return matched
        if query.startswith("DELETE FROM iwiki.code_graph_publication_sessions"):
            tenant, domain_id, sid = params
            for idx, s in enumerate(self.sessions):
                if (
                    s["iwiki_id"] == tenant
                    and s["domain_id"] == domain_id
                    and s["session_id"] == sid
                    and s["state"] == "staging"
                    and min(s["lease_expires_at"], s["recovery_deadline"]) <= self.now
                ):
                    removed = self.sessions.pop(idx)
                    return [(removed["snapshot_id"],)]
            return []
        if query.startswith("DELETE FROM iwiki.code_graph_snapshots"):
            return []
        if "WHERE s.state <> 'staging'" in query and "FOR UPDATE OF s SKIP LOCKED" in query:
            return [
                (b["iwiki_id"], b["domain_id"], b["session_id"], b["kind"], b["ordinal"])
                for b in self.terminal_batches
                if self._filter_match(b, query, params)
            ]
        if query.startswith("DELETE FROM iwiki.code_graph_batches"):
            tenant, domain_id, sid, kind, ordinal = params
            for idx, b in enumerate(self.terminal_batches):
                if (
                    b["iwiki_id"] == tenant
                    and b["domain_id"] == domain_id
                    and b["session_id"] == sid
                    and b["kind"] == kind
                    and b["ordinal"] == ordinal
                ):
                    removed = self.terminal_batches.pop(idx)
                    return [(removed["byte_count"],)]
            return []
        if query.startswith("SELECT pg_advisory_xact_lock"):
            self.advisory_locks.append(int(params[0]))
            return [(None,)]
        if query.startswith("UPDATE iwiki.publication_policy SET"):
            limits, stag_ret, sup_ret, ttl, clean_lim = params
            self.policy = {
                "limits": list(limits),
                "staging_retention_seconds": stag_ret,
                "superseded_retention_seconds": sup_ret,
                "session_ttl_seconds": ttl,
                "staging_cleanup_limit": clean_lim,
            }
            return []
        raise AssertionError(f"unexpected SQL: {query}")


def test_inspect_publication_status_classifies_live_expired_retained_and_terminal():
    db = _FakeAdminDB()
    report = inspect_publication_status(
        "postgresql://unused",
        settings=HostedCodeGraphConfig(),
        iwiki_id="personal",
        connection_factory=db.connection_factory,
    )
    assert report["policy"]["matches_config"] is True
    server = report["server"]
    assert server["accounting_consistent"] is True
    assert server["live_sessions"] == 1
    assert server["expired_sessions"] == 2
    assert server["terminal_sessions_with_bytes"] == 1
    assert server["live_charged_bytes"] == 93_227_215
    assert server["expired_charged_bytes"] == 174_523_305 + 5_000_000
    assert server["terminal_charged_bytes"] == 1024
    assert server["reclaimable_past_retention_sessions"] == 1
    assert server["reclaimable_past_retention_bytes"] == 5_000_000 + 1024
    assert server["reclaimable_expired_sessions"] == 2
    assert server["reclaimable_expired_bytes"] == 174_523_305 + 5_000_000 + 1024
    assert server["expired_attempts"] == 1

    # iwiki_id filter narrows owners/sessions while keeping global server totals exact.
    by_owner = {o["quota_owner"]: o for o in report["owners"]}
    assert set(by_owner) == {"tok-aiop", "old-owner"}
    aiop = by_owner["tok-aiop"]
    assert aiop["total_charged_bytes"] == 174_523_305 + 93_227_215
    assert aiop["remaining_staged_bytes"] == 268_435_456 - (174_523_305 + 93_227_215)
    assert aiop["reclaimable_past_retention_bytes"] == 0
    assert aiop["reclaimable_expired_bytes"] == 174_523_305

    statuses = {s["session_id"]: s["status"] for s in report["sessions"]}
    assert statuses == {
        "sess-live": "live",
        "sess-expired-retained": "expired_retained",
        "sess-old-ready": "terminal_past_retention",
    }


def test_cleanup_admin_default_include_retained_and_dry_run_protect_live():
    db = _FakeAdminDB()
    with pytest.raises(ValueError, match="--domain requires --iwiki"):
        cleanup_publication_staging_admin(
            "postgresql://unused",
            domain="aioperator",
            connection_factory=db.connection_factory,
        )
    with pytest.raises(ValueError, match="limit must be"):
        cleanup_publication_staging_admin(
            "postgresql://unused",
            limit=0,
            connection_factory=db.connection_factory,
        )

    preview = cleanup_publication_staging_admin(
        "postgresql://unused",
        dry_run=True,
        connection_factory=db.connection_factory,
    )
    assert preview["dry_run"] is True
    assert preview["candidate_sessions"] == 1
    assert preview["candidate_bytes"] == 5_000_000 + 1024
    assert preview["live_sessions_preserved"] == 1
    assert len(db.sessions) == 3

    default_run = cleanup_publication_staging_admin(
        "postgresql://unused",
        connection_factory=db.connection_factory,
    )
    assert default_run["reclaimed_sessions"] == 1
    assert default_run["reclaimed_bytes"] == 5_000_000 + 1024
    assert default_run["reclaimed_batches"] == 6
    assert default_run["live_sessions_preserved"] == 1
    assert {s["session_id"] for s in db.sessions} == {"sess-live", "sess-expired-retained"}

    retained_preview = cleanup_publication_staging_admin(
        "postgresql://unused",
        iwiki_id="personal",
        domain="aioperator",
        include_retained=True,
        dry_run=True,
        connection_factory=db.connection_factory,
    )
    assert retained_preview["candidate_sessions"] == 1
    assert retained_preview["candidate_bytes"] == 174_523_305
    assert len(db.sessions) == 2

    reclaimed = cleanup_publication_staging_admin(
        "postgresql://unused",
        iwiki_id="personal",
        domain="aioperator",
        include_retained=True,
        connection_factory=db.connection_factory,
    )
    assert reclaimed["reclaimed_sessions"] == 1
    assert reclaimed["reclaimed_batches"] == 54
    assert reclaimed["reclaimed_bytes"] == 174_523_305
    assert reclaimed["live_sessions_preserved"] == 1
    assert reclaimed["live_bytes_preserved"] == 93_227_215
    assert [s["session_id"] for s in db.sessions] == ["sess-live"]


def test_sync_publication_policy_uses_advisory_lock_and_respects_dry_run():
    db = _FakeAdminDB()
    updated = HostedCodeGraphConfig(
        max_publisher_staged_bytes=536_870_912,
        staging_retention_seconds=3600,
    )
    dry = sync_publication_policy(
        "postgresql://unused",
        updated,
        dry_run=True,
        connection_factory=db.connection_factory,
    )
    assert dry["dry_run"] is True
    assert dry["changed"] is True
    assert db.advisory_locks == []
    assert db.policy["limits"][3] == 268_435_456

    applied = sync_publication_policy(
        "postgresql://unused",
        updated,
        connection_factory=db.connection_factory,
    )
    assert applied["changed"] is True
    assert applied["after"]["max_publisher_staged_bytes"] == 536_870_912
    assert applied["after"]["staging_retention_seconds"] == 3600
    assert db.advisory_locks == [7595435311942266218]
    assert db.policy["limits"][3] == 536_870_912

    noop = sync_publication_policy(
        "postgresql://unused",
        updated,
        connection_factory=db.connection_factory,
    )
    assert noop["changed"] is False


def _sample_batch() -> SnapshotBatch:
    payload = canonical_json_bytes([{"file_id": "f1"}])
    return SnapshotBatch(
        kind="files",
        ordinal=0,
        row_count=1,
        byte_count=len(payload),
        payload_hash=canonical_bytes_sha256(payload, prefix=True),
        payload=payload,
    )


def _sample_header() -> SnapshotHeader:
    return SnapshotHeader(
        protocol_version=1,
        schema_version=2,
        repository_id="docs",
        source_fingerprint="src",
        parser_fingerprint="parser",
        normalizer_version="n1",
        unicode_data_version="15.1",
        languages=("python",),
        expected_counts={"repositories": 1, "files": 1, "symbols": 0, "relations": 0},
        graph_payload_revision="sha256:" + "a" * 64,
    )


def _make_store(owner: str = "owner-1") -> PostgresCodeGraphStore:
    return PostgresCodeGraphStore(
        "postgresql://unused",
        "wiki-a",
        "docs",
        owner,
        lock_timeout_ms=5000,
        session_ttl_seconds=900,
        staging_retention_seconds=86400,
        staging_cleanup_limit=100,
        require_database_principal=False,
    )


def test_publish_batch_reclaims_past_retention_on_iq002_and_retries_once(monkeypatch, caplog):
    store = _make_store("owner-1")
    session = PublicationSession("sid-1", NOW.isoformat(), None, 0, 1000, 1_000_000)
    batch = _sample_batch()
    attempts = {"calls": 0}

    def fake_once(_session, _batch):
        attempts["calls"] += 1
        if attempts["calls"] == 1:
            raise _FakeQuotaError("IQ002")
        return {"accepted": True}

    monkeypatch.setattr(store, "_publish_batch_once", fake_once)
    monkeypatch.setattr(store, "_reclaim_expired_staging_on_quota", lambda: 1)

    with caplog.at_level(logging.INFO, logger="iwiki_mcp.postgres.codegraph"):
        result = store.publish_batch(session, batch)
    assert result == {"accepted": True}
    assert attempts["calls"] == 2
    assert any(
        "code_graph_quota_reclaimed operation=batch reclaimed_sessions=1" in record.getMessage()
        for record in caplog.records
    )


def test_quota_refusal_logs_redacted_warning_for_begin_and_batch(monkeypatch, caplog):
    store = _make_store("tok-secret-owner")
    session = PublicationSession("sid-secret", NOW.isoformat(), None, 0, 1000, 1_000_000)
    batch = _sample_batch()

    @contextmanager
    def failing_begin_tx(*_args, **_kwargs):
        raise _FakeQuotaError("IQ001")
        yield  # pragma: no cover

    monkeypatch.setattr(store, "_publication_transaction", failing_begin_tx)
    with caplog.at_level(logging.WARNING, logger="iwiki_mcp.postgres.codegraph"):
        begin_reply = store.begin(_sample_header())
    assert begin_reply["error"] == "publication_quota_exceeded"
    assert begin_reply["resource"] == "sessions"

    monkeypatch.setattr(
        store,
        "_publish_batch_once",
        lambda *_args: (_ for _ in ()).throw(_FakeQuotaError("IQ002")),
    )
    monkeypatch.setattr(store, "_reclaim_expired_staging_on_quota", lambda: 0)
    with caplog.at_level(logging.WARNING, logger="iwiki_mcp.postgres.codegraph"):
        batch_reply = store.publish_batch(session, batch)
    assert batch_reply["error"] == "publication_quota_exceeded"
    assert batch_reply["resource"] == "staged_bytes"

    messages = [record.getMessage() for record in caplog.records]
    assert "code_graph_quota_refused operation=begin resource=sessions" in messages
    assert (
        f"code_graph_quota_refused operation=batch resource=staged_bytes "
        f"batch_bytes={batch.byte_count}"
    ) in messages
    joined = "\n".join(messages)
    assert "tok-secret-owner" not in joined
    assert "sid-secret" not in joined


@pytest.mark.parametrize(
    "attempt_row,expected_key,expected_val",
    [
        (None, "error", "unauthorized"),
        ((NOW - datetime.timedelta(seconds=5), {"state": "ready"}), "error", "session_expired"),
        ((NOW + datetime.timedelta(seconds=60), None), "error", "session_expired"),
        (
            (NOW + datetime.timedelta(seconds=60), {"state": "ready", "snapshot_revision": "r1"}),
            "state",
            "ready",
        ),
    ],
)
def test_abort_falls_back_to_attempt_when_session_cleaned(
    monkeypatch, attempt_row, expected_key, expected_val
):
    store = _make_store("owner-1")

    class _FakeCursor:
        def execute(self, _query, _params=None):
            return None

        def fetchone(self):
            return attempt_row

    @contextmanager
    def fake_tx(*_args, **_kwargs):
        yield _FakeCursor(), 1

    monkeypatch.setattr(store, "_publication_transaction", fake_tx)
    monkeypatch.setattr(store, "_database_now", lambda _cursor: NOW)
    monkeypatch.setattr(store, "_load_session", lambda *_args: None)

    reply = store.abort(
        PublicationSession("sid-1", NOW.isoformat(), None, 0, 1000, 1_000_000)
    )
    assert reply[expected_key] == expected_val


def test_admin_publication_parser_and_skip_auto_migration(monkeypatch, tmp_path):
    assert admin.is_admin_command(["publication", "status"])
    parser = admin.build_parser()
    parsed = parser.parse_args(
        [
            "publication",
            "cleanup",
            "--config",
            "server.toml",
            "--iwiki",
            "personal",
            "--domain",
            "aioperator",
            "--include-retained",
            "--dry-run",
            "--limit",
            "25",
            "--json",
        ]
    )
    assert parsed.command == "publication"
    assert parsed.publication_command == "cleanup"
    assert parsed.include_retained is True
    assert parsed.dry_run is True
    assert parsed.limit == 25

    with pytest.raises(SystemExit):
        parser.parse_args(["publication", "status", "--project", "/tmp/p"])

    migrate_flags = []

    def fake_service(_path, _env, *, migrate=True):
        migrate_flags.append(migrate)
        return SimpleNamespace(
            dsn="postgresql://unused",
            config=SimpleNamespace(
                code_graph=HostedCodeGraphConfig(),
                server=SimpleNamespace(lock_timeout_ms=5000),
            ),
        )

    monkeypatch.setattr(admin, "_service", fake_service)
    monkeypatch.setattr(
        admin,
        "inspect_publication_status",
        lambda *_args, **_kwargs: {"ok": True},
    )
    out = StringIO()
    rc = admin.run(
        ["publication", "status", "--config", str(tmp_path / "c.toml"), "--json"],
        stdout=out,
        stderr=StringIO(),
    )
    assert rc == 0
    assert migrate_flags == [False]
    assert json.loads(out.getvalue()) == {"ok": True}


class _AbortPeer:
    def __init__(self, abort_reply, *, support=None):
        self.abort_reply = abort_reply
        self.support = {} if support is None else support
        self.calls = []
        self.session = PublicationSession(
            "sid-pinned",
            (
                datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(hours=1)
            ).isoformat(),
            None,
            0,
            1,
            5_000_000,
        )

    def check_resume_support(self):
        return {}

    def check_abort_resume_support(self):
        self.calls.append("abort_capabilities")
        return self.support

    def begin(self, _header, **_kwargs):
        return self.session

    def inspect(self, _session, cursor=None):
        return {"error": "remote_mcp_failed", "reason": "timeout"}

    def abort(self, session):
        self.calls.append(("abort", session.session_id))
        return self.abort_reply


def _mcp_project(tmp_path):
    root = create_sqlite_project(tmp_path)
    cfg = root / ".iwiki.toml"
    cfg.write_text(
        cfg.read_text().replace('publish_mode = "sqlite"', 'publish_mode = "mcp"')
    )
    return root


def _seed_pinned_session(project, monkeypatch):
    peer = _AbortPeer({"state": "aborted"})
    monkeypatch.setattr(application, "McpSnapshotPublisher", lambda _transport: peer)
    with pytest.raises(application.CodeGraphResumeError, match="resume_transport_failed"):
        application.resume_project(str(project), environ=ENV)
    return peer


@pytest.mark.parametrize(
    "abort_reply,expected_state,expected_aborted,expected_unknown",
    [
        ({"state": "aborted"}, "aborted", True, False),
        (
            {"state": "ready", "snapshot_revision": "sha256:" + "c" * 64},
            "ready",
            False,
            False,
        ),
        ({"error": "session_expired"}, "expired", False, True),
    ],
)
def test_code_publish_abort_resume_clears_pin_on_terminal_outcomes(
    tmp_path,
    monkeypatch,
    abort_reply,
    expected_state,
    expected_aborted,
    expected_unknown,
):
    project = _mcp_project(tmp_path)
    _seed_pinned_session(project, monkeypatch)
    peer = _AbortPeer(abort_reply)
    monkeypatch.setattr(application, "McpSnapshotPublisher", lambda _transport: peer)

    out, err = StringIO(), StringIO()
    rc = admin.run(
        ["code", "publish", "--project", str(project), "--abort-resume", "--json"],
        environ=ENV,
        stdout=out,
        stderr=err,
    )
    assert rc == 0
    payload = json.loads(out.getvalue())
    assert payload["state"] == expected_state
    assert payload["aborted"] is expected_aborted
    assert payload["outcome_unknown"] is expected_unknown
    assert peer.calls == ["abort_capabilities", ("abort", "sid-pinned")]

    # Second run reports absent because the local pin was removed.
    second_out = StringIO()
    assert (
        admin.run(
            ["code", "publish", "--project", str(project), "--abort-resume", "--json"],
            environ=ENV,
            stdout=second_out,
            stderr=StringIO(),
        )
        == 0
    )
    assert json.loads(second_out.getvalue()) == {
        "state": "absent",
        "aborted": False,
        "outcome_unknown": False,
    }


def test_code_publish_abort_resume_preserves_pin_on_error_and_incompatible_peer(
    tmp_path, monkeypatch
):
    project = _mcp_project(tmp_path)
    _seed_pinned_session(project, monkeypatch)

    # Mutually exclusive flags are rejected as usage error (exit 2).
    assert (
        admin.run(
            [
                "code",
                "publish",
                "--project",
                str(project),
                "--resume",
                "--abort-resume",
                "--json",
            ],
            environ=ENV,
            stdout=StringIO(),
            stderr=StringIO(),
        )
        == 2
    )

    # Incompatible peer (older server without require_session_binding on abort) exits 2.
    old_peer = _AbortPeer(
        {"state": "aborted"}, support={"error": "incompatible_peer"}
    )
    monkeypatch.setattr(application, "McpSnapshotPublisher", lambda _transport: old_peer)
    out = StringIO()
    rc = admin.run(
        ["code", "publish", "--project", str(project), "--abort-resume", "--json"],
        environ=ENV,
        stdout=out,
        stderr=StringIO(),
    )
    assert rc == 2
    assert json.loads(out.getvalue())["error"] == "resume_incompatible"
    assert old_peer.calls == ["abort_capabilities"]

    # Transient transport failure exits 1 and preserves local pin for retry.
    busy_peer = _AbortPeer({"error": "busy"})
    monkeypatch.setattr(application, "McpSnapshotPublisher", lambda _transport: busy_peer)
    out2 = StringIO()
    rc2 = admin.run(
        ["code", "publish", "--project", str(project), "--abort-resume", "--json"],
        environ=ENV,
        stdout=out2,
        stderr=StringIO(),
    )
    assert rc2 == 1
    assert json.loads(out2.getvalue())["error"] == "resume_busy"

    # Rotated token is refused before contacting remote.
    changed_env = {**ENV, "IWIKI_CODE_GRAPH_MCP_TOKEN": "rotated-secret"}
    out3 = StringIO()
    rc3 = admin.run(
        ["code", "publish", "--project", str(project), "--abort-resume", "--json"],
        environ=changed_env,
        stdout=out3,
        stderr=StringIO(),
    )
    assert rc3 == 1
    assert json.loads(out3.getvalue())["error"] == "resume_access_denied"
    assert "token-secret-value" not in out3.getvalue()
    assert "rotated-secret" not in out3.getvalue()


def test_mcp_transport_checks_abort_resume_schema_and_binds_abort():
    calls = []

    class _FakeSession:
        def __init__(self, abort_props):
            self.abort_props = abort_props

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def initialize(self):
            return None

        async def list_tools(self, cursor=None):
            return SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="wiki_code_publish_abort",
                        inputSchema={"properties": self.abort_props},
                    )
                ],
                nextCursor=None,
            )

        async def call_tool(self, name, arguments):
            calls.append((name, dict(arguments)))
            if name == "wiki_bind":
                payload = {
                    "primary": "docs",
                    "read": ["docs"],
                    "write": ["docs"],
                    "binding_source": "session",
                }
            else:
                payload = {"state": "aborted", "binding_source": "session"}
            return SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(text=json.dumps(payload))],
            )

    old_publisher = McpSnapshotPublisher(
        RemoteMcpTransport(
            environ=ENV,
            primary="docs",
            verify_binding=True,
            session_factory=lambda _u, _h: _FakeSession({"session_id": {}}),
        )
    )
    assert old_publisher.check_abort_resume_support()["error"] == "incompatible_peer"

    new_publisher = McpSnapshotPublisher(
        RemoteMcpTransport(
            environ=ENV,
            primary="docs",
            verify_binding=True,
            session_factory=lambda _u, _h: _FakeSession(
                {"session_id": {}, "require_session_binding": {}}
            ),
        )
    )
    assert new_publisher.check_abort_resume_support() == {}
    session = PublicationSession("sid-1", NOW.isoformat(), None, 0, 1000, 1_000_000)
    reply = new_publisher.abort(session)
    assert reply["state"] == "aborted"
    assert (
        "wiki_code_publish_abort",
        {"session_id": "sid-1", "require_session_binding": True},
    ) in calls
