# ADR-001: MCP Server Architecture

## Status
Accepted

## Context
External AI agents (opencode) need read-only access to the code dependency graph and semantic search. The server must be stateless (no session management) to survive restarts and support concurrent agents.

## Decision
Use a custom Starlette ASGI app implementing the MCP JSON-RPC protocol over HTTP. No FastMCP, no session IDs. Each request is self-contained.

## Consequences
- Agents can connect/reconnect without session state loss
- No dependency on FastMCP's session lifecycle
- Simpler deployment — no WebSocket or SSE stream management
- Must implement JSON-RPC protocol handling manually

# ADR-002: Zero-Downtime Graph Rebuild

## Status
Accepted

## Context
Neo4j graph rebuilds take minutes. During rebuild, agents must continue querying without interruption.

## Decision
Use generation tagging (gen=N) in Neo4j. New graph builds as gen N+1 while gen N serves queries. Atomic swap via GraphIndexProxy. Old generation kept for rollback.

## Consequences
- Zero query failures during rebuild (tested: 206 concurrent queries, 0 failures)
- Old graph data available for instant rollback
- Slightly higher Neo4j storage during rebuild (two generations)

# ADR-003: Shadow Collection Rebuild for Weaviate

## Status
Accepted

## Context
Semantic index rebuild requires re-embedding all chunks (minutes to hours). Queries must not return empty results during rebuild.

## Decision
Build into a shadow collection (CodeChunkB) while the active collection (CodeChunk) serves queries. Atomic swap on commit. Old collection kept for rollback.

## Consequences
- Queries always return results from the active collection
- Old data available for rollback if new build quality is worse
- Doubled Weaviate storage during rebuild

# ADR-004: Reinforcement Learning via Reranking

## Status
Accepted

## Context
Embedding model retraining is expensive and slow. We need a way to improve search quality from agent feedback without retraining.

## Decision
Apply a reranking layer on top of Weaviate results using learned per-symbol boost/penalty weights. Weights computed from feedback: boost_weight = (positive - negative) / (positive + negative + 5) * 2 - 1. Final score = embedding_score + 0.15 * boost_weight.

## Consequences
- Search quality improves with each PR review
- No model retraining needed
- Single agent cannot hijack rankings (needs multiple votes)
- At 10 accepted feedbacks, a full rebuild is auto-triggered

# ADR-005: Quality-Gated Feedback Consumption

## Status
Accepted

## Context
Not all AI agent feedback is useful. Vague or generic feedback should not influence the system.

## Decision
Each feedback entry is scored 0.0-1.0 based on: tool usage, specificity, constructiveness, expected-results description, rating consistency, and length. Only score > 0.5 is accepted.

## Consequences
- Vague feedback rejected automatically
- Only actionable feedback influences boost weights
- At 10 accepted feedbacks, auto-build triggers

# ADR-006: External Index Writer, Active-Build Pointer, Pre-Swap Eval Gate

## Status
Accepted (opt-in: `INDEXER_MODE=embedded` remains the default)

## Context
The API process served queries and also ran full rebuilds, incremental
ingest, replay, rollback and the reinforcement agent. Builds competed with
query latency and died with every deploy restart. Moving writes to another
process had failed before: on 2026-10-19 a side process swapped its own graph
proxy and then deleted the generation the live server was still reading
(every query empty). Serving state was spread over three places (Neo4j
`IndexMeta` marker, `index_meta_kv` row, in-process proxies), and a full build
was promoted without checking whether it ranked worse.

## Decision
- `python -m app.indexer` is the only writer when `INDEXER_MODE=external`. It
  holds a Postgres advisory lock for its lifetime and consumes an
  `index_jobs` queue (claimed with `FOR UPDATE SKIP LOCKED`); the API enqueues
  and answers 202. API-process write entrypoints refuse
  (`IndexWriteDelegatedError`); rollback is enqueued.
- A singleton `active_build` row (build_id, neo4j_gen, weaviate_collection,
  snapshot_id, version) is the source of truth, written in the same
  transaction as `build_registry.complete_build` (and after rollbacks). The
  marker and kv row stay as mirrors; startup reads the pointer first and lets
  a mirror win only if it was written clearly later (an older image swapped).
- Servers *follow* the pointer (5s poll, rebind via proxy swap / read-only
  collection switch) and heartbeat what they serve. Retention keeps N and
  N-1 as before and deletes older gens — or reuses the previous Weaviate
  collection — only when no live heartbeat reports it (bounded wait, then
  keep). The writer never reaches into server memory.
- Full graph+semantic builds are scored before the swap: candidate (shadow
  collection + new gen) vs serving build, same golden set, same raw hybrid
  search. MRR drop > `EVAL_GATE_MAX_DROP` with ≥ `EVAL_GATE_MIN_CASES` →
  refuse (discard both, mark failed, alert). Eval-infrastructure problems
  skip the gate (recorded in build metadata) rather than block builds.
- Compose: `indexer` service behind the `indexer` profile; backend
  `INDEXER_MODE` defaults to embedded. Opt-in because the deployer
  auto-applies `docker-compose.yml` on push and only (re)deploys `backend`
  — defaulting to external would ship a queue with no consumer, or an
  indexer image the deployer never updates.

## Consequences
- Builds survive backend deploys and stop competing with queries; at most
  one pointer poll (≤5s) of lag after a swap, during which N-1 still serves.
- With the gate on, the graph swap waits for the embed (both promote
  together); a gate refusal costs a full embed but never serves a regression.
- The baseline is measured live, not read from `quality_score` (hit@10 of the
  boosted pipeline over an older golden set — not comparable).
- Two processes load the embedding model. The indexer's image must be
  redeployed explicitly (auto-deploy only rolls `backend`).
- An embedded backend and an indexer never write together: the indexer idles
  while a live embedded heartbeat exists.

# ADR-007: Several Repositories in One Index

## Status
Accepted (opt-in: `CODEGRAPH_REPOS` unset keeps the single implicit repo)

## Context
A frontend and its backend live in different repositories; the HTTP links
(client call -> route handler) that let blast radius cross the process
boundary only exist when both sides are in one graph. One server per repo
cannot link them, and two repos commonly share file paths (`src/index.ts`)
and symbol names.

## Decision
- `CODEGRAPH_REPOS` (JSON list: name, path, branch, languages, scip_dir)
  indexes every repo into ONE gen / collection / snapshot. With more than one
  repo, stored ids are `<repo>//<local id>`: `//` cannot occur in any
  existing id syntax and names exclude `:` and `/`, so the prefix strips
  unambiguously and the last-`::` short name is untouched. Single-repo ids
  are never prefixed.
- Extraction and name resolution run per repo in its LOCAL id space (the
  unchanged single-repo code), then ids are prefixed; only HTTP links are
  computed across repos. Incremental sync re-runs that per-repo pass on one
  repo's chunks and tracks per-repo commits in `index_snapshots.repo_commits`.
- `repo` is stored on chunks/edges (Postgres), nodes (Neo4j) and objects
  (Weaviate). Tool repo filters use the id prefix (valid on any gen) and the
  Weaviate `repo` property.

## Consequences
- Switching to or from several repos changes ids: a full re-index, and
  feedback keyed by old ids stops applying unless remapped.
- Paths are only unique per repo: path-taking tools need or infer `repo`.
- Single-repo output is byte-for-byte unchanged (`repo` is not serialized
  when empty; golden digest test).
