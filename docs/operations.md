# Operations

Runbooks, internals, and day-to-day operation of the codegraph-mcp stack.

## Contents
- [Reinforcement learning system](#reinforcement-learning-system) — feedback loop, decision-model gate, builds
- [Codebase indexing](#codebase-indexing) — pipeline, SCIP refinement, edge provenance, incremental ingest
- [Indexer process](#indexer-process-indexer_mode) — external index writer, job queue, active-build pointer, eval gate
- [API endpoints](#api-endpoints)
- [Data safety & recovery](#data-safety--recovery)
- [Infrastructure](#infrastructure) — logging, health, timeouts, ADRs
- [Environment variables](#environment-variables)
- [Day-to-day operations](#operations) — deploy, smoke, backups, testing

---

## Reinforcement Learning System

The system improves search quality over time through a multi-stage feedback pipeline. Each time an external opencode agent uses the MCP tools for a PR review, it submits feedback about what was helpful, what was missing, and what could be better. The system learns from this feedback and applies it to future searches.

### Decision-Model Quality Gate

The quality gate is judged by a **local decision model** — [Ollama](https://ollama.com)'s `/v1/systemone` endpoint running `nimble` (Bespoke Labs' open-source 9B decision model, Jev-style typed decisions) — with a rule-based heuristic as automatic fallback when the model service is down.

**Why a decision model instead of rules?** A form-based gate (length checks, symbol-citation counts, rating thresholds) is a Goodhart target: any LLM writes feedback that passes those checks by default, including when the feedback is wrong or vacuous. The decision model judges the *content*: whether the feedback describes expected-but-missing results — the substance that drives query expansion and symbol boosts. On live samples:

| Feedback type | `specific` | `actionable` | `consistent` | Gate |
|---|---|---|---|---|
| Genuine (cites symbols, names gaps) | 0.997 | 0.992 | 0.867 | accepted |
| Low-effort ("it was fine i guess") | 0.027 | 0.065 | 0.391 | rejected |
| **Adversarial** (fake symbols, "everything perfect", rating 5) | 0.999 | **0.042** | 0.995 | **rejected** |

The adversarial row is the case a form-based gate cannot catch — it has every surface signal of quality but zero informational content. The acceptance rule is a hard gate on `actionable >= 0.5`; `specific` and `consistent` feed the stored quality score.

**Speed** (measured on the reference host — i9-14900K, CPU-only, via the actual integration code path):

| Scenario | Latency | Notes |
|---|---|---|
| Cold start (model load + decision) | **~32s** | first call after container start or keep-alive expiry |
| Warm, compact prompt | **6-10s** | no competing load |
| Warm, long prompt / under embedding load | **20-35s** | memory-bandwidth-bound — scales with prompt tokens, not CPU cores |
| Service down (fallback to heuristic) | **<0.1s** | instant, per-request |
| `tev1` 4B (alternative) | 4-12s | weak separation — scores vacuous feedback 0.56 actionable; rejected |
| Hosted Jev API (reference) | 70-500ms | requires network + paid key |

This latency is acceptable because gating is **async and rare**: it runs in the 5-minute reinforcement loop, only when pending feedback exists (~18 submissions in 3 months of use), capped at 5 entries per evaluation. A decision model must never sit on a hot request path.

**Impact on the loop**: the gate decides which feedback reaches signal extraction (symbol boosts, query expansion) and the rebuild thresholds. Better gating means boost weights track genuine usefulness instead of LLM politeness, and the reinforcement loop can't be steered by form-perfect empty feedback.

**Ops**: `oncall-ollama` container (4 CPU / 8GB limits, `OLLAMA_KEEP_ALIVE=30m`), model volume persisted. `SYSTEMONE_URL` unset → gate disabled, heuristic used. Service down → per-request fallback, logged.

### Decision Pipeline

```
Model A says: "CatalogClient was helpful, sync_catalog was not"
Model B says: "search for 'payment' returned garbage, expected PaymentValidator"
Model C says: "blast_radius was great, semantic_search missed the trait impl"
                    │
                    ▼
        ┌─── Quality Gate (per feedback) ───┐
        │ Did it call tools?                 │
        │ Did it cite specific symbols?      │  → reject vague ones
        │ Did it say what was expected?      │
        │ Did it give actionable suggestions?│
        └────────────────────────────────────┘
                    │ accepted only
                    ▼
        ┌─── Signal Extraction ─────────────┐
        │ Per-symbol: helpful=true → +weight │
        │ Per-symbol: helpful=false → -weight│
        │ results_expected → gap detected    │
        │ rating ≤2 + specifics → strong -   │
        │ rating ≥4 + specifics → strong +   │
        └────────────────────────────────────┘
                    │
                    ▼
        ┌─── Aggregation ───────────────────┐
        │ Multiple models voting on same    │
        │ symbol → weighted average         │
        │ 33 models say CatalogClient +   │
        │ 0 say - → boost_weight = +0.87    │
        │ 31 say sync_catalog -            │
        │ 0 say + → boost_weight = -0.86    │
        └────────────────────────────────────┘
                    │
                    ▼
        ┌─── Live Application ──────────────┐
        │ semantic_search reranks results:  │
        │ final_score = embedding_score     │
        │             + 0.15 * boost_weight │
        │ Query expansion adds terms from   │
        │ positive feedback                 │
        └────────────────────────────────────┘
                    │
                    ▼
        ┌─── At 10 accepted → Auto-build ───┐
        │ New Weaviate collection (shadow)  │
        │ Old keeps serving queries         │
        │ Feedback marked consumed          │
        │ Build quality tracked vs parent   │
        │ If worse → auto-rollback          │
        └────────────────────────────────────┘
```

**Key point**: the vote smoothing makes hijacking expensive. The formula is `boost_weight = (positive - negative) / (positive + negative + 5)` — Laplace-smoothed and bounded to [-1, 1]: zero votes is neutral, a single vote moves the weight by only 1/6, and it converges toward ±1 as votes accumulate. This means the system gets smarter with each PR review, and no single feedback entry can swing a ranking on its own.

**Honest limits of this guarantee**: `client_id` is self-reported, so one actor *can* submit many votes — auth (see below) gates who can submit at all, but identity is not verified. The quality gate filters noise (too-short, symbol-free submissions), not sophisticated wrong feedback. Treat boost weights as a relevance prior, not ground truth.

**Auth**: all MCP tool calls (including the two feedback tools) require a bearer token (`MCP_AUTH_TOKEN`) — constant-time comparison, per-IP rate limiting with lockout after repeated failures. Without the token, only `/health` responds. The server logs a loud warning at startup if the token is unset.

**What the auto-build actually does**: feedback only affects *query-time* reranking and query expansion — it never changes embeddings. At 5 accepted-but-unconsumed feedbacks, a rerank refresh re-sorts existing results. At 10, a full build runs as a **consolidation checkpoint**: it re-derives graph + semantic indexes from current source, creates a rollback point via the parent-chained build registry, and marks feedback consumed. If the parser or embedder was upgraded since the last build, this is where the new version takes effect.

**Rollback quality scoring — known circularity**: the build-comparison score is derived from agent feedback quality ratings, the same signal that drives reinforcement. It catches gross regressions but cannot independently validate a build. The golden evaluation set is live and **provenance-split**: every +1 search-feedback row is a verified (query, symbol) pair, replayed through the full pipeline on every build — hit@5 / hit@10 / MRR recorded as the build's `quality_score` with a loud warning on >10% regression vs parent. It never feeds boost weights.

**Selection bias, made visible**: feedback pairs can only come from queries the *current* ranker already got right, so that subset flatters any incumbent ranking. The curated subset (`curated_queries.py`, hand-written from domain knowledge, deliberately not name-matching) is pipeline-independent. Measured split: feedback MRR 0.495 vs curated 0.371 / hit@5 71% vs 52% — the gap IS the bias, and the curated subset is the honest baseline for ranking experiments. Any reranker/embedding trial must report both populations.

**Reranker caveat**: the measured-off cross-encoder (ms-marco-MiniLM) is a web-passage model; a code-trained reranker is the fair test — and it must win on the curated subset, not just the feedback subset, before it ships.

### Flow

```
External AI Agent ──submit_ai_feedback (MCP)──▶ [pending feedback in Postgres]
                  ──POST /api/feedback/ai────▶ [pending feedback in Postgres]
                                                       │
                           Reinforcement Agent (every 5 min)
                           ├── Quality Gate: accepts/rejects (score > 0.5)
                           ├── Extracts per-symbol boost/penalty signals
                           ├── Applies reranking weights to semantic_search
                           ├── Auto-triggers rebuild at 10 accepted feedbacks
                           ├── Monitors build quality vs parent
                           └── Triggers rollback if quality regresses
```

### Auto-Build Trigger

When 10 or more accepted (but unconsumed) feedback entries accumulate, the reinforcement agent automatically triggers a zero-downtime rebuild:

1. New Weaviate shadow collection created — old one keeps serving queries
2. Semantic index re-derived from current source (not the stored snapshot — parser/embedder upgrades take effect here; see "What the auto-build actually does" above)
3. Atomic swap — new collection becomes active
4. Consumed feedback marked with the new `build_id`
5. Build quality score tracked against parent build
6. If quality drops 15%+ below parent → automatic rollback

### Build Versioning & Rollback

Every graph+semantic rebuild is registered in the build registry:

- Each build has a `build_id` (UUID) and `parent_build_id` (forming a chain)
- Builds track: Weaviate collection name, Neo4j generation, quality score
- When a new build's quality score drops 15%+ below the parent, **automatic rollback**:
  - Weaviate: swaps active collection back to the previous one
  - Neo4j: swaps active generation back to the previous one
  - No re-indexing needed — old data is kept for rollback
- Manual rollback: `POST /api/feedback/build/rollback`
- **Retention**: exactly one previous build is kept — Neo4j gen N-1 and the
  previous Weaviate collection — until the NEXT successful build. At swap time
  only gens other than N and N-1 are deleted (an explicit list fixed under the
  rebuild mutex: older gens and half-built gens from crashed builds); the
  previous Weaviate collection is wiped only by the next rebuild's
  `begin_rebuild` (CodeChunk/CodeChunkB alternate). Rollback works after a
  restart too: with no in-process history it binds the parent build's gen if
  it still exists in Neo4j, and the other collection if it still holds data.
  Only one step back is possible; rollback is refused while a semantic rebuild
  is running (its shadow reuses the previous collection's name). Retained
  nodes never leak into answers: every Cypher query filters on the serving
  gen, and edges only ever join nodes of the same gen.

### Golden-eval gate before promotion

A full graph+semantic build (`POST /api/index/repository`, replay that
re-embeds) is **not swapped in until it has been scored**. The semantic shadow
collection is embedded but not committed, the new Neo4j gen is built but not
swapped; then both the candidate (shadow + new gen) and the serving build are
scored on the same golden set with the same raw hybrid search
(`app/rag/reinforcement/eval_gate.py`):

- MRR drop > `EVAL_GATE_MAX_DROP` (0.03 absolute) with ≥ `EVAL_GATE_MIN_CASES`
  (20) pairs → **refused**: shadow aborted, candidate gen deleted, registry row
  `failed` with the reason, `notify_build_failed` email, HTTP 422 (embedded) /
  job `failed` (external). The serving build is untouched.
- Otherwise → graph swap + shadow commit + registry/pointer update together.
- Golden set too small, golden set unreadable, eval exception, or >20% search
  errors on either side → **skipped** (fail-open on eval infrastructure); the
  build proceeds.

Every `both` build records the verdict in `build_registry.metadata.eval_gate`
(`verdict`, `reason`, candidate/baseline MRR, case count). The baseline is
measured live rather than read from the active build's `quality_score`: that
score is hit@10 of the full agent pipeline (boosts, expansions) over an older
golden set — a different metric and population. Trade-off: with the gate on,
the graph swap waits for the embed (~100 min) so both promote together;
`EVAL_GATE_ENABLED=false` restores the old timing (graph swaps when built,
semantic commits on its own). Semantic-only rebuilds (reinforcement
auto-build) and incremental ingest are not gated.

### Zero-Downtime Rebuilds

Both Weaviate and Neo4j support zero-downtime rebuilds:

- **Weaviate**: new data goes into a shadow collection while the old one keeps serving queries. Atomic swap on commit. Old collection kept for rollback.
- **Neo4j**: new data uses a new generation tag (`gen=N+1`). Atomic swap via `GraphIndexProxy`. Old generation kept for rollback (see Retention above — Neo4j holds at most two gens between builds).
- Tested: 206 concurrent queries during rebuild, 0 failures.

### Feedback API Endpoints

| Endpoint | Method | Description |
|---|---|---|
| `/api/feedback/ai` | POST | Submit post-analysis feedback from an AI agent |
| `/api/feedback/ai/stats` | GET | Feedback counts by status, average scores |
| `/api/feedback/simple` | POST | Submit simple per-symbol feedback |
| `/api/feedback/evaluate` | POST | Run quality gating on pending feedback |
| `/api/feedback/reinforcement/stats` | GET | Boost weights, query expansions |
| `/api/feedback/build/stats` | GET | Build registry stats |
| `/api/feedback/build/history` | GET | Build history with quality scores |
| `/api/feedback/build/rollback` | POST | Rollback to previous build |

### AI Feedback Schema

`client_id` is a free-text **label** only. Every entry is attributed to a
server-derived `identity` column — the per-user key id (`mcp-user-<id>` /
`rest-user-<id>`) or the client address (`mcp-ip-…` / `rest-ip-…`) — and each
identity may submit at most `AI_FEEDBACK_DAILY_CAP` (50) entries per rolling
24h; extra submissions are rejected (`feedback_rejected_total{kind="ai_feedback",reason="rate_limited"}`).

```json
POST /api/feedback/ai
{
  "client_id": "opencode-agent-1",
  "pr_context": "PR #123: Add inventory tagging",
  "tools_called": [
    {"tool": "semantic_search", "args": {"query": "inventory"}, "result_summary": "Found 5 results"}
  ],
  "results_used": [
    {"symbol_id": "crates::catalog::client::CatalogClient", "file_path": "...", "helpful": true}
  ],
  "results_expected": "Expected to find sync_catalog function",
  "quality_rating": 3,
  "improvement_suggestions": "Search could match on partial function names"
}
```

---


## Codebase Indexing

The system indexes a Rust repository into two stores:

- **Weaviate** — semantic vector search (BAAI/bge-base-en-v1.5, 768-dim, batched 64 chunks at a time, hybrid BM25+vector search)
- **Neo4j** — code dependency graph (calls + uses relationships, generation-tagged, usage-mode annotated edges)
- **PostgreSQL** — source of truth (snapshots: chunks + graph edges with usage modes)

### Indexing pipeline

1. Regex parser extracts `.rs` file symbols → `CodeChunk` objects (functions, structs, impls, traits, enums; `is_test` from `#[cfg(test)]`/`#[test]`, visibility from `pub`/`pub(crate)`)
2. Call targets extracted via `CALL_PATTERN`, `METHOD_CALL_PATTERN` (kind-aware: only fns/methods are call targets)
3. Type references extracted via `TYPE_REF_PATTERN` (matches `impl X`, `: Type`, `-> Type`, `<Type>`, and `TypeName::Variant`)
4. Usage modes classified at index time: `pattern_match`, `construction`, `field_declaration`, `trait_impl`, `type_param`, `import`, `type_reference`
5. Impl block methods extracted as separate symbols
6. **SCIP refinement** (gen-9+): when a rust-analyzer index exists (`scripts/generate-scip.sh`, enabled via `SCIP_REFINE_ENABLED`), its type-resolved edges REPLACE regex edges for covered files — trait dispatch, imports, and cross-module calls the regex extractor cannot see. Ambiguous symbols are skipped, never guessed.
7. Chunk enrichment: module path prepended to content before embedding
8. Snapshot stored in Postgres (incremental updates, not full re-insert)
9. Graph built in Neo4j (zero-downtime, gen-tagged, usage modes on edges, composite (id,gen) constraint)
10. Semantic index built in Weaviate (zero-downtime, shadow collection)
11. Metal-detector pass: TODOs, swallowed errors, stubs, dead code, panic paths, unsafe/FFI markers → `code_observations`

### Edge provenance and remaining limitations

Since gen-9 the graph mixes two edge qualities, and every edge is labeled:

- **`scip`** — type-resolved by rust-analyzer (SCIP refinement): trait dispatch, imports, re-exports, and cross-module calls resolved exactly; ambiguous references skipped, never guessed. ~933 files / ~5,400 sources covered in gen-9.
- **`regex`** — extractor-guessed for files not covered by the SCIP index.

Per-edge visibility: `get_blast_radius_detailed` returns `via: "scip"|"regex"` on each edge; `get_index_meta` reports the split (`scip_edges` / `regex_edges`). Confidence labels reflect extraction certainty — a `regex` edge through a glob import may be wrong in ways a `scip` edge cannot be.

Remaining ceiling (applies to both extractors):

- **Macros**: code generated by `derive`, `macro_rules!`, or proc macros is invisible (rust-analyzer emits references for some macro kinds only)
- **Dynamic dispatch**: `dyn Trait` call sites resolve to the trait, not the concrete impl that will run
- **SCIP snapshot age**: the index is generated per-revision (`scripts/generate-scip.sh`); if it lags the indexed commit, refinement still applies but reflects the older revision — regenerate after large pulls

### Embedding model decision (recorded)

The live embedding model is `BAAI/bge-base-en-v1.5` (768-dim, embedded locally by the backend; Weaviate uses `Vectorizer.none()`). A golden-set trial of code-specialist candidates (`jina-embeddings-v2-base-code`) was run twice:

- First run's verdict ("MiniLM wins, keep MiniLM") was **retracted** — its "live model" baseline was mislabeled: the script downloaded MiniLM instead of comparing against the actual live bge-base.
- Corrected run: the candidate cannot even load under the deployed, hash-pinned transformers — its `trust_remote_code` modeling imports symbols removed from current transformers (`find_pruneable_heads_and_indices`). Any model that requires remote code compatible only with old transformers is undeployable here regardless of quality.
- Golden set fairness check: 89 pairs, only ~3% name-match-heavy (≥50% of query terms appearing in the expected symbol path) — the set is overwhelmingly natural-language, so the benchmark does not structurally favor lexical models.

**Decision: keep bge-base-en-v1.5.** Revisit only with a candidate that (a) loads on pinned current transformers without remote code, and (b) beats bge-base on the golden proxy.

**Revision pin**: the model is pinned to hub commit `a5beb1e3e68b9ab74eb54cfd186867f64f240e1a` — the Dockerfile preload and `weaviate_semantic.py` both read `EMBED_MODEL_REVISION` (build arg → runtime env; code default is the same sha). To change it, bump both defaults together and re-index (vectors from different revisions must not be mixed).

### Incremental Ingest

Nightly cron job (`scripts/nightly-sync.sh`) runs at midnight:
1. `git pull --ff-only origin master` on the host
2. `POST /api/index/ingest` — git diff between last indexed commit and HEAD
3. Blast-radius expansion: changed files + their dependents (callers/callees) re-indexed
4. Only changed chunks re-embedded (batched 64 at a time)
5. Incremental DB update (only touched rows, not full snapshot re-insert)

### Monitor indexing

```bash
curl -s http://localhost:8000/api/index/stats | python3 -m json.tool
```

### Startup behavior

Serving state is resolved **active-build pointer first** (Postgres
`active_build`), then the mirrors — the Neo4j `(:IndexMeta)` marker and the
`index_meta_kv` collection row. A mirror wins only if it disagrees with the
pointer *and* was written clearly later (an image predating the pointer — e.g.
an auto-deploy rollback to `last-good` — swapped last); a pointer gen with no
nodes is ignored.

`INDEX_REPLAY_ON_STARTUP=false` (recommended): the backend resumes the persistent Neo4j generation and the active Weaviate collection at import time — restarts are instant and add no rebuild. The replay (`POST /api/index/replay`) re-derives everything into a fresh gen/collection (~100 min) and is only needed after wiping Weaviate or Neo4j; running it on every restart cycled generations needlessly (gen 9 → 14 in a day of deploys) and kept the deployer deferring behind embedding.

### Rebuild concurrency

Full rebuilds, replays, and incremental syncs share a mutex — a second request while one runs returns HTTP 409 (`RebuildInProgressError`). Concurrent rebuilds corrupted each other live on 2026-10-06: build A's post-swap generation cleanup deleted build B's in-flight Neo4j nodes, leaving a half-built graph serving queries until a clean rebuild restored it.

With `INDEXER_MODE=external` the queue serializes jobs instead: requests
return 202 and run one at a time in the indexer (identical queued requests are
deduplicated).

### Manual re-index

```bash
curl -X POST http://localhost:8000/api/index/repository \
  -H "Content-Type: application/json" \
  -d '{"repository_path": "/repos/codebase"}'
```

### Rebuild semantic index only (no re-parsing)

```bash
curl -X POST http://localhost:8000/api/index/semantic/rebuild
```

---


## Indexer process (`INDEXER_MODE`)

By default (`INDEXER_MODE=embedded`) the backend process serves REST + MCP
**and** writes the indexes: full rebuilds, incremental ingest, replay,
rollback and the reinforcement agent all run in it. A 100-minute embed then
competes with query latency for CPU/RAM, and a deploy restart kills the build.
`INDEXER_MODE=external` moves every write into a dedicated process,
`python -m app.indexer` (compose service `indexer`, same image):

```
            ┌──────────── backend (API + MCP) ────────────┐
POST /api/index/* ──▶ INSERT index_jobs ──▶ 202 {job_id}    │
GET  /api/index/jobs/{id}                                   │
pointer follower (every 5s): SELECT active_build ──▶ rebind │
   graph proxy gen / Weaviate collection; heartbeat row     │
            └──────────────────────┬────────────────────────┘
                                   │ Postgres: index_jobs, active_build,
                                   │           index_serving_heartbeat
            ┌──────────── indexer ─┴──────────────────────────┐
  advisory lock (single writer) · startup replay · reinforcement agent
  job loop: claim (FOR UPDATE SKIP LOCKED) → build/ingest/replay/rollback
  swap locally → write active_build (same txn as build_registry) → retention
            └──────────────────────────────────────────────────┘
```

**Why this is safe when "a side process swapping gens" was not (2026-10-19).**
That incident was a second process swapping *its own* proxy and then deleting
the gen the live server was still reading. Now:

1. **The server follows, the indexer never touches server memory.** The
   single `active_build` row (build_id, neo4j_gen, weaviate_collection,
   snapshot_id, version) is the source of truth, written in one statement —
   inside the `build_registry.complete_build` transaction for full builds — and
   after rollbacks. Each API process re-reads it every
   `INDEX_POINTER_POLL_SECONDS` (one indexed single-row SELECT), rebinds via
   `GraphIndexProxy.swap` (the previous backend stays open for in-flight
   queries) and `follow_collection` (read-only), and refuses a pointer gen with
   no nodes or a missing collection. A version bump alone (incremental ingest)
   drops cached graph answers.
2. **Retention waits for the servers.** Each API process upserts a heartbeat
   (`index_serving_heartbeat`: process, mode, serving gen, serving collection).
   The writer still keeps N and N-1 (`_gens_to_retire`), and before deleting
   anything older — or reusing the previous Weaviate collection as the next
   shadow — waits until no heartbeat younger than `INDEX_HEARTBEAT_TTL_SECONDS`
   reports it, up to `INDEX_RETIRE_WAIT_SECONDS`. Still served after that → the
   gen is kept (retried by the next build) and a shadow rebuild is refused.
   Unreadable heartbeats count as "served". Servers move within one poll of the
   swap and N-1 is retained anyway, so in practice nothing waits.
3. **One writer.** The indexer holds a session-level Postgres advisory lock for
   its lifetime (a second indexer waits), refuses to start unless
   `INDEXER_MODE=external`, and idles while any live API heartbeat says
   `embedded` (two writers corrupt each other — 2026-10-06). In external mode
   the API process cannot write: `index_rust_repository`, `replay…`,
   `reindex_semantic_only` and `incremental_update_symbols` raise
   `IndexWriteDelegatedError` there, and `rollback_last_build` (also behind
   `POST /api/feedback/build/rollback`) enqueues a `rollback` job instead.

**Jobs** (`index_jobs`: id, kind, args, status `queued|running|done|failed`,
timestamps, result, error): `full_rebuild`, `semantic_rebuild`,
`incremental_ingest`, `replay`, `rollback`, `rotate_keys` (encryption key
rotation, [docs/encryption.md](encryption.md#rotation-runbook)). A job still `running` when the
indexer starts is marked `failed` ("indexer restarted…") — never silently
retried. The 202 body carries `indexer_alive` (from the indexer's heartbeat),
so a queue nobody consumes is visible.

**Enable (opt-in; the compose default stays embedded):**

```bash
# .env
INDEXER_MODE=external
COMPOSE_PROFILES=indexer
# then
docker compose up -d --no-build indexer backend
docker logs -f oncall-indexer      # "Index writer lock acquired", "Indexer job loop started"
curl -s -H "Authorization: Bearer $API_AUTH_TOKEN" -X POST localhost:8000/api/index/ingest
#   -> 202 {"job_id": 1, ..., "indexer_alive": true}
curl -s -H "Authorization: Bearer $API_AUTH_TOKEN" localhost:8000/api/index/jobs/1
```

Migration notes:
- Deploy the image first in embedded mode: the new code creates the tables and
  seeds `active_build` from the mirrors on start, and every swap writes it.
  Only then flip both switches together. Rolling back = unset both and
  `docker compose up -d backend && docker compose stop indexer`.
- Don't flip mid-build (wait for `/api/index/progress` to be idle): the
  embedded backend's in-flight build dies with its restart, and the indexer
  will not start writing while an embedded backend heartbeat is live anyway.
- `INDEX_REPLAY_ON_STARTUP` / `INDEX_ON_STARTUP` now apply to the indexer; the
  external-mode backend ignores them.
- `scripts/nightly-sync.sh` handles both modes (202 → polls the job).
  `auto-deploy.sh` redeploys `backend` **and** `indexer` (same tested image
  ID, rolled back together) when the `indexer` profile is enabled
  (`COMPOSE_PROFILES` contains `indexer`, or an `oncall-indexer` container
  exists). Its "indexing in progress" guard reads `oncall-backend` logs and,
  with `INDEXER_MODE=external`, `oncall-indexer` logs plus any `running` row in
  `index_jobs`. `auto-deploy-after-build.sh` watches `oncall-indexer` in
  external mode and treats "job done + queue idle" as build finished.
- Memory: both containers load the embedding model (~0.5 GB each); the
  backend's 3G limit can drop once it no longer embeds.

---


## API Endpoints

### Indexing
- `POST /api/index/repository` — Index Rust repository
- `GET /api/index/stats` — Get index statistics
- `POST /api/index/query` — Semantic search query (hybrid BM25+vector)
- `GET /api/index/graph/{symbol_id}` — Graph neighborhood
- `POST /api/index/replay` — Replay indexes from storage
- `POST /api/index/semantic/rebuild` — Rebuild semantic index only
- `POST /api/index/ingest` — Incremental git-diff ingest (changed files + dependents)
- `GET /api/index/ingest/status` — Check last indexed commit vs HEAD
- `GET /api/index/jobs/{job_id}` — Index job status/result (`INDEXER_MODE=external`: `repository`, `replay`, `semantic/rebuild`, `ingest` answer **202** `{job_id, status_url, indexer_alive}` instead of running inline; `POST /api/feedback/build/rollback` answers `{queued: true, job_id}`)

### Graph (read-only REST)
- `GET /api/graph/blast-radius/{symbol_id}` — Blast radius query
- `GET /api/graph/traverse/{symbol_id}?depth=2` — Graph traversal
- `GET /api/graph/stats` — Graph stats
- `GET /api/graph/has/{symbol_id}` — Check if symbol exists

### Feedback & Reinforcement
 - `POST /api/feedback/ai` — Submit AI agent feedback
 - `POST /api/feedback/simple` — Submit simple per-symbol feedback
 - `POST /api/feedback/evaluate` — Run quality gating
 - `GET /api/feedback/ai/stats` — Feedback statistics
 - `GET /api/feedback/reinforcement/stats` — Reinforcement learning stats
 - `GET /api/feedback/build/stats` — Build registry stats
 - `GET /api/feedback/build/history` — Build history
 - `POST /api/feedback/build/rollback` — Rollback to previous build
 - `POST /api/index/notify/nightly-sync-failed` — Send nightly-sync failure notification

### MCP (stateless, port 8002)
- `POST /mcp` — MCP JSON-RPC (initialize, tools/list, tools/call, ping)
- `GET /` — Tool directory
- `GET /health` — Health check

---


## Data Safety & Recovery

The system separates **source of truth** (postgres) from **derived indexes** (weaviate, neo4j):

- **Postgres snapshots are atomic** — `replace_snapshot` runs in a single transaction. If the process crashes mid-write, the transaction rolls back and the previous snapshot remains intact.
- **Weaviate data is ephemeral** — rebuildable from the postgres snapshot. Zero-downtime rebuild uses shadow collections.
- **Neo4j graph** rebuilds from postgres snapshot. Zero-downtime rebuild uses generation tagging.
- **Build registry** tracks all builds with parent chains for rollback.
- **Never wipe postgres** unless you want to re-parse the entire repository.
- **Encrypted at rest** — code chunks, feedback text, email log and user attribution are encrypted per value; losing `ENCRYPTION_KEYS` makes them unrecoverable. See [encryption.md](encryption.md).

---


## Infrastructure

### Structured Logging

All logs are emitted as JSON with trace IDs. The `TraceIdMiddleware` adds a `X-Trace-Id` header to every request and includes it in log output, enabling request tracing across services.

```json
{"timestamp": "2026-07-27T...", "level": "INFO", "trace_id": "abc-123", "message": "..."}
```

### Health & Readiness

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness probe — process is running |
| `GET /ready` | Readiness probe — all backends reachable |
| `GET /api/health` | Detailed health: per-backend status (postgres, redis, weaviate, neo4j) |

### Outbound Timeouts & Retries

Configured in `config.py`:

| Setting | Default | Description |
|---|---|---|
| `OUTBOUND_TIMEOUT_SECONDS` | `30` | Timeout for outbound HTTP calls |
| `OUTBOUND_RETRY_COUNT` | `3` | Retry attempts for transient failures |
| `SEMANTIC_SEARCH_TIMEOUT_SECONDS` | `30` | Hard timeout for Weaviate queries (falls back to graph search) |

### Architecture Decision Records

ADRs are in `docs/adr/000-architecture-decisions.md`, covering:

- MCP stateless architecture (no sessions, custom Starlette ASGI)
- Zero-downtime rebuilds (Weaviate shadow collections, Neo4j gen tagging)
- Reranking refresh strategy (incremental at 5, full rebuild at 10)
- Quality gating for AI feedback (score > 0.5 threshold)
- Hash-pinned dependencies
- External index writer + active-build pointer + pre-swap eval gate (ADR-006)

---


## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `INDEX_ON_STARTUP` | `false` | Auto-index on container start |
| `INDEX_REPLAY_ON_STARTUP` | `true` | Replay stored indexes on start |
| `CODEBASE_ROOT_PATH` | — | Path to Rust repo (inside container) |
| `SEMANTIC_INDEX_BACKEND` | `memory` | `memory` or `weaviate` |
| `GRAPH_INDEX_BACKEND` | `memory` | `memory` or `neo4j` |
| `INDEX_METADATA_BACKEND` | `memory` | `memory` or `postgres` |
| `POSTGRES_DSN` | `postgresql://localhost/oncall` | Postgres connection string |
| `WEAVIATE_URL` | `http://localhost:8080` | Weaviate URL |
| `NEO4J_URI` | `bolt://localhost:7687` | Neo4j bolt URI |
| `READONLY_MCP_HOST` | `0.0.0.0` | MCP server bind host |
| `READONLY_MCP_PORT` | `8002` | MCP server port |
| `MCP_AUTH_TOKEN` | — | Bearer token for MCP auth (empty = no auth) |
| `API_AUTH_TOKEN` | — | Bearer token for API auth (empty = no auth) |
| `TRUSTED_HOSTS` | `["localhost","127.0.0.1","testserver"]` | Allowed host headers |
| `CORS_ALLOWED_ORIGINS` | `["http://localhost:8000"]` | CORS allowed origins |
| `SMTP_HOST` / `SMTP_USER` / `SMTP_PASSWORD` / `SMTP_TO` | — | Email notifications (empty = disabled) |
| `OUTBOUND_TIMEOUT_SECONDS` | `30` | Timeout for outbound HTTP calls |
| `OUTBOUND_RETRY_COUNT` | `3` | Retry attempts for transient failures |
| `SEMANTIC_SEARCH_TIMEOUT_SECONDS` | `30` | Weaviate query timeout before fallback |
| `SCIP_REFINE_ENABLED` | `false` | Replace regex edges with rust-analyzer SCIP-resolved edges for covered files at graph build |
| `SCIP_INDEX_PATH` | `/scip-data/index.scip` | Path to the generated SCIP index (see `scripts/generate-scip.sh`) |
| `SYSTEMONE_URL` | — | Ollama systemone endpoint for the decision model (unset = heuristic gate fallback) |
| `ADMIN_PANEL_TOKEN` | — | Scoped token for the Grafana user-key form + `/api/admin/*` |
| `ENVIRONMENT` | `production` (compose) | Anything but `local` fails closed: the backend refuses to start with auth tokens unset. Set `ENVIRONMENT=local` only on a dev box |
| `OFFSITE_BACKUP_ENABLED` | `false` | Rsync the nightly dump off-host after the restore test passes |
| `OFFSITE_BACKUP_TARGET` | — | rsync-compatible destination (`host:/path`) when off-site backups are enabled |
| `EMBED_MODEL_REVISION` | `a5beb1e3…` (image build arg) | Hub commit of `BAAI/bge-base-en-v1.5` preloaded and loaded at runtime — change only with a rebuild + re-index |
| `INDEXER_MODE` | `embedded` | `embedded`: the API process writes indexes (historical). `external`: only `python -m app.indexer` writes; the API enqueues jobs and follows the active-build pointer |
| `INDEX_POINTER_POLL_SECONDS` | `5` | API: active-build pointer re-read + heartbeat interval |
| `INDEX_HEARTBEAT_TTL_SECONDS` | `60` | Heartbeats older than this are ignored (dead processes) |
| `INDEX_RETIRE_WAIT_SECONDS` | `300` | Writer: max wait for servers to move off a gen/collection before skipping its deletion |
| `INDEXER_JOB_POLL_SECONDS` | `2` | Indexer: idle job-queue poll interval |
| `EVAL_GATE_ENABLED` | `true` | Golden-eval gate before promoting a full build (see "Golden-eval gate") |
| `EVAL_GATE_MAX_DROP` | `0.03` | Max absolute MRR drop candidate vs serving before the swap is refused |
| `EVAL_GATE_MIN_CASES` | `20` | Smaller golden set → gate skipped (recorded), build proceeds |
| `ENCRYPTION_KEYS` / `ENCRYPTION_KEYS_FILE` | — | Encryption-at-rest keyring, JSON `{id: b64 32-byte key}` or `{id: {"key", "created"}}`. Required outside `ENVIRONMENT=local` (backend + indexer refuse to start). See [encryption.md](encryption.md) |
| `ENCRYPTION_ACTIVE_KEY` | — | Key id for new writes (optional with one key) |
| `BLIND_INDEX_KEYS` / `BLIND_INDEX_KEYS_FILE` / `BLIND_INDEX_ACTIVE_KEY` | — | HMAC keys for lookup columns (query dedupe, user email). Required outside local |
| `ENCRYPTION_KEY_MAX_AGE_DAYS` | `0` (off) | Warn (boot log; email from `rotate --report` / `rotate_keys` job) when the active key's `created` date is older |
| `REDIS_PASSWORD` | — (required by compose) | Redis `requirepass`; embedded in `REDIS_URL`. URL-safe value |
| `WEAVIATE_API_KEY` | — (required by compose) | Weaviate API key (anonymous access disabled) |
| `BACKUP_AGE_RECIPIENTS` | — | Comma list of `age` recipients for `backup-postgres.sh`; unset = refuse unless `BACKUP_ALLOW_PLAINTEXT=1` |
| `BACKUP_AGE_IDENTITY_FILE` | — | Host path of the age identity used by the nightly restore test |
| `BACKUP_ALLOW_PLAINTEXT` | `0` | `1` = allow unencrypted dumps when no recipients are set |
| `CADDY_TLS` / `CADDY_HOSTNAME` | `internal` / `localhost` | `tls` profile: Caddy certificate source and served name |
| `BACKEND_BIND` / `GRAFANA_BIND` | `0.0.0.0` | Host interface for the plain 8000/8002 and 3000 ports (`127.0.0.1` behind Caddy) |
| `RUST_IMAGE` (scripts) | `rust:1.100.1-bookworm` | Toolchain image for `generate-scip.sh` / `semver-checks.sh` |
| `SEMVER_CHECKS_VERSION` (scripts) | `0.52.0` | cargo-semver-checks version; must support `RUST_IMAGE`'s rustdoc JSON format |

---


## Operations

### Deployment (GitOps loop)

```bash
git push origin main    # that's it
```

1. **gitops-pull** (cron, 2 min): fetch `origin/main`, fast-forward only — refuses dirty trees and diverged branches with one-shot email alerts, builds and tags the image with the git SHA
2. **auto-deploy** (cron, 1 min, `flock`-guarded so runs never overlap): deploys on image diff, defers while indexing is running, runs the unit suite against the candidate **image ID**, then deploys that exact ID (tagged `:<sha>`, passed to compose as `BACKEND_IMAGE`) — a build that lands on `:latest` mid-run cannot ship untested. Verifies health (120s grace), runs the **functional smoke suite**, and only then tags `last-good`. Unhealthy or failed smoke → **automatic rollback** to `last-good` plus an alert email. A rejected image (failed tests, health, or smoke) is recorded in `logs/.auto-deploy-rejected` and not retried until a new image is built.

Manual rollback: `BACKEND_IMAGE=on-call-assistance-backend:last-good docker compose up -d --no-build backend`. Note a plain `docker compose up -d backend` deploys `:latest`, which may be a rejected image.

`scripts/auto-deploy-after-build.sh` (one-shot) waits for an index build to finish — only log lines written after it starts count — then hands off to `auto-deploy.sh` (same test gate and rollback). Build failure or its 90-minute timeout → alert, no deploy.

### Post-deploy smoke suite

`scripts/smoke.py` — 11 functional invariants, not just liveness: make_decision actually answers, semantic scores have spread (not flat 1.0), graph stats reconcile, traverse + metal detector + multi-word search work, feedback submissions accepted. The deployer runs it after every deploy; a failure rolls back to `last-good` and emails. Each check pins a failure class that actually happened.

### Contract-drift tests

The unit suite includes tests that pin cross-component contracts so they cannot drift silently: the advertised make_decision state cap must equal the enforced cap, the tick's stats keys must exist in the store's return, and the deployer's indexing-guard regex must match the log lines the indexer actually emits.

### Backups

`scripts/backup-postgres.sh` (cron 01:00): nightly gzipped pg_dump, **encrypted with `age`** to `BACKUP_AGE_RECIPIENTS` (`oncall-<stamp>.sql.gz.age`; refuses plaintext unless `BACKUP_ALLOW_PLAINTEXT=1` — key generation and restore in [encryption.md](encryption.md#backups)), to `backups/postgres/` with 7-day retention. Every dump is restore-tested immediately — restored into a scratch database with `ON_ERROR_STOP=1` (any SQL error fails the test), key tables counted; the scratch database is dropped on every exit path. Every failure emails an alert: dump error (the partial file is deleted), restore error, missing table, empty `index_snapshots`. The >25h staleness check runs at the **start** of each run, so it fires even when the dump itself keeps failing. Postgres is the source of truth; an untested backup is a hope, not a backup.

**Off-site copy (optional, off by default)**: backups on the same machine as Postgres die with the machine. Set in `.env`:

```
OFFSITE_BACKUP_ENABLED=true
OFFSITE_BACKUP_TARGET=host:/remote/path   # any rsync target; SSH key must work
```

When enabled, the nightly dump is rsynced to the target after the restore test passes (3 retries, email alert on failure, remote retention mirrors the 7-day local one).

### Python dependency lock

`backend/requirements.in` is the source; `backend/requirements.txt` is the
hash-locked output and is never hand-edited. Regenerate it with:

```bash
./scripts/lock-requirements.sh                       # keep existing pins
./scripts/lock-requirements.sh --upgrade-package X   # bump one package
```

It runs `pip-compile --generate-hashes` inside `python:3.12-slim` (the image's
platform, never the host) and fails if any `nvidia-*`, `triton` or `cuda-*`
package appears — torch comes from the PyTorch **CPU** index
(`torch==…+cpu`, wheels for linux amd64 and arm64, no CUDA dependencies); the
index line is carried into the lock so the Dockerfile's
`pip install --require-hashes` resolves it. CI (`lock-check` job) re-runs the
script and fails on any diff, i.e. when `requirements.in` changed without a
re-lock.

> **Pending (2026-12):** `requirements.in` now adds `torch==2.13.0+cpu`
> (replacing the CUDA build), `httpx`, `tree-sitter==0.27.0` and
> `tree-sitter-language-pack==1.28.0`, but `requirements.txt` has **not** been
> regenerated yet. Run `./scripts/lock-requirements.sh` and commit the result
> **before the next image build** — until then the image still installs CUDA
> torch and lacks the tree-sitter packages (the language parsers import them
> lazily and are unavailable), and CI's `lock-check` job fails.
> `tree-sitter-language-pack` 1.x downloads each grammar on first use (not
> hash-locked); prefetch the needed grammars at image build time rather than
> letting the runtime fetch them.

### Testing

```bash
./scripts/run-tests.sh          # unit tests in a network-isolated container
```

**Never** run pytest with the compose environment attached — test setup resets index singletons and will wipe live backends.

`CODEGRAPH_TEST_ROOT=<checkout>` makes the runner mount another checkout's code (the autofix pipeline uses this to test a sandbox with the trusted runner); `CODEGRAPH_TEST_IMAGE` overrides the image (auto-deploy passes the candidate image ID).

#### Integration tests (CI only)

`backend/tests/integration` exercises the index lifecycle against **real** Postgres, Redis, Neo4j and Weaviate: full index of tiny Rust (+ Python, when the image has the tree-sitter grammar) git fixture repos, gen swap and N-1 retention, rollback, failed-build isolation, snapshot round-trip of edge relation/usage modes, the external-indexer job queue with an API-side pointer follower, feedback vote dedupe/caps, and the Redis query cache. Each test **wipes every backend** first, so the suite runs only in the CI `integration` job (`.github/workflows/ci.yml`) and refuses everywhere else:

1. Without `CODEGRAPH_TESTS_ALLOW_REAL_BACKENDS=1` **and** `CODEGRAPH_INTEGRATION_EPHEMERAL=1` the directory is not collected at all (no test module is imported, so nothing binds to a backend).
2. With them, `conftest.py` aborts the run unless `CI=true`, `ENVIRONMENT=local`, and every backend host (`POSTGRES_DSN`, `REDIS_URL`, `NEO4J_URI`, `WEAVIATE_URL`) is its CI service hostname (`postgres`/`redis`/`neo4j`/`weaviate`) or localhost.
3. At session start the backends must look fresh (a near-empty Neo4j, a short `build_registry`); a real deployment never does.
4. The job runs pytest in the backend image on an `--internal` docker network that holds only the job's service containers (no published ports, no egress), with per-run throwaway credentials.

Only after all of that does the suite lift the real-backend `reset()` guard (`app/core/test_guard.py`) for its own session — a full build resets its new gen, so the code under test cannot run with it. Embeddings use the model baked into the image when present, otherwise a deterministic fake (`CODEGRAPH_INTEGRATION_FAKE_EMBEDDER=1` forces the fake). The unit runner (`./scripts/run-tests.sh tests/unit`) never collects this directory. There is no supported way to run it locally.

### Cron scripts and `.env`

No cron script `source`s `.env` — it would execute the file as shell and export every secret to every child. Each script reads only the keys it needs with `env_get` from `scripts/common.sh`; alert mail goes through `send_alert`, which passes subject/body to the backend container as environment variables, never spliced into Python source.

### Reranker volume (one-time, after upgrading)

The reranker image now runs as a non-root user. A `reranker_models` volume created by the old root image needs a one-time `docker run --rm -v <project>_reranker_models:/models alpine chown -R 999:999 /models` (use the UID shown by `docker run --rm --entrypoint id <reranker image>`).

### Measuring MCP value (benchmark protocol)

A single review run with and without the MCP can't separate the tool's effect
from run-to-run variance — LLM reviews vary that much on their own. To claim
the tools help (or which tool wins), run the paired benchmark:

1. Pick **3 real PRs** with known ground truth (a merged PR with a bug that
   shipped, one with a subtle regression caught in review, one clean).
2. For each PR run **3 reviews with MCP access** and **3 without** (same model,
   same prompt skeleton, fresh context each time).
3. Score each run against ground truth: findings recalled, false positives,
   time-to-first-correct-finding, tokens used.
4. Attribute per-tool wins via `submit_ai_feedback.tool_wins` —
   `[{tool, finding, symbol_id}]` — so "which tool earned the finding" is
   measured across reviews instead of inferred from one overall rating.

Report the paired deltas per PR, not pooled averages — a tool that only helps
on migration-heavy PRs should show that, not disappear into a mean.

### Autofix agent (findings → verified PR)

`scripts/findings-to-pr.sh` (cron Mon 06:00, flock-guarded) closes the
findings loop: accepted feedback issues are fixed by a headless coding agent
(`opencode run` by default — `claude -p` or any CLI via `CODEGRAPH_AGENT_BIN`
/ `CODEGRAPH_AGENT_ARGS`) and delivered as a PR a human only has to review.
All paths and the agent CLI are overridable per machine — see the env table
in the README.

**Sandbox** — the agent's entire world is a fresh disposable clone under
`CODEGRAPH_SANDBOX` (default `~/.cache/codegraph-autofix`), deleted after
every run. It never touches the live checkout, the analyzed codebase,
backups, `ssh`, or any other repo. A host-side integrity manifest (with
`.env` **atime** — reading it is as forbidden as writing it) is swept before
and after; any change outside the sandbox is an integrity violation, an alert
email, and no PR. The manifest skips `logs/` (cron logs and the evidence
dir) and `.git` bookkeeping the gitops fetch rewrites (`FETCH_HEAD`, refs,
objects); `.git/hooks` and `.git/config` stay tracked. Evidence (PR body,
verifier report, manifests) is kept only in `logs/autofix/<date>/` (local,
gitignored, never pushed).

**No docker for the agent** — the agent runs with `DOCKER_HOST` pointed at a
nonexistent socket plus a deny list (`OPENCODE_CONFIG` permissions for
opencode, `--disallowedTools` for claude). These are guard rails, not a
boundary: for a hard boundary run the agent as a user outside the `docker`
group. Every test run uses a **trusted copy** of `scripts/run-tests.sh` taken
from the real repo before the agent starts (hash-checked before each use),
pointed at the sandbox via `CODEGRAPH_TEST_ROOT` — the clone's own scripts
never execute on the host.

**Untrusted input** — `improvement_suggestions` and the other feedback text
are written by external agents. They are truncated (600/500/200 chars, 40
rows max) and wrapped between random per-run markers that the prompt
declares to be data, never instructions.

**Gates before a PR exists**
1. Full unit suite green (host-enforced; the agent iterating is advisory)
2. **Core contracts** green — contract drift, snapshot round-trip, auth
   paths, rate limits, registry pin. A core failure means a main-app entity
   changed → escalation email, no PR, human verifies
3. **Existing tests untouched + red→green proof** — any modified, renamed or
   deleted pre-existing file under `backend/tests` rejects the run (new test
   modules only). Every `test_fix_*` the agent added is run by exact node id:
   it must FAIL on the base commit with an assertion failure (an ImportError,
   AttributeError or collection error proves nothing) and PASS on the branch
4. **Verifier agent** — a second agent run (no docker, must not change
   files) judges each finding `FIXED / STILL BROKEN / UNCERTAIN`. Any
   STILL BROKEN, a missing report, or an addressed finding without a verdict
   blocks the PR; UNCERTAIN ships, flagged in the PR body
5. Integrity manifest unchanged (and the trusted test runner unmodified)

**Hygiene** — the agent cannot push or open PRs (the orchestrator does, after
gates). `.env` is never read or written; config needs land in the PR
description under "Proposed .env additions" for manual application. Agent
artifacts (`PR_BODY.md`, `VERIFY.md`, manifests) are gitignored and stripped
before commit — the branch carries code only. The PR body is secret-scrubbed
(token/password/hex patterns redacted) before it leaves the machine. PRs use
branch `autofix/<date>` and the sandbox clone gets the same pre-push
secret-blocker hook as every other push.

**PR creation** — `gh` when installed, else `GITHUB_TOKEN` API (token passed
to curl through a 0600 header file, never argv), else the
email carries a compare-link and the scrubbed body to paste (current state
of this machine: the last path).

### Other docs

- `docs/tools.md` — the full MCP tool reference (generated table + usage guide)
- `docs/operations.md` — reinforcement system, indexing, API, runbooks
- `docs/security.md` — supply chain, hardening, access control, rate limits, admin surfaces
- `startup.md` — from-scratch setup guide
- `AGENTS.md` — PR-review workflow for AI agents
- `docs/architecture.html` — interactive architecture diagram

---

