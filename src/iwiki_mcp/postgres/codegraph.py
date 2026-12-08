"""PostgreSQL code-graph publication sessions and atomic snapshot activation."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from functools import wraps
from dataclasses import asdict, replace
import datetime
import hmac
import json
import logging
import re
import secrets
import time
from typing import Any, ContextManager, Iterator

import psycopg
from psycopg.types.json import Jsonb

from ..codegraph.canonical import canonical_sha256
from ..codegraph.context import (
    KNOWN_RELATIONS,
    ContextRequest,
    relation_from_row,
)
from ..codegraph.linking import (
    MarkdownPageSnapshot,
    SelectorError,
    index_selector_snapshot,
    links_stale,
    markdown_revision,
    resolve_selectors,
)
from ..codegraph.models import ContextNode, ContextRelation, SearchResult
from ..codegraph.publication import (
    PublicationSession,
    SnapshotBatch,
    SnapshotHeader,
    graph_payload_revision,
    header_payload,
)
from ..codegraph.config import KNOWN_LANGUAGES
from ..codegraph.query import (
    MATCH_RANK,
    ValidatedSearchRequest,
    normalized_path_prefix,
    result_key,
    search_result_from_row,
)
from ..codegraph.reader import EMPTY_CONTEXT_RESULT, MISSING_READ_RESULT
from .store import validate_direct_principal


LOGGER = logging.getLogger(__name__)

_FILE_INSERT_BATCH_SIZE = 1000
_SYMBOL_INSERT_BATCH_SIZE = 1000
_RELATION_INSERT_BATCH_SIZE = 1000
_WIKI_LINK_INSERT_BATCH_SIZE = 1000
_MATERIALIZE_CHUNK_BYTES = 16 * 1024 * 1024
_LOCK_NAMESPACE = 0x4957494B
_LOCK_NOT_AVAILABLE = "55P03"
_QUERY_CANCELED = "57014"
_SQLSTATE_PATTERN = re.compile(r"^[0-9A-Z]{5}$")
_ROW_KINDS = ("repositories", "files", "symbols", "relations")


def _error(code: str, hint: str, **extra: object) -> dict[str, object]:
    return {"error": code, "hint": hint, **extra}


_UNAUTHORIZED = _error(
    "unauthorized", "this publisher does not own the session"
)
_EXPIRED = _error("session_expired", "begin a new publication session")
_INCOMPLETE = _error(
    "snapshot_incomplete", "publish every expected batch before finalizing"
)
_BATCH_CONFLICT = _error(
    "batch_conflict", "resend the identical batch or begin a new session"
)
_SNAPSHOT_CONFLICT = _error(
    "snapshot_conflict", "begin a new publication session and retry"
)
_MARKDOWN_UNAVAILABLE = _error(
    "markdown_unavailable", "reindex against the current Markdown revision"
)
_BUSY = _error(
    "busy", "another publication holds this domain", retryable=True
)
_STATEMENT_TIMEOUT = _error(
    "statement_timeout",
    "a database statement timed out during publication; retry or inspect server diagnostics",
    retryable=True,
)
_REVISION_MISMATCH = _error(
    "revision_mismatch", "rebuild the snapshot from the current graph payload"
)
_INVALID_BATCH = _error(
    "invalid_batch", "send batches that match the declared header"
)


_INVALID_ATTEMPT = _error("invalid_attempt", "check the recovery key, deadline and limits")
_BIND_REQUIRED = _error(
    "binding_not_selected", "call wiki_bind to select a primary domain for this session"
)
_INVALID_CURSOR = _error("invalid_cursor", "use the continuation returned for this session")
_RECOVERY_SECONDS = 86400
_ATTEMPT_KEY = re.compile(r"[A-Za-z0-9_-]{16,128}")
_RECEIPT_CURSOR = re.compile(
    r"(repositories|files|symbols|relations):(0|[1-9][0-9]{0,9}):[0-9a-f]{32}"
)


class _AttemptExpired(Exception):
    """Roll back tentative writes before reporting an expired upload."""


class _InvalidRecoveryDeadline(Exception):
    """Roll back tentative writes before reporting an out-of-range deadline."""


def _report_publication_error(operation):
    @wraps(operation)
    def wrapped(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except _AttemptExpired:
            return dict(_EXPIRED)
        except _InvalidRecoveryDeadline:
            return dict(_INVALID_ATTEMPT)
        except psycopg.Error as error:
            resource = {"IQ001": "sessions", "IQ002": "staged_bytes"}.get(error.sqlstate)
            if resource:
                return _error(
                    "publication_quota_exceeded", "retry when publication capacity is available",
                    resource=resource,
                )
            if error.sqlstate == "IQ003":
                return dict(_EXPIRED)
            if error.sqlstate in {_LOCK_NOT_AVAILABLE, "40001", "40P01"}:
                return dict(_BUSY)
            if error.sqlstate == _QUERY_CANCELED:
                return dict(_STATEMENT_TIMEOUT)
            if error.sqlstate == "42501":
                return dict(_UNAUTHORIZED)
            raise
    return wrapped


_FINALIZE_STAGES = frozenset({
    "authorize",
    "load_session",
    "materialize",
    "payload_revision",
    "markdown_pages",
    "derive_links",
    "advisory_lock",
    "preconditions",
    "insert_files",
    "insert_symbols",
    "insert_relations",
    "insert_wiki_links",
    "activate_state",
    "delete_batches",
    "commit_deadline",
    "commit",
})
_REFRESH_STAGES = frozenset({
    "load_active",
    "markdown_pages",
    "snapshot_rows",
    "derive_links",
    "delete_wiki_links",
    "insert_wiki_links",
    "update_snapshot",
    "commit",
})
_ALLOWED_OUTCOMES = frozenset({
    "ready",
    "missing_snapshot",
    "unauthorized",
    "session_expired",
    "snapshot_incomplete",
    "batch_conflict",
    "snapshot_conflict",
    "markdown_unavailable",
    "busy",
    "statement_timeout",
    "revision_mismatch",
    "invalid_batch",
    "invalid_attempt",
    "binding_not_selected",
    "publication_quota_exceeded",
    "failed",
})


def _allowlisted_sqlstate(exc: BaseException) -> str:
    if isinstance(exc, psycopg.Error):
        state = getattr(exc, "sqlstate", None)
        if isinstance(state, str) and _SQLSTATE_PATTERN.fullmatch(state):
            return state
    return "none"


def _classify_exception(exc: BaseException) -> str:
    if isinstance(exc, _AttemptExpired):
        return "session_expired"
    if isinstance(exc, _InvalidRecoveryDeadline):
        return "invalid_attempt"
    if isinstance(exc, SelectorError):
        return "selector_error"
    if isinstance(exc, psycopg.Error):
        state = _allowlisted_sqlstate(exc)
        if state == _QUERY_CANCELED:
            return "statement_timeout"
        if state in {_LOCK_NOT_AVAILABLE, "40001", "40P01"}:
            return "lock_or_serialization"
        if state in {"IQ001", "IQ002"}:
            return "publication_quota_exceeded"
        if state == "IQ003":
            return "session_expired"
        if state == "42501":
            return "insufficient_privilege"
        if state.startswith("23"):
            return "integrity_error"
        if state.startswith("22"):
            return "data_error"
        if state.startswith("53"):
            return "insufficient_resources"
        if state.startswith("54"):
            return "program_limit"
        if state.startswith("57"):
            return "operator_intervention"
        if state.startswith("08"):
            return "connection_error"
        if isinstance(exc, psycopg.OperationalError):
            return "operational_error"
        return "database_error"
    if isinstance(exc, (ValueError, TypeError, KeyError)):
        return "payload_error"
    if isinstance(exc, MemoryError):
        return "memory_error"
    return "unexpected_error"


def _outcome_label(result: dict[str, object]) -> str:
    candidate = result.get("error") or result.get("state")
    if isinstance(candidate, str) and candidate in _ALLOWED_OUTCOMES:
        return candidate
    return "failed"


class _StageMetrics:
    """Operator-only safe timing and count telemetry for one graph operation."""

    def __init__(self, allowed_stages: frozenset[str], initial_stage: str) -> None:
        self._allowed = allowed_stages
        self._started = time.monotonic()
        self._stage_started = self._started
        self.stage = initial_stage if initial_stage in allowed_stages else "authorize"
        self.durations_ms: dict[str, int] = {}
        self.counts: dict[str, int] = {}

    def _close_stage(self, now: float) -> None:
        elapsed = max(0, int((now - self._stage_started) * 1000))
        self.durations_ms[self.stage] = self.durations_ms.get(self.stage, 0) + elapsed
        self._stage_started = now

    def enter(self, stage: str) -> None:
        if stage not in self._allowed:
            return
        now = time.monotonic()
        self._close_stage(now)
        self.stage = stage

    def set_counts(self, **counts: int) -> None:
        for key, value in counts.items():
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                self.counts[key] = value

    def _format_fields(self) -> str:
        total_ms = max(0, int((time.monotonic() - self._started) * 1000))
        parts = [f"total_ms={total_ms}"]
        for key in (
            "batches",
            "staged_bytes",
            "files",
            "symbols",
            "relations",
            "pages",
            "wiki_links",
            "selector_errors",
        ):
            if key in self.counts:
                parts.append(f"{key}={self.counts[key]}")
        for stage in (
            "materialize",
            "payload_revision",
            "markdown_pages",
            "snapshot_rows",
            "derive_links",
            "advisory_lock",
            "insert_files",
            "insert_symbols",
            "insert_relations",
            "delete_wiki_links",
            "insert_wiki_links",
            "activate_state",
            "delete_batches",
            "update_snapshot",
            "commit",
        ):
            if stage in self.durations_ms:
                parts.append(f"{stage}_ms={self.durations_ms[stage]}")
        return " ".join(parts)

    def log_outcome(self, event: str, outcome: str) -> None:
        self._close_stage(time.monotonic())
        safe_outcome = outcome if outcome in _ALLOWED_OUTCOMES else "failed"
        LOGGER.info(
            "%s outcome=%s stage=%s %s",
            event,
            safe_outcome,
            self.stage,
            self._format_fields(),
        )

    def log_failure(self, event: str, exc: BaseException) -> None:
        self._close_stage(time.monotonic())
        LOGGER.error(
            "%s outcome=failed stage=%s error_class=%s sqlstate=%s %s",
            event,
            self.stage,
            _classify_exception(exc),
            _allowlisted_sqlstate(exc),
            self._format_fields(),
        )


def _receipt_cursor(key: str, session_id: str, kind: str, ordinal: int) -> str:
    position = f"{kind}:{ordinal}"
    signature = hmac.digest(bytes.fromhex(key), f"{session_id}:{position}".encode(), "sha256")
    return f"{position}:{signature[:16].hex()}"


def _current_markdown_revision(cursor, iwiki_id, domain_id: int) -> str:
    """Hash the domain's current Markdown exactly as a publication does."""
    cursor.execute(
        "SELECT slug, markdown FROM iwiki.pages "
        "WHERE iwiki_id = %s AND domain_id = %s ORDER BY slug",
        (iwiki_id, domain_id),
    )
    return markdown_revision(
        tuple(
            MarkdownPageSnapshot(slug=slug, markdown=markdown)
            for slug, markdown in cursor.fetchall()
        )
    )


class PostgresCodeGraphStore:
    """Publish tenant-scoped graph snapshots with fixed non-transferable owners."""

    # Cleanup runs on a background worker, not inside a publication, so it
    # carries no wall-clock deadline: nothing is waiting on it. The cycle
    # ceiling only stops one cycle running unboundedly against a pathological
    # backlog; it sits far above the ~30000 rows one publication adds, so a
    # ceiling-limited cycle still drains faster than publications accumulate.
    _RECEIPT_PAGE_SIZE = 256
    _CLEANUP_BATCH_ROWS = 10000
    _CLEANUP_CYCLE_ROWS = 200000

    def __init__(
        self,
        dsn: str,
        iwiki_id: str,
        domain: str,
        owner_id: str,
        *,
        lock_timeout_ms: int,
        session_ttl_seconds: int,
        staging_retention_seconds: int,
        staging_cleanup_limit: int,
        superseded_retention_seconds: int = 86400,
        superseded_cleanup_limit: int = 2,
        connection_factory: Callable[[], ContextManager[psycopg.Connection]] | None = None,
        require_database_principal: bool = False,
        clock: Callable[[], datetime.datetime] | None = None,
        issue_ticket: Callable[[str, dict], bytes] | None = None,
        cleanup_binding: object | None = None,
        cleanup_settings: object | None = None,
    ) -> None:
        self._dsn = dsn
        self._issue_ticket = issue_ticket
        self.iwiki_id = iwiki_id
        self.domain = domain
        self.owner_id = owner_id
        self._legacy_sessions_only = False
        self._last_materialize_stats = (0, 0)
        self._lock_timeout_ms = lock_timeout_ms
        self._session_ttl_seconds = session_ttl_seconds
        self._staging_retention_seconds = staging_retention_seconds
        self._superseded_retention_seconds = superseded_retention_seconds
        self._superseded_cleanup_limit = superseded_cleanup_limit
        self._staging_cleanup_limit = staging_cleanup_limit
        # Only set for the direct (`publish_mode = "postgres"`) publisher,
        # which runs with no hosted server and therefore no maintenance
        # runtime to sweep on its behalf -- see `begin`'s R7 fallback.
        self._cleanup_binding = cleanup_binding
        self._cleanup_settings = cleanup_settings
        self._connection_factory = connection_factory or (
            lambda: psycopg.connect(dsn)
        )
        self._clock = clock or (
            lambda: datetime.datetime.now(datetime.timezone.utc)
        )
        if require_database_principal and validate_direct_principal(
            dsn,
            iwiki_id=iwiki_id,
            read_domains=(domain,),
            write_domains=(domain,),
            connection_factory=self._connection_factory,
        ) is not None:
            raise ValueError("invalid_config")

    # -- infrastructure -------------------------------------------------

    @contextmanager
    def _connection(self) -> Iterator[psycopg.Connection]:
        """One connection, many transactions.

        Cleanup commits per batch, so binding a connection to a single
        transaction would mean one connect per 10,000 rows — roughly ninety
        of them to drain a million. The factory yields a context manager, as
        `AuthStore` and `postgres/store.py` already require, so a pooled
        connection returns to its pool instead of being closed.
        """
        with self._connection_factory() as connection:
            yield connection

    @contextmanager
    def _transaction_on(
        self, connection: psycopg.Connection
    ) -> Iterator[psycopg.Cursor]:
        with connection.transaction():
            with connection.cursor() as cursor:
                yield cursor

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Cursor]:
        with self._connection() as connection:
            with self._transaction_on(connection) as cursor:
                yield cursor

    @contextmanager
    def _publication_transaction(self, operation, claims):
        # Issue on the authentication connection before acquiring a publication connection.
        ticket = self._issue_ticket(operation, claims) if self._issue_ticket else None
        with self._transaction() as cursor:
            if operation == "inspect":
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            else:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            cursor.execute(
                "SELECT set_config('lock_timeout', %s, true)",
                (f"{self._lock_timeout_ms}ms",),
            )
            domain_id = self._domain_id(cursor)
            if operation == "begin":
                self._cleanup_staging(cursor, domain_id)
            cursor.execute(
                "SELECT iwiki.authorize_code_publication(%s,%s,%s,%s,%s,%s,%s,%s)",
                (self.iwiki_id, domain_id, self.owner_id, operation, Jsonb(claims), ticket,
                 claims.get("generated_session_id"), claims.get("generated_snapshot_id")),
            )
            yield cursor, domain_id

    def _domain_id(self, cursor) -> int:
        cursor.execute(
            "SELECT domain_id FROM iwiki.domains "
            "WHERE iwiki_id = %s AND slug = %s",
            (self.iwiki_id, self.domain),
        )
        row = cursor.fetchone()
        if row is None:
            raise ValueError("scope_mismatch")
        return row[0]

    def _domain_state(self, cursor, domain_id: int) -> tuple[int, str | None]:
        cursor.execute(
            "INSERT INTO iwiki.code_graph_domain_state (iwiki_id, domain_id) "
            "VALUES (%s, %s) ON CONFLICT (iwiki_id, domain_id) DO NOTHING",
            (self.iwiki_id, domain_id),
        )
        cursor.execute(
            "SELECT domain_lock_id, active_snapshot_id "
            "FROM iwiki.code_graph_domain_state "
            "WHERE iwiki_id = %s AND domain_id = %s",
            (self.iwiki_id, domain_id),
        )
        return cursor.fetchone()

    def _markdown_generation(self, cursor, domain_id: int) -> int:
        cursor.execute(
            "SELECT markdown_generation FROM iwiki.domains "
            "WHERE iwiki_id = %s AND domain_id = %s",
            (self.iwiki_id, domain_id),
        )
        return cursor.fetchone()[0]

    def _active_revision(self, cursor, domain_id: int) -> str | None:
        cursor.execute(
            "SELECT s.snapshot_revision "
            "FROM iwiki.code_graph_domain_state d "
            "JOIN iwiki.code_graph_snapshots s "
            "ON s.iwiki_id = d.iwiki_id AND s.domain_id = d.domain_id "
            "AND s.snapshot_id = d.active_snapshot_id "
            "WHERE d.iwiki_id = %s AND d.domain_id = %s",
            (self.iwiki_id, domain_id),
        )
        row = cursor.fetchone()
        return row[0] if row is not None else None

    def _load_session(self, cursor, domain_id: int, session_id: str):
        cursor.execute(
            "SELECT s.snapshot_id, s.owner_id, s.state, s.lease_expires_at, "
            "s.base_snapshot_revision, s.captured_markdown_generation, "
            "s.terminal_result, s.recovery_deadline, a.max_batch_rows, a.max_batch_bytes "
            "FROM iwiki.code_graph_publication_sessions s "
            "LEFT JOIN iwiki.code_graph_publication_attempts a "
            "USING (iwiki_id, domain_id, session_id) "
            "WHERE s.iwiki_id = %s AND s.domain_id = %s AND s.session_id = %s "
            "FOR UPDATE OF s",
            (self.iwiki_id, domain_id, session_id),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        return {
            "snapshot_id": row[0],
            "owner_id": row[1],
            "state": row[2],
            "lease_expires_at": row[3],
            "base_snapshot_revision": row[4],
            "captured_markdown_generation": row[5],
            "terminal_result": row[6],
            "recovery_deadline": row[7],
            "max_batch_rows": row[8],
            "max_batch_bytes": row[9],
        }

    def restrict_to_legacy_sessions(self) -> None:
        """Restrict this request's store when its hosted binding is defaulted."""
        self._legacy_sessions_only = True

    def _session_access(self, record) -> dict[str, object] | None:
        if record is None or record["owner_id"] != self.owner_id:
            return dict(_UNAUTHORIZED)
        if self._legacy_sessions_only and record["recovery_deadline"] is not None:
            return dict(_BIND_REQUIRED)
        return None

    def _guard(self, record, now: datetime.datetime) -> dict[str, object] | None:
        rejection = self._session_access(record)
        if rejection is not None:
            return rejection
        if record["recovery_deadline"] is not None and record["recovery_deadline"] <= now:
            return dict(_EXPIRED)
        if record["state"] != "staging":
            return None
        if record["lease_expires_at"] <= now:
            return dict(_EXPIRED)
        return None

    @staticmethod
    def _database_now(cursor):
        cursor.execute("SELECT iwiki.publication_now()")
        return cursor.fetchone()[0]

    def _check_commit_deadline(self, cursor, deadline, lease_expires_at):
        expires = min(deadline, lease_expires_at) if deadline is not None else lease_expires_at
        if self._database_now(cursor) >= expires:
            raise _AttemptExpired

    def _renew(self, cursor, domain_id: int, session_id: str, now):
        expires = now + datetime.timedelta(seconds=self._session_ttl_seconds)
        cursor.execute(
            "UPDATE iwiki.code_graph_publication_sessions "
            "SET lease_expires_at = LEAST(%s, recovery_deadline), updated_at = %s "
            "WHERE iwiki_id = %s AND domain_id = %s AND session_id = %s",
            (expires, now, self.iwiki_id, domain_id, session_id),
        )

    # -- lifecycle ------------------------------------------------------

    @_report_publication_error
    def begin(
        self, header: SnapshotHeader, *, attempt_key: str | None = None,
        recovery_deadline: int | None = None, max_batch_rows: int | None = None,
        max_batch_bytes: int | None = None,
    ) -> PublicationSession | dict[str, object]:
        """Stage one owned session after bounded expired-staging cleanup."""
        deadline = None
        if attempt_key is not None or recovery_deadline is not None:
            if self._legacy_sessions_only:
                return dict(_BIND_REQUIRED)
            if (not isinstance(attempt_key, str) or not _ATTEMPT_KEY.fullmatch(attempt_key)
                    or type(recovery_deadline) is not int
                    or type(max_batch_rows) is not int or max_batch_rows <= 0
                    or type(max_batch_bytes) is not int or max_batch_bytes <= 0):
                return dict(_INVALID_ATTEMPT)
        session_id = secrets.token_hex(16)
        snapshot_id = secrets.token_hex(16)
        claims = {
            "header": header_payload(header), "attempt_key": attempt_key,
            "recovery_deadline": recovery_deadline,
            "max_batch_rows": max_batch_rows, "max_batch_bytes": max_batch_bytes,
            "generated_session_id": session_id, "generated_snapshot_id": snapshot_id,
        }
        try:
            with self._publication_transaction("begin", claims) as (cursor, domain_id):
                now = self._database_now(cursor)
                expires = now + datetime.timedelta(seconds=self._session_ttl_seconds)
                if recovery_deadline is not None:
                    if recovery_deadline <= now.timestamp():
                        raise _AttemptExpired
                    if recovery_deadline > now.timestamp() + _RECOVERY_SECONDS:
                        raise _InvalidRecoveryDeadline
                    deadline = datetime.datetime.fromtimestamp(
                        recovery_deadline, datetime.timezone.utc
                    )
                    expires = min(deadline, expires)
                self._domain_state(cursor, domain_id)
                generation = self._markdown_generation(cursor, domain_id)
                base_revision = self._active_revision(cursor, domain_id)
                if deadline is not None:
                    digest = canonical_sha256(header_payload(header), prefix=True)
                    cursor.execute(
                        "INSERT INTO iwiki.code_graph_publication_attempts "
                        "(iwiki_id, domain_id, owner_id, attempt_key, session_id, "
                        "recovery_deadline, header_digest, graph_payload_revision, cursor_key, "
                        "max_batch_rows, max_batch_bytes, initial_lease, base_snapshot_revision, "
                        "base_markdown_token) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT DO NOTHING",
                        (
                            self.iwiki_id, domain_id, self.owner_id, attempt_key, session_id,
                            deadline, digest, header.graph_payload_revision, secrets.token_hex(32),
                            max_batch_rows, max_batch_bytes, expires, base_revision, generation,
                        ),
                    )
                    if not cursor.rowcount:
                        return self._repeat_begin(
                            cursor,
                            domain_id,
                            attempt_key,
                            digest,
                            deadline,
                            self._database_now(cursor),
                        )
                cursor.execute(
                    "INSERT INTO iwiki.code_graph_snapshots "
                    "(iwiki_id, domain_id, snapshot_id, state, header, "
                    "graph_payload_revision, markdown_revision, "
                    "markdown_generation, counts, created_at) "
                    "VALUES (%s, %s, %s, 'staging', %s, %s, %s, %s, %s, %s)",
                    (
                        self.iwiki_id,
                        domain_id,
                        snapshot_id,
                        Jsonb(header_payload(header)),
                        header.graph_payload_revision,
                        f"generation:{generation}",
                        generation,
                        Jsonb(dict(header.expected_counts)),
                        now,
                    ),
                )
                cursor.execute(
                    "INSERT INTO iwiki.code_graph_publication_sessions "
                    "(iwiki_id, domain_id, session_id, snapshot_id, owner_id, "
                    "state, lease_expires_at, base_snapshot_revision, "
                    "captured_markdown_generation, created_at, updated_at, recovery_deadline) "
                    "VALUES (%s, %s, %s, %s, %s, 'staging', %s, %s, %s, %s, %s, %s)",
                    (
                        self.iwiki_id,
                        domain_id,
                        session_id,
                        snapshot_id,
                        self.owner_id,
                        expires,
                        base_revision,
                        generation,
                        now,
                        now,
                        deadline,
                    ),
                )
                cursor.execute(
                    "SELECT lease_expires_at FROM iwiki.code_graph_publication_sessions "
                    "WHERE iwiki_id = %s AND domain_id = %s AND session_id = %s",
                    (self.iwiki_id, domain_id, session_id),
                )
                expires = cursor.fetchone()[0]
                self._check_commit_deadline(cursor, deadline, expires)
        except psycopg.Error as error:
            if error.sqlstate == "IQ001":
                LOGGER.warning(
                    "code_graph_quota_refused operation=begin resource=sessions"
                )
            raise
        self._schedule_local_cleanup()
        return PublicationSession(
            session_id=session_id,
            lease_expires_at=expires.isoformat(),
            base_snapshot_revision=base_revision,
            base_markdown_token=generation,
            max_batch_rows=max_batch_rows,
            max_batch_bytes=max_batch_bytes,
        )

    def _repeat_begin(self, cursor, domain_id, key, digest, deadline, now):
        cursor.execute(
            "SELECT a.header_digest, a.recovery_deadline, a.session_id, a.initial_lease, "
            "a.base_snapshot_revision, a.base_markdown_token, a.max_batch_rows, a.max_batch_bytes, "
            "a.terminal_result, s.lease_expires_at "
            "FROM iwiki.code_graph_publication_attempts a "
            "LEFT JOIN iwiki.code_graph_publication_sessions s "
            "USING (iwiki_id, domain_id, session_id) "
            "WHERE a.iwiki_id = %s AND a.domain_id = %s AND a.owner_id = %s AND a.attempt_key = %s",
            (self.iwiki_id, domain_id, self.owner_id, key),
        )
        row = cursor.fetchone()
        if row is None:
            return dict(_UNAUTHORIZED)
        if row[1] <= now:
            return dict(_EXPIRED)
        if row[:2] != (digest, deadline):
            return dict(_SNAPSHOT_CONFLICT)
        if row[8] is None and (row[9] is None or row[9] <= now):
            return dict(_EXPIRED)
        return PublicationSession(row[2], row[3].isoformat(), row[4], row[5], row[6], row[7])

    @_report_publication_error
    def inspect(self, session_id: str, cursor: str | None = None) -> dict[str, object]:
        """Read one stable receipt page or the outcome preserved across snapshot cleanup."""
        if self._legacy_sessions_only:
            return dict(_BIND_REQUIRED)
        claims = {"session_id": session_id, "cursor": cursor}
        with self._publication_transaction("inspect", claims) as (db, domain_id):
            db.execute(
                "SELECT a.recovery_deadline, a.header_digest, a.graph_payload_revision, "
                "a.max_batch_rows, a.max_batch_bytes, a.terminal_result, a.cursor_key, "
                "s.lease_expires_at FROM iwiki.code_graph_publication_attempts a "
                "LEFT JOIN iwiki.code_graph_publication_sessions s "
                "USING (iwiki_id, domain_id, session_id) "
                "WHERE a.iwiki_id = %s AND a.domain_id = %s "
                "AND a.owner_id = %s AND a.session_id = %s",
                (self.iwiki_id, domain_id, self.owner_id, session_id),
            )
            row = db.fetchone()
            if row is None:
                return dict(_UNAUTHORIZED)
            deadline, digest, revision, max_rows, max_bytes, terminal, secret, lease = row
            now = self._database_now(db)
            if deadline <= now:
                return dict(_EXPIRED)
            after = ("", -1)
            if cursor is not None:
                match = _RECEIPT_CURSOR.fullmatch(cursor) if isinstance(cursor, str) else None
                if not match:
                    return dict(_INVALID_CURSOR)
                after = (match[1], int(match[2]))
                if not hmac.compare_digest(cursor, _receipt_cursor(secret, session_id, *after)):
                    return dict(_INVALID_CURSOR)
            answer = {
                "session_id": session_id, "header_digest": digest,
                "graph_payload_revision": revision,
                "max_batch_rows": max_rows, "max_batch_bytes": max_bytes,
                "recovery_deadline": int(deadline.timestamp()),
            }
            if terminal is not None:
                if terminal.get("state") != "ready":
                    return dict(_SNAPSHOT_CONFLICT)
                return {**answer, "state": "ready",
                        "snapshot_revision": terminal["snapshot_revision"]}
            if lease is None or lease <= now:
                return dict(_EXPIRED)
            db.execute(
                "SELECT kind, ordinal, payload_hash FROM iwiki.code_graph_batches "
                "WHERE iwiki_id = %s AND domain_id = %s AND session_id = %s "
                "AND (kind, ordinal) > (%s, %s) ORDER BY kind, ordinal LIMIT %s",
                (self.iwiki_id, domain_id, session_id, *after, self._RECEIPT_PAGE_SIZE + 1),
            )
            rows = db.fetchall()
        page = rows[:self._RECEIPT_PAGE_SIZE]
        next_cursor = None
        if len(rows) > len(page):
            next_cursor = _receipt_cursor(secret, session_id, page[-1][0], page[-1][1])
        return {
            **answer, "state": "staging", "lease_expires_at": lease.isoformat(),
            "receipts": [{"kind": kind, "ordinal": ordinal, "payload_hash": digest}
                         for kind, ordinal, digest in page],
            "next_cursor": next_cursor,
        }

    def _schedule_local_cleanup(self) -> None:
        """R7 fallback: sweep on `begin` when no hosted runtime ever will.

        The hosted request path already sweeps from `server.py`, where the
        binding and the installed `MaintenanceRuntime` are both in scope, so
        this is a no-op there (`_cleanup_binding` stays `None`). It only
        fires for the direct `publish_mode = "postgres"` publisher, which
        never touches the MCP server -- without this, that deployment shape
        schedules no cleanup at all and its superseded backlog never drains.
        Scheduled, never awaited: the publication above is already
        committed and must not be charged for draining someone else's
        backlog, so a failure here is logged and swallowed, never raised.
        """
        if self._cleanup_binding is None:
            return
        try:
            from ..codegraph import application as _codegraph_application

            _codegraph_application.schedule_wiki_cleanup(
                self._cleanup_binding,
                self.owner_id,
                self._cleanup_settings,
                lock_timeout_ms=self._lock_timeout_ms,
                runtime=None,
            )
        except Exception as exc:  # noqa: BLE001 - maintenance must not escape
            LOGGER.warning(
                "code graph cleanup could not be scheduled: %s",
                type(exc).__name__,
            )

    def _reclaim_expired_staging_on_quota(self) -> int:
        """Reclaim only past-retention expired staging rows for this domain."""
        try:
            with self._transaction() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                cursor.execute(
                    "SELECT set_config('lock_timeout', %s, true)",
                    (f"{self._lock_timeout_ms}ms",),
                )
                domain_id = self._domain_id(cursor)
                return int(self._cleanup_staging(cursor, domain_id))
        except Exception:
            return 0

    @_report_publication_error
    def publish_batch(
        self, session: PublicationSession, batch: SnapshotBatch
    ) -> dict[str, object]:
        """Accept one idempotent batch under owner, state, and lease checks."""
        try:
            return self._publish_batch_once(session, batch)
        except psycopg.Error as error:
            if error.sqlstate != "IQ002":
                raise
            reclaimed = self._reclaim_expired_staging_on_quota()
            if reclaimed <= 0:
                LOGGER.warning(
                    "code_graph_quota_refused operation=batch "
                    "resource=staged_bytes batch_bytes=%d",
                    batch.byte_count,
                )
                raise
            LOGGER.info(
                "code_graph_quota_reclaimed operation=batch "
                "reclaimed_sessions=%d",
                reclaimed,
            )
        try:
            return self._publish_batch_once(session, batch)
        except psycopg.Error as error:
            if error.sqlstate == "IQ002":
                LOGGER.warning(
                    "code_graph_quota_refused operation=batch "
                    "resource=staged_bytes batch_bytes=%d",
                    batch.byte_count,
                )
            raise

    def _publish_batch_once(
        self, session: PublicationSession, batch: SnapshotBatch
    ) -> dict[str, object]:
        claims = {
            "session_id": session.session_id, "kind": batch.kind, "ordinal": batch.ordinal,
            "payload_hash": batch.payload_hash, "row_count": batch.row_count,
            "byte_count": batch.byte_count,
        }
        with self._publication_transaction("batch", claims) as (cursor, domain_id):
            record = self._load_session(cursor, domain_id, session.session_id)
            now = self._database_now(cursor)
            rejection = self._guard(record, now)
            if rejection is not None:
                return rejection
            if record["state"] != "staging":
                return dict(_SNAPSHOT_CONFLICT)
            if record["recovery_deadline"] is not None and (
                record["max_batch_rows"] is None
                or batch.row_count > record["max_batch_rows"]
                or batch.byte_count > record["max_batch_bytes"]
            ):
                return dict(_INVALID_BATCH)
            if batch.kind not in _ROW_KINDS or batch.ordinal < 0:
                return dict(_INVALID_BATCH)
            cursor.execute(
                "SELECT payload_hash FROM iwiki.code_graph_batches "
                "WHERE iwiki_id = %s AND domain_id = %s AND session_id = %s "
                "AND kind = %s AND ordinal = %s",
                (
                    self.iwiki_id,
                    domain_id,
                    session.session_id,
                    batch.kind,
                    batch.ordinal,
                ),
            )
            stored = cursor.fetchone()
            if stored is not None and stored[0] != batch.payload_hash:
                return dict(_BATCH_CONFLICT)
            if stored is None:
                cursor.execute(
                    "INSERT INTO iwiki.code_graph_batches "
                    "(iwiki_id, domain_id, session_id, kind, ordinal, "
                    "payload_hash, row_count, byte_count, payload, accepted_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        self.iwiki_id,
                        domain_id,
                        session.session_id,
                        batch.kind,
                        batch.ordinal,
                        batch.payload_hash,
                        batch.row_count,
                        batch.byte_count,
                        batch.payload,
                        now,
                    ),
                )
            self._renew(cursor, domain_id, session.session_id, now)
            # Judge acceptance against the original lease, before this batch's renewal.
            self._check_commit_deadline(
                cursor, record["recovery_deadline"], record["lease_expires_at"]
            )
        return {"accepted": True}

    @_report_publication_error
    def finalize(self, session: PublicationSession) -> dict[str, object]:
        """Activate one complete snapshot atomically or return an exact code."""
        claims = {"session_id": session.session_id}
        metrics = _StageMetrics(_FINALIZE_STAGES, "authorize")
        try:
            with self._publication_transaction("finalize", claims) as (
                cursor,
                domain_id,
            ):
                result = self._finalize_in_transaction(
                    cursor, domain_id, session, metrics
                )
                if result.get("state") == "ready":
                    metrics.enter("commit")
        except Exception as exc:
            metrics.log_failure("code_graph_finalize", exc)
            raise
        metrics.log_outcome("code_graph_finalize", _outcome_label(result))
        return result

    def _finalize_in_transaction(
        self,
        cursor,
        domain_id: int,
        session: PublicationSession,
        metrics: _StageMetrics,
    ) -> dict[str, object]:
        metrics.enter("load_session")
        record = self._load_session(cursor, domain_id, session.session_id)
        now = self._database_now(cursor)
        if record is None:
            return self._finalize_attempt(cursor, domain_id, session.session_id, now)
        rejection = self._guard(record, now)
        if rejection is not None:
            return rejection
        if record["state"] != "staging":
            terminal = record["terminal_result"]
            return dict(terminal) if terminal else dict(_SNAPSHOT_CONFLICT)
        metrics.enter("materialize")
        self._last_materialize_stats = (0, 0)
        rows, failure = self._materialize(cursor, domain_id, session.session_id)
        batch_count, staged_bytes = self._last_materialize_stats
        metrics.set_counts(batches=batch_count, staged_bytes=staged_bytes)
        if failure is not None:
            return failure
        metrics.set_counts(
            files=len(rows["files"]),
            symbols=len(rows["symbols"]),
            relations=len(rows["relations"]),
        )
        metrics.enter("payload_revision")
        header = self._header(cursor, domain_id, record["snapshot_id"])
        if graph_payload_revision(rows) != header["graph_payload_revision"]:
            return dict(_REVISION_MISMATCH)
        metrics.enter("markdown_pages")
        pages = self._markdown_pages(cursor, domain_id)
        if pages is None:
            return dict(_MARKDOWN_UNAVAILABLE)
        metrics.set_counts(pages=len(pages))
        revision = markdown_revision(
            tuple(
                MarkdownPageSnapshot(slug=slug, markdown=markdown)
                for _page_id, slug, markdown in pages
            )
        )
        metrics.enter("derive_links")
        selector_errors: list[int] = []
        links = _derive_links(
            pages, rows, self.domain, selector_errors=selector_errors
        )
        metrics.set_counts(
            wiki_links=len(links),
            selector_errors=selector_errors[0] if selector_errors else 0,
        )
        metrics.enter("advisory_lock")
        lock_id, _active = self._domain_state(cursor, domain_id)
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            (_LOCK_NAMESPACE, lock_id),
        )
        metrics.enter("preconditions")
        if self._active_revision(cursor, domain_id) != record[
            "base_snapshot_revision"
        ]:
            return dict(_SNAPSHOT_CONFLICT)
        if self._markdown_generation(cursor, domain_id) != record[
            "captured_markdown_generation"
        ]:
            return dict(_SNAPSHOT_CONFLICT)
        if record["recovery_deadline"] is not None:
            rejection = self._guard(record, self._database_now(cursor))
            if rejection is not None:
                return rejection
        result = self._activate(
            cursor,
            domain_id,
            session,
            record,
            rows,
            header,
            now,
            revision,
            links,
            metrics=metrics,
        )
        metrics.enter("commit_deadline")
        self._check_commit_deadline(
            cursor, record["recovery_deadline"], record["lease_expires_at"]
        )
        return result

    def _finalize_attempt(self, cursor, domain_id, session_id, now):
        cursor.execute(
            "SELECT recovery_deadline, terminal_result "
            "FROM iwiki.code_graph_publication_attempts "
            "WHERE iwiki_id = %s AND domain_id = %s AND owner_id = %s AND session_id = %s",
            (self.iwiki_id, domain_id, self.owner_id, session_id),
        )
        attempt = cursor.fetchone()
        if attempt is None:
            return dict(_UNAUTHORIZED)
        if self._legacy_sessions_only:
            return dict(_BIND_REQUIRED)
        if attempt[0] <= now or attempt[1] is None:
            return dict(_EXPIRED)
        return dict(attempt[1])

    def _delete_session_batches(self, cursor, domain_id, session_id):
        cursor.execute(
            "DELETE FROM iwiki.code_graph_batches "
            "WHERE iwiki_id = %s AND domain_id = %s AND session_id = %s",
            (self.iwiki_id, domain_id, session_id),
        )

    @_report_publication_error
    def abort(self, session: PublicationSession) -> dict[str, object]:
        """Discard one owned staging session and its staged snapshot."""
        claims = {"session_id": session.session_id}
        with self._publication_transaction("abort", claims) as (cursor, domain_id):
            now = self._database_now(cursor)
            record = self._load_session(cursor, domain_id, session.session_id)
            if record is None:
                return self._finalize_attempt(
                    cursor, domain_id, session.session_id, now
                )
            rejection = self._session_access(record)
            if rejection is not None:
                return rejection
            if record["state"] != "staging":
                terminal = record["terminal_result"]
                return dict(terminal) if terminal else {"state": record["state"]}
            cursor.execute(
                "UPDATE iwiki.code_graph_publication_sessions "
                "SET state = 'aborted', terminal_result = %s, updated_at = %s "
                "WHERE iwiki_id = %s AND domain_id = %s AND session_id = %s",
                (
                    Jsonb({"state": "aborted"}),
                    now,
                    self.iwiki_id,
                    domain_id,
                    session.session_id,
                ),
            )
            self._delete_session_batches(cursor, domain_id, session.session_id)
            self._fail_snapshot(cursor, domain_id, record["snapshot_id"])
        return {"state": "aborted"}

    def cleanup_staging(self, now: datetime.datetime) -> int:
        """Drop at most the configured number of expired staging sessions."""
        with self._transaction() as cursor:
            domain_id = self._domain_id(cursor)
            return self._cleanup_staging(cursor, domain_id)

    def _snapshot_rows(self, cursor, domain_id: int, snapshot_id: str) -> dict:
        """Read only the fields link derivation requires for one active snapshot."""
        cursor.execute(
            "SELECT file_id, row_data->>'path' FROM iwiki.code_graph_files "
            "WHERE iwiki_id = %s AND domain_id = %s AND snapshot_id = %s",
            (self.iwiki_id, domain_id, snapshot_id),
        )
        files = [
            {"file_id": row[0], "path": row[1]}
            for row in cursor.fetchall()
            if row[1] is not None
        ]
        cursor.execute(
            "SELECT symbol_id, row_data->>'qualified_name' "
            "FROM iwiki.code_graph_symbols "
            "WHERE iwiki_id = %s AND domain_id = %s AND snapshot_id = %s",
            (self.iwiki_id, domain_id, snapshot_id),
        )
        symbols = [
            {"symbol_id": row[0], "qualified_name": row[1]}
            for row in cursor.fetchall()
            if row[1] is not None
        ]
        cursor.execute(
            "SELECT relation_id, source_file_id, source_symbol_id "
            "FROM iwiki.code_graph_relations "
            "WHERE iwiki_id = %s AND domain_id = %s AND snapshot_id = %s",
            (self.iwiki_id, domain_id, snapshot_id),
        )
        relations = [
            {
                "relation_id": row[0],
                "source_file_id": row[1],
                "source_symbol_id": row[2],
            }
            for row in cursor.fetchall()
        ]
        return {"files": files, "symbols": symbols, "relations": relations}

    @_report_publication_error
    def refresh_wiki_links(self) -> dict[str, object]:
        """Re-derive the active snapshot's Wiki links from current Markdown.

        Parses no source and resolves no symbol: the graph is taken as it
        stands and only `code_graph_wiki_links` and the stored Markdown
        revision change. Either the whole link set is replaced and the revision
        advances, or the transaction leaves everything untouched.
        """
        metrics = _StageMetrics(_REFRESH_STAGES, "load_active")
        try:
            with self._transaction() as cursor:
                result = self._refresh_wiki_links_in_transaction(cursor, metrics)
                if result.get("state") == "ready":
                    metrics.enter("commit")
        except Exception as exc:
            metrics.log_failure("code_graph_refresh_links", exc)
            raise
        metrics.log_outcome("code_graph_refresh_links", _outcome_label(result))
        return result

    def _refresh_wiki_links_in_transaction(
        self, cursor, metrics: _StageMetrics
    ) -> dict[str, object]:
        domain_id = self._domain_id(cursor)
        cursor.execute(
            "SELECT s.snapshot_id, s.snapshot_revision, "
            "s.markdown_revision, s.markdown_generation "
            "FROM iwiki.code_graph_domain_state d "
            "JOIN iwiki.code_graph_snapshots s "
            "ON s.iwiki_id = d.iwiki_id AND s.domain_id = d.domain_id "
            "AND s.snapshot_id = d.active_snapshot_id "
            "WHERE d.iwiki_id = %s AND d.domain_id = %s "
            "AND s.state = 'ready'",
            (self.iwiki_id, domain_id),
        )
        active = cursor.fetchone()
        if active is None:
            return {
                "domain": self.domain,
                "state": "missing_snapshot",
                "hint": "publish a code graph snapshot for this domain",
            }
        snapshot_id, snapshot_revision, stored_revision, stored_token = active
        metrics.enter("markdown_pages")
        pages = self._markdown_pages(cursor, domain_id)
        if pages is None:
            return {"domain": self.domain, **dict(_MARKDOWN_UNAVAILABLE)}
        metrics.set_counts(pages=len(pages))
        generation = self._markdown_generation(cursor, domain_id)
        revision = markdown_revision(
            tuple(
                MarkdownPageSnapshot(slug=slug, markdown=markdown)
                for _page_id, slug, markdown in pages
            )
        )
        metrics.enter("snapshot_rows")
        snapshot_rows = self._snapshot_rows(cursor, domain_id, snapshot_id)
        metrics.set_counts(
            files=len(snapshot_rows["files"]),
            symbols=len(snapshot_rows["symbols"]),
            relations=len(snapshot_rows["relations"]),
        )
        metrics.enter("derive_links")
        selector_errors: list[int] = []
        links = _derive_links(
            pages,
            snapshot_rows,
            self.domain,
            selector_errors=selector_errors,
        )
        metrics.set_counts(
            wiki_links=len(links),
            selector_errors=selector_errors[0] if selector_errors else 0,
        )
        metrics.enter("delete_wiki_links")
        cursor.execute(
            "DELETE FROM iwiki.code_graph_wiki_links "
            "WHERE iwiki_id = %s AND domain_id = %s AND snapshot_id = %s",
            (self.iwiki_id, domain_id, snapshot_id),
        )
        metrics.enter("insert_wiki_links")
        _insert_wiki_links(
            cursor, self.iwiki_id, domain_id, snapshot_id, links
        )
        metrics.enter("update_snapshot")
        cursor.execute(
            "UPDATE iwiki.code_graph_snapshots "
            "SET markdown_revision = %s, markdown_generation = %s "
            "WHERE iwiki_id = %s AND domain_id = %s AND snapshot_id = %s",
            (
                revision,
                generation,
                self.iwiki_id,
                domain_id,
                snapshot_id,
            ),
        )
        return {
            "domain": self.domain,
            "state": "ready",
            "snapshot_id": snapshot_id,
            "snapshot_revision": snapshot_revision,
            "markdown_revision": revision,
            "previous_markdown_revision": stored_revision,
            "stored_markdown_generation": generation,
            "previous_markdown_generation": stored_token,
            "wiki_links": len(links),
            "wiki_links_stale": False,
        }

    def status(self) -> dict[str, object]:
        """Report the active ready snapshot without exposing staged rows."""
        with self._transaction() as cursor:
            domain_id = self._domain_id(cursor)
            generation = self._markdown_generation(cursor, domain_id)
            cursor.execute(
                "SELECT s.snapshot_id, s.snapshot_revision, s.ready_at, "
                "s.counts, s.markdown_revision, s.markdown_generation "
                "FROM iwiki.code_graph_domain_state d "
                "JOIN iwiki.code_graph_snapshots s "
                "ON s.iwiki_id = d.iwiki_id AND s.domain_id = d.domain_id "
                "AND s.snapshot_id = d.active_snapshot_id "
                "WHERE d.iwiki_id = %s AND d.domain_id = %s "
                "AND s.state = 'ready'",
                (self.iwiki_id, domain_id),
            )
            row = cursor.fetchone()
            if row is None:
                return {
                    "domain": self.domain,
                    "state": "missing",
                    "snapshot_revision": None,
                }
            # Decided inside the transaction: the predicate may still have to
            # read the pages through this cursor.
            stale = links_stale(
                row[4],
                lambda: _current_markdown_revision(
                    cursor, self.iwiki_id, domain_id
                ),
                stored_generation=row[5],
                current_generation=generation,
            )
        return {
            "domain": self.domain,
            "state": "ready",
            "snapshot_id": row[0],
            "snapshot_revision": row[1],
            "ready_at": row[2].isoformat(),
            "counts": row[3],
            "markdown_revision": row[4],
            "stored_markdown_generation": row[5],
            "current_markdown_generation": generation,
            "wiki_links_stale": stale,
        }

    # -- helpers --------------------------------------------------------

    def _cleanup_staging(self, cursor, domain_id: int) -> int:
        cursor.execute(
            "SELECT iwiki.cleanup_publication_staging(%s,%s,%s,%s)",
            (self.iwiki_id, domain_id, self._staging_retention_seconds,
             self._staging_cleanup_limit),
        )
        return cursor.fetchone()[0]

    # Order matters: `code_graph_files` drains last because it roots the
    # child foreign-key chain (see `_delete_snapshot_row`'s comment below),
    # which is what lets that method guard on one table instead of four.
    _CLEANUP_CHILD_TABLES = (
        "code_graph_wiki_links",
        "code_graph_relations",
        "code_graph_symbols",
        "code_graph_files",
    )

    def run_cleanup_cycle(self, connection=None) -> int:
        """Drain this domain's superseded backlog and return rows removed.

        The caller may hand in a connection — a maintenance worker does, so
        the whole cycle rides one pooled connection — or let the cycle open
        its own for the local path.
        """
        if connection is not None:
            return self._drain(connection)
        with self._connection() as own:
            return self._drain(own)

    def _drain(self, connection) -> int:
        # A single-item list, not a plain int: `_drain_snapshot` mutates it
        # as each batch commits, so an exception raised mid-snapshot still
        # leaves the caller an accurate count of what is actually gone from
        # the database -- not just whatever full snapshots finished before
        # the one that failed.
        progress = [0]
        try:
            with self._transaction_on(connection) as cursor:
                domain_id = self._domain_id(cursor)
                self._cleanup_staging(cursor, domain_id)
            while progress[0] < self._CLEANUP_CYCLE_ROWS:
                with self._transaction_on(connection) as cursor:
                    candidates = self._superseded_candidates(
                        cursor, domain_id, self._clock()
                    )
                if not candidates:
                    break
                progressed = False
                for snapshot_id in candidates:
                    if progress[0] >= self._CLEANUP_CYCLE_ROWS:
                        break
                    before = progress[0]
                    self._drain_snapshot(
                        connection,
                        domain_id,
                        snapshot_id,
                        self._CLEANUP_CYCLE_ROWS - progress[0],
                        progress,
                    )
                    progressed = progressed or progress[0] > before
                if not progressed:
                    break
        except Exception as exc:
            # Carried so the caller's failure log can report progress, not
            # just an exception class: a cycle that fails on its first batch
            # and one that fails after 199,000 rows must not read alike.
            exc.rows_removed = progress[0]
            raise
        LOGGER.info(
            "code graph cleanup removed %s rows from one domain", progress[0]
        )
        return progress[0]

    def _superseded_candidates(self, cursor, domain_id: int, now) -> list:
        """Ready snapshots that are no longer active and past the retention.

        The active snapshot is excluded by the query rather than by an
        ordering assumption, and the state predicate leaves staging and
        failed snapshots untouched.
        """
        threshold = now - datetime.timedelta(
            seconds=self._superseded_retention_seconds
        )
        cursor.execute(
            "SELECT s.snapshot_id FROM iwiki.code_graph_snapshots s "
            "JOIN iwiki.code_graph_domain_state d "
            "ON d.iwiki_id = s.iwiki_id AND d.domain_id = s.domain_id "
            "WHERE s.iwiki_id = %s AND s.domain_id = %s "
            "AND s.state = 'ready' AND s.ready_at <= %s "
            "AND s.snapshot_id IS DISTINCT FROM d.active_snapshot_id "
            "ORDER BY s.ready_at LIMIT %s",
            (
                self.iwiki_id,
                domain_id,
                threshold,
                self._superseded_cleanup_limit,
            ),
        )
        return [row[0] for row in cursor.fetchall()]

    def _drain_snapshot(
        self,
        connection,
        domain_id: int,
        snapshot_id: str,
        budget: int,
        progress: list[int] | None = None,
    ) -> int:
        """Delete one snapshot's rows, children first, committing per batch.

        Each statement is keyed by `snapshot_id` so it rides the primary-key
        prefix. Letting the foreign keys cascade instead searches every child
        table once per deleted parent row, and those keys carry no index of
        their own beyond that prefix: one such prune ran for 49 minutes on a
        live domain and took the server with it.

        `progress`, when given, is updated in step with every commit rather
        than only once this call returns, so a caller that catches an
        exception raised partway through still sees the rows already gone
        from the database, not zero.
        """
        removed = 0
        for table in self._CLEANUP_CHILD_TABLES:
            while removed < budget:
                with self._transaction_on(connection) as cursor:
                    if not self._still_superseded(
                        cursor, domain_id, snapshot_id
                    ):
                        return removed
                    taken = self._delete_batch(
                        cursor,
                        table,
                        domain_id,
                        snapshot_id,
                        min(self._CLEANUP_BATCH_ROWS, budget - removed),
                    )
                if not taken:
                    break
                removed += taken
                if progress is not None:
                    progress[0] += taken
        with self._transaction_on(connection) as cursor:
            if not self._still_superseded(cursor, domain_id, snapshot_id):
                return removed
            taken = self._delete_snapshot_row(cursor, domain_id, snapshot_id)
            removed += taken
            if progress is not None:
                progress[0] += taken
        return removed

    def _still_superseded(
        self, cursor, domain_id: int, snapshot_id: str
    ) -> bool:
        """A revert during the drain must not strip the snapshot it restored.

        The retention window buys exactly one thing: a manual revert target.
        Per-batch commits stretch a snapshot's drain over minutes, so the
        check runs per batch rather than once per cycle -- one indexed lookup
        per 10,000 rows narrows the race to a single batch.
        """
        cursor.execute(
            "SELECT 1 FROM iwiki.code_graph_domain_state "
            "WHERE iwiki_id = %s AND domain_id = %s "
            "AND active_snapshot_id = %s",
            (self.iwiki_id, domain_id, snapshot_id),
        )
        return cursor.fetchone() is None

    def _delete_batch(
        self,
        cursor,
        table: str,
        domain_id: int,
        snapshot_id: str,
        limit: int,
    ) -> int:
        cursor.execute(
            "SELECT iwiki.cleanup_publication_snapshot(%s,%s,%s,%s,%s,%s)",
            (self.iwiki_id, domain_id, snapshot_id, table,
             self._superseded_retention_seconds, limit),
        )
        return cursor.fetchone()[0]

    def _delete_snapshot_row(self, cursor, domain_id: int, snapshot_id: str) -> int:
        return self._delete_batch(cursor, "code_graph_snapshots", domain_id, snapshot_id, 1)

    def _fail_snapshot(self, cursor, domain_id: int, snapshot_id: str):
        cursor.execute(
            "UPDATE iwiki.code_graph_snapshots SET state = 'failed' "
            "WHERE iwiki_id = %s AND domain_id = %s AND snapshot_id = %s "
            "AND state = 'staging'",
            (self.iwiki_id, domain_id, snapshot_id),
        )

    def _markdown_pages(self, cursor, domain_id: int):
        """Read authoritative target Markdown, or None when it is unreadable."""
        try:
            cursor.execute(
                "SELECT page_id, slug, markdown FROM iwiki.pages "
                "WHERE iwiki_id = %s AND domain_id = %s ORDER BY slug",
                (self.iwiki_id, domain_id),
            )
        except psycopg.errors.InsufficientPrivilege:
            return None
        return cursor.fetchall()

    def _header(self, cursor, domain_id: int, snapshot_id: str):
        cursor.execute(
            "SELECT header FROM iwiki.code_graph_snapshots "
            "WHERE iwiki_id = %s AND domain_id = %s AND snapshot_id = %s",
            (self.iwiki_id, domain_id, snapshot_id),
        )
        return cursor.fetchone()[0]

    def _materialize(self, cursor, domain_id: int, session_id: str):
        cursor.execute(
            "SELECT counts FROM iwiki.code_graph_snapshots s "
            "JOIN iwiki.code_graph_publication_sessions p "
            "ON p.iwiki_id = s.iwiki_id AND p.domain_id = s.domain_id "
            "AND p.snapshot_id = s.snapshot_id "
            "WHERE p.iwiki_id = %s AND p.domain_id = %s AND p.session_id = %s",
            (self.iwiki_id, domain_id, session_id),
        )
        expected = cursor.fetchone()[0]
        cursor.execute(
            "SELECT kind, ordinal, row_count, byte_count "
            "FROM iwiki.code_graph_batches "
            "WHERE iwiki_id = %s AND domain_id = %s AND session_id = %s "
            "ORDER BY kind, ordinal",
            (self.iwiki_id, domain_id, session_id),
        )
        manifest = cursor.fetchall()
        ordinals: dict[str, list[int]] = {kind: [] for kind in _ROW_KINDS}
        row_totals: dict[str, int] = {kind: 0 for kind in _ROW_KINDS}
        by_kind: dict[str, list[tuple[int, int]]] = {kind: [] for kind in _ROW_KINDS}
        total_bytes = 0
        for kind, ordinal, row_count, byte_count in manifest:
            if kind not in ordinals:
                return None, dict(_INVALID_BATCH)
            ordinals[kind].append(ordinal)
            row_totals[kind] += row_count
            by_kind[kind].append((ordinal, byte_count))
            total_bytes += max(0, int(byte_count))
        self._last_materialize_stats = (len(manifest), total_bytes)
        for kind in _ROW_KINDS:
            if ordinals[kind] != list(range(len(ordinals[kind]))):
                return None, dict(_INVALID_BATCH)
        if any(row_totals[kind] != expected[kind] for kind in _ROW_KINDS):
            return None, dict(_INCOMPLETE)
        collected: dict[str, list] = {kind: [] for kind in _ROW_KINDS}
        if manifest and total_bytes <= _MATERIALIZE_CHUNK_BYTES:
            cursor.execute(
                "SELECT kind, ordinal, payload, row_count "
                "FROM iwiki.code_graph_batches "
                "WHERE iwiki_id = %s AND domain_id = %s AND session_id = %s "
                "ORDER BY kind, ordinal",
                (self.iwiki_id, domain_id, session_id),
            )
            fetched = cursor.fetchall()
            if len(fetched) != len(manifest):
                return None, dict(_INCOMPLETE)
            for kind, _ordinal, payload, row_count in fetched:
                rows = json.loads(bytes(payload))
                if not isinstance(rows, list) or len(rows) != row_count:
                    return None, dict(_INVALID_BATCH)
                collected[kind].extend(rows)
        elif manifest:
            for kind in _ROW_KINDS:
                entries = by_kind[kind]
                index = 0
                while index < len(entries):
                    start_ord = entries[index][0]
                    chunk_bytes = 0
                    end_index = index
                    while end_index < len(entries):
                        batch_bytes = max(0, int(entries[end_index][1]))
                        if (
                            end_index > index
                            and chunk_bytes + batch_bytes > _MATERIALIZE_CHUNK_BYTES
                        ):
                            break
                        chunk_bytes += batch_bytes
                        end_index += 1
                    end_ord = entries[end_index - 1][0]
                    expected_batches = end_index - index
                    cursor.execute(
                        "SELECT ordinal, payload, row_count "
                        "FROM iwiki.code_graph_batches "
                        "WHERE iwiki_id = %s AND domain_id = %s AND session_id = %s "
                        "AND kind = %s AND ordinal BETWEEN %s AND %s "
                        "ORDER BY ordinal",
                        (
                            self.iwiki_id,
                            domain_id,
                            session_id,
                            kind,
                            start_ord,
                            end_ord,
                        ),
                    )
                    fetched = cursor.fetchall()
                    if len(fetched) != expected_batches:
                        return None, dict(_INCOMPLETE)
                    for _ordinal, payload, row_count in fetched:
                        rows = json.loads(bytes(payload))
                        if not isinstance(rows, list) or len(rows) != row_count:
                            return None, dict(_INVALID_BATCH)
                        collected[kind].extend(rows)
                    index = end_index
        if any(len(collected[kind]) != expected[kind] for kind in _ROW_KINDS):
            return None, dict(_INCOMPLETE)
        failure = _validate_references(collected)
        if failure is not None:
            return None, failure
        return collected, None

    def _activate(
        self,
        cursor,
        domain_id,
        session,
        record,
        rows,
        header,
        now,
        markdown_revision_value,
        links,
        *,
        metrics: _StageMetrics | None = None,
    ) -> dict[str, object]:
        snapshot_id = record["snapshot_id"]
        snapshot_revision = canonical_sha256(
            {
                "graph_payload_revision": header["graph_payload_revision"],
                "markdown_revision": markdown_revision_value,
                "repository_id": header["repository_id"],
            },
            prefix=True,
        )
        if metrics is not None:
            metrics.enter("insert_files")
        files = rows["files"]
        for start in range(0, len(files), _FILE_INSERT_BATCH_SIZE):
            batch = files[start:start + _FILE_INSERT_BATCH_SIZE]
            cursor.execute(
                "INSERT INTO iwiki.code_graph_files "
                "(iwiki_id, domain_id, snapshot_id, file_id, repository_id, "
                "row_data) SELECT %s, %s, %s, row_data->>'file_id', "
                "row_data->>'repository_id', row_data "
                "FROM jsonb_array_elements(%s) AS payload(row_data)",
                (
                    self.iwiki_id,
                    domain_id,
                    snapshot_id,
                    Jsonb(batch),
                ),
            )
        if metrics is not None:
            metrics.enter("insert_symbols")
        symbols = rows["symbols"]
        for start in range(0, len(symbols), _SYMBOL_INSERT_BATCH_SIZE):
            batch = symbols[start:start + _SYMBOL_INSERT_BATCH_SIZE]
            cursor.execute(
                "INSERT INTO iwiki.code_graph_symbols "
                "(iwiki_id, domain_id, snapshot_id, symbol_id, file_id, "
                "row_data) SELECT %s, %s, %s, row_data->>'symbol_id', "
                "row_data->>'file_id', row_data "
                "FROM jsonb_array_elements(%s) AS payload(row_data)",
                (
                    self.iwiki_id,
                    domain_id,
                    snapshot_id,
                    Jsonb(batch),
                ),
            )
        if metrics is not None:
            metrics.enter("insert_relations")
        relations = rows["relations"]
        for start in range(0, len(relations), _RELATION_INSERT_BATCH_SIZE):
            batch = relations[start:start + _RELATION_INSERT_BATCH_SIZE]
            cursor.execute(
                "INSERT INTO iwiki.code_graph_relations "
                "(iwiki_id, domain_id, snapshot_id, relation_id, "
                "source_file_id, source_symbol_id, target_symbol_id, row_data) "
                "SELECT %s, %s, %s, row_data->>'relation_id', "
                "row_data->>'source_file_id', row_data->>'source_symbol_id', "
                "row_data->>'target_symbol_id', row_data "
                "FROM jsonb_array_elements(%s) AS payload(row_data)",
                (
                    self.iwiki_id,
                    domain_id,
                    snapshot_id,
                    Jsonb(batch),
                ),
            )
        if metrics is not None:
            metrics.enter("insert_wiki_links")
        _insert_wiki_links(cursor, self.iwiki_id, domain_id, snapshot_id, links)
        if metrics is not None:
            metrics.enter("activate_state")
        cursor.execute(
            "UPDATE iwiki.code_graph_snapshots "
            "SET state = 'ready', snapshot_revision = %s, ready_at = %s, "
            "markdown_revision = %s, "
            "header = header || jsonb_build_object('repositories', %s) "
            "WHERE iwiki_id = %s AND domain_id = %s AND snapshot_id = %s",
            (
                snapshot_revision,
                now,
                markdown_revision_value,
                Jsonb(rows["repositories"]),
                self.iwiki_id,
                domain_id,
                snapshot_id,
            ),
        )
        cursor.execute(
            "UPDATE iwiki.code_graph_domain_state "
            "SET active_snapshot_id = %s, active_snapshot_state = 'ready', "
            "updated_at = %s WHERE iwiki_id = %s AND domain_id = %s",
            (snapshot_id, now, self.iwiki_id, domain_id),
        )
        result = {
            "state": "ready",
            "snapshot_id": snapshot_id,
            "snapshot_revision": snapshot_revision,
            "markdown_revision": markdown_revision_value,
            "counts": {kind: len(rows[kind]) for kind in _ROW_KINDS},
            "wiki_links": len(links),
        }
        cursor.execute(
            "UPDATE iwiki.code_graph_publication_sessions "
            "SET state = 'ready', terminal_result = %s, updated_at = %s "
            "WHERE iwiki_id = %s AND domain_id = %s AND session_id = %s",
            (
                Jsonb(result),
                now,
                self.iwiki_id,
                domain_id,
                session.session_id,
            ),
        )
        if metrics is not None:
            metrics.enter("delete_batches")
        self._delete_session_batches(cursor, domain_id, session.session_id)
        return result


def _validate_references(rows) -> dict[str, object] | None:
    files = {row.get("file_id") for row in rows["files"]}
    symbols = {row.get("symbol_id") for row in rows["symbols"]}
    if any(row.get("file_id") not in files for row in rows["symbols"]):
        return dict(_INVALID_BATCH)
    for relation in rows["relations"]:
        if relation.get("source_file_id") not in files:
            return dict(_INVALID_BATCH)
        source = relation.get("source_symbol_id")
        target = relation.get("target_symbol_id")
        if source is not None and source not in symbols:
            return dict(_INVALID_BATCH)
        if target is not None and target not in symbols:
            return dict(_INVALID_BATCH)
    return None


_SNAPSHOT_FILTER = "iwiki_id = %s AND domain_id = %s AND snapshot_id = %s"

_FILES_CTE = f"""files AS (
    SELECT
        row_data->>'file_id' AS file_id,
        row_data->>'repository_id' AS repository_id,
        row_data->>'path' AS path,
        row_data->>'path_casefold' AS path_casefold,
        row_data->>'file_local_name' AS file_local_name,
        row_data->>'file_name_tokens_casefold' AS file_name_tokens_casefold,
        row_data->>'language' AS language,
        row_data->>'content_hash' AS content_hash,
        (row_data->>'size_bytes')::bigint AS size_bytes,
        row_data->>'module_id' AS module_id,
        row_data->>'module_qualified_name' AS module_qualified_name,
        row_data->>'module_local_name' AS module_local_name,
        row_data->>'module_name_tokens_casefold' AS module_name_tokens_casefold,
        (row_data->>'start_line')::bigint AS start_line,
        (row_data->>'end_line')::bigint AS end_line,
        (row_data->>'start_byte')::bigint AS start_byte,
        (row_data->>'end_byte')::bigint AS end_byte
    FROM iwiki.code_graph_files
    WHERE {_SNAPSHOT_FILTER}
)"""

_SYMBOLS_CTE = f"""symbols AS (
    SELECT
        row_data->>'symbol_id' AS symbol_id,
        row_data->>'file_id' AS file_id,
        row_data->>'kind' AS kind,
        row_data->>'qualified_name' AS qualified_name,
        row_data->>'local_name' AS local_name,
        row_data->>'name_tokens_casefold' AS name_tokens_casefold,
        row_data->>'signature' AS signature,
        row_data->>'signature_casefold' AS signature_casefold,
        (row_data->>'start_line')::bigint AS start_line,
        (row_data->>'end_line')::bigint AS end_line,
        (row_data->>'start_byte')::bigint AS start_byte,
        (row_data->>'end_byte')::bigint AS end_byte
    FROM iwiki.code_graph_symbols
    WHERE {_SNAPSHOT_FILTER}
)"""

_RELATIONS_CTE = f"""relations AS (
    SELECT
        row_data->>'relation_id' AS relation_id,
        row_data->>'source_file_id' AS source_file_id,
        row_data->>'source_module_id' AS source_module_id,
        row_data->>'source_symbol_id' AS source_symbol_id,
        row_data->>'target_module_id' AS target_module_id,
        row_data->>'target_symbol_id' AS target_symbol_id,
        row_data->>'target_reference' AS target_reference,
        row_data->>'relation_type' AS relation_type,
        (row_data->>'source_start_line')::bigint AS source_start_line,
        (row_data->>'source_end_line')::bigint AS source_end_line,
        (row_data->>'source_start_byte')::bigint AS source_start_byte,
        (row_data->>'source_end_byte')::bigint AS source_end_byte,
        row_data->>'binding_name' AS binding_name,
        row_data->>'binding_kind' AS binding_kind,
        row_data->>'binding_name_tokens_casefold'
            AS binding_name_tokens_casefold,
        (row_data->>'confidence')::double precision AS confidence,
        row_data->>'resolution_state' AS resolution_state,
        row_data->>'metadata_json' AS metadata_json
    FROM iwiki.code_graph_relations
    WHERE {_SNAPSHOT_FILTER}
)"""

_RELATION_COLUMNS = """
    relation_id, source_file_id, source_module_id, source_symbol_id,
    target_module_id, target_symbol_id, target_reference, relation_type,
    source_start_line, source_end_line, source_start_byte, source_end_byte,
    binding_name, binding_kind, binding_name_tokens_casefold, confidence,
    resolution_state, metadata_json
"""

_FILE_ENTITY_SELECT = """
    f.file_id AS entity_id, 'file' AS entity_type, f.file_id AS file_id,
    NULL::text AS module_id, NULL::text AS symbol_id, 'file' AS kind,
    f.path AS qualified_name, f.file_local_name AS local_name,
    f.file_name_tokens_casefold AS name_tokens_casefold,
    NULL::text AS signature, NULL::text AS signature_casefold,
    f.path AS path, f.path_casefold AS path_casefold,
    f.start_line AS start_line, f.end_line AS end_line,
    f.start_byte AS start_byte, f.end_byte AS end_byte
"""

_MODULE_ENTITY_SELECT = """
    f.module_id AS entity_id, 'module' AS entity_type, f.file_id AS file_id,
    f.module_id AS module_id, NULL::text AS symbol_id, 'module' AS kind,
    f.module_qualified_name AS qualified_name,
    f.module_local_name AS local_name,
    f.module_name_tokens_casefold AS name_tokens_casefold,
    NULL::text AS signature, NULL::text AS signature_casefold,
    f.path AS path, f.path_casefold AS path_casefold,
    f.start_line AS start_line, f.end_line AS end_line,
    f.start_byte AS start_byte, f.end_byte AS end_byte
"""

_SYMBOL_ENTITY_SELECT = """
    s.symbol_id AS entity_id, 'symbol' AS entity_type, f.file_id AS file_id,
    f.module_id AS module_id, s.symbol_id AS symbol_id, s.kind AS kind,
    s.qualified_name AS qualified_name, s.local_name AS local_name,
    s.name_tokens_casefold AS name_tokens_casefold,
    s.signature AS signature, s.signature_casefold AS signature_casefold,
    f.path AS path, f.path_casefold AS path_casefold,
    s.start_line AS start_line, s.end_line AS end_line,
    s.start_byte AS start_byte, s.end_byte AS end_byte
"""

_EMPTY_ENTITY_SELECT = """
    NULL::text AS entity_id, NULL::text AS entity_type,
    NULL::text AS file_id, NULL::text AS module_id, NULL::text AS symbol_id,
    NULL::text AS kind, NULL::text AS qualified_name,
    NULL::text AS local_name, NULL::text AS name_tokens_casefold,
    NULL::text AS signature, NULL::text AS signature_casefold,
    NULL::text AS path, NULL::text AS path_casefold,
    NULL::bigint AS start_line, NULL::bigint AS end_line,
    NULL::bigint AS start_byte, NULL::bigint AS end_byte
"""

_ENTITY_OUTPUT_COLUMNS = (
    "entity_id, entity_type, file_id, module_id, symbol_id, kind, "
    "qualified_name, local_name, name_tokens_casefold, signature, "
    "signature_casefold, path, path_casefold, start_line, end_line, "
    "start_byte, end_byte"
)

_ENTITY_ORDER = 'qualified_name COLLATE "C", entity_id COLLATE "C"'


def _lexical(column: str, tokens: tuple[str, ...]) -> tuple[str, list[Any]]:
    if not tokens:
        return "false", []
    return (
        " AND ".join(f"strpos({column}, %s) > 0" for _token in tokens),
        [f"\x1f{token}\x1f" for token in tokens],
    )


def _path_filter(
    request: ValidatedSearchRequest, column: str
) -> tuple[str, list[Any]]:
    # `request.path` is already normalized by `validate_search_request`
    # (query.py); re-normalize here too so a request built by any other
    # caller still binds a literal, case-sensitive prefix that matches the
    # stored (also `module_key`-normalized) path -- the same contract the
    # SQLite reader enforces, trailing separator included.
    if request.path is None:
        return "", []
    return (
        f"AND starts_with({column}, %s)",
        [normalized_path_prefix(request.path)],
    )


def _excluded_filter(
    excluded_ids: tuple[str, ...], column: str
) -> tuple[str, list[Any]]:
    if not excluded_ids:
        return "", []
    return f"AND {column} <> ALL(%s)", [list(excluded_ids)]


def _canonical_predicate(
    request: ValidatedSearchRequest,
    name: str,
    *,
    qualified: str,
    local: str,
    tokens: str,
    signature: str,
    raw_signature: str,
    path: str,
    raw_path: str,
) -> tuple[str, list[Any]]:
    prefix = f"starts_with({qualified}, %s) OR starts_with({local}, %s)"
    exact = f"{qualified} = %s OR {local} = %s"
    tail = [request.query] * 4
    if name == "qualified_exact":
        return f"{qualified} = %s", [request.query]
    if name == "local_exact":
        return f"{local} = %s AND {qualified} <> %s", [request.query] * 2
    if name == "canonical_lexical":
        lexical, parameters = _lexical(tokens, request.tokens)
        return (
            f"({lexical}) AND NOT ({prefix}) AND NOT ({exact})",
            [*parameters, *tail],
        )
    if name == "signature":
        return (
            f"{raw_signature} IS NOT NULL AND "
            f"strpos(COALESCE({signature}, lower({raw_signature})), %s) > 0 "
            f"AND NOT ({prefix}) AND NOT ({exact})",
            [request.query.casefold(), *tail],
        )
    if name == "path":
        return (
            f"strpos(COALESCE({path}, lower({raw_path})), %s) > 0 "
            f"AND NOT ({prefix}) AND NOT ({exact})",
            [request.query.casefold(), *tail],
        )
    raise AssertionError(f"unsupported canonical rank: {name}")


def _prefix_predicates(
    request: ValidatedSearchRequest, *, qualified: str, local: str
) -> tuple[tuple[str, list[Any]], tuple[str, list[Any]]]:
    return (
        (
            f"starts_with({qualified}, %s) AND {qualified} <> %s "
            f"AND {local} <> %s",
            [request.query] * 3,
        ),
        (
            f"starts_with({local}, %s) AND {local} <> %s "
            f"AND {qualified} <> %s AND NOT starts_with({qualified}, %s)",
            [request.query] * 4,
        ),
    )


def _alias_predicate(
    request: ValidatedSearchRequest, name: str
) -> tuple[str, list[Any]]:
    if name == "alias_exact":
        return "r.binding_name = %s", [request.query]
    if name == "alias_prefix":
        return (
            "starts_with(r.binding_name, %s) AND r.binding_name <> %s",
            [request.query] * 2,
        )
    lexical, parameters = _lexical(
        "r.binding_name_tokens_casefold", request.tokens
    )
    return (
        f"({lexical}) AND r.binding_name <> %s "
        "AND NOT starts_with(r.binding_name, %s)",
        [*parameters, request.query, request.query],
    )


def _entity_specs(
    request: ValidatedSearchRequest, name: str, repository_id: str
) -> list[dict[str, Any]]:
    symbol_kinds = [
        kind for kind in request.kinds if kind not in {"file", "module"}
    ]
    specs: list[dict[str, Any]] = []
    if "file" in request.kinds and name != "signature":
        specs.append({
            "select": _FILE_ENTITY_SELECT,
            "from": "files AS f",
            "common": "f.repository_id = %s AND f.language = ANY(%s)",
            "common_parameters": [repository_id, list(request.languages)],
            "qualified": "f.path",
            "local": "f.file_local_name",
            "tokens": "f.file_name_tokens_casefold",
            "signature": "NULL::text",
            "raw_signature": "NULL::text",
            "path": "f.path_casefold",
            "raw_path": "f.path",
            "entity_id": "f.file_id",
        })
    if "module" in request.kinds and name != "signature":
        specs.append({
            "select": _MODULE_ENTITY_SELECT,
            "from": "files AS f",
            "common": (
                "f.repository_id = %s AND f.language = ANY(%s) "
                "AND f.module_id IS NOT NULL"
            ),
            "common_parameters": [repository_id, list(request.languages)],
            "qualified": "f.module_qualified_name",
            "local": "f.module_local_name",
            "tokens": "f.module_name_tokens_casefold",
            "signature": "NULL::text",
            "raw_signature": "NULL::text",
            "path": "f.path_casefold",
            "raw_path": "f.path",
            "entity_id": "f.module_id",
        })
    if symbol_kinds:
        specs.append({
            "select": _SYMBOL_ENTITY_SELECT,
            "from": "symbols AS s JOIN files AS f ON f.file_id = s.file_id",
            "common": (
                "f.repository_id = %s AND f.language = ANY(%s) "
                "AND s.kind = ANY(%s)"
            ),
            "common_parameters": [
                repository_id, list(request.languages), symbol_kinds,
            ],
            "qualified": "s.qualified_name",
            "local": "s.local_name",
            "tokens": "s.name_tokens_casefold",
            "signature": "s.signature_casefold",
            "raw_signature": "s.signature",
            "path": "f.path_casefold",
            "raw_path": "f.path",
            "entity_id": "s.symbol_id",
        })
    return specs


def _canonical_rank_query(
    repository_id: str,
    request: ValidatedSearchRequest,
    name: str,
    excluded_ids: tuple[str, ...],
    scope: tuple[str, int, str],
) -> tuple[str, list[Any]]:
    branches: list[str] = []
    parameters: list[Any] = [*scope, *scope]
    for spec in _entity_specs(request, name, repository_id):
        path_sql, path_parameters = _path_filter(request, "f.path")
        excluded_sql, excluded_parameters = _excluded_filter(
            excluded_ids, str(spec["entity_id"])
        )
        if name == "canonical_prefix":
            predicates = _prefix_predicates(
                request,
                qualified=str(spec["qualified"]),
                local=str(spec["local"]),
            )
        else:
            predicates = (_canonical_predicate(
                request,
                name,
                qualified=str(spec["qualified"]),
                local=str(spec["local"]),
                tokens=str(spec["tokens"]),
                signature=str(spec["signature"]),
                raw_signature=str(spec["raw_signature"]),
                path=str(spec["path"]),
                raw_path=str(spec["raw_path"]),
            ),)
        for predicate, predicate_parameters in predicates:
            branches.append(
                f"SELECT {spec['select']}\n"
                f"FROM {spec['from']}\n"
                f"WHERE {spec['common']} {path_sql}\n"
                f"  AND {predicate} {excluded_sql}"
            )
            parameters.extend(spec["common_parameters"])
            parameters.extend(path_parameters)
            parameters.extend(predicate_parameters)
            parameters.extend(excluded_parameters)
    if not branches:
        branches.append(f"SELECT {_EMPTY_ENTITY_SELECT} WHERE false")
    branch_sql = "\n    UNION ALL\n    ".join(branches)
    sql = f"""WITH {_FILES_CTE}, {_SYMBOLS_CTE}
SELECT candidates.*, {MATCH_RANK[name]} AS match_rank,
       NULL::text AS matched_alias, 0 AS alias_target_count
FROM (
    {branch_sql}
) AS candidates
ORDER BY {_ENTITY_ORDER} LIMIT %s"""
    return sql, parameters


def _alias_rank_query(
    repository_id: str,
    request: ValidatedSearchRequest,
    name: str,
    excluded_ids: tuple[str, ...],
    scope: tuple[str, int, str],
) -> tuple[str, list[Any]]:
    symbol_kinds = [
        kind for kind in request.kinds if kind not in {"file", "module"}
    ]
    predicate, predicate_parameters = _alias_predicate(request, name)
    alias_columns = (
        "r.binding_name AS binding_name, r.binding_name_tokens_casefold "
        "AS binding_name_tokens_casefold,"
    )
    alias_common = (
        "r.relation_type = 'IMPORTS' AND r.binding_kind = 'explicit_alias' "
        "AND r.resolution_state IN "
        "('resolved', 'ambiguous', 'partially_resolved')"
    )
    branches: list[str] = []
    parameters: list[Any] = [*scope, *scope, *scope]
    if "module" in request.kinds:
        path_sql, path_parameters = _path_filter(request, "f.path")
        excluded_sql, excluded_parameters = _excluded_filter(
            excluded_ids, "f.module_id"
        )
        branches.append(f"""SELECT DISTINCT {alias_columns}
{_MODULE_ENTITY_SELECT}
FROM relations AS r JOIN files AS f ON f.module_id = r.target_module_id
WHERE {alias_common}
  AND f.repository_id = %s AND f.language = ANY(%s) {path_sql}
  AND {predicate} {excluded_sql}""")
        parameters.extend([
            repository_id, list(request.languages), *path_parameters,
        ])
        parameters.extend(predicate_parameters)
        parameters.extend(excluded_parameters)
    if symbol_kinds:
        path_sql, path_parameters = _path_filter(request, "f.path")
        excluded_sql, excluded_parameters = _excluded_filter(
            excluded_ids, "s.symbol_id"
        )
        branches.append(f"""SELECT DISTINCT {alias_columns}
{_SYMBOL_ENTITY_SELECT}
FROM relations AS r JOIN symbols AS s ON s.symbol_id = r.target_symbol_id
JOIN files AS f ON f.file_id = s.file_id
WHERE {alias_common}
  AND f.repository_id = %s AND f.language = ANY(%s)
  AND s.kind = ANY(%s) {path_sql}
  AND {predicate} {excluded_sql}""")
        parameters.extend([
            repository_id,
            list(request.languages),
            symbol_kinds,
            *path_parameters,
        ])
        parameters.extend(predicate_parameters)
        parameters.extend(excluded_parameters)
    if not branches:
        branches.append(
            "SELECT NULL::text AS binding_name, "
            "NULL::text AS binding_name_tokens_casefold, "
            f"{_EMPTY_ENTITY_SELECT} WHERE false"
        )
    branch_sql = "\n    UNION ALL\n    ".join(branches)
    sql = f"""WITH {_FILES_CTE}, {_SYMBOLS_CTE}, {_RELATIONS_CTE},
alias_targets AS (
    {branch_sql}
), alias_counts AS (
    SELECT binding_name, COUNT(DISTINCT entity_id) AS target_count
    FROM alias_targets GROUP BY binding_name
), ranked AS (
    SELECT a.*, c.target_count, ROW_NUMBER() OVER (
        PARTITION BY a.entity_id ORDER BY a.binding_name COLLATE "C"
    ) AS row_number
    FROM alias_targets AS a JOIN alias_counts AS c USING (binding_name)
)
SELECT {_ENTITY_OUTPUT_COLUMNS}, {MATCH_RANK[name]} AS match_rank,
       binding_name AS matched_alias, target_count AS alias_target_count
FROM ranked WHERE row_number = 1
ORDER BY {_ENTITY_ORDER}, binding_name COLLATE "C" LIMIT %s"""
    return sql, parameters


def _rank_query(
    repository_id: str,
    request: ValidatedSearchRequest,
    name: str,
    excluded_ids: tuple[str, ...],
    scope: tuple[str, int, str],
) -> tuple[str, list[Any]]:
    if name.startswith("alias_"):
        return _alias_rank_query(
            repository_id, request, name, excluded_ids, scope
        )
    return _canonical_rank_query(
        repository_id, request, name, excluded_ids, scope
    )


def _context_node_from_row(row: tuple[Any, ...]) -> ContextNode:
    return ContextNode(
        entity_id=str(row[0]),
        entity_type=str(row[1]),
        file_id=None if row[2] is None else str(row[2]),
        module_id=None if row[3] is None else str(row[3]),
        symbol_id=None if row[4] is None else str(row[4]),
        kind=str(row[5]),
        qualified_name=str(row[6]),
        local_name=str(row[7]),
        signature=None if row[9] is None else str(row[9]),
        path=str(row[11]),
        start_line=int(row[13]),
        end_line=int(row[14]),
        start_byte=int(row[15]),
        end_byte=int(row[16]),
    )


_SELECTOR_SPECIFICITY = {"source_glob": 0, "file": 1, "symbol": 2}


def snapshot_language_scope(header: object) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split a snapshot header's declared languages into usable and unknown.

    The published header -- not the server's own project configuration --
    is the authority for what a hosted read may return. A language the
    running binary cannot query is dropped rather than allowed to reach
    the SQL layer, and reported so the caller can tell an empty result
    from a version skew.
    """
    declared = header.get("languages") if isinstance(header, dict) else None
    values = declared if isinstance(declared, list) else []
    known = {value for value in values if value in KNOWN_LANGUAGES}
    unknown = {
        value for value in values
        if isinstance(value, str) and value not in KNOWN_LANGUAGES
    }
    return tuple(sorted(known)), tuple(sorted(unknown))


class PostgresCodeGraphReader:
    """Answer bounded reads from one active PostgreSQL graph snapshot."""

    def __init__(
        self,
        dsn: str,
        iwiki_id: str,
        domain: str,
        *,
        max_snapshot_age_seconds: int,
        connection_factory: Callable[[], ContextManager[psycopg.Connection]] | None = None,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        self._dsn = dsn
        self.iwiki_id = iwiki_id
        self.domain = domain
        self._max_snapshot_age_seconds = max_snapshot_age_seconds
        self._connection_factory = connection_factory or (
            lambda: psycopg.connect(dsn)
        )
        self._clock = clock or (
            lambda: datetime.datetime.now(datetime.timezone.utc)
        )

    # -- infrastructure -------------------------------------------------

    @contextmanager
    def _read(self) -> Iterator[psycopg.Cursor]:
        with self._connection_factory() as connection:
            with connection.transaction():
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION READ ONLY")
                    yield cursor

    def _domain_id(self, cursor) -> int:
        cursor.execute(
            "SELECT domain_id FROM iwiki.domains "
            "WHERE iwiki_id = %s AND slug = %s",
            (self.iwiki_id, self.domain),
        )
        row = cursor.fetchone()
        if row is None:
            raise ValueError("scope_mismatch")
        return row[0]

    def _status(self, cursor) -> tuple[dict[str, object], tuple | None]:
        domain_id = self._domain_id(cursor)
        cursor.execute(
            "SELECT s.snapshot_id, s.snapshot_revision, "
            "s.graph_payload_revision, s.ready_at, s.counts, "
            "s.markdown_revision, s.markdown_generation, d.markdown_generation "
            "FROM iwiki.code_graph_domain_state st "
            "JOIN iwiki.code_graph_snapshots s "
            "ON s.iwiki_id = st.iwiki_id AND s.domain_id = st.domain_id "
            "AND s.snapshot_id = st.active_snapshot_id AND s.state = 'ready' "
            "JOIN iwiki.domains d "
            "ON d.iwiki_id = st.iwiki_id AND d.domain_id = st.domain_id "
            "WHERE st.iwiki_id = %s AND st.domain_id = %s",
            (self.iwiki_id, domain_id),
        )
        row = cursor.fetchone()
        if row is None:
            return {"domain": self.domain, **MISSING_READ_RESULT}, None
        age = int((self._clock() - row[3]).total_seconds())
        limit = self._max_snapshot_age_seconds
        fresh = limit == 0 or age <= limit
        status: dict[str, object] = {
            "domain": self.domain,
            "state": "ready",
            "fresh": fresh,
            "revision": row[1],
            "snapshot_revision": row[1],
            "graph_payload_revision": row[2],
            "markdown_revision": row[5],
            "stored_markdown_revision": row[5],
            "stored_markdown_generation": row[6],
            "current_markdown_generation": row[7],
            "wiki_links_stale": links_stale(
                row[5],
                lambda: _current_markdown_revision(
                    cursor, self.iwiki_id, domain_id
                ),
                stored_generation=row[6],
                current_generation=row[7],
            ),
            "counts": row[4],
            "age_seconds": age,
            "max_snapshot_age_seconds": limit,
            "warnings": [],
        }
        if not fresh:
            status["error"] = "stale_snapshot"
            return status, None
        return status, (self.iwiki_id, domain_id, row[0])

    # -- public reads ---------------------------------------------------

    def status(self) -> dict[str, object]:
        """Report snapshot readiness, freshness, and stored Markdown binding."""
        try:
            with self._read() as cursor:
                return self._status(cursor)[0]
        except (ValueError, psycopg.Error):
            return {"domain": self.domain, **MISSING_READ_RESULT}

    def specification_snapshot(self):
        """Capture private selector rows inside one read-only transaction."""
        from ..specifications import SpecificationGraphSnapshot

        try:
            with self._read() as cursor:
                cursor.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
                )
                status, scope = self._status(cursor)
                revision = status.get("revision")
                if scope is None or not isinstance(revision, str):
                    return None
                cursor.execute(
                    "SELECT row_data FROM iwiki.code_graph_files "
                    "WHERE iwiki_id = %s AND domain_id = %s AND snapshot_id = %s "
                    "ORDER BY row_data->>'file_id'",
                    scope,
                )
                files = tuple(dict(row[0]) for row in cursor.fetchall())
                cursor.execute(
                    "SELECT row_data FROM iwiki.code_graph_symbols "
                    "WHERE iwiki_id = %s AND domain_id = %s AND snapshot_id = %s "
                    "ORDER BY row_data->>'symbol_id'",
                    scope,
                )
                symbols = tuple(dict(row[0]) for row in cursor.fetchall())
                return SpecificationGraphSnapshot(
                    revision=revision,
                    files=files,
                    symbols=symbols,
                )
        except (ValueError, TypeError, psycopg.Error):
            return None

    def _snapshot_header(self, cursor, scope: tuple):
        cursor.execute(
            "SELECT header FROM iwiki.code_graph_snapshots "
            "WHERE iwiki_id = %s AND domain_id = %s AND snapshot_id = %s",
            scope,
        )
        row = cursor.fetchone()
        return None if row is None else row[0]

    def search(
        self,
        request: ValidatedSearchRequest | Callable[
            [tuple[str, ...]], ValidatedSearchRequest
        ],
    ) -> dict[str, object]:
        """Rank entities of one fresh snapshot without reading project source.

        `request` may be a builder taking the active snapshot's declared
        languages: the language filter can only be validated once the
        snapshot is known, and the snapshot is resolved here.
        """
        try:
            with self._read() as cursor:
                status, scope = self._status(cursor)
                if scope is None:
                    return {**status, "results": []}
                if callable(request):
                    languages, unknown = snapshot_language_scope(
                        self._snapshot_header(cursor, scope)
                    )
                    status["warnings"] = list(status["warnings"]) + [
                        f"unknown_snapshot_language:{name}" for name in unknown
                    ]
                    request = request(languages)
                results = self._search(cursor, scope, request)
        except (ValueError, psycopg.Error):
            return {"domain": self.domain, **MISSING_READ_RESULT, "results": []}
        return {**status, "results": [asdict(item) for item in results]}

    def context(self, request: ContextRequest) -> dict[str, object]:
        """Traverse bounded typed context without exposing any file source."""
        try:
            with self._read() as cursor:
                status, scope = self._status(cursor)
                if scope is None:
                    return {
                        **status,
                        "seeds": list(request.seeds),
                        **EMPTY_CONTEXT_RESULT,
                    }
                effective = request
                stale = bool(status["wiki_links_stale"])
                if stale and request.include_wiki:
                    effective = replace(request, include_wiki=False)
                response = self._context(cursor, scope, effective)
                if stale and request.include_wiki:
                    response["warnings"].append("wiki_links_stale")
        except (ValueError, psycopg.Error):
            return {
                "domain": self.domain,
                **MISSING_READ_RESULT,
                "seeds": list(request.seeds),
                **EMPTY_CONTEXT_RESULT,
            }
        return {**status, **response}

    # -- search ---------------------------------------------------------

    def _search(
        self,
        cursor,
        scope: tuple,
        request: ValidatedSearchRequest,
    ) -> tuple[SearchResult, ...]:
        results: dict[str, SearchResult] = {}
        winner_keys: dict[str, tuple[int, str, str, str]] = {}
        for name in MATCH_RANK:
            remaining = request.limit - len(results)
            if remaining == 0:
                break
            sql, parameters = _rank_query(
                self.domain, request, name, tuple(results), scope
            )
            cursor.execute(sql, [*parameters, remaining])
            for row in cursor.fetchall():
                item = search_result_from_row(row)
                winner_key = (
                    MATCH_RANK[item.match],
                    item.qualified_name,
                    item.entity_id,
                    item.matched_alias or "",
                )
                if winner_key < winner_keys.get(
                    item.entity_id, (10, "", "", "")
                ):
                    results[item.entity_id] = item
                    winner_keys[item.entity_id] = winner_key
        return tuple(sorted(results.values(), key=result_key)[:request.limit])

    # -- context --------------------------------------------------------

    def _nodes(
        self, cursor, scope: tuple, entity_ids: tuple[str, ...]
    ) -> dict[str, ContextNode]:
        if not entity_ids:
            return {}
        identifiers = list(entity_ids)
        cursor.execute(
            f"""WITH {_FILES_CTE}, {_SYMBOLS_CTE}
SELECT {_FILE_ENTITY_SELECT}
FROM files AS f WHERE f.repository_id = %s AND f.file_id = ANY(%s)
UNION ALL
SELECT {_MODULE_ENTITY_SELECT}
FROM files AS f WHERE f.repository_id = %s AND f.module_id = ANY(%s)
UNION ALL
SELECT {_SYMBOL_ENTITY_SELECT}
FROM symbols AS s JOIN files AS f ON f.file_id = s.file_id
WHERE f.repository_id = %s AND s.symbol_id = ANY(%s)""",
            [
                *scope,
                *scope,
                self.domain,
                identifiers,
                self.domain,
                identifiers,
                self.domain,
                identifiers,
            ],
        )
        return {
            str(row[0]): _context_node_from_row(row)
            for row in cursor.fetchall()
        }

    def _frontier_relations(
        self,
        cursor,
        scope: tuple,
        frontier: tuple[ContextNode, ...],
        request: ContextRequest,
    ) -> tuple[ContextRelation, ...]:
        candidates: dict[str, ContextRelation] = {}
        relation_filter = set(request.relations or KNOWN_RELATIONS)
        for node in frontier:
            allowed = (
                {"DECLARES", "IMPORTS"}
                if node.entity_type == "module"
                else set(KNOWN_RELATIONS)
            ) & relation_filter
            if not allowed:
                continue
            arms: list[str] = []
            parameters: list[Any] = [*scope, sorted(allowed)]
            if request.direction in ("out", "both"):
                if node.entity_type == "file":
                    arms.append(
                        "(source_file_id = %s AND source_module_id IS NULL "
                        "AND source_symbol_id IS NULL)"
                    )
                elif node.entity_type == "module":
                    arms.append("source_module_id = %s")
                else:
                    arms.append("source_symbol_id = %s")
                parameters.append(node.entity_id)
            if request.direction in ("in", "both"):
                if node.entity_type == "module":
                    arms.append("target_module_id = %s")
                    parameters.append(node.entity_id)
                elif node.entity_type == "symbol":
                    arms.append("target_symbol_id = %s")
                    parameters.append(node.entity_id)
            if not arms:
                continue
            cursor.execute(
                f"WITH {_RELATIONS_CTE} SELECT {_RELATION_COLUMNS} "
                "FROM relations WHERE relation_type = ANY(%s) "
                f"AND ({' OR '.join(arms)})",
                parameters,
            )
            for row in cursor.fetchall():
                item = relation_from_row(row)
                candidates[item.relation_id] = item
        return tuple(sorted(candidates.values(), key=lambda item: (
            item.relation_type,
            item.source_entity_id,
            item.target_entity_id or item.target_reference or "",
            item.source_start_byte,
            item.relation_id,
        )))

    def _file_row(
        self, cursor, scope: tuple, file_id: str
    ) -> dict[str, object] | None:
        cursor.execute(
            f"""WITH {_FILES_CTE}
SELECT file_id, path, language, content_hash, size_bytes, start_line,
       end_line, start_byte, end_byte
FROM files WHERE repository_id = %s AND file_id = %s""",
            [*scope, self.domain, file_id],
        )
        row = cursor.fetchone()
        if row is None:
            return None
        return {
            "file_id": str(row[0]),
            "path": str(row[1]),
            "language": str(row[2]),
            "content_hash": str(row[3]),
            "size_bytes": int(row[4]),
            "start_line": int(row[5]),
            "end_line": int(row[6]),
            "start_byte": int(row[7]),
            "end_byte": int(row[8]),
        }

    def _module_id(self, cursor, scope: tuple, file_id: str) -> str | None:
        cursor.execute(
            f"WITH {_FILES_CTE} SELECT module_id FROM files "
            "WHERE repository_id = %s AND file_id = %s",
            [*scope, self.domain, file_id],
        )
        row = cursor.fetchone()
        return None if row is None or row[0] is None else str(row[0])

    def _wiki_pages(
        self, cursor, scope: tuple, relation_ids: tuple[str, ...]
    ) -> list[dict[str, object]]:
        cursor.execute(
            "SELECT selector, provenance FROM iwiki.code_graph_wiki_links "
            f"WHERE {_SNAPSHOT_FILTER} AND relation_id = ANY(%s) "
            "ORDER BY relation_id",
            [*scope, list(relation_ids)],
        )
        selected: dict[str, dict[str, object]] = {}
        for selector, provenance in cursor.fetchall():
            item = {
                "domain": self.domain,
                "page_id": str(provenance["page"]),
                "relation_type": str(provenance["relation_type"]),
                "selector_kind": str(selector["kind"]),
                "source": str(selector["source"]),
            }
            current = selected.get(str(item["page_id"]))
            if current is None or _SELECTOR_SPECIFICITY[
                str(item["selector_kind"])
            ] > _SELECTOR_SPECIFICITY[str(current["selector_kind"])]:
                selected[str(item["page_id"])] = item
        return [selected[key] for key in sorted(selected)]

    def _context(
        self, cursor, scope: tuple, request: ContextRequest
    ) -> dict[str, object]:
        seed_nodes = self._nodes(cursor, scope, request.seeds)
        warnings: list[str] = []
        if len(seed_nodes) != len(set(request.seeds)):
            warnings.append("unknown_seed")
        accepted: dict[str, ContextNode] = {}
        accepted_files: dict[str, dict[str, object]] = {}
        truncated = False

        def admit(node: ContextNode) -> bool:
            nonlocal truncated
            if node.entity_id in accepted:
                return True
            if len(accepted) >= request.max_nodes:
                warnings.append("max_nodes_exhausted")
                truncated = True
                return False
            assert node.file_id is not None
            if node.file_id not in accepted_files:
                if len(accepted_files) >= request.max_files:
                    warnings.append("max_files_exhausted")
                    truncated = True
                    return False
                row = self._file_row(cursor, scope, node.file_id)
                if row is None:
                    return False
                accepted_files[node.file_id] = row
            accepted[node.entity_id] = node
            return True

        initial: list[ContextNode] = []
        for seed in request.seeds:
            node = seed_nodes.get(seed)
            if node is None or not admit(node):
                continue
            initial.append(node)
            if node.entity_type == "file":
                module_id = self._module_id(cursor, scope, node.entity_id)
                if module_id is not None:
                    neighbor = self._nodes(
                        cursor, scope, (module_id,)
                    ).get(module_id)
                    if neighbor is not None and admit(neighbor):
                        initial.append(neighbor)

        frontier = tuple(initial)
        accepted_relations: dict[str, ContextRelation] = {}
        for _level in range(0 if truncated else request.depth):
            next_frontier: list[ContextNode] = []
            frontier_ids = {node.entity_id for node in frontier}
            for relation in self._frontier_relations(
                cursor, scope, frontier, request
            ):
                neighbor_id = None
                if relation.source_entity_id in frontier_ids:
                    neighbor_id = relation.target_entity_id
                elif relation.target_entity_id in frontier_ids:
                    neighbor_id = relation.source_entity_id
                if neighbor_id is not None and neighbor_id not in accepted:
                    neighbor = self._nodes(
                        cursor, scope, (neighbor_id,)
                    ).get(neighbor_id)
                    if neighbor is None or not admit(neighbor):
                        if truncated:
                            break
                        continue
                    next_frontier.append(neighbor)
                accepted_relations[relation.relation_id] = relation
            frontier = tuple(next_frontier)
            if truncated or not frontier:
                break

        if request.include_source:
            warnings.append("source_unavailable")

        wiki_pages: list[dict[str, object]] = []
        if request.include_wiki and accepted_relations:
            wiki_pages = self._wiki_pages(
                cursor, scope, tuple(sorted(accepted_relations))
            )

        return {
            "seeds": list(request.seeds),
            "nodes": [asdict(node) for node in accepted.values()],
            "relations": [asdict(item) for item in accepted_relations.values()],
            "files": list(accepted_files.values()),
            "wiki_pages": wiki_pages,
            "source_unavailable": request.include_source,
            "limits": {
                "depth": request.depth,
                "max_nodes": request.max_nodes,
                "max_files": request.max_files,
                "max_source_bytes": request.max_source_bytes,
            },
            "truncated": truncated,
            "warnings": list(dict.fromkeys(warnings)),
        }


def _derive_links(
    pages,
    rows,
    domain: str,
    *,
    selector_errors: list[int] | None = None,
) -> list[dict[str, object]]:
    """Resolve target page selectors against the staged graph snapshot."""
    snapshot = {"files": rows["files"], "symbols": rows["symbols"]}
    snapshot_index = index_selector_snapshot(snapshot)
    relations_by_symbol: dict[str, list[str]] = {}
    relations_by_file: dict[str, list[str]] = {}
    for relation in rows["relations"]:
        relation_id = str(relation["relation_id"])
        symbol = relation.get("source_symbol_id")
        if symbol is not None:
            relations_by_symbol.setdefault(str(symbol), []).append(relation_id)
        relations_by_file.setdefault(
            str(relation["source_file_id"]), []
        ).append(relation_id)
    derived: list[dict[str, object]] = []
    skipped = 0
    for page_id, slug, markdown in pages:
        try:
            resolved = resolve_selectors(
                markdown,
                snapshot,
                domain=domain,
                page_id=slug,
                snapshot_index=snapshot_index,
            )
        except SelectorError:
            skipped += 1
            continue
        for link in resolved:
            symbol_id = link.get("symbol_id")
            file_id = link.get("file_id")
            candidates = (
                relations_by_symbol.get(str(symbol_id), ())
                if symbol_id is not None
                else relations_by_file.get(str(file_id), ())
            )
            for relation_id in candidates:
                derived.append(
                    {
                        "relation_id": relation_id,
                        "page_id": page_id,
                        "selector": {
                            "kind": link["selector_kind"],
                            "source": link["source"],
                        },
                        "provenance": {
                            "page": slug,
                            "link_id": link["link_id"],
                            "relation_type": link["relation_type"],
                            "confidence": link["confidence"],
                        },
                    }
                )
    if selector_errors is not None:
        selector_errors.append(skipped)
    return derived


def _insert_wiki_links(cursor, iwiki_id: str, domain_id: int, snapshot_id, links):
    """Insert derived Wiki links in bounded set-based batches."""
    if not links:
        return
    for start in range(0, len(links), _WIKI_LINK_INSERT_BATCH_SIZE):
        batch = links[start:start + _WIKI_LINK_INSERT_BATCH_SIZE]
        cursor.execute(
            "INSERT INTO iwiki.code_graph_wiki_links "
            "(iwiki_id, domain_id, snapshot_id, relation_id, page_id, "
            "selector, provenance) SELECT %s, %s, %s, "
            "row_data->>'relation_id', (row_data->>'page_id')::bigint, "
            "row_data->'selector', row_data->'provenance' "
            "FROM jsonb_array_elements(%s) AS payload(row_data) "
            "ON CONFLICT DO NOTHING",
            (iwiki_id, domain_id, snapshot_id, Jsonb(batch)),
        )
