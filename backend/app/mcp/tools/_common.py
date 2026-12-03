"""Shared helpers, caches and constants for the read-only graph MCP tools.

Read-only: no write, index, file, cargo, or mutation operations
(the submit_* feedback tools write only to the feedback tables).
"""

import logging
import time

from app.rag.retrieval.graph import graph_index
from app.rag.retrieval.semantic import semantic_index

logger = logging.getLogger(__name__)


_MAX_PER_DIRECTION = 50
_MAX_TRAVERSE_NEIGHBORHOODS = 50
_BOOST_ALPHA = 0.15  # how much learned weights affect final score


def _compute_risk_score(upstream: list[str], downstream: list[str], used_by: list[str], uses: list[str]) -> str:
    total = len(upstream) + len(downstream) + len(used_by) + len(uses)
    callers = len(upstream) + len(used_by)
    if total > 100 or callers > 20:
        return "critical"
    if total > 40 or callers > 10:
        return "high"
    if total > 10 or callers > 3:
        return "medium"
    return "low"


def _compute_risk_factors(upstream: list[str], downstream: list[str], used_by: list[str], uses: list[str]) -> dict[str, object]:
    total = len(upstream) + len(downstream) + len(used_by) + len(uses)
    callers = len(upstream) + len(used_by)
    callees = len(downstream) + len(uses)
    score = _compute_risk_score(upstream, downstream, used_by, uses)

    reasons: list[str] = []
    if callers > 20:
        reasons.append(f"{callers} upstream callers (threshold: 20)")
    if total > 100:
        reasons.append(f"{total} total connections (threshold: 100)")
    if callers > 10 and score != "critical":
        reasons.append(f"{callers} upstream callers (threshold: 10)")
    if total > 40 and score != "critical":
        reasons.append(f"{total} total connections (threshold: 40)")
    if callers > 3 and score in ("medium",):
        reasons.append(f"{callers} upstream callers (threshold: 3)")
    if total > 10 and score in ("medium",):
        reasons.append(f"{total} total connections (threshold: 10)")
    if not reasons:
        reasons.append(f"Low connectivity: {total} connections, {callers} callers")

    return {
        "score": score,
        "total_connections": total,
        "upstream_callers": callers,
        "downstream_callees": callees,
        "formula": "critical: total>100 or callers>20 | high: total>40 or callers>10 | medium: total>10 or callers>3 | low: otherwise",
        "reasons": reasons,
    }


def _get_symbol_metadata(symbol_id: str) -> dict[str, object] | None:
    """Fetch symbol metadata from Postgres snapshot via the semantic index."""
    chunk = semantic_index.get_chunk(symbol_id)
    if chunk:
        return {
            "symbol_id": chunk.symbol_id,
            "kind": chunk.kind,
            "file_path": chunk.file_path,
            "start_line": chunk.start_line,
            "end_line": chunk.end_line,
        }
    from app.core.index_store import index_metadata_store
    snapshot = index_metadata_store.load_snapshot()
    if snapshot:
        for chunk in snapshot.chunks:
            if chunk.symbol_id == symbol_id:
                return {
                    "symbol_id": chunk.symbol_id,
                    "kind": chunk.kind,
                    "file_path": chunk.file_path,
                    "start_line": chunk.start_line,
                    "end_line": chunk.end_line,
                }
    return None


# std trait impls and per-module helper clones: appear in (nearly) every
# module, so they carry no drift signal — diff_modules excludes them from
# its score (a 0.70 "drift" was 20x one helper + From/from impls)
_BOILERPLATE_SYMBOL_NAMES = frozenset({
    "from", "tryfrom", "display", "debug", "clone", "partial_eq", "eq",
    "hash", "serialize", "deserialize", "default", "as_ref", "borrow",
    "deref", "into", "to_string", "into_iter", "from_iter", "iterator",
    "ist_day_start_utc", "now_utc", "now_naive_utc",
})


def _is_noise_symbol(symbol_id: str) -> bool:
    """Filter index noise: wildcard bindings (`_`), single-char scraps, and
    pseudo-symbols (file summaries, module exports, keyword-named parser
    artifacts). Pseudo-symbols kept surfacing as top-ranked results and
    collecting +1 feedback — index artifacts are not rankable code."""
    name = symbol_id.split("::")[-1]
    if name in ("_", "file_summary", "module_exports", "fn", "let", "match", "if", "Relation"):
        return True
    return len(name) <= 1 and not name.isalnum()


def _filter_noise(results: list) -> list:
    return [r for r in results if not _is_noise_symbol(r["symbol_id"] if isinstance(r, dict) else r)]


def _repo_filter(repo: str | None) -> tuple[str | None, dict | None]:
    """Validate a tool's optional `repo` argument -> (repo name or None,
    error payload or None). Unknown names are an error listing the
    configured repos; in single-repo mode only the implicit repo's name (or
    nothing) is accepted and never narrows anything."""
    from app.core.repos import UnknownRepoError, repo_error, resolve_repo_arg

    try:
        return resolve_repo_arg(repo), None
    except UnknownRepoError as exc:
        return None, repo_error(exc)


def _iter_snapshot_chunks():
    from app.core.index_store import index_metadata_store

    snap = index_metadata_store.load_snapshot()
    return snap.chunks if snap else []


_FRESHNESS_CACHE: tuple[float, dict | None] = (0.0, None)
_FRESHNESS_TTL = 300  # seconds


def _stale_index_warning(repo: str | None = None) -> dict | None:
    """Warn when the index is behind repo HEAD — results may be partial.

    Cached for 5 minutes so tool calls don't run git or load the snapshot
    on every request. Multi-repo: per-repo commits; `repo` checks one
    repository, None checks them all (the warning lists the stale ones).
    """
    global _FRESHNESS_CACHE
    import time as _t

    from app.core.repos import is_multi_repo

    if is_multi_repo():
        return _stale_repos_warning(repo)

    now = _t.time()
    if now - _FRESHNESS_CACHE[0] > _FRESHNESS_TTL:
        warning = None
        try:
            from app.rag.ingestion.git_ingestor import get_current_head, get_last_indexed_commit
            head = get_current_head()
            last = get_last_indexed_commit()
            if head and last and head != last:
                warning = {
                    "index_stale": True,
                    "last_indexed_commit": last[:12],
                    "current_head": head[:12],
                    "message": (
                        f"Index is behind HEAD ({last[:8]} vs {head[:8]}) — results may miss "
                        "recently changed or added symbols. Refresh with POST /api/index/ingest."
                    ),
                }
        except Exception:
            logger.debug("Freshness check failed", exc_info=True)
        _FRESHNESS_CACHE = (now, warning)

    return _FRESHNESS_CACHE[1]


_REPO_FRESHNESS_CACHE: dict[str, tuple[float, dict | None]] = {}


def _repo_freshness(name: str) -> dict | None:
    """{'last_indexed_commit', 'current_head'} when repo `name` is behind HEAD."""
    import time as _t

    now = _t.time()
    cached = _REPO_FRESHNESS_CACHE.get(name)
    if cached is not None and now - cached[0] <= _FRESHNESS_TTL:
        return cached[1]
    stale = None
    try:
        from app.rag.ingestion.git_ingestor import get_current_head, get_last_indexed_commit

        head = get_current_head(repo=name)
        last = get_last_indexed_commit(name)
        if head and last and head != last:
            stale = {"last_indexed_commit": last[:12], "current_head": head[:12]}
    except Exception:
        logger.debug("Freshness check failed for repo %s", name, exc_info=True)
    _REPO_FRESHNESS_CACHE[name] = (now, stale)
    return stale


def _stale_repos_warning(repo: str | None) -> dict | None:
    from app.core.repos import configured_repos

    names = [repo] if repo else [r.name for r in configured_repos()]
    stale = {n: info for n in names if (info := _repo_freshness(n))}
    if not stale:
        return None
    warning: dict[str, object] = {
        "index_stale": True,
        "repos": stale,
        "message": (
            f"Index is behind HEAD for repo(s) {', '.join(sorted(stale))} — results may miss recently "
            "changed or added symbols. Refresh with POST /api/index/ingest?repo=<name>."
        ),
    }
    if repo and repo in stale:
        warning.update(stale[repo])
    return warning


def _attach_stale_warning(result: dict, repo: str | None = None) -> dict:
    warning = _stale_index_warning(repo) if repo else _stale_index_warning()
    if warning:
        result["index_warning"] = warning
    return result


def _god_type_blocklist() -> set[str]:
    """Types with massive USES fan-in (GlobalState, config structs) — including
    them in blast-radius type expansion turns every query into noise."""
    import time as _time

    global _GOD_TYPES_CACHE
    now = _time.time()
    if _GOD_TYPES_CACHE and now - _GOD_TYPES_CACHE[0] < 300:
        return _GOD_TYPES_CACHE[1]
    try:
        with graph_index._active()._get_driver().session() as session:
            result = session.run(
                """
                MATCH (t:Symbol {gen: $gen})<-[r:USES]-(u:Symbol {gen: $gen})
                WITH t, count(r) AS fan_in
                WHERE fan_in > 50
                RETURN t.id AS id
                """,
                gen=graph_index._active()._gen,
            )
            blocked = {r["id"] for r in result}
    except Exception:
        blocked = set()
    _GOD_TYPES_CACHE = (now, blocked)
    return blocked


_GOD_TYPES_CACHE: tuple[float, set[str]] | None = None


_TEST_SYMBOLS_CACHE: tuple[float, set[str]] = (0.0, set())


def _test_symbol_ids() -> set[str]:
    """Symbol ids flagged is_test (5-min cache) — test callers must not
    inflate production risk scores."""
    global _TEST_SYMBOLS_CACHE
    now = time.monotonic()
    if now - _TEST_SYMBOLS_CACHE[0] > 300:
        try:
            _TEST_SYMBOLS_CACHE = (now, graph_index.get_test_symbol_ids())
        except Exception:
            _TEST_SYMBOLS_CACHE = (now, set())
    return _TEST_SYMBOLS_CACHE[1]


def _callers_of(symbol_id: str) -> set[str]:
    neighborhood = (
        graph_index.get_blast_radius(symbol_id)
        if hasattr(graph_index, "get_blast_radius")
        else graph_index.get_neighbors(symbol_id)
    )
    result = neighborhood.model_dump() if hasattr(neighborhood, "model_dump") else neighborhood
    return {
        e["symbol_id"] if isinstance(e, dict) else e
        for e in result.get("upstream", [])
        if (e["symbol_id"] if isinstance(e, dict) else e)
    }


def _short_name(symbol_id: str) -> set[str]:
    parts = symbol_id.split("::")
    names = {parts[-1]} if parts else set()
    if len(parts) >= 2:
        names.add(f"{parts[-2]}::{parts[-1]}")
    return names


# ============================================================================
# Phase 2: git-history-aware tools
# ============================================================================

def _symbol_chunk(symbol_id: str):
    from app.core.index_store import index_metadata_store
    snapshot = index_metadata_store.load_snapshot()
    if not snapshot:
        return None
    for chunk in snapshot.chunks:
        if chunk.symbol_id == symbol_id:
            return chunk
    return None


def _sccs(edges: list[tuple[str, str]], min_size: int = 2) -> list[list[str]]:
    """Iterative Tarjan strongly connected components (no recursion limits)."""
    graph: dict[str, list[str]] = {}
    for src, dst in edges:
        graph.setdefault(src, []).append(dst)

    index_counter = [0]
    index: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    sccs: list[list[str]] = []

    for root in graph:
        if root in index:
            continue
        work = [(root, iter(graph[root]))]
        while work:
            node, it = work[-1]
            if node not in index:
                index[node] = lowlink[node] = index_counter[0]
                index_counter[0] += 1
                stack.append(node)
                on_stack.add(node)
            advanced = False
            for succ in it:
                if succ not in graph:
                    continue
                if succ not in index:
                    work.append((succ, iter(graph[succ])))
                    advanced = True
                    break
                if succ in on_stack:
                    lowlink[node] = min(lowlink[node], index[succ])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                lowlink[parent] = min(lowlink[parent], lowlink[node])
            if lowlink[node] == index[node]:
                component: list[str] = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    component.append(w)
                    if w == node:
                        break
                if len(component) >= max(min_size, 2):
                    sccs.append(sorted(component))
    return sccs
