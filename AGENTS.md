# On-Call Graph — PR Review with MCP Tools

You have access to a read-only code dependency graph via the `oncall-graph` MCP server. Use these tools during PR review to understand blast radius, dependencies, and find relevant code.

## CRITICAL: Running Tests Safely

**NEVER run pytest with the docker compose environment attached** (no `docker compose run backend pytest`, no sourcing `.env` before pytest). Test setUp() calls reset() on index singletons — against real backends this WIPES the live Neo4j graph, Weaviate collection, and Postgres build registry (total index outage; happened 2026-09-29, recovery cost a full 2h re-index).

Always use: `./scripts/run-tests.sh` — runs pytest in a `--network none` container (no network path to any backend). Protection layers: (1) `tests/unit/conftest.py` forces in-memory backends, (2) `app/core/test_guard.py` makes real-backend reset() raise under pytest, (3) the script cuts the network entirely.

## Available MCP Tools (32)

Two **consolidated** tools cover the most-used families: `search` (`mode`: name | batch | fuzzy | semantic) and `blast_radius` (`symbol_id` or `symbol_ids`, `detailed`, `summary_only`). The per-mode tools below remain available under their original names as aliases with identical output.

| Tool | When to use |
|---|---|
| `search` | Consolidated search — `mode=name` (default, = search_symbols), `batch` (`queries` list), `fuzzy` (= search_symbols_enhanced), `semantic` (= semantic_search) |
| `blast_radius` | Consolidated blast radius — `symbol_id` (= get_blast_radius), `+detailed=true` (= get_blast_radius_detailed), or `symbol_ids` (= batch_blast_radius) |
| `search_symbols` | FIRST — find exact symbol_ids by partial name (e.g. "CatalogClient"); optional `repo` filter on multi-repo servers |
| `search_symbols_batch` | Resolve many names in ONE call (imports, call targets) — cuts round trips |
| `search_symbols_enhanced` | When search_symbols returns 0 — searches file paths, short names, fuzzy matching |
| `get_blast_radius` | Get callers, callees, type-users, used-types for a symbol + risk score + usage modes + optional usage_modes_filter |
| `get_blast_radius_detailed` | Same as blast_radius but with confidence scores AND usage modes per edge (high/medium/low) |
| `batch_blast_radius` | Get blast radius for multiple changed symbols at once |
| `get_symbol_content` | Read the full source code of a symbol |
| `semantic_search` | Find code by meaning (e.g. "payment validation logic"). 30s timeout, hybrid BM25+vector, auto-fallback to graph search |
| `analyze_pr_diff` | Parse a git diff, classify change types (new/signature_change/body_only/trait_impl/struct_field/deleted), get blast radius in one call. Multi-repo: pass `repo` (else inferred from the diff paths) |
| `find_dependency_path` | How does symbol A affect symbol B? Shortest path. Prefers CALLS over USES. |
| `traverse_graph` | Multi-hop impact radius (depth 1-5) from a symbol. Supports summary_only mode. |
| `get_graph_stats` | Total nodes and edges in the graph |
| `get_index_meta` | Graph build metadata — gen, commit hash, classifier version, timestamp. Verify graph freshness. |
| `get_symbols_in_file` | List all symbols defined in a file. Resolve diff file paths to exact symbols. Multi-repo: pass `repo` when the path exists in several repos |
| `submit_search_feedback` | After using semantic_search — rate results +1 (helpful), -1 (not helpful), or query-level (no symbol) |
| `submit_ai_feedback` | After completing PR review — submit full analysis summary (tools called, results used, expected, rating, suggestions) |
| `get_reinforcement_stats` | See which symbols are boosted/penalized from past feedback |
| `find_warnings_in_blast_radius` | Metal detector — TODO/FIXME comments, swallowed errors, stub fns, commented-out code, fail-open defaults within a symbol's blast radius |
| `find_field_access` | Readers/writers of a struct field — "who reads LedgerEntry.external_ref_id" without grep |
| `find_string_producers` | Symbols producing a string literal — catches two producers disagreeing (Rust "EXT-REF-" vs SQL 'REF-') |
| `find_route_consumers` | HTTP clients <-> route handlers across languages — "who calls GET /api/users/{id}", a handler's frontend/service callers, or a client's handlers |
| `diff_modules` | Symbol-set drift between counterpart modules (sync vs async generators, handler mirrors) |
| `find_cycles` | Circular dependencies in the module graph |
| `get_crate_graph` | Workspace crate dependency graph, dependents, cross-crate risk |
| `find_hotspots` | Rank files by churn × connectivity × missing tests × incidents × ownership |
| `recent_changes_near` | Recent commits touching a symbol or its blast radius (merge-conflict risk) |
| `get_tests_for_symbol` | Test fns covering a symbol — gauge regression coverage before changes |
| `find_dead_code` | Symbols with no callers, type-refs, or uses — deletion candidates |
| `resolve_stacktrace` | Resolve a raw Rust panic backtrace to graph symbols with context |
| `make_decision` | Typed judgments (noul yes/no, score, choice) from the local decision model. 10-35s per call — for decisions worth waiting on (PR risk, triage, gating), NOT per-message |

All tools are read-only. They cannot modify the index, run code, or access files.

## PR Review Workflow

1. **Verify graph freshness**: Call `get_index_meta` to confirm the graph is up-to-date.
2. **Analyze diff**: Call `analyze_pr_diff` with the full diff text — classifies change types and gets blast radius. On a multi-repo server (`get_index_meta` lists `repos`) pass `repo=<name>` for the repository the PR targets; if omitted it is inferred from the diff's paths, and an ambiguous diff returns an error with a hint.
3. **Filter by impact**: Use `get_blast_radius` with `usage_modes_filter=["pattern_match", "construction"]` to find only callers that would break.
4. **Traverse**: If significant, call `traverse_graph` with `depth=2` and `summary_only=true` for compact blast radius size.
5. **File lookup**: Use `get_symbols_in_file` to resolve diff file paths to exact symbols.
6. **Risk assessment** — flag any PR that modifies a symbol with:
   - `risk_score: critical` or `high`
   - >10 downstream callers or >5 upstream callers
   - >20 total connections

## Submitting Feedback (IMPORTANT — DO NOT SKIP)

After completing your PR analysis, you MUST submit feedback via MCP tools so the system improves.

### Step 1: Rate individual search results (optional)

After calling `semantic_search`, if you can identify specific results:

```
submit_search_feedback({
  "query_text": "payment load reservation flow",
  "symbol_id": "crates::billing::load::payment_reservation",
  "feedback": -1,
  "original_score": 0.72,
  "reason": "Not the relevant payment flow — surfaced a rate limiter instead"
})
```

Or query-level (no specific symbol):
```
submit_search_feedback({
  "query_text": "account activity report audit trail",
  "reason": "Expected activity report and manual deactivation anchors but they were not surfaced"
})
```

### Step 2: Submit full analysis summary (REQUIRED)

After your entire PR review is done, call this MCP tool with everything:

```
submit_ai_feedback({
  "client_id": "opencode-agent",
  "pr_context": "PR title or branch name",
  "tools_called": [
    {"tool": "search_symbols", "args": {"query": "RedisConfig"}, "result_summary": "resolved crates::common::redis::config::RedisConfig"},
    {"tool": "get_blast_radius", "args": {"symbol_id": "crates::common::redis::config::build_client"}, "result_summary": "shared Redis bootstrap path"}
  ],
  "results_used": [
    {"symbol_id": "crates::common::redis::config::build_client", "file_path": "crates/common/src/redis/config.rs", "helpful": true, "notes": "Best anchor for redis-rs upgrade"}
  ],
  "results_expected": "Expected to find activity report and manual deactivation anchors",
  "quality_rating": 3,
  "improvement_suggestions": "Search should match on partial function names, not just semantic meaning"
})
```

This goes through a quality gate (only specific, actionable feedback is accepted). At 10 accepted feedbacks, a new build is auto-triggered.

### 3. Check reinforcement stats (optional)

```
get_reinforcement_stats({})
```

Shows how many symbols are boosted/penalized from accumulated feedback.

## Notes

- The MCP server is **stateless** — no session required. You can call `tools/list` and `tools/call` directly.
- The graph indexes a Rust codebase by default. Python, Java, and TypeScript/React are opt-in via `CODEGRAPH_LANGUAGES` (see `docs/languages.md`). Symbol IDs use `::` paths in every language — `crates::catalog::client::CatalogClient` (rust), `acme.billing.service::BillingService::charge` (python), `com.acme.billing::InvoiceService::total` (java), `src/components/Button::Button` (typescript).; `get_blast_radius(usage_modes_filter=["jsx_render"])` lists what renders a React component.
- **Multi-repo servers** (`CODEGRAPH_REPOS`, see `docs/operations.md#multiple-repositories`): symbol ids are `<repo>//<id>` (e.g. `web//src/components/Button::Button`, `api//app.api.users::get_user`) and results carry a `repo` field. `search`/`search_symbols*`/`semantic_search`/`find_hotspots`/`find_dead_code`/`find_cycles` accept an optional `repo` filter; `get_symbols_in_file` and `analyze_pr_diff` take `repo` when a path is ambiguous. Edges cross repos only through HTTP route links (frontend `fetch` -> backend route), so `get_blast_radius` on a backend handler shows its frontend callers. `get_index_meta.repos` reports per-repo freshness.
- All 32 tools are available at `http://<host-ip>:8002/mcp` via MCP JSON-RPC.
- The feedback API is at `http://<host-ip>:8000/api/feedback/`.
