"""PostgreSQL specification projection contract."""
from __future__ import annotations

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from hashlib import sha256
from types import SimpleNamespace
import pytest

from iwiki_mcp import server
from iwiki_mcp.engine.config import Config
from iwiki_mcp.postgres.auth import AccessError, AuthContext
from iwiki_mcp.postgres.store import PostgresStore
from iwiki_mcp.specification_store import (
    DomainProjection,
    FindingRecord,
    GitSpecificationStore,
    ResolutionAttempt,
    ScenarioLocation,
)
from iwiki_mcp.specifications import (
    PageSnapshot,
    UnavailableSpecificationGraphResolver,
    assemble_projection,
    graph_state_fingerprint,
)


def _cfg():
    return Config(
        base_url="http://example.invalid/v1",
        api_key="test",
        embed_model="test-embedding",
        dimensions=3,
        chunk_size=512,
        chunk_overlap=64,
        summary_max=400,
        top_k=8,
        score_threshold=0.0,
        graph_depth=2,
        ignore=None,
        seed_top_k=2,
        bfs_top_k=10,
        seed_threshold=0.0,
    )


def _embed(_cfg_value, texts):
    return [[1.0, 0.0, 0.0] for _text in texts]


def _empty_projection(domain="docs"):
    return DomainProjection(
        domain=domain,
        markdown_revision="sha256:" + "0" * 64,
        scenarios=(),
        bindings=(),
        evidence=(),
        findings=(),
    )


def _resolution_attempt(domain="docs"):
    return ResolutionAttempt(
        binding_id="spec:binding:" + "0" * 64,
        domain=domain,
        scenario_id="stable-id",
        state="unresolved",
        targets=(),
        unresolved_reference="missing.Target",
        graph_revision="graph-1",
        graph_state_fingerprint="sha256:" + "1" * 64,
        specification_source_hash="2" * 64,
        checked_at="2026-08-29T12:00:00Z",
        reason=None,
    )


def _specification_markdown(scenario_id="stable-id", heading="Stable behavior"):
    return (
        "---\n"
        "type: specification\n"
        "title: Stable behavior\n"
        "description: Observable stable behavior.\n"
        "tags: [fixture]\n"
        "status: developing\n"
        "---\n"
        "# Stable behavior\n\n"
        f"## {heading}\n\n"
        "Scenario prose.\n\n"
        "```iwiki-gwt\n"
        f'id = "{scenario_id}"\n'
        'title = "Stable behavior"\n'
        "given = []\n"
        'when = { role = "command", name = "RunStable" }\n'
        'then = [{ role = "event", name = "StableRan" }]\n'
        "code = [\n"
        '  { relation = "implements", phase = "when", symbol = "app.run" },\n'
        '  { relation = "verifies", symbol = "tests.test_run" }\n'
        "]\n"
        "```\n"
    )


def _golden_markdown(
    scenario_id, title, given, when, then, code, *, heading=None,
):
    return (
        "---\n"
        "type: specification\n"
        f"title: {title}\n"
        "---\n"
        f"# {title}\n\n"
        f"## {heading or title}\n\n"
        "```iwiki-gwt\n"
        f'id = "{scenario_id}"\n'
        f'title = "{title}"\n'
        f"given = {given}\n"
        f"when = {when}\n"
        f"then = {then}\n"
        "code = [\n"
        + "".join(f"  {item},\n" for item in code)
        + "]\n"
        "```\n"
    )


def _complete_golden_pages():
    aggregate = _golden_markdown(
        "confirm-account",
        "Aggregate behavior",
        '[{ role = "event", name = "AccountRequested" }]',
        '{ role = "command", name = "ConfirmAccount" }',
        '[{ role = "event", name = "AccountConfirmed" }]',
        (
            '{ relation = "implements", phase = "when", symbol = "accounts.confirm" }',
            '{ relation = "verifies", file = "tests/test_accounts.py" }',
        ),
    )
    boundary = _golden_markdown(
        "accept-payment",
        "Boundary behavior",
        '[{ role = "fact", name = "Customer active" }]',
        '{ role = "request", name = "POST /payments" }',
        '[{ role = "response", name = "202 Accepted" }, '
        '{ role = "event", name = "PaymentAccepted" }]',
        (
            '{ relation = "implements", source_glob = "src/payments/**" }',
            '{ relation = "verifies", symbol = "tests.test_accept_payment" }',
            '{ relation = "verifies", file = "tests/test_payments.py" }',
        ),
    )
    duplicate = _golden_markdown(
        "duplicate-behavior",
        "Duplicate behavior",
        "[]",
        '{ role = "action", name = "Duplicate" }',
        '[{ role = "outcome", name = "Duplicated" }]',
        (
            '{ relation = "implements", symbol = "duplicate.run" }',
            '{ relation = "verifies", file = "tests/test_duplicate.py" }',
        ),
    )
    incomplete = _golden_markdown(
        "incomplete-behavior",
        "Incomplete behavior",
        "[]",
        '{ role = "command", name = "Incomplete" }',
        '[{ role = "event", name = "IncompleteRan" }]',
        ('{ relation = "implements", symbol = "incomplete.run" }',),
    )
    return (
        ("specification/aggregate", aggregate),
        ("specification/boundary", boundary),
        ("specification/duplicate-a", duplicate),
        ("specification/duplicate-b", duplicate),
        ("specification/incomplete", incomplete),
    )


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("replace_specification_projection", (_empty_projection(),)),
        ("search_specifications", (("docs",), "scenario", 20)),
        ("specification_context", ("docs", "stable-id")),
        ("record_specification_resolution", (_resolution_attempt(),)),
        ("specification_status", ("docs",)),
    ],
)
def test_projection_methods_authorize_before_opening_sql(method, args):
    def forbidden_connection():
        raise AssertionError("SQL opened before authorization")

    store = PostgresStore(
        "postgresql://example.invalid/unused",
        "wiki-a",
        _cfg(),
        auth_context=AuthContext(
            iwiki_id="wiki-a",
            token_id="fixture",
            read_domains=(),
            write_domains=(),
            primary=None,
        ),
        connection_factory=forbidden_connection,
    )

    with pytest.raises(AccessError):
        getattr(store, method)(*args)


@pytest.mark.parametrize("mode", ["disabled", "optional", "strict"])
def test_specification_mode_is_validated_and_preserved_by_with_embedder(mode):
    store = PostgresStore(
        "postgresql://example.invalid/unused",
        "wiki-a",
        _cfg(),
        specification_mode=mode,
        connection_factory=lambda: None,
    )

    assert store.specification_mode == mode
    assert store.with_embedder(lambda _cfg, _texts: []).specification_mode == mode


def test_invalid_specification_mode_is_rejected_before_sql():
    with pytest.raises(ValueError, match="invalid specification mode"):
        PostgresStore(
            "postgresql://example.invalid/unused",
            "wiki-a",
            _cfg(),
            specification_mode="advisory",
            connection_factory=lambda: None,
        )


def test_store_resolves_the_mode_per_domain(store_factory):
    store = store_factory(
        specification_mode=lambda domain: "disabled" if domain == "billing" else "strict"
    )

    assert store._mode_for("docs") == "strict"
    assert store._mode_for("billing") == "disabled"


def test_store_still_accepts_a_plain_string(store_factory):
    store = store_factory(specification_mode="strict")

    assert store._mode_for("docs") == "strict"


@pytest.mark.postgres_integration
def test_search_specifications_filters_out_a_domain_disabled_by_its_own_policy(
    store_factory,
):
    store = store_factory(
        specification_mode=lambda domain: "disabled" if domain == "other" else "optional"
    )
    store.create_domain("other")
    markdown = _specification_markdown()
    docs_page = store.write_page("docs", "specification/stable", markdown)
    other_page = store.write_page("other", "specification/stable", markdown)
    store.replace_specification_projection(assemble_projection(
        "docs",
        [PageSnapshot("specification/stable", markdown, docs_page["revision"])],
    ))
    store.replace_specification_projection(assemble_projection(
        "other",
        [PageSnapshot("specification/stable", markdown, other_page["revision"])],
    ))

    results = store.search_specifications(("docs", "other"), "stable", 20)

    assert [item.scenario_id for item in results] == ["stable-id"]
    assert {item.domain for item in results} == {"docs"}


@pytest.mark.parametrize("mode", ["disabled", "optional", "strict"])
def test_postgres_binding_passes_effective_specification_mode_to_store(
    monkeypatch, mode,
):
    from iwiki_mcp import server

    captured = {}

    def capture_store(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return object()

    binding = SimpleNamespace(
        iwiki_id="wiki-a",
        read=("docs",),
        write=("docs",),
        primary="docs",
        specification_mode=mode,
        connection_dsn=lambda: "postgresql://example.invalid/unused",
    )
    monkeypatch.setattr(server._postgres_store, "PostgresStore", capture_store)
    monkeypatch.setattr(server.Config, "load", _cfg)
    monkeypatch.setattr(server, "_HOSTED_CONFIG", None)
    monkeypatch.setattr(server, "_HOSTED_POOL", None)
    monkeypatch.setattr(server, "_AUTH_CONTEXT", SimpleNamespace(get=lambda: None))

    server._postgres_store_for_binding(binding)

    assert captured["kwargs"]["specification_mode"] == mode


def test_disabled_projection_methods_authorize_then_open_no_sql():
    def forbidden_connection():
        raise AssertionError("disabled specifications opened SQL")

    store = PostgresStore(
        "postgresql://example.invalid/unused",
        "wiki-a",
        _cfg(),
        specification_mode="disabled",
        auth_context=AuthContext(
            iwiki_id="wiki-a",
            token_id="fixture",
            read_domains=("docs",),
            write_domains=("docs",),
            primary="docs",
        ),
        connection_factory=forbidden_connection,
    )

    assert store.replace_specification_projection(_empty_projection()) == {
        "state": "disabled"
    }
    assert store.search_specifications(("docs",), "stable", 20) == ()
    assert store.specification_context("docs", "stable-id") is None
    assert store.record_specification_resolution(_resolution_attempt()) is None
    assert store.specification_status("docs").state == "disabled"


@pytest.mark.parametrize("fault", ["_lock_specification_domain", "_specification_pages"])
def test_optional_refresh_read_fault_rolls_back_savepoint_and_commits_outer_mutation(
    monkeypatch, fault,
):
    events = []

    class Connection:
        depth = 0

        @contextmanager
        def transaction(self):
            self.depth += 1
            depth = self.depth
            events.append(("enter", depth))
            try:
                yield
            except Exception:
                events.append(("rollback", depth))
                raise
            else:
                events.append(("commit", depth))
            finally:
                self.depth -= 1

    store = PostgresStore(
        "postgresql://example.invalid/unused",
        "wiki-a",
        _cfg(),
        specification_mode="optional",
        connection_factory=lambda: None,
    )

    def fail_read(*_args):
        assert connection.depth == 2
        raise RuntimeError("private database detail")

    if fault == "_specification_pages":
        monkeypatch.setattr(store, "_lock_specification_domain", lambda *_args: 1)
    monkeypatch.setattr(store, fault, fail_read)
    connection = Connection()
    with connection.transaction():
        events.append("page mutation")
        warning = store._publish_specification_projection(
            connection, object(), _empty_projection()
        )

    assert warning == "specification projection is stale"
    assert "private database detail" not in warning
    assert events == [
        ("enter", 1),
        "page mutation",
        ("enter", 2),
        ("rollback", 2),
        ("commit", 1),
    ]


def test_projection_reconstructs_canonical_findings_from_persisted_metadata():
    duplicate = {
        "locations": [
            {
                "anchor": "second",
                "heading": "Second",
                "slug": "specification/z-second",
            },
            {
                "anchor": "first",
                "heading": "First",
                "slug": "specification/a-first",
            },
        ],
        "scenario_id": "shared-id",
        "type": "duplicate_scenario_id",
    }
    unsafe = {
        "reason": "postgresql://secret.invalid/private",
        "slug": "specification/broken",
        "type": "invalid_scenario",
    }

    class Cursor:
        sql = ""

        def execute(self, sql, _params):
            self.sql = sql

        def fetchall(self):
            return []

        def fetchone(self):
            if "specification_projection_state" in self.sql:
                return (
                    "sha256:" + "0" * 64,
                    "sha256:" + "1" * 64,
                    0,
                    0,
                    [unsafe, duplicate],
                )
            raise AssertionError(self.sql)

    store = PostgresStore(
        "postgresql://example.invalid/unused",
        "wiki-a",
        _cfg(),
        specification_mode="optional",
        connection_factory=lambda: None,
    )

    projection = store._specification_projection_from_cursor(
        Cursor(), "docs", domain_id=7
    )

    assert projection.findings == (
        FindingRecord(
            type="duplicate_scenario_id",
            scenario_id="shared-id",
            locations=(
                ScenarioLocation("specification/a-first", "First", "first"),
                ScenarioLocation("specification/z-second", "Second", "second"),
            ),
        ),
        FindingRecord(
            type="invalid_scenario",
            slug="specification/broken",
            reason="invalid_finding_reason",
        ),
    )


def test_projection_replace_writes_canonical_findings_in_metadata_upsert(monkeypatch):
    pages = (
        PageSnapshot(
            "specification/z-second",
            _specification_markdown("shared-id"),
            2,
        ),
        PageSnapshot(
            "specification/a-first",
            _specification_markdown("shared-id"),
            1,
        ),
    )
    projection = assemble_projection("docs", pages)
    calls = []

    class Cursor:
        def execute(self, sql, params):
            calls.append((sql, params))

    store = PostgresStore(
        "postgresql://example.invalid/unused",
        "wiki-a",
        _cfg(),
        specification_mode="optional",
        connection_factory=lambda: None,
    )
    monkeypatch.setattr(store, "_lock_specification_domain", lambda *_args: 7)
    monkeypatch.setattr(
        store,
        "_specification_pages",
        lambda *_args: tuple(
            (page.slug, page.markdown, page.revision) for page in pages
        ),
    )
    monkeypatch.setattr(
        store,
        "_specification_projection_from_cursor",
        lambda *_args: _empty_projection(),
    )

    store._replace_specification_projection(Cursor(), projection)

    metadata_sql, metadata_params = calls[-1]
    assert "findings = EXCLUDED.findings" in metadata_sql
    assert metadata_params[-1].obj == [{
        "type": "duplicate_scenario_id",
        "scenario_id": "shared-id",
        "locations": [
            {
                "anchor": "stable-behavior",
                "heading": "Stable behavior",
                "slug": "specification/a-first",
            },
            {
                "anchor": "stable-behavior",
                "heading": "Stable behavior",
                "slug": "specification/z-second",
            },
        ],
    }]


def test_index_domain_rebuilds_projection_from_its_sorted_page_snapshot(monkeypatch):
    events = []

    class Cursor:
        sql = ""

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, _params):
            self.sql = sql

        def fetchall(self):
            if "p.revision" in self.sql:
                return [(11, "specification/a", _specification_markdown(), 4)]
            return [(11, "specification/a", _specification_markdown())]

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            return Cursor()

        @contextmanager
        def transaction(self):
            yield

    store = PostgresStore(
        "postgresql://example.invalid/unused",
        "wiki-a",
        _cfg(),
        specification_mode="optional",
        connection_factory=lambda: Connection(),
    )

    @contextmanager
    def connect():
        yield Connection()

    monkeypatch.setattr(store, "_connect", connect)
    monkeypatch.setattr(
        store,
        "_prepare_page",
        lambda domain, slug, markdown: (
            domain, slug, markdown, (), (SimpleNamespace(),), (),
        ),
    )
    monkeypatch.setattr(
        store,
        "_replace_derived",
        lambda _cursor, page_id, *_args: events.append(("ordinary", page_id)),
    )

    def assemble(domain, pages, previous_evidence=(), *, markdown_revision=None):
        events.append(("snapshot", domain, tuple(pages), previous_evidence))
        return _empty_projection(domain)

    monkeypatch.setattr("iwiki_mcp.specifications.assemble_projection", assemble)
    monkeypatch.setattr(
        store,
        "_publish_specification_projection",
        lambda _connection, _cursor, projection: events.append(
            ("projection", projection.domain)
        ),
    )

    result = store.index_domain("docs")

    assert result["indexed_chunks"] == 1
    assert events[0][0] == "snapshot"
    assert events[0][2] == (
        PageSnapshot("specification/a", _specification_markdown(), 4),
    )
    assert events[1:] == [("ordinary", 11), ("projection", "docs")]


def test_resolution_write_uses_projection_domain_lock(monkeypatch):
    events = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            return Cursor()

    store = PostgresStore(
        "postgresql://example.invalid/unused",
        "wiki-a",
        _cfg(),
        specification_mode="optional",
        connection_factory=lambda: Connection(),
    )

    @contextmanager
    def connect():
        yield Connection()

    monkeypatch.setattr(store, "_connect", connect)
    monkeypatch.setattr(
        store,
        "_specification_domain",
        lambda *_args: pytest.fail("unlocked domain lookup used"),
    )
    monkeypatch.setattr(
        store,
        "_lock_specification_domain",
        lambda _cursor, domain: events.append(("lock", domain)) or 7,
    )
    monkeypatch.setattr(
        store,
        "_record_specification_resolution",
        lambda _cursor, domain_id, _attempt: events.append(("write", domain_id)),
    )

    store.record_specification_resolution(_resolution_attempt())

    assert events == [("lock", "docs"), ("write", 7)]


def test_changed_domain_snapshot_requests_full_transaction_retry(monkeypatch):
    from iwiki_mcp.postgres import store as store_module

    store = PostgresStore(
        "postgresql://example.invalid/unused",
        "wiki-a",
        _cfg(),
        specification_mode="optional",
        connection_factory=lambda: None,
    )
    projection = _empty_projection()

    changed = getattr(store_module, "_SpecificationSnapshotChanged")
    monkeypatch.setattr(
        store,
        "_replace_specification_projection",
        lambda *_args: (_ for _ in ()).throw(changed()),
    )

    class Connection:
        @contextmanager
        def transaction(self):
            yield

    with pytest.raises(changed):
        store._publish_specification_projection(
            Connection(), object(), projection
        )


def test_changed_domain_snapshot_reprepares_before_retry():
    from iwiki_mcp.postgres.store import _SpecificationSnapshotChanged

    store = PostgresStore(
        "postgresql://example.invalid/unused",
        "wiki-a",
        _cfg(),
        specification_mode="strict",
        connection_factory=lambda: None,
    )
    prepared = []
    mutations = []

    def prepare():
        prepared.append(len(prepared) + 1)
        return prepared[-1]

    def mutate(projection):
        mutations.append(projection)
        if len(mutations) == 1:
            raise _SpecificationSnapshotChanged
        return projection

    assert store._run_specification_transaction("docs", prepare, mutate) == 2
    assert prepared == [1, 2]
    assert mutations == [1, 2]


@pytest.mark.postgres_integration
def test_projection_round_trip_search_context_status_and_restart(store_factory):
    store = store_factory()
    markdown = _specification_markdown()
    created = store.write_page("docs", "specification/stable", markdown)
    projection = assemble_projection(
        "docs",
        [PageSnapshot("specification/stable", markdown, created["revision"])],
    )

    assert store.replace_specification_projection(projection) == {
        "state": "ready",
        "scenarios": 1,
        "bindings": 2,
    }
    assert [item.scenario_id for item in store.search_specifications(
        ("docs",), "stable", 20
    )] == ["stable-id"]
    context = store.specification_context("docs", "stable-id")
    assert context is not None
    assert context.scenario == projection.scenarios[0]
    assert context.bindings == projection.bindings
    assert context.evidence == ()
    assert store.specification_status("docs").scenario_count == 1

    binding = context.bindings[0]
    attempt = ResolutionAttempt(
        binding_id=binding.binding_id,
        domain="docs",
        scenario_id="stable-id",
        state="unresolved",
        targets=(),
        unresolved_reference=binding.selector,
        graph_revision="graph-1",
        graph_state_fingerprint="sha256:" + "1" * 64,
        specification_source_hash=context.scenario.source_hash,
        checked_at="2026-08-29T12:00:00Z",
        reason=None,
    )
    store.record_specification_resolution(attempt)

    restarted = store_factory()
    restarted_context = restarted.specification_context("docs", "stable-id")
    assert restarted_context is not None
    assert restarted_context.evidence == (attempt,)


@pytest.mark.postgres_integration
def test_git_and_postgres_complete_specification_outputs_have_golden_parity(
    store_factory, tmp_path, monkeypatch,
):
    postgres = store_factory()
    snapshots = []
    for slug, markdown in _complete_golden_pages():
        created = postgres.write_page("docs", slug, markdown)
        snapshots.append(PageSnapshot(slug, markdown, created["revision"]))
    postgres_projection = assemble_projection(
        "docs", tuple(snapshots),
    )
    assert postgres_projection.scenario_count == 2
    assert postgres_projection.binding_count == 5
    assert {item.type for item in postgres_projection.findings} == {
        "duplicate_scenario_id", "incomplete_bindings",
    }

    ready_fingerprint = graph_state_fingerprint({
        "state": "ready", "reason": None, "revision": "graph-r1",
    })
    unavailable_fingerprint = graph_state_fingerprint({
        "state": "source_unavailable",
        "reason": "source_unavailable",
        "revision": None,
    })
    scenarios = {
        item.scenario_id: item for item in postgres_projection.scenarios
    }
    attempts = []
    states = ("resolved", "ambiguous", "unresolved", "graph_unavailable")
    for binding, state in zip(postgres_projection.bindings, states):
        unavailable = state == "graph_unavailable"
        targets = {
            "resolved": ("symbol:one",),
            "ambiguous": ("symbol:one", "symbol:two"),
        }.get(state, ())
        attempts.append(ResolutionAttempt(
            binding_id=binding.binding_id,
            domain=binding.domain,
            scenario_id=binding.scenario_id,
            state=state,
            targets=targets,
            unresolved_reference=(
                binding.selector if state in {"unresolved", "graph_unavailable"}
                else None
            ),
            graph_revision=None if unavailable else "graph-r1",
            graph_state_fingerprint=(
                unavailable_fingerprint if unavailable else ready_fingerprint
            ),
            specification_source_hash=(
                scenarios[binding.scenario_id].source_hash
            ),
            checked_at="2026-08-29T12:00:00Z",
            reason="source_unavailable" if unavailable else None,
        ))
    postgres_projection = postgres_projection.with_evidence(tuple(attempts))
    postgres.replace_specification_projection(postgres_projection)

    git_base = tmp_path / "wiki"
    (git_base / "docs").mkdir(parents=True)
    git_snapshots = []
    for slug, markdown in _complete_golden_pages():
        path = git_base / "docs" / f"{slug}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(markdown, encoding="utf-8")
        revision = "sha256:" + sha256(markdown.encode("utf-8")).hexdigest()
        git_snapshots.append(PageSnapshot(slug, markdown, revision))
    git_projection = assemble_projection("docs", tuple(git_snapshots))
    assert git_projection.bindings == postgres_projection.bindings
    git_projection = git_projection.with_evidence(tuple(attempts))
    git = GitSpecificationStore(str(git_base))
    git.replace_projection(git_projection)

    def normalize_scenario(item):
        value = asdict(item)
        value.pop("page_revision")
        return value

    assert tuple(normalize_scenario(item) for item in postgres.search_specifications(
        ("docs",), "behavior", 100
    )) == tuple(normalize_scenario(item) for item in git.search(
        ("docs",), "behavior", 100
    ))

    def normalize_context(context):
        value = asdict(context)
        value["scenario"].pop("page_revision")
        value.pop("projection_revision")
        return value

    for scenario_id in ("accept-payment", "confirm-account"):
        assert normalize_context(postgres.specification_context(
            "docs", scenario_id
        )) == normalize_context(git.context("docs", scenario_id))

    def normalize_status(status):
        value = asdict(status)
        value.pop("markdown_revision")
        return value

    assert normalize_status(
        postgres.specification_status("docs")
    ) == normalize_status(git.status("docs"))

    binding = server.base.Binding(
        base=str(git_base),
        read=("docs",), write=("docs",), primary="docs",
        project_dir=str(tmp_path / "project"),
    )
    resolver = UnavailableSpecificationGraphResolver("not_configured")
    monkeypatch.setattr(
        server, "_specification_graph_resolver", lambda *_args: resolver
    )
    monkeypatch.setattr(
        server,
        "_specification_store",
        lambda _binding: server._PostgresSpecificationQueryStore(postgres),
    )
    postgres_lint = server._specification_lint_report(binding, "docs")
    monkeypatch.setattr(
        server,
        "_specification_store",
        lambda _binding: server._GitSpecificationQueryStore(binding),
    )
    git_lint = server._specification_lint_report(binding, "docs")

    postgres_lint.pop("projection_revision")
    git_lint.pop("projection_revision")
    assert postgres_lint == git_lint
    assert {item.state for item in attempts} == {
        "resolved", "ambiguous", "unresolved", "graph_unavailable",
    }
    contexts = [
        postgres.specification_context("docs", scenario_id)
        for scenario_id in ("accept-payment", "confirm-account")
    ]
    assert {item.role for context in contexts for item in context.scenario.items} >= {
        "event", "command", "fact", "request", "response",
    }


@pytest.mark.postgres_integration
@pytest.mark.parametrize("fault", ["_lock_specification_domain", "_specification_pages"])
def test_strict_projection_failure_rolls_back_page_and_optional_preserves_rows(
    store_factory, monkeypatch, fault,
):
    store = store_factory()
    store.specification_mode = "strict"
    original = _specification_markdown()
    store.write_page("docs", "specification/stable", original)
    before = store.specification_context("docs", "stable-id")
    assert before is not None

    def fail_projection(*_args, **_kwargs):
        raise RuntimeError("private database detail")

    if fault == "_lock_specification_domain":
        monkeypatch.setattr(store, fault, fail_projection)
    else:
        original_lock = store._lock_specification_domain
        original_pages = store._specification_pages
        armed = False

        def arm_page_read(cursor, domain):
            nonlocal armed
            domain_id = original_lock(cursor, domain)
            armed = True
            return domain_id

        def fail_locked_page_read(cursor, domain_id):
            nonlocal armed
            if armed:
                armed = False
                return fail_projection(cursor, domain_id)
            return original_pages(cursor, domain_id)

        monkeypatch.setattr(store, "_lock_specification_domain", arm_page_read)
        monkeypatch.setattr(store, fault, fail_locked_page_read)
    changed = original.replace("Scenario prose.", "Changed prose.")
    with pytest.raises(ValueError, match="specification projection update failed"):
        store.update_page("docs", "specification/stable", changed, 1)
    assert store.read_page("docs", "specification/stable")["revision"] == 1

    store.specification_mode = "optional"
    result = store.update_page("docs", "specification/stable", changed, 1)
    assert result["revision"] == 2
    assert result["warning"] == "specification projection is stale"
    after = store.specification_context("docs", "stable-id")
    assert after is not None
    assert after.scenario == before.scenario
    assert after.bindings == before.bindings
    assert after.evidence == before.evidence
    assert after.findings == before.findings
    assert after.projection_revision == before.projection_revision
    assert after.projection_state == "stale"


@pytest.mark.postgres_integration
def test_ordinary_and_disabled_mutations_do_not_replace_projection(
    store_factory, monkeypatch,
):
    store = store_factory()
    calls = []

    def observe(*_args, **_kwargs):
        calls.append(True)
        raise AssertionError("specification projection reached")

    monkeypatch.setattr(store, "_replace_specification_projection", observe)
    ordinary = (
        "---\ntype: concept\ntitle: Ordinary\ndescription: ordinary page\n"
        "tags: [fixture]\nstatus: stable\n---\n# Ordinary\n\n## Details\nBody.\n"
    )
    store.write_page("docs", "concept/ordinary", ordinary)
    store.update_page(
        "docs", "concept/ordinary", ordinary.replace("Body.", "Changed."), 1
    )
    store.delete_page("docs", "concept/ordinary", 2)
    store.specification_mode = "disabled"
    store.write_page(
        "docs", "specification/disabled", _specification_markdown("disabled-id")
    )

    assert calls == []


@pytest.mark.postgres_integration
def test_domain_duplicates_are_coherent_and_strict_rejection_preserves_projection(
    store_factory,
):
    store = store_factory()
    store.specification_mode = "strict"
    store.write_page(
        "docs", "specification/first", _specification_markdown("shared-id")
    )
    before = store.specification_context("docs", "shared-id")
    assert before is not None

    with pytest.raises(ValueError, match="invalid specification page"):
        store.write_page(
            "docs", "specification/second", _specification_markdown("shared-id")
        )

    assert store.read_page("docs", "specification/second") is None
    assert store.specification_context("docs", "shared-id") == before

    store.specification_mode = "optional"
    result = store.write_page(
        "docs", "specification/second", _specification_markdown("shared-id")
    )
    assert result["revision"] == 1
    assert store.specification_context("docs", "shared-id") is None
    assert store.specification_status("docs").scenario_count == 0


@pytest.mark.postgres_integration
def test_optional_duplicate_server_context_reports_sorted_authorized_locations(
    store_factory, monkeypatch, tmp_path,
):
    import psycopg

    store = store_factory()
    store.specification_mode = "optional"
    store.write_page(
        "docs", "specification/z-second", _specification_markdown("shared-id")
    )
    store.write_page(
        "docs", "specification/a-first", _specification_markdown("shared-id")
    )
    with psycopg.connect(store._dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT markdown_revision, projection_revision, scenario_count, "
                "binding_count, findings, updated_at "
                "FROM iwiki.specification_projection_state"
            )
            metadata_before = cursor.fetchone()
    binding = server.base.PostgresBinding(
        host="127.0.0.1",
        port=5432,
        database="iwiki_bdd_test",
        user="iwiki_test",
        sslmode="disable",
        password="iwiki_test_only",
        iwiki_id=store.iwiki_id,
        read=("docs",),
        write=("docs",),
        primary="docs",
        project_dir=str(tmp_path),
        embed_model="test-embedding",
        embed_dimensions=3,
        rerank_model="",
        specification_mode="optional",
    )
    monkeypatch.setattr(server, "_resolved_binding", lambda: binding)
    monkeypatch.setattr(
        server,
        "_specification_store",
        lambda _binding: server._PostgresSpecificationQueryStore(store),
    )
    monkeypatch.setattr(
        server,
        "_specification_graph_resolver",
        lambda _binding, _domain: server._specifications.UnavailableSpecificationGraphResolver(
            "not_configured"
        ),
    )

    result = server.wiki_spec_context("docs", "shared-id")

    assert result["error"] == "ambiguous_scenario_id"
    assert result["locations"] == [
        {
            "slug": "specification/a-first",
            "heading": "Stable behavior",
            "anchor": "stable-behavior",
        },
        {
            "slug": "specification/z-second",
            "heading": "Stable behavior",
            "anchor": "stable-behavior",
        },
    ]
    assert all("docs" not in item["slug"] for item in result["locations"])

    original_lock = store._lock_specification_domain

    def fail_refresh(*_args, **_kwargs):
        raise RuntimeError("private database detail")

    monkeypatch.setattr(store, "_lock_specification_domain", fail_refresh)
    changed = _specification_markdown("changed-id")
    updated = store.update_page(
        "docs", "specification/a-first", changed, expected_revision=1
    )
    assert updated["revision"] == 2
    assert updated["warning"] == "specification projection is stale"
    monkeypatch.setattr(store, "_lock_specification_domain", original_lock)

    restarted = store_factory()
    monkeypatch.setattr(
        server,
        "_specification_store",
        lambda _binding: server._PostgresSpecificationQueryStore(restarted),
    )
    stale = server.wiki_spec_context("docs", "shared-id")
    assert stale["error"] == "ambiguous_scenario_id"
    assert stale["locations"] == result["locations"]
    assert restarted.specification_status("docs").state == "stale"
    with psycopg.connect(store._dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT markdown_revision, projection_revision, scenario_count, "
                "binding_count, findings, updated_at "
                "FROM iwiki.specification_projection_state"
            )
            assert cursor.fetchone() == metadata_before


@pytest.mark.postgres_integration
def test_move_and_delete_preserve_unaffected_resolution_evidence(store_factory):
    store = store_factory()
    store.specification_mode = "strict"
    first = _specification_markdown("first-id", "Original heading")
    second = _specification_markdown("second-id", "Second heading")
    store.write_page("docs", "specification/first", first)
    store.write_page("docs", "specification/second", second)
    context = store.specification_context("docs", "first-id")
    assert context is not None
    binding = context.bindings[0]
    attempt = ResolutionAttempt(
        binding_id=binding.binding_id,
        domain="docs",
        scenario_id="first-id",
        state="unresolved",
        targets=(),
        unresolved_reference=binding.selector,
        graph_revision="graph-1",
        graph_state_fingerprint="sha256:" + "1" * 64,
        specification_source_hash=context.scenario.source_hash,
        checked_at="2026-08-29T12:00:00Z",
        reason=None,
    )
    store.record_specification_resolution(attempt)

    moved = first.replace("## Original heading", "## Moved heading")
    store.update_page("docs", "specification/first", moved, 1)
    after_move = store.specification_context("docs", "first-id")
    assert after_move is not None
    assert after_move.scenario.heading == "Moved heading"
    assert after_move.evidence == (attempt,)

    store.delete_page("docs", "specification/second", 1)
    after_delete = store.specification_context("docs", "first-id")
    assert after_delete is not None
    assert after_delete.evidence == (attempt,)
    assert store.specification_context("docs", "second-id") is None


@pytest.mark.postgres_integration
def test_concurrent_distinct_specification_pages_both_commit_coherent_projection(
    store_factory,
):
    store = store_factory()
    store.specification_mode = "strict"

    def write(item):
        slug, scenario_id = item
        return store.write_page(
            "docs", slug, _specification_markdown(scenario_id)
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(write, (
            ("specification/first", "first-id"),
            ("specification/second", "second-id"),
        )))

    assert [result.get("error") for result in results] == [None, None]
    assert store.specification_context("docs", "first-id") is not None
    assert store.specification_context("docs", "second-id") is not None
    assert store.specification_status("docs").scenario_count == 2


@pytest.mark.postgres_integration
@pytest.mark.parametrize("keep_survivor", [False, True])
def test_optional_delete_refresh_failure_keeps_detached_stale_rows_then_rebuilds(
    store_factory, monkeypatch, keep_survivor
):
    import psycopg

    store = store_factory()
    store.specification_mode = "optional"
    victim = _specification_markdown("victim-id", "Victim behavior")
    store.write_page("docs", "specification/victim", victim)
    if keep_survivor:
        survivor = _specification_markdown("survivor-id", "Survivor behavior")
        store.write_page("docs", "specification/survivor", survivor)

    with psycopg.connect(store._dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT markdown_revision, projection_revision, scenario_count, "
                "binding_count, updated_at FROM iwiki.specification_projection_state"
            )
            metadata_before = cursor.fetchone()

    original_lock = store._lock_specification_domain

    def fail_refresh(*_args, **_kwargs):
        raise RuntimeError("private database detail")

    monkeypatch.setattr(store, "_lock_specification_domain", fail_refresh)
    result = store.delete_page("docs", "specification/victim", 1)

    assert result == {
        "page": "docs/specification/victim.md",
        "deleted": True,
        "warning": "specification projection is stale",
    }
    restarted = store_factory()
    assert [item.scenario_id for item in restarted.search_specifications(
        ("docs",), "victim", 20
    )] == ["victim-id"]
    stale = restarted.specification_context("docs", "victim-id")
    assert stale is not None
    assert stale.projection_state == "stale"
    assert stale.scenario.page_slug == "specification/victim"
    assert restarted.specification_status("docs").state == "stale"
    with psycopg.connect(store._dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT page_id, page_slug FROM iwiki.specification_scenarios "
                "WHERE scenario_id = 'victim-id'"
            )
            assert cursor.fetchone() == (None, "specification/victim")
            cursor.execute(
                "SELECT markdown_revision, projection_revision, scenario_count, "
                "binding_count, updated_at FROM iwiki.specification_projection_state"
            )
            assert cursor.fetchone() == metadata_before

    monkeypatch.setattr(store, "_lock_specification_domain", original_lock)
    rebuilt = restarted.index_domain("docs")

    assert rebuilt["specifications"] == {
        "mode": "optional",
        "state": "ready",
        "scenarios": int(keep_survivor),
        "bindings": 2 * int(keep_survivor),
    }
    assert restarted.search_specifications(("docs",), "victim", 20) == ()
    assert store.specification_context("docs", "victim-id") is None
    ready = store.specification_status("docs")
    assert ready.state == "ready"
    assert ready.scenario_count == int(keep_survivor)


@pytest.mark.postgres_integration
def test_public_index_rebuilds_upgraded_specification_without_metadata(
    clean_postgres,
):
    import psycopg

    from iwiki_mcp.postgres.migrations import MIGRATIONS, MigrationSettings, run_migrations

    settings = MigrationSettings(
        dsn=clean_postgres,
        embed_model="test-embedding",
        embed_dimensions=3,
        statement_timeout_ms=30_000,
        lock_timeout_ms=5_000,
    )
    run_migrations(settings, migrations=MIGRATIONS[:6])
    with psycopg.connect(clean_postgres) as connection:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO iwiki.iwikis VALUES ('wiki-a', 'wiki-a')")
            cursor.execute(
                "INSERT INTO iwiki.domains (iwiki_id, slug) "
                "VALUES ('wiki-a', 'docs') RETURNING domain_id"
            )
            domain_id = cursor.fetchone()[0]
            cursor.execute(
                "INSERT INTO iwiki.pages (iwiki_id, domain_id, slug, markdown) "
                "VALUES ('wiki-a', %s, 'specification/upgraded', %s)",
                (domain_id, _specification_markdown("upgraded-id")),
            )
    run_migrations(settings)
    store = PostgresStore(
        clean_postgres,
        "wiki-a",
        _cfg(),
        embedder=_embed,
        specification_mode="optional",
    )

    assert store.specification_status("docs").state == "stale"

    rebuilt = store.index_domain("docs")

    assert rebuilt["specifications"] == {
        "mode": "optional",
        "state": "ready",
        "scenarios": 1,
        "bindings": 2,
    }
    assert store.specification_status("docs").state == "ready"
    assert store.specification_context("docs", "upgraded-id") is not None


@pytest.mark.postgres_integration
@pytest.mark.parametrize(
    ("mode", "projection_state"),
    [("optional", "stale"), ("strict", "failed")],
)
def test_public_index_projection_failure_keeps_ordinary_index_and_sanitizes_warning(
    store_factory, monkeypatch, mode, projection_state,
):
    import psycopg

    store = store_factory()
    store.specification_mode = mode
    store.write_page(
        "docs", "specification/stable", _specification_markdown()
    )

    def fail_lock(*_args):
        raise RuntimeError("private database detail")

    monkeypatch.setattr(store, "_lock_specification_domain", fail_lock)

    rebuilt = store.index_domain("docs")

    assert rebuilt["warning"] == "specification projection is stale"
    assert "private database detail" not in str(rebuilt)
    assert rebuilt["specifications"]["state"] == projection_state
    with psycopg.connect(store._dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM iwiki.chunks c JOIN iwiki.pages p "
                "ON p.iwiki_id = c.iwiki_id AND p.page_id = c.page_id "
                "JOIN iwiki.domains d ON d.iwiki_id = p.iwiki_id "
                "AND d.domain_id = p.domain_id "
                "WHERE d.iwiki_id = %s AND d.slug = 'docs'",
                (store.iwiki_id,),
            )
            assert cursor.fetchone()[0] > 0


@pytest.mark.postgres_integration
@pytest.mark.parametrize("first", ["refresh", "resolution"])
def test_source_change_concurrency_never_persists_obsolete_resolution(
    store_factory, monkeypatch, first,
):
    import psycopg
    from threading import Event

    store = store_factory()
    store.specification_mode = "strict"
    markdown = _specification_markdown()
    created = store.write_page("docs", "specification/stable", markdown)
    context = store.specification_context("docs", "stable-id")
    binding = context.bindings[0]
    attempt = ResolutionAttempt(
        binding_id=binding.binding_id,
        domain="docs",
        scenario_id="stable-id",
        state="unresolved",
        targets=(),
        unresolved_reference=binding.selector,
        graph_revision="graph-2",
        graph_state_fingerprint="sha256:" + "2" * 64,
        specification_source_hash=context.scenario.source_hash,
        checked_at="2026-08-29T13:00:00Z",
        reason=None,
    )
    changed_markdown = markdown.replace("RunStable", "RunChanged")
    with psycopg.connect(store._dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE iwiki.pages SET markdown = %s, revision = revision + 1 "
                "WHERE iwiki_id = %s AND slug = %s",
                (changed_markdown, store.iwiki_id, "specification/stable"),
            )
    projection = assemble_projection(
        "docs",
        [PageSnapshot(
            "specification/stable", changed_markdown, created["revision"] + 1
        )],
    )
    locked = Event()
    release = Event()
    if first == "refresh":
        original = store._specification_projection_from_cursor

        def pause_first(cursor, domain, domain_id=None):
            if domain_id is not None and not locked.is_set():
                locked.set()
                assert release.wait(5)
            return original(cursor, domain, domain_id)

        monkeypatch.setattr(
            store, "_specification_projection_from_cursor", pause_first
        )

        def first_call(executor):
            return executor.submit(store.replace_specification_projection, projection)

        def second_call(executor):
            return executor.submit(store.record_specification_resolution, attempt)
    else:
        original = store._record_specification_resolution

        def pause_first(cursor, domain_id, value):
            if not locked.is_set():
                locked.set()
                assert release.wait(5)
            return original(cursor, domain_id, value)

        monkeypatch.setattr(store, "_record_specification_resolution", pause_first)

        def first_call(executor):
            return executor.submit(store.record_specification_resolution, attempt)

        def second_call(executor):
            return executor.submit(store.replace_specification_projection, projection)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first_result = first_call(executor)
        assert locked.wait(5)
        second_result = second_call(executor)
        release.set()
        first_result.result(timeout=5)
        if first == "refresh":
            with pytest.raises(
                ValueError, match="resolution attempt does not match projection"
            ):
                second_result.result(timeout=5)
        else:
            second_result.result(timeout=5)

    after = store.specification_context("docs", "stable-id")
    assert after.scenario.source_hash == projection.scenarios[0].source_hash
    assert after.scenario.source_hash != attempt.specification_source_hash
    assert after.evidence == ()


@pytest.mark.postgres_integration
def test_postgres_multidomain_lint_lists_each_visible_domain_once(store_factory, monkeypatch):
    store = store_factory()
    store.create_domain("shared")
    binding = SimpleNamespace(
        read=("docs", "shared"), primary="docs", specification_mode="optional",
        project_dir="/not-used",
    )
    monkeypatch.setattr(server, "_is_postgres", lambda _: True)
    monkeypatch.setattr(server, "_resolved_binding", lambda: binding)
    monkeypatch.setattr(server, "_postgres_store_for_binding", lambda _: store)

    list_pages = store.list_pages
    listed = []

    def count_pages(domain):
        listed.append(domain)
        return list_pages(domain)

    monkeypatch.setattr(store, "list_pages", count_pages)
    result = server.wiki_lint()

    assert result["domains"] == ["docs", "shared"]
    assert listed == ["docs", "shared"]


@pytest.mark.postgres_integration
def test_postgres_lint_reads_one_projection_and_preserves_absence(
    store_factory, monkeypatch, tmp_path,
):
    store = store_factory()
    store.create_domain("shared")
    store.write_page("docs", "first", _specification_markdown("first-id"))
    store.write_page("docs", "second", _specification_markdown("second-id"))
    first_context = store.specification_context("docs", "first-id")
    assert first_context is not None
    first_binding = first_context.bindings[0]
    store.record_specification_resolution(
        ResolutionAttempt(
            binding_id=first_binding.binding_id,
            domain="docs",
            scenario_id="first-id",
            state="resolved",
            targets=("symbol:one",),
            unresolved_reference=None,
            graph_revision="graph-r1",
            graph_state_fingerprint=graph_state_fingerprint({
                "state": "ready", "revision": "graph-r1", "reason": None,
            }),
            specification_source_hash=first_context.scenario.source_hash,
            checked_at="2026-08-30T10:00:00Z",
            reason=None,
        )
    )
    binding = server.base.Binding(
        base=str(tmp_path), read=("docs", "shared"), write=("docs", "shared"),
        primary="docs", project_dir=str(tmp_path),
    )
    scans = []
    graph_calls = []
    read_pages = store._specification_pages

    def count_pages(cursor, domain_id):
        scans.append(domain_id)
        return read_pages(cursor, domain_id)

    class FailingGraph:
        def status(self):
            graph_calls.append(True)
            raise RuntimeError("graph failed")

    monkeypatch.setattr(store, "_specification_pages", count_pages)
    monkeypatch.setattr(server, "_resolved_binding", lambda: binding)
    monkeypatch.setattr(
        server, "_specification_store",
        lambda _: server._PostgresSpecificationQueryStore(store),
    )
    monkeypatch.setattr(server, "_postgres_code_reader", lambda _: FailingGraph())
    monkeypatch.setattr(server, "_is_postgres", lambda _: True)

    report = server._specification_lint_report(binding, "docs")
    assert report["state"] == "ready"
    assert report["scenarios"] == 2
    assert [item["type"] for item in report["findings"]] == [
        "resolution_stale_graph",
        "resolution_not_checked",
        "resolution_not_checked",
        "resolution_not_checked",
    ]
    assert graph_calls == [True]
    assert len(scans) == 1

    binding = replace(binding, primary="shared")
    assert server._specification_lint_report(binding, "docs") == report
    empty = server._specification_lint_report(binding, "shared")
    assert empty["state"] == "absent"
    assert empty["projection_revision"] is None
    assert graph_calls == [True]
    assert len(scans) == 3

    without_scenarios = _specification_markdown().split("```iwiki-gwt", 1)[0]
    store.write_page("shared", "authoring-only", without_scenarios)
    authoring_only = server._specification_lint_report(binding, "shared")
    assert authoring_only["state"] == "ready"
    assert authoring_only["scenarios"] == 0
    assert [item["type"] for item in authoring_only["findings"]] == ["missing_scenario"]
    assert graph_calls == [True]

    scans.clear()
    search = server.wiki_spec_search("behavior", limit=100)
    assert [item["scenario_id"] for item in search["results"]] == ["first-id", "second-id"]
    assert len(scans) == 2

    store.write_page("docs", "third", _specification_markdown("third-id"))
    assert server._specification_lint_report(binding, "docs")["scenarios"] == 3


@pytest.mark.postgres_integration
def test_hosted_code_reader_borrows_and_returns_pool_connection(store_factory, monkeypatch):
    from psycopg_pool import ConnectionPool

    store = store_factory()
    binding = SimpleNamespace(
        iwiki_id=store.iwiki_id, primary="docs", connection_dsn=lambda: store._dsn,
    )
    monkeypatch.setattr(
        server, "_resolve_binding_policy", lambda *_: SimpleNamespace(value=lambda _: 0),
    )
    with ConnectionPool(store._dsn, min_size=1, max_size=1) as pool:
        monkeypatch.setattr(server, "_HOSTED_POOL", pool)
        reader = server._postgres_code_reader(binding)
        assert reader.status()["state"] == "missing"
        assert reader.status()["state"] == "missing"
        stats = pool.get_stats()
        assert stats.get("requests_num", 0) == 2
        assert stats["pool_available"] == 1


@pytest.mark.postgres_integration
def test_postgres_specification_lint_hashes_changed_markdown_once(
    pg_ready_graph, monkeypatch, tmp_path,
):
    from iwiki_mcp.postgres import codegraph

    graph = pg_ready_graph
    store = PostgresStore(graph.admin_dsn, graph.iwiki_id, _cfg(), embedder=_embed)
    for slug in ("first", "second"):
        store.write_page("docs", slug, _specification_markdown(f"{slug}-id"))
    binding = server.base.Binding(
        base=str(tmp_path), read=("docs", "private"), write=("docs", "private"),
        primary="docs", project_dir=str(tmp_path),
    )
    reader = graph.reader(now=graph.ready_at())
    graph_status = reader.status
    markdown_revision = codegraph._current_markdown_revision
    status_reads = []
    hashes = []

    def count_status():
        status = graph_status()
        status_reads.append(status)
        return status

    def count_hash(*args):
        hashes.append(True)
        return markdown_revision(*args)

    monkeypatch.setattr(reader, "status", count_status)
    monkeypatch.setattr(codegraph, "_current_markdown_revision", count_hash)
    monkeypatch.setattr(server, "_is_postgres", lambda _: True)
    monkeypatch.setattr(server, "_postgres_code_reader", lambda _: reader)
    monkeypatch.setattr(
        server, "_specification_store",
        lambda _: server._PostgresSpecificationQueryStore(store),
    )

    report = server._specification_lint_report(binding, "docs")
    assert report["scenarios"] == 2
    assert len(status_reads) == 1
    assert status_reads[0]["wiki_links_stale"] is True
    assert hashes == [True]

    secondary = server._specification_lint_report(replace(binding, primary="private"), "docs")
    assert secondary == report
    assert len(status_reads) == 1
    assert hashes == [True]


@pytest.mark.postgres_integration
def test_postgres_projection_read_keeps_snapshot_across_concurrent_commit(
    store_factory, monkeypatch,
):
    reader = store_factory()
    writer = PostgresStore(reader._dsn, reader.iwiki_id, _cfg(), embedder=_embed)
    writer.write_page("docs", "first", _specification_markdown("first-id"))
    read_pages = reader._specification_pages

    def read_after_commit(cursor, domain_id):
        writer.write_page("docs", "second", _specification_markdown("second-id"))
        return read_pages(cursor, domain_id)

    with monkeypatch.context() as patch:
        patch.setattr(reader, "_specification_pages", read_after_commit)
        status, projection = reader.read_specification_projection("docs")

    assert status.state == "ready"
    assert [item.scenario_id for item in projection.scenarios] == ["first-id"]
    status, projection = reader.read_specification_projection("docs")
    assert status.state == "ready"
    assert [item.scenario_id for item in projection.scenarios] == ["first-id", "second-id"]
