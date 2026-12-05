"""End-to-end: one graph covers both Python and TypeScript sources."""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path

from iwiki_mcp.codegraph import application
from iwiki_mcp.codegraph import context as context_module
from iwiki_mcp.codegraph.config import CodeGraphConfig
from iwiki_mcp.codegraph.indexer import CodeGraphIndexer
from iwiki_mcp.codegraph.languages.bash import BashAdapter
from iwiki_mcp.codegraph.linking import WikiSelectorResolver
from iwiki_mcp.codegraph.location import CodeGraphLocationResolver
from iwiki_mcp.codegraph.query import CodeGraphQuery, validate_search_request

FIXTURES = Path(__file__).parents[1] / "fixtures" / "codegraph"
_DOMAIN = "project"


def _build_indexer(
    cache_base: Path,
    project_dir: Path,
    *,
    languages: tuple[str, ...] | None = None,
    adapter_factories=None,
    exclude: tuple[str, ...] = (),
) -> CodeGraphIndexer:
    """Construct one CodeGraphIndexer the way CodeGraphRuntime.__init__ does.

    Mirrors the composition performed at
    ``iwiki_mcp.codegraph.runtime.CodeGraphRuntime.__init__`` (see
    ``runtime.py`` around the ``CodeGraphIndexer(...)`` call): a
    ``CodeGraphLocationResolver`` resolves the on-disk cache paths, and
    ``application.code_graph_adapter_factories`` is the production composition
    root for the per-language adapter factories.
    """
    (cache_base / _DOMAIN).mkdir(parents=True)
    config = (
        CodeGraphConfig(exclude=exclude)
        if languages is None
        else CodeGraphConfig(languages=languages, exclude=exclude)
    )
    paths = CodeGraphLocationResolver(
        str(cache_base), _DOMAIN, str(project_dir)
    ).resolve(ensure_excluded=False)
    factories = (
        adapter_factories
        if adapter_factories is not None
        else application.code_graph_adapter_factories(_DOMAIN)
    )
    return CodeGraphIndexer(
        cache_base=str(cache_base),
        project_dir=str(project_dir),
        domain=_DOMAIN,
        config=config,
        paths=paths,
        adapter_factories=factories,
        resolver_version="resolver-v1",
        wiki_selector_resolver=WikiSelectorResolver(str(cache_base)),
    )


def test_mixed_repo_builds_one_snapshot_with_both_languages(tmp_path):
    project_dir = FIXTURES / "mixed_python_typescript"
    indexer = _build_indexer(
        tmp_path / "cache", project_dir, languages=("python", "typescript")
    )

    built = indexer.build_rows()

    assert set(built.header.languages) == {"python", "typescript"}
    assert {row["language"] for row in built.tables["files"]} == {
        "python", "typescript",
    }
    assert {row["path"] for row in built.tables["files"]} == {
        "service.py", "__init__.py", "base.ts", "client.ts",
    }


def test_mixed_repo_search_returns_both_languages(tmp_path):
    project_dir = FIXTURES / "mixed_python_typescript"
    indexer = _build_indexer(
        tmp_path / "cache", project_dir, languages=("python", "typescript")
    )

    built = indexer.build(force=True)
    assert built["state"] == "ready"

    request = validate_search_request(
        "e", configured_languages=("python", "typescript"), limit=100
    )
    with indexer.store.read_lease() as connection:
        results = CodeGraphQuery(_DOMAIN).search(connection, request)

    languages_found = {result.entity_id.split(":", 1)[0] for result in results}
    assert {"py", "ts"} <= languages_found


def test_python_only_repo_search_unaffected(tmp_path):
    project_dir = FIXTURES / "python_basic"
    mixed_factories = application.code_graph_adapter_factories(_DOMAIN)
    python_only_factories = {"python": mixed_factories["python"]}

    # Build once the way the repository was indexed before TypeScript
    # support existed (only the Python factory registered), and once the
    # way it is indexed today (both factories registered, but the project
    # config still only requests "python"). If registering the TypeScript
    # adapter changed anything about Python-only indexing or search, these
    # two builds would diverge.
    baseline_indexer = _build_indexer(
        tmp_path / "baseline",
        project_dir,
        languages=("python",),
        adapter_factories=python_only_factories,
    )
    mixed_indexer = _build_indexer(
        tmp_path / "mixed",
        project_dir,
        languages=("python",),
        adapter_factories=mixed_factories,
    )

    baseline_built = baseline_indexer.build(force=True)
    mixed_built = mixed_indexer.build(force=True)
    assert baseline_built["state"] == "ready"
    assert mixed_built["state"] == "ready"

    request = validate_search_request("run", configured_languages=("python",))
    with baseline_indexer.store.read_lease() as connection:
        baseline_results = CodeGraphQuery(_DOMAIN).search(connection, request)
    with mixed_indexer.store.read_lease() as connection:
        mixed_results = CodeGraphQuery(_DOMAIN).search(connection, request)

    baseline_ids = [result.entity_id for result in baseline_results]
    mixed_ids = [result.entity_id for result in mixed_results]
    assert baseline_ids  # the fixture's Service.run method must be found
    assert baseline_ids == mixed_ids


def test_single_language_filter_excludes_the_other_language(tmp_path):
    project_dir = FIXTURES / "mixed_python_typescript"
    indexer = _build_indexer(
        tmp_path / "cache", project_dir, languages=("python", "typescript")
    )
    built = indexer.build(force=True)
    assert built["state"] == "ready"

    rows = indexer.build_rows()
    python_symbol_id = next(
        row["symbol_id"]
        for row in rows.tables["symbols"]
        if row["local_name"] == "process"
    )
    typescript_symbol_id = next(
        row["symbol_id"]
        for row in rows.tables["symbols"]
        if row["local_name"] == "Client"
    )
    assert python_symbol_id.startswith("py:")
    assert typescript_symbol_id.startswith("ts:")

    with indexer.store.read_lease() as connection:
        typescript_only = CodeGraphQuery(_DOMAIN).search(
            connection,
            validate_search_request(
                "e", languages=["typescript"],
                configured_languages=("python", "typescript"), limit=100,
            ),
        )
        python_only = CodeGraphQuery(_DOMAIN).search(
            connection,
            validate_search_request(
                "e", languages=["python"],
                configured_languages=("python", "typescript"), limit=100,
            ),
        )

    typescript_only_ids = {result.entity_id for result in typescript_only}
    python_only_ids = {result.entity_id for result in python_only}
    assert python_symbol_id not in typescript_only_ids
    assert not any(entity_id.startswith("py:") for entity_id in typescript_only_ids)
    assert typescript_symbol_id not in python_only_ids
    assert not any(entity_id.startswith("ts:") for entity_id in python_only_ids)
    # Sanity: both filtered searches still found something in their own
    # language, proving the IN (...) filter narrows rather than empties.
    assert typescript_symbol_id in typescript_only_ids
    assert python_symbol_id in python_only_ids


def test_typescript_multi_dot_basename_module_name_strips_from_first_dot(tmp_path):
    # "component.spec.ts" is a pervasive real-world TS/Jest/Angular naming
    # convention with more than one dot in its basename. store.py's shared
    # validator re-derives a module's expected local name via a single
    # rsplit(".", 1), so the local/qualified name must strip everything
    # from the FIRST dot onward ("component"), not just the last suffix
    # ("component.spec") -- the latter still contains a literal "." and
    # would fail validation on a real build.
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "component.spec.ts").write_text(
        "export class Widget {}\n", encoding="utf-8",
    )
    indexer = _build_indexer(
        tmp_path / "cache", project_dir, languages=("typescript",),
    )

    built = indexer.build(force=True)

    assert built["state"] == "ready"
    file_row = next(
        row for row in indexer.build_rows().tables["files"]
        if row["path"] == "component.spec.ts"
    )
    assert file_row["module_local_name"] == "component"
    assert file_row["module_qualified_name"] == "component"


def test_typescript_nested_local_declarations_do_not_collide(tmp_path):
    # Regression for C1: two functions each declaring a local arrow function
    # of the same name must not flatten to the same module-scoped
    # qualified_name -- that collision breaks symbol_id's PRIMARY KEY
    # constraint and fails the whole snapshot build, not just this file.
    # A unit-level assertion on parsed.symbols alone would not catch this:
    # the failure only manifests as a real SQLite PRIMARY KEY violation
    # during persistence, so this exercises the real build_rows()/build()
    # path exactly like the other tests in this module.
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "a.ts").write_text(
        "function f() { const h = () => 1; }\n"
        "function g() { const h = () => 2; }\n",
        encoding="utf-8",
    )
    indexer = _build_indexer(
        tmp_path / "cache", project_dir, languages=("typescript",),
    )

    built = indexer.build(force=True)

    assert built["state"] == "ready"
    rows = indexer.build_rows()
    qualified_names = {
        row["qualified_name"] for row in rows.tables["symbols"]
    }
    assert {"a.f", "a.f.h", "a.g", "a.g.h"} <= qualified_names
    symbol_ids = [row["symbol_id"] for row in rows.tables["symbols"]]
    assert len(symbol_ids) == len(set(symbol_ids))


def test_typescript_anonymous_scope_collisions_deduplicate_with_warning(tmp_path):
    # Regression for the residual C1 gap: the first fix wave threaded scope
    # through NAMED declaration parents (functions, methods, classes,
    # namespaces), but declarations inside an ANONYMOUS or block scope --
    # callback bodies passed to another call, or if/else branches -- get no
    # named scope segment of their own, so same-named siblings there still
    # collide on qualified_name/symbol_id. This is a safety-net dedup, not a
    # scoping fix: it must not crash the build, must keep exactly one
    # symbol per colliding id, and must surface duplicate_symbol_identity.
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "callback.ts").write_text(
        "describe('a', () => { function setup(){} });\n"
        "describe('b', () => { function setup(){} });\n",
        encoding="utf-8",
    )
    (project_dir / "block.ts").write_text(
        "if (x) { function f(){} } else { function f(){} }\n",
        encoding="utf-8",
    )
    indexer = _build_indexer(
        tmp_path / "cache", project_dir, languages=("typescript",),
    )

    built = indexer.build(force=True)

    assert built["state"] == "ready"
    assert "duplicate_symbol_identity" in built["warnings"]
    rows = indexer.build_rows()
    symbol_ids = [row["symbol_id"] for row in rows.tables["symbols"]]
    assert len(symbol_ids) == len(set(symbol_ids))


_ALL_LANGUAGES = ("python", "typescript", "javascript")


def _build_tables(cache_base: Path, *, languages: tuple[str, ...]):
    project_dir = FIXTURES / "mixed_python_typescript_javascript"
    indexer = _build_indexer(cache_base, project_dir, languages=languages)
    return indexer.build_rows().tables


def _rows_for_languages(tables, table, prefixes):
    if table == "files":
        return [row for row in tables[table] if row["language"] in prefixes]
    key = "symbol_id" if table == "symbols" else "relation_id"
    return [
        row for row in tables[table]
        if any(row[key].startswith(prefix + ":") for prefix in prefixes)
    ]


def _search(cache_base: Path, *, query: str, languages: list[str]):
    project_dir = FIXTURES / "mixed_python_typescript_javascript"
    indexer = _build_indexer(cache_base, project_dir, languages=_ALL_LANGUAGES)
    built = indexer.build(force=True)
    assert built["state"] == "ready"
    request = validate_search_request(
        query, languages=languages, configured_languages=_ALL_LANGUAGES, limit=100,
    )
    with indexer.store.read_lease() as connection:
        return CodeGraphQuery(_DOMAIN).search(connection, request)


def test_javascript_rows_carry_their_own_language(tmp_path):
    tables = _build_tables(tmp_path / "all", languages=_ALL_LANGUAGES)
    assert {row["language"] for row in tables["files"]} == {
        "python", "typescript", "javascript",
    }
    extensions = {
        row["path"].rsplit(".", 1)[-1]
        for row in tables["files"] if row["language"] == "javascript"
    }
    assert extensions == {"js", "jsx", "cjs", "mjs"}


def test_identifiers_do_not_collide_across_languages(tmp_path):
    tables = _build_tables(tmp_path / "all", languages=_ALL_LANGUAGES)
    for table, key in (("symbols", "symbol_id"), ("relations", "relation_id")):
        identifiers = [row[key] for row in tables[table]]
        assert len(identifiers) == len(set(identifiers))
    # The fixture's intended collision must actually exist: shared/utils.py
    # and shared/utils.js both derive the dotted qualified name
    # "shared.utils.helper" -- if that collision ever stopped existing, this
    # guard test would be protecting against nothing.
    colliding_symbol_ids = {
        row["symbol_id"] for row in tables["symbols"]
        if row["qualified_name"] == "shared.utils.helper"
    }
    assert len(colliding_symbol_ids) == 2
    prefixes = {symbol_id.split(":", 1)[0] for symbol_id in colliding_symbol_ids}
    assert prefixes == {"py", "js"}


def test_javascript_cross_file_calls_and_inherits_resolve_into_typescript(tmp_path):
    tables = _build_tables(tmp_path / "all", languages=_ALL_LANGUAGES)
    symbol_ids_by_qualified_name = {
        row["qualified_name"]: row["symbol_id"] for row in tables["symbols"]
    }
    build_symbol_id = symbol_ids_by_qualified_name["shapes.build"]
    shape_symbol_id = symbol_ids_by_qualified_name["shapes.Shape"]
    assert any(
        row["relation_id"].startswith("js:")
        and row["relation_type"] == "CALLS"
        and row["resolution_state"] == "resolved"
        and row["target_symbol_id"] == build_symbol_id
        for row in tables["relations"]
    )
    assert any(
        row["relation_id"].startswith("js:")
        and row["relation_type"] == "INHERITS"
        and row["resolution_state"] == "resolved"
        and row["target_symbol_id"] == shape_symbol_id
        for row in tables["relations"]
    )


def test_javascript_import_resolves_into_typescript(tmp_path):
    tables = _build_tables(tmp_path / "all", languages=_ALL_LANGUAGES)
    shapes_module_id = next(
        row["module_id"] for row in tables["files"] if row["path"].endswith("shapes.ts")
    )
    assert any(
        row["relation_id"].startswith("js:")
        and row["relation_type"] == "IMPORTS"
        and row["resolution_state"] == "resolved"
        and row["target_module_id"] == shapes_module_id
        for row in tables["relations"]
    )


def test_mjs_extension_bearing_specifier_resolves(tmp_path):
    tables = _build_tables(tmp_path / "all", languages=_ALL_LANGUAGES)
    esm_file_id = next(
        row["file_id"] for row in tables["files"] if row["path"].endswith("esm.mjs")
    )
    shapes_module_id = next(
        row["module_id"] for row in tables["files"] if row["path"].endswith("shapes.ts")
    )
    assert any(
        row["source_file_id"] == esm_file_id
        and row["relation_type"] == "IMPORTS"
        and row["resolution_state"] == "resolved"
        and row["target_module_id"] == shapes_module_id
        for row in tables["relations"]
    )


def test_python_and_typescript_rows_are_unchanged_by_adding_javascript(tmp_path):
    without = _build_tables(tmp_path / "without", languages=("python", "typescript"))
    with_js = _build_tables(tmp_path / "with", languages=_ALL_LANGUAGES)
    assert _rows_for_languages(without, "files", {"python", "typescript"}) == \
        _rows_for_languages(with_js, "files", {"python", "typescript"})
    for table, prefixes in (("symbols", ("py", "ts")), ("relations", ("py", "ts"))):
        assert _rows_for_languages(without, table, prefixes) == \
            _rows_for_languages(with_js, table, prefixes)


def test_search_filtered_to_javascript_returns_only_javascript_symbols(tmp_path):
    # "helper" exists in BOTH shared/utils.py and shared/utils.js (the R6.1
    # collision fixture), so filtering by language must actually narrow the
    # result set rather than merely coexist with a JavaScript-unique term.
    javascript_results = _search(
        tmp_path / "search-js", query="helper", languages=["javascript"],
    )
    assert javascript_results
    # Search results include module/file hits (symbol_id is None for those),
    # not just symbol hits, so filter on entity_id, mirroring the language
    # scoping check the module's existing single-language filter test uses
    # (test_single_language_filter_excludes_the_other_language).
    assert all(item.entity_id.startswith("js:") for item in javascript_results)

    python_results = _search(
        tmp_path / "search-py", query="helper", languages=["python"],
    )
    assert python_results
    assert all(item.entity_id.startswith("py:") for item in python_results)


def test_search_reports_accurate_ranges_for_a_javascript_symbol(tmp_path):
    results = _search(tmp_path / "ranges", query="Widget", languages=["javascript"])
    widget = next(item for item in results if item.local_name == "Widget")
    source = (FIXTURES / "mixed_python_typescript_javascript" / "widget.jsx").read_bytes()
    assert source[widget.start_byte:widget.end_byte].startswith(b"Widget")
    assert widget.start_line >= 1 and widget.end_line >= widget.start_line


def _context_for(cache_base: Path, *, path_suffix: str) -> dict[str, object]:
    """Run one CodeGraphContext.context() query the way the MCP tool does.

    Seeds on the file's module id rather than a symbol id: DECLARES and
    IMPORTS relations for top-level declarations are sourced from the
    module (see resolver.py's `source_module_id` fallback when there is no
    enclosing symbol), not from any single symbol, so only a module seed
    reaches both edge kinds directly. depth=2 then lets the traversal step
    from the module's DECLARES-linked symbols (app.js's `run` and `Panel`)
    to their own CALLS and INHERITS relations.
    """
    project_dir = FIXTURES / "mixed_python_typescript_javascript"
    indexer = _build_indexer(cache_base, project_dir, languages=_ALL_LANGUAGES)
    built = indexer.build(force=True)
    assert built["state"] == "ready"
    module_id = next(
        row["module_id"] for row in indexer.build_rows().tables["files"]
        if row["path"].endswith(path_suffix)
    )
    request = context_module.validate_context_request([module_id], depth=2)
    engine = context_module.CodeGraphContext(_DOMAIN, None, 1_000_000)
    with indexer.store.read_lease() as connection:
        return engine.context(connection, request)


def test_context_for_a_javascript_symbol_returns_its_relations(tmp_path):
    result = _context_for(tmp_path / "context", path_suffix="app.js")
    kinds = {row["relation_type"] for row in result["relations"]}
    assert {"DECLARES", "IMPORTS", "CALLS", "INHERITS"} <= kinds


def test_typescript_files_respect_exclude_patterns(tmp_path):
    project_dir = FIXTURES / "mixed_python_typescript"
    indexer = _build_indexer(
        tmp_path / "cache",
        project_dir,
        languages=("python", "typescript"),
        exclude=("vendor/",),
    )

    built = indexer.build_rows()

    paths = {row["path"] for row in built.tables["files"]}
    assert not any(path.startswith("vendor/") for path in paths)
    assert paths == {"service.py", "__init__.py", "base.ts", "client.ts"}
    assert not any(
        "ShouldNeverBeIndexed" in row["qualified_name"]
        for row in built.tables["symbols"]
    )


def test_bash_only_factory_build_indexes_only_sh_files(tmp_path):
    indexer = _build_indexer(
        tmp_path / "cache", FIXTURES / "bash_basic", languages=("bash",)
    )

    rows = indexer.build_rows()

    assert rows.header.languages == ("bash",)
    assert {
        row["path"] for row in rows.tables["files"]
    } == {"main.sh", "lib.sh"}
    assert {row["language"] for row in rows.tables["files"]} == {"bash"}
    assert {
        row["local_name"] for row in rows.tables["symbols"]
    } == {"helper", "run", "library_only"}


def test_omitted_languages_stays_python_only_and_explicit_python_is_compatible(tmp_path):
    project_dir = FIXTURES / "bash_basic"
    omitted = _build_indexer(tmp_path / "omitted", project_dir)
    explicit = _build_indexer(
        tmp_path / "explicit", project_dir, languages=("python",)
    )

    omitted_rows = omitted.build_rows()
    explicit_rows = explicit.build_rows()

    assert omitted_rows.header.languages == ("python",)
    assert explicit_rows.header.languages == ("python",)
    assert not omitted_rows.tables["files"]
    assert not explicit_rows.tables["files"]
    assert not omitted_rows.tables["symbols"]
    assert not explicit_rows.tables["symbols"]
    assert not omitted_rows.tables["relations"]
    assert not explicit_rows.tables["relations"]


def test_bash_does_not_change_python_rows_or_resolve_across_languages(tmp_path):
    project_dir = FIXTURES / "mixed_python_bash"
    python_indexer = _build_indexer(
        tmp_path / "python", project_dir, languages=("python",)
    )
    mixed_indexer = _build_indexer(
        tmp_path / "mixed", project_dir, languages=("python", "bash")
    )

    python_tables = python_indexer.build_rows().tables
    mixed_tables = mixed_indexer.build_rows().tables
    for table, key in (
        ("files", "language"),
        ("symbols", "symbol_id"),
        ("relations", "relation_id"),
    ):
        def is_python_row(row):
            if table == "files":
                return row[key] == "python"
            return row[key].startswith("py:")

        python_rows = [row for row in python_tables[table] if is_python_row(row)]
        mixed_rows = [row for row in mixed_tables[table] if is_python_row(row)]
        assert json.dumps(python_rows, sort_keys=True) == json.dumps(
            mixed_rows, sort_keys=True
        )
    assert all(
        row["file_id"].startswith("sh:") for row in mixed_tables["files"]
        if row["language"] == "bash"
    )
    assert all(
        row["symbol_id"].startswith("sh:") for row in mixed_tables["symbols"]
        if row["file_id"].startswith("sh:")
    )
    bash_calls = [
        row for row in mixed_tables["relations"]
        if row["relation_id"].startswith("sh:") and row["relation_type"] == "CALLS"
    ]
    assert bash_calls
    assert all(
        row["target_symbol_id"] is None
        or row["target_symbol_id"].startswith("sh:")
        for row in bash_calls
    )
    bash_shared_name_id = next(
        row["symbol_id"]
        for row in mixed_tables["symbols"]
        if row["local_name"] == "shared_name"
        and row["symbol_id"].startswith("sh:")
    )
    bash_run_id = next(
        row["symbol_id"]
        for row in mixed_tables["symbols"]
        if row["local_name"] == "run" and row["symbol_id"].startswith("sh:")
    )
    run_shared_name_calls = [
        row for row in bash_calls
        if row["source_symbol_id"] == bash_run_id
        and row["target_symbol_id"] == bash_shared_name_id
    ]
    assert len(run_shared_name_calls) == 1
    assert run_shared_name_calls[0]["resolution_state"] == "resolved"


def test_bash_factory_search_and_context_return_bash_entities(tmp_path):
    indexer = _build_indexer(
        tmp_path / "cache", FIXTURES / "bash_basic", languages=("bash",)
    )
    assert indexer.build(force=True)["state"] == "ready"
    with indexer.store.read_lease() as connection:
        results = CodeGraphQuery(_DOMAIN).search(
            connection,
            validate_search_request("run", configured_languages=("bash",)),
        )
        module_id = next(
            row["module_id"] for row in indexer.build_rows().tables["files"]
            if row["path"] == "main.sh"
        )
        result = context_module.CodeGraphContext(_DOMAIN, None, 1_000_000).context(
            connection, context_module.validate_context_request([module_id], depth=2)
        )

    assert results and all(item.entity_id.startswith("sh:") for item in results)
    assert {row["relation_type"] for row in result["relations"]} >= {
        "DECLARES", "CALLS"
    }
    assert all("source" not in row for row in result["files"])


def test_bash_static_indexing_never_persists_source_or_command_arguments(tmp_path):
    sentinel = tmp_path / "must-not-exist"
    source_body_marker = "BASH_SOURCE_BODY_DO_NOT_PERSIST"
    command_argument_marker = "BASH_PRINTF_ARGUMENT_DO_NOT_PERSIST"
    source = (
        f"safe() {{ source {source_body_marker}; touch {str(sentinel)}; "
        f"printf '%s' {command_argument_marker}; eval \"$(danger)\"; }}\n"
    ).encode()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "dangerous.sh").write_bytes(source)
    indexer = _build_indexer(tmp_path / "cache", project_dir, languages=("bash",))

    tables = indexer.build_rows().tables
    assert not sentinel.exists()
    parsed = BashAdapter(_DOMAIN, (), parser_version="test-parser").parse_file(
        source, "dangerous.sh"
    )
    assert not sentinel.exists()
    parsed_serialized = json.dumps(
        {
            "file": asdict(parsed.file),
            "symbols": [asdict(item) for item in parsed.symbols],
            "references": [asdict(item) for item in parsed.references],
            "warnings": parsed.warnings,
        },
        sort_keys=True,
    )
    table_serialized = {
        name: json.dumps(rows, sort_keys=True)
        for name, rows in tables.items()
    }

    for serialized in (parsed_serialized, *table_serialized.values()):
        assert str(sentinel) not in serialized
        assert source_body_marker not in serialized
        assert command_argument_marker not in serialized
    assert "safe()" not in parsed_serialized
    assert "$(danger)" not in parsed_serialized
    calls = [
        row["target_reference"] for row in tables["relations"]
        if row["relation_type"] == "CALLS"
    ]
    assert {"touch", "printf"} <= set(calls)
    assert {"touch", "printf", "eval", "danger"} == set(calls)


def test_bash_duplicate_functions_pass_staging_validation_and_keep_ambiguous_calls(
    tmp_path,
):
    project_dir = tmp_path / "project"
    (project_dir / "scripts").mkdir(parents=True)
    source = (
        b"_reload() { :; }\n"
        b"if true; then\n"
        b"  _reload() { :; }\n"
        b"fi\n"
        b"run() { _reload; }\n"
    )
    (project_dir / "scripts" / "ci_deploy.sh").write_bytes(source)
    indexer = _build_indexer(tmp_path / "cache", project_dir, languages=("bash",))

    built = indexer.build(force=True)
    assert built["state"] == "ready"

    tables = indexer.build_rows().tables
    reloads = [
        row for row in tables["symbols"]
        if row["local_name"] == "_reload"
    ]
    run_symbol = next(
        row for row in tables["symbols"]
        if row["local_name"] == "run"
    )
    assert len(reloads) == 2
    assert len({row["symbol_id"] for row in reloads}) == 2
    assert [row["signature"] for row in reloads] == [
        f"occurrence:{row['start_byte']}" for row in reloads
    ]
    assert all(row["signature_casefold"] is None for row in reloads)
    assert run_symbol["signature"] is None

    reload_calls = [
        row for row in tables["relations"]
        if row["relation_type"] == "CALLS"
        and row["source_symbol_id"] == run_symbol["symbol_id"]
        and row["target_symbol_id"] is not None
    ]
    assert len(reload_calls) == 2
    assert {row["resolution_state"] for row in reload_calls} == {"ambiguous"}
    assert {row["target_symbol_id"] for row in reload_calls} == {
        row["symbol_id"] for row in reloads
    }

    with indexer.store.read_lease() as connection:
        search_results = CodeGraphQuery(_DOMAIN).search(
            connection,
            validate_search_request("_reload", configured_languages=("bash",)),
        )
        ctx = context_module.CodeGraphContext(_DOMAIN, None, 1_000_000).context(
            connection,
            context_module.validate_context_request(
                [run_symbol["symbol_id"]], depth=1
            ),
        )
    assert {item.entity_id for item in search_results} == {
        row["symbol_id"] for row in reloads
    }
    assert len([
        row for row in ctx["relations"]
        if row["relation_type"] == "CALLS" and row["resolution_state"] == "ambiguous"
    ]) == 2
