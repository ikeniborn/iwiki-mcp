# Tools

*Part of the [iwiki-mcp documentation](../README.md#documentation). Русская версия: [tools-reference.ru.md](tools-reference.ru.md).*

| Tool | What it does |
|---|---|
| `wiki_search` | Read modes are exactly `hybrid`, `lexical`, and `semantic`; an explicit mode overrides `IWIKI_SEARCH_MODE` (default `hybrid`), while `vector` is rejected as a public mode. Semantic page descriptions, lexical page matches, graph pages, global semantic chunks, and lexical sections are ranked independently and fused with RRF before final top-k. Results contain `hit` (`semantic`/`lexical`/`both`) and `source` (`seed`/`graph`/`global`/`lexical`). When `IWIKI_RERANK_MODEL` is set, exact current chunks from the full candidate ceiling are sent in one authenticated 60-second LiteLLM batch, while provider `top_n` is limited to requested final `k`; failure preserves preliminary order and returns only sanitized `rerank` metadata. `scope`, `domains`, `k`, `threshold`, `type`, and `tags` constrain read search. `intent="write"` remains the isolated summary-vector write-target lookup and ignores read mode/reranking; its target is the bound primary and falls back to the first named domain only when no primary is bound, and the hosted gate authorizes that same domain. On a hosted server every answer additionally carries `binding_source`, and one whose scope came from the binding rather than the call — a read without `domains`, or any write-intent lookup — adds `binding_defaulted` to `warnings`. |
| `wiki_read_page` | Read one Markdown page by domain and slug. With `heading`, return only that one `##` section (including its `section_hash`) instead of the whole page. Whole-page reads include `trust_tier` and the PostgreSQL `revision` or Git `page_hash`. |
| `wiki_list_pages` | List page slugs and files in a domain. |
| `wiki_related` | Return related sections for a section id within one domain; its `{"vector": [], "graph": []}` shape and domain-local fallback stay unchanged. |
| `wiki_write_page` | Validate and write a new page, index the domain, commit and push. |
| `wiki_verify_page` | Record a source check for the reviewed whole page. Pass `verifier` and the observed PostgreSQL `expected_revision` or Git `expected_page_hash`. |
| `wiki_update_page` | Update one existing page: section-only (`heading` + `new_body`), code-only (`code`), or combined atomically. With `new_heading`, rename that heading and atomically rewrite exact visible incoming links when their domains are writable. Accepts `expected_section_hash` for optimistic concurrency. |
| `wiki_insert_section` | Insert one new `##` section (positioned with `after_heading` / `before_heading`) without rewriting the rest of the page. |
| `wiki_delete_section` | Delete one existing `##` section without rewriting the rest of the page. Accepts `expected_section_hash`. |
| `wiki_move_section` | Reorder one existing `##` section (positioned with `after_heading` / `before_heading`) without rewriting its body. Accepts `expected_section_hash`. |
| `wiki_delete_page` | Delete one page by domain and slug: remove the file, append a `delete` log op, reindex the domain, commit and push. Rolls back on failure. |
| `wiki_index` | Rebuild one domain index (defaulting to the bound write domain when omitted), commit and push. |
| `wiki_list_domains` | List visible domain directories in the base with index sizes. |
| `wiki_create_domain` | On hosted PostgreSQL (`streamable-http`), requires token `can_create_domain` authority and atomically provisions the domain, hosted database principal grant, caller read/write and grant-management rows, and session expansion (idempotent for the creator; `domain_not_owned` if another token owns the domain). On Git storage, creates an empty domain directory and commits it; `index.jsonl` / `log.jsonl` are created lazily at the domain root on first write or index. |
| `wiki_bind` | Narrow PostgreSQL scope and, in a hosted HTTP session, optionally carry a project `project_policy` object (`specification_mode`, `max_snapshot_age_seconds`) for that session — `specification_mode` alone via the deprecated `specification_mode` parameter, never both; a later `wiki_bind` call **replaces** the whole `project_policy` object rather than merging it, so a bind that omits a field it previously set drops that field back to the hosted default; local PostgreSQL stdio rejects both parameters, while Git configuration changes return `project_config_manual_edit_required` and must be made manually. |
| `wiki_status` | Show resolved storage/base, read/write/primary domains, visible domains, specification/policy status, and (on hosted PostgreSQL) `binding_source` and `can_create_domain`. |
| `wiki_lint` | Read-only Markdown-authoritative health report: broken/reserved/unavailable-domain links, orphans, stale pages, `missing_source`, and section gaps, plus an independent per-domain SQLite graph parity report (`state`, fingerprint, pages, edges, anchors). It never creates or rebuilds the cache; non-ready or mismatched graph state includes a `wiki_index` remediation hint. The per-domain `freshness` list reports `review_due` and `invalid_stale_after` on both backends. |
| `wiki_remediation_plan` | Group current lint findings into read-only update/delete remediation actions. |
| `wiki_migrate_okf` | Backfill OKF frontmatter and normalize type-directory layout, autonomously with a chat model or as a review plan without one. |
| `wiki_apply_okf` | Apply reviewed OKF metadata and layout decisions; a type-directory move atomically rewrites exact visible incoming links. |
| `wiki_export_okf` | Run the deterministic in-place OKF conformance sweep and regenerate root `index.md` / `log.md`. |
| `wiki_sync` | Run `git pull --rebase` and `git push` in the base. |
| `wiki_code_status` | Report the code graph's build/read state, plus this process's build job when `job_id` names one from a prior `wiki_code_index`. See [code-graph.md](code-graph.md). Omitting `job_id` reports the domain's current or last build; an id never issued, aged out, or naming another domain answers normally with `job_unknown` in `warnings` instead of an error. On PostgreSQL storage no local build exists, so every `job_id` is unknown by construction. Pass `job_only=true` and `job_id` in the originating local process to poll without a snapshot read. |
| `wiki_code_index` | Build or rebuild the local code graph from the project's checkout, publishing it per `code_graph.publish_mode` when configured. See [code-graph.md](code-graph.md). Refuses with `source_unavailable` on a PostgreSQL binding (no local checkout to index); `wait_seconds` only bounds how long the call waits for the build, not the build itself, which keeps running toward its own `max_full_rebuild_seconds` deadline. |
| `wiki_code_search` | Search typed code-graph entities (`kinds`: file/module/class/function/async_function/method) by `query`, `path` prefix, and `languages`. See [code-graph.md](code-graph.md) and [code-graph-publishing.md](code-graph-publishing.md). On PostgreSQL storage the active published snapshot's declared languages govern the filter, not the reading server's own config: a language the snapshot lacks is `unsupported_language`, one this server binary cannot parse is `invalid_config`. |
| `wiki_code_context` | Traverse the code graph breadth-first from exact entity IDs (`seeds`, prefixed `py:`/`ts:`/`js:`/`sh:` — take them from `wiki_code_search`, never a qualified name), bounded by `depth`, `relations`, `max_nodes`, `max_files`, `max_source_bytes`. See [code-graph.md](code-graph.md). On a remote PostgreSQL read, `include_source=true` yields graph structure plus `source_unavailable` instead of file contents. |
| `wiki_code_publish_begin` | Open one owned publication session for the bound primary, under `code_graph.publish_mode = "mcp"`. See [code-graph-publishing.md](code-graph-publishing.md). Needs a hosted authenticated Streamable HTTP session whose bound primary is writable, else `unsupported_storage` / `unsupported_transport` / `unauthorized`; the answer reports the server's effective `max_batch_rows` and `max_batch_bytes` to size batches against. |
| `wiki_code_publish_batch` | Accept one canonically serialized, hash-matched row batch (`kind`, `ordinal`, `rows`, `payload_hash`) of an open session. See [code-graph-publishing.md](code-graph-publishing.md). Never hand-assemble a batch — rebuild with `wiki_code_index` and let `iwiki-mcp code publish` stream it; repeating an accepted `ordinal` with different rows returns `batch_conflict`. |
| `wiki_code_publish_inspect` | Inspect an owned resumable upload. Returns a bounded receipt page or the recorded terminal result. Does not extend the staging lease. |
| `wiki_code_publish_finalize` | Recompute revisions and atomically activate one complete staged snapshot, replacing the domain's previously active one. See [code-graph-publishing.md](code-graph-publishing.md). |
| `wiki_code_publish_abort` | Discard one owned staging session without touching the active snapshot. See [code-graph-publishing.md](code-graph-publishing.md). |
| `wiki_code_refresh_links` | Re-derive one domain's `DOCUMENTED_BY` Wiki links against its active published snapshot, without reparsing source or resolving symbols. See [code-graph-publishing.md](code-graph-publishing.md). Needs PostgreSQL storage and a hosted authenticated session with write access to the named domain (named explicitly rather than taken from the binding, because a lapsed session binding would otherwise retarget the mutation); without an active ready snapshot it answers `missing_snapshot` rather than starting a build. |
| `wiki_list_domain_grants` | List the read/write/manage-grants flags every token holds on one domain the caller administers. Needs a hosted PostgreSQL authenticated session (`unsupported_transport` otherwise); administers another token's access, never the caller's own scope. |
| `wiki_set_domain_grant` | Grant or revise another token's `can_read`/`can_write` on one domain the caller manages (`can_write` requires `can_read`; an all-false grant is rejected — use `wiki_revoke_domain_grant`). Needs a hosted PostgreSQL authenticated session; never call it to widen a binding a 403 refused. |
| `wiki_revoke_domain_grant` | Remove another token's grant on one domain the caller manages. Needs a hosted PostgreSQL authenticated session; `revoked: false` in the result means the token held no grant to remove, not an error. |
| `wiki_spec_search` | Search projected Given-When-Then scenarios by `query` within `domains` (defaults to the bound read scope) with hybrid semantic/lexical ranking. See [specifications.md](specifications.md). Only domains in `disabled` specification mode are excluded from results; each result's `mode` and `projection_state` are reported per domain, and omitting `domains` hands the scope to the binding — read the returned `domains` list before treating it as the project's. |
| `wiki_spec_context` | Read one scenario plus its persisted resolution evidence and freshness (`fresh`/`stale_spec`/`stale_graph`), without resolving or mutating it. See [specifications.md](specifications.md). Read-only; requires the domain be in read scope and its specification mode not `disabled`. |
| `wiki_spec_resolve` | Resolve one scenario's declared code bindings against the code graph and persist sanitized evidence (`resolved`/`ambiguous`/`unresolved`/`graph_unavailable`). See [specifications.md](specifications.md). Requires write scope and never expands binding or code-publication authority; hosted, the scenario's domain must be the bound primary — a refusal names which binding relation failed (`invalid_domain`, `primary_not_selected`, `primary_not_writable`, `not_bound_primary`). |

`wiki_write_page` refuses to overwrite an existing page in v1. `wiki_update_page` also supports content edits: section-only requires paired `heading` and `new_body`; code-only uses `code` and preserves the page body byte-for-byte; combined atomically performs both. The published root JSON Schema stays a plain object with `domain` and `slug` root-required: client tool validation rejects a root combinator, so a root `anyOf` would make clients drop the tool. Runtime validation enforces the mutually exclusive operations instead and rejects partial, no-op, or unsafe selectors before mutation. `new_heading` is optional with a section update: it rewrites exact incoming relative links in the page domain and exact `iwiki://` links from visible read domains. A nonempty valid `code` mapping completely replaces selectors (`code.symbols`, `code.files`, `code.source_globs`); `{}` or all-empty lists clears them; omitted or `null` `code` preserves them on a section update. A code-only response omits `heading` and adds no fields; section and combined responses retain `heading`.

```json
{"domain":"engineering","slug":"api/auth","code":{"symbols":[{"qualified_name":"auth.login"}],"files":[],"source_globs":[]}}
{"domain":"engineering","slug":"api/auth","heading":"API","new_body":"Updated login contract.","code":{"source_globs":["src/auth/**/*.py"]}}
```

Git retains its existing freshness and strict-spec transaction, then reindexes, commits, and refreshes the graph once. PostgreSQL uses the current `expected_revision` CAS in one revision and transaction; unchanged chunks reuse embeddings. Republish makes Code-graph Wiki links current. `wiki_apply_okf` applies the same transaction only when a type change moves a page. `wiki_insert_section` and `wiki_delete_section` add or remove one `##` section, and `wiki_move_section` reorders one, all without rewriting the rest of the page. `wiki_update_page`, `wiki_delete_section`, and `wiki_move_section` accept `expected_section_hash` (from a prior `wiki_read_page(..., heading=...)`) for optimistic concurrency: a stale hash is rejected with `section_conflict` instead of silently overwriting a concurrent edit.

The cross-domain operation starts only when every discovered visible referrer is in `write`; a visible read-only referrer blocks before any Markdown changes. Hidden domains are not inspected or reported, and are never rewritten. Results include `transaction_id`, `rewritten_pages`, `affected_domains`, and `rewritten_links` in addition to normal write fields.

Each cross-domain operation holds the base mutation lock, stages only affected Markdown plus domain-root `index.jsonl` / `log.jsonl`, and creates one local commit carrying `Iwiki-Transaction: <id>`. Its fsynced local journal is `.iwiki/transactions/<id>` and advances `prepared` → `applied` → `committed` → `finalized`. A pre-commit interruption restores snapshots; a post-commit interruption repairs/marks the derived graph and finalizes the journal before another overlapping mutation. Ambiguous recovery returns `manual_recovery_required`. Push remains fail-soft: a local commit and authoritative portable files are retained if publication fails.

`wiki_lint` reports `missing_source` pages whose ingest source has disappeared. Remove such a stale page explicitly with `wiki_delete_page` after confirming with the user; `wiki_sync` then propagates the deletion to the remote like any other commit.

Project-relative stale-source resolution remains a separate audited follow-up; this
release does not silently change that behavior.

The server also exposes the MCP resource `iwiki://authoring-rules` for page-structure rules.

## Current guidance and historical documents

Check `tools/list` for `lifecycle`, `exclude_tags` and `superseded_by`. Search defaults to `current`. An obsolete name can locate a section on its successor. Read the original address to retrieve historical text. Omitting the replacement preserves it during edits. An empty string clears it. On PostgreSQL, read the revision immediately before the update.

```python
wiki_search(query="deploy", lifecycle="current", exclude_tags=["task", "task-history"])
wiki_search(query="deploy", lifecycle="all", tags=["task"])
page = wiki_read_page(domain="docs", slug="guide/old")
wiki_update_page(domain="docs", slug="guide/old", status="deprecated", superseded_by="/guide/current.md", expected_revision=page["revision"])
wiki_read_page(domain="docs", slug="guide/old")
```

## Record a source verification

The examples show separate operations. Record verification only after the named verifier has checked that version against its source.

For a PostgreSQL edit, read the current revision first. This example sets the deadline in a separate metadata update.

```text
page = wiki_read_page(domain="docs", slug="guide/backup")
wiki_update_page(domain="docs", slug="guide/backup", heading="Recovery", new_body="Restore from the latest verified backup.", author="agent:release-editor/2.3", expected_revision=page["revision"])
page = wiki_read_page(domain="docs", slug="guide/backup")
wiki_update_page(domain="docs", slug="guide/backup", stale_after="2027-04-01", expected_revision=page["revision"])
```

```text
reviewed = wiki_read_page(domain="docs", slug="guide/backup")
wiki_verify_page(domain="docs", slug="guide/backup", verifier="human:alice", expected_revision=reviewed["revision"])
```

For a Git review, pass the hash of the whole page. If either backend rejects the precondition, reread and review the current text before retrying.

```text
reviewed = wiki_read_page(domain="docs", slug="guide/backup")
wiki_verify_page(domain="docs", slug="guide/backup", verifier="process:backup-audit", expected_page_hash=reviewed["page_hash"])
```
