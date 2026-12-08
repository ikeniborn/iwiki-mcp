"""Unit tests for PostgreSQL finalize batching, chunking, resilience, and diagnostics."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import logging

import psycopg
import pytest

from iwiki_mcp.codegraph.publication import (
    PublicationSession,
    SnapshotHeader,
    graph_payload_revision,
    header_payload,
    iter_snapshot_batches,
)
from iwiki_mcp.postgres import codegraph as pg_codegraph
from iwiki_mcp.postgres.codegraph import (
    PostgresCodeGraphStore,
    _derive_links,
    _insert_wiki_links,
)


def _sample_rows(
    *,
    files: int = 2,
    symbols: int = 2,
    relations: int = 2,
    domain: str = "docs",
) -> dict[str, list[dict[str, object]]]:
    file_rows = [
        {
            "file_id": f"py:file:{i:064x}",
            "repository_id": domain,
            "path": f"src/mod_{i}.py",
            "path_casefold": f"src/mod_{i}.py",
            "file_local_name": f"mod_{i}.py",
            "file_name_tokens_casefold": f"\x1fmod\x1f{i}\x1f",
            "language": "python",
            "content_hash": "a" * 64,
            "parser_version": "ts:1",
            "size_bytes": 100,
            "start_line": 1,
            "end_line": 10,
            "start_byte": 0,
            "end_byte": 100,
            "module_key": f"mod_{i}",
            "module_id": f"py:module:{i:064x}",
            "module_qualified_name": f"mod_{i}",
            "module_local_name": f"mod_{i}",
            "module_name_tokens_casefold": f"\x1fmod\x1f{i}\x1f",
        }
        for i in range(files)
    ]
    symbol_rows = [
        {
            "symbol_id": f"py:symbol:{i:064x}",
            "file_id": file_rows[i % max(1, files)]["file_id"],
            "kind": "function",
            "qualified_name": f"mod_{i % max(1, files)}.fn_{i}",
            "local_name": f"fn_{i}",
            "name_tokens_casefold": f"\x1ffn\x1f{i}\x1f",
            "start_line": 1,
            "end_line": 5,
            "start_byte": 0,
            "end_byte": 50,
            "signature": f"def fn_{i}()",
            "signature_casefold": f"def fn_{i}()",
            "visibility": "public",
            "content_hash": "b" * 64,
            "metadata_json": "{}",
        }
        for i in range(symbols)
    ]
    relation_rows = [
        {
            "relation_id": f"py:rel:{i:064x}",
            "source_file_id": file_rows[0]["file_id"],
            "source_module_id": file_rows[0]["module_id"],
            "source_symbol_id": symbol_rows[0]["symbol_id"] if symbol_rows else None,
            "target_module_id": None,
            "target_symbol_id": symbol_rows[0]["symbol_id"] if symbol_rows else None,
            "target_reference": "fn_0",
            "relation_type": "CALLS",
            "source_start_line": 2,
            "source_end_line": 2,
            "source_start_byte": 10,
            "source_end_byte": 20,
            "binding_name": None,
            "binding_kind": None,
            "binding_name_tokens_casefold": None,
            "confidence": 1.0,
            "resolution_state": "resolved",
            "metadata_json": "{}",
        }
        for i in range(relations)
    ]
    return {
        "repositories": [
            {
                "repository_id": domain,
                "git_commit": "0" * 40,
                "source_fingerprint": "c" * 64,
                "config_fingerprint": "d" * 64,
                "parser_fingerprint": "e" * 64,
                "normalizer_version": "v1",
                "unicode_data_version": "16.0.0",
                "state": "ready",
                "indexed_at": "2026-12-08T00:00:00Z",
            }
        ],
        "files": file_rows,
        "symbols": symbol_rows,
        "relations": relation_rows,
    }


def _header(rows, domain="docs") -> SnapshotHeader:
    return SnapshotHeader(
        protocol_version=1,
        schema_version=2,
        repository_id=domain,
        source_fingerprint="c" * 64,
        parser_fingerprint="e" * 64,
        normalizer_version="v1",
        unicode_data_version="16.0.0",
        languages=("python",),
        expected_counts={kind: len(items) for kind, items in rows.items()},
        graph_payload_revision=graph_payload_revision(rows),
    )


class _FakeFinalizeDB:
    """In-memory cursor/connection emulator for finalize and refresh_wiki_links."""

    def __init__(
        self,
        *,
        rows: dict[str, list[dict[str, object]]],
        pages: list[tuple[int, str, str]],
        domain: str = "docs",
        owner_id: str = "owner-1",
        max_batch_rows: int = 5000,
        max_batch_bytes: int = 5_000_000,
        on_execute=None,
        on_commit=None,
        missing_batches: set[tuple[str, int]] | None = None,
    ) -> None:
        self.domain = domain
        self.owner_id = owner_id
        self.rows = rows
        self.header = _header(rows, domain=domain)
        self.pages = pages
        self.now = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)
        self.lease = self.now + timedelta(hours=1)
        self.session_id = "sess-secret-id"
        self.snapshot_id = "snap-secret-id"
        self.markdown_generation = 7
        self.active_snapshot_revision = None
        self.batches = [
            batch
            for batch in iter_snapshot_batches(
                rows, max_rows=max_batch_rows, max_bytes=max_batch_bytes
            )
            if missing_batches is None or (batch.kind, batch.ordinal) not in missing_batches
        ]
        self.on_execute = on_execute
        self.on_commit = on_commit
        self.executed: list[tuple[str, object]] = []
        self.inserted: dict[str, list[int]] = {
            "files": [],
            "symbols": [],
            "relations": [],
            "wiki_links": [],
        }
        self.committed = False
        self.rolled_back = False

    def factory(self):
        db = self

        class _Cursor:
            def __init__(self):
                self._result = []

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, query, params=None):
                db.executed.append((query, params))
                if db.on_execute is not None:
                    db.on_execute(query, params)
                self._result = db._dispatch(query, params)

            def fetchone(self):
                return self._result[0] if self._result else None

            def fetchall(self):
                return list(self._result)

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            @contextmanager
            def transaction(self):
                try:
                    yield
                except BaseException:
                    db.rolled_back = True
                    raise
                if db.on_commit is not None:
                    db.on_commit()
                db.committed = True

            def cursor(self):
                return _Cursor()

        return _Conn()

    def _dispatch(self, query: str, params):
        if query.startswith("SELECT domain_id FROM iwiki.domains"):
            return [(42,)]
        if query.startswith("SELECT iwiki.publication_now()"):
            return [(self.now,)]
        if query.startswith("SELECT s.snapshot_id, s.owner_id, s.state,"):
            return [(
                self.snapshot_id,
                self.owner_id,
                "staging",
                self.lease,
                self.active_snapshot_revision,
                self.markdown_generation,
                None,
                None,
                None,
                None,
            )]
        if query.startswith("SELECT counts FROM iwiki.code_graph_snapshots"):
            return [(dict(self.header.expected_counts),)]
        if query.startswith("SELECT kind, ordinal, row_count, byte_count"):
            return [
                (b.kind, b.ordinal, b.row_count, b.byte_count)
                for b in sorted(self.batches, key=lambda item: (item.kind, item.ordinal))
            ]
        if query.startswith("SELECT kind, ordinal, payload, row_count"):
            return [
                (b.kind, b.ordinal, b.payload, b.row_count)
                for b in sorted(self.batches, key=lambda item: (item.kind, item.ordinal))
            ]
        if query.startswith("SELECT ordinal, payload, row_count"):
            kind, start_ord, end_ord = params[3], params[4], params[5]
            return [
                (b.ordinal, b.payload, b.row_count)
                for b in sorted(self.batches, key=lambda item: item.ordinal)
                if b.kind == kind and start_ord <= b.ordinal <= end_ord
            ]
        if query.startswith("SELECT header FROM iwiki.code_graph_snapshots"):
            return [(header_payload(self.header),)]
        if query.startswith("SELECT page_id, slug, markdown FROM iwiki.pages"):
            return list(self.pages)
        if query.startswith("SELECT domain_lock_id, active_snapshot_id"):
            return [(99, None)]
        if query.startswith("SELECT s.snapshot_revision"):
            return (
                [(self.active_snapshot_revision,)]
                if self.active_snapshot_revision is not None
                else []
            )
        if query.startswith("SELECT markdown_generation FROM iwiki.domains"):
            return [(self.markdown_generation,)]
        if query.startswith("SELECT s.snapshot_id, s.snapshot_revision,"):
            return [(self.snapshot_id, "sha256:" + "f" * 64, "sha256:" + "1" * 64, 1)]
        if query.startswith("SELECT file_id, row_data->>'path' FROM iwiki.code_graph_files"):
            return [(r["file_id"], r["path"]) for r in self.rows["files"]]
        if query.startswith(
            "SELECT symbol_id, row_data->>'qualified_name' FROM iwiki.code_graph_symbols"
        ):
            return [(r["symbol_id"], r["qualified_name"]) for r in self.rows["symbols"]]
        if query.startswith(
            "SELECT relation_id, source_file_id, source_symbol_id "
            "FROM iwiki.code_graph_relations"
        ):
            return [
                (r["relation_id"], r["source_file_id"], r["source_symbol_id"])
                for r in self.rows["relations"]
            ]
        for kind, table in (
            ("files", "code_graph_files"),
            ("symbols", "code_graph_symbols"),
            ("relations", "code_graph_relations"),
            ("wiki_links", "code_graph_wiki_links"),
        ):
            if query.startswith(f"INSERT INTO iwiki.{table} "):
                self.inserted[kind].append(len(params[-1].obj))
                return []
        return []


def _store(db: _FakeFinalizeDB) -> PostgresCodeGraphStore:
    return PostgresCodeGraphStore(
        "postgresql://secret-user:secret-pass@db.invalid/wiki",
        "tenant-secret",
        db.domain,
        db.owner_id,
        lock_timeout_ms=5000,
        session_ttl_seconds=900,
        staging_retention_seconds=86400,
        staging_cleanup_limit=100,
        connection_factory=db.factory,
    )


def _session_ref(db: _FakeFinalizeDB) -> PublicationSession:
    return PublicationSession(
        session_id=db.session_id,
        lease_expires_at=db.lease.isoformat(),
        base_snapshot_revision=None,
        base_markdown_token=db.markdown_generation,
    )


def _selector_page(qualified_name: str, *, title: str = "Valid") -> str:
    return (
        "---\n"
        "type: concept\n"
        f"title: {title}\n"
        "description: desc\n"
        "tags: [fixture]\n"
        "status: stable\n"
        "code:\n"
        "  symbols:\n"
        f"    - qualified_name: {qualified_name}\n"
        "---\n"
        "# Page\n\n## Overview\ntext\n"
    )


@pytest.mark.parametrize(
    ("counts", "expected_batches"),
    [
        ((0, 0, 0), {"files": [], "symbols": [], "relations": [], "wiki_links": []}),
        (
            (1000, 1000, 1000),
            {"files": [1000], "symbols": [1000], "relations": [1000], "wiki_links": [1000]},
        ),
        (
            (1001, 1001, 1001),
            {
                "files": [1000, 1],
                "symbols": [1000, 1],
                "relations": [1000, 1],
                "wiki_links": [1000, 1],
            },
        ),
    ],
)
def test_finalize_batches_files_symbols_relations_and_wiki_links(
    counts, expected_batches, caplog
):
    n_files, n_symbols, n_relations = counts
    rows = _sample_rows(files=n_files, symbols=n_symbols, relations=n_relations)
    pages = [(1, "concept/secret-page", _selector_page("mod_0.fn_0"))] if n_symbols else []
    db = _FakeFinalizeDB(rows=rows, pages=pages)
    store = _store(db)

    with caplog.at_level(logging.INFO, logger=pg_codegraph.__name__):
        result = store.finalize(_session_ref(db))

    assert result["state"] == "ready"
    assert db.committed is True
    assert db.inserted == expected_batches
    records = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("code_graph_finalize ")
    ]
    assert len(records) == 1
    line = records[0]
    assert "outcome=ready stage=commit " in line
    assert f"files={n_files} symbols={n_symbols} relations={n_relations}" in line
    assert f"wiki_links={n_relations if n_symbols else 0}" in line
    for secret in ("tenant-secret", "sess-secret-id", "snap-secret-id", "concept/secret-page"):
        assert secret not in line


def test_finalize_chunks_large_materialization_and_short_circuits_incomplete(monkeypatch):
    rows = _sample_rows(files=4, symbols=6, relations=8)
    db = _FakeFinalizeDB(rows=rows, pages=[], max_batch_rows=2, max_batch_bytes=50_000)
    monkeypatch.setattr(pg_codegraph, "_MATERIALIZE_CHUNK_BYTES", 1024)
    store = _store(db)

    result = store.finalize(_session_ref(db))

    assert result["state"] == "ready"
    chunk_queries = [
        q for q, _ in db.executed if q.startswith("SELECT ordinal, payload, row_count")
    ]
    assert len(chunk_queries) >= 4
    assert not any(
        q.startswith("SELECT kind, ordinal, payload, row_count") for q, _ in db.executed
    )

    incomplete_db = _FakeFinalizeDB(
        rows=rows,
        pages=[],
        max_batch_rows=2,
        max_batch_bytes=50_000,
        missing_batches={("relations", 3)},
    )
    incomplete_result = _store(incomplete_db).finalize(_session_ref(incomplete_db))
    assert incomplete_result["error"] == "snapshot_incomplete"
    assert not any(
        "payload" in q and "code_graph_batches" in q for q, _ in incomplete_db.executed
    )


def test_finalize_maps_57014_statement_timeout_and_logs_stage_without_secrets(caplog):
    rows = _sample_rows(files=2, symbols=2, relations=3)
    pages = [(1, "concept/secret-slug", _selector_page("mod_0.fn_0"))]

    def fail_on_links(query, _params):
        if query.startswith("INSERT INTO iwiki.code_graph_wiki_links "):
            exc = psycopg.errors.QueryCanceled(
                "canceling statement due to statement timeout SELECT /secret/path"
            )
            raise exc

    db = _FakeFinalizeDB(rows=rows, pages=pages, on_execute=fail_on_links)

    with caplog.at_level(logging.ERROR, logger=pg_codegraph.__name__):
        result = _store(db).finalize(_session_ref(db))

    assert result["error"] == "statement_timeout"
    assert result["retryable"] is True
    assert db.rolled_back is True
    assert db.committed is False
    records = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("code_graph_finalize ")
    ]
    assert len(records) == 1
    line = records[0]
    assert "outcome=failed stage=insert_wiki_links error_class=statement_timeout" in line
    assert "sqlstate=57014" in line
    for forbidden in ("/secret/path", "SELECT", "concept/secret-slug", "sess-secret-id"):
        assert forbidden not in line + repr(result)


def test_finalize_unexpected_sql_error_logs_classified_stage_and_reraises(caplog):
    rows = _sample_rows(files=2, symbols=2, relations=3)

    def fail_on_symbols(query, _params):
        if query.startswith("INSERT INTO iwiki.code_graph_symbols "):
            raise psycopg.errors.ProgramLimitExceeded("secret /private/file detail")

    db = _FakeFinalizeDB(rows=rows, pages=[], on_execute=fail_on_symbols)

    with caplog.at_level(logging.ERROR, logger=pg_codegraph.__name__):
        with pytest.raises(psycopg.errors.ProgramLimitExceeded):
            _store(db).finalize(_session_ref(db))

    line = next(
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("code_graph_finalize ")
    )
    assert "outcome=failed stage=insert_symbols error_class=program_limit sqlstate=54000" in line
    assert "secret" not in line and "/private/file" not in line


def test_finalize_and_refresh_tolerate_legacy_yaml_and_invalid_selectors(caplog):
    rows = _sample_rows(files=2, symbols=2, relations=3)
    pages = [
        (1, "concept/valid", _selector_page("mod_0.fn_0")),
        (
            2,
            "concept/legacy-no-code",
            "---\ntype: concept\ntitle: Legacy: unquoted colon\n---\n# Legacy\n\n## Body\nhi\n",
        ),
        (
            3,
            "concept/legacy-with-code",
            _selector_page("mod_0.fn_0", title="Legacy: unquoted colon with selectors"),
        ),
        (
            4,
            "concept/bad-selector",
            "---\ntype: concept\ntitle: Bad\ncode:\n  unsupported:\n    - x\n---\n# Bad\n",
        ),
    ]
    errors: list[int] = []
    links = _derive_links(pages, rows, "docs", selector_errors=errors)
    assert errors == [1]
    assert {item["page_id"] for item in links} == {1, 3}
    assert len(links) == 6

    db = _FakeFinalizeDB(rows=rows, pages=pages)
    with caplog.at_level(logging.INFO, logger=pg_codegraph.__name__):
        finalized = _store(db).finalize(_session_ref(db))
        refreshed = _store(db).refresh_wiki_links()

    assert finalized["state"] == "ready"
    assert finalized["wiki_links"] == 6
    assert refreshed["state"] == "ready"
    assert refreshed["wiki_links"] == 6
    assert any(
        "code_graph_finalize outcome=ready" in r.getMessage()
        and "selector_errors=1" in r.getMessage()
        for r in caplog.records
    )
    assert any(
        "code_graph_refresh_links outcome=ready" in r.getMessage()
        and "selector_errors=1" in r.getMessage()
        for r in caplog.records
    )


def test_refresh_wiki_links_uses_projected_columns_batches_links_and_maps_57014(caplog):
    rows = _sample_rows(files=1, symbols=1, relations=1001)
    pages = [(1, "concept/valid", _selector_page("mod_0.fn_0"))]
    db = _FakeFinalizeDB(rows=rows, pages=pages)

    result = _store(db).refresh_wiki_links()

    assert result["state"] == "ready"
    assert result["wiki_links"] == 1001
    assert db.inserted["wiki_links"] == [1000, 1]
    assert not any(q.startswith("SELECT row_data FROM iwiki.") for q, _ in db.executed)

    def timeout_on_links(query, _params):
        if query.startswith("INSERT INTO iwiki.code_graph_wiki_links "):
            raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")

    timed_out_db = _FakeFinalizeDB(rows=rows, pages=pages, on_execute=timeout_on_links)
    with caplog.at_level(logging.ERROR, logger=pg_codegraph.__name__):
        timed_out = _store(timed_out_db).refresh_wiki_links()

    assert timed_out["error"] == "statement_timeout"
    assert timed_out["retryable"] is True
    assert any(
        "code_graph_refresh_links outcome=failed stage=insert_wiki_links "
        "error_class=statement_timeout sqlstate=57014" in r.getMessage()
        for r in caplog.records
    )


def test_insert_wiki_links_helper_batches_at_1000():
    batches: list[int] = []

    class _Cursor:
        def execute(self, _query, params):
            batches.append(len(params[-1].obj))

    links = [{"relation_id": f"r{i}", "page_id": 1, "selector": {}, "provenance": {}}
             for i in range(1001)]
    _insert_wiki_links(_Cursor(), "w", 1, "s", [])
    assert batches == []
    _insert_wiki_links(_Cursor(), "w", 1, "s", links)
    assert batches == [1000, 1]
