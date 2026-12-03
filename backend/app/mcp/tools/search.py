"""Symbol search tools: exact/batch/fuzzy name search and hybrid semantic search.

Read-only: no write, index, file, cargo, or mutation operations
(the submit_* feedback tools write only to the feedback tables).
"""

import logging
import uuid

from app.core.config import settings as _settings
from app.core.repos import annotate as _annotate_repo
from app.core.repos import chunks_of as _chunks_of
from app.core.repos import id_prefix as _id_prefix
from app.core.repos import in_repo as _in_repo
from app.mcp.tools._common import (
    _BOOST_ALPHA,
    _attach_stale_warning,
    _filter_noise,
    _is_noise_symbol,
    _repo_filter,
)
from app.mcp.tools.feedback import _remember_search
from app.rag.retrieval.graph import graph_index
from app.rag.retrieval.semantic import semantic_index

logger = logging.getLogger(__name__)


def _graph_search(query: str, limit: int, repo: str | None) -> list[dict]:
    """graph_index.search_symbols, restricted to one repo when several are
    indexed (stored ids carry a '<repo>//' prefix)."""
    prefix = _id_prefix(repo)
    if prefix:
        return graph_index.search_symbols(query, limit=limit, repo_prefix=prefix)
    return graph_index.search_symbols(query, limit=limit)


def search_symbols(query: str, limit: int = 20, repo: str = "") -> dict[str, object]:
    """Search for symbols in the graph by partial name match. Use this FIRST when you don't know the exact symbol_id — it returns matching symbol IDs that you can then pass to get_blast_radius or traverse_graph. Provide a partial name (e.g. 'CatalogClient', 'process_review', 'sync_catalog'). Optional repo: restrict to one indexed repository (multi-repo servers; ids are then '<repo>//<id>')."""
    limit = max(1, min(limit, 50))
    if not query or not query.strip():
        return {"error": "query must be a non-empty symbol-name fragment", "query": query}
    repo_name, err = _repo_filter(repo)
    if err:
        return {**err, "query": query}
    results = _annotate_repo(_filter_noise(_graph_search(query, max(limit * 2, 50), repo_name))[:limit])
    return {
        "query": query,
        "matches": len(results),
        "symbols": results,
    }


def search_symbols_batch(queries: list[str], limit: int = 5, repo: str = "") -> dict[str, object]:
    """Resolve many partial names in ONE call — same per-name results as search_symbols, but one round trip instead of N. Use this whenever you have a list of names (imports from a diff, field names, call targets). Provide queries: list of partial names (e.g. ['lookup_txn', 'check_if_txn', 'find_by_ref_id']). Optional: limit per query (default 5, max 20); repo to restrict to one indexed repository."""
    if not queries or not isinstance(queries, list):
        return {"error": "queries must be a non-empty list of name fragments"}
    repo_name, err = _repo_filter(repo)
    if err:
        return err
    limit = max(1, min(int(limit or 5), 20))
    results: dict[str, list] = {}
    unresolved: list[str] = []
    for q in queries[:40]:
        q = str(q).strip()
        if not q:
            continue
        hits = _annotate_repo(_filter_noise(_graph_search(q, max(limit * 2, 30), repo_name))[:limit])
        results[q] = hits
        if not hits:
            unresolved.append(q)
    return {
        "queries_resolved": len(results),
        "results": results,
        "unresolved": unresolved,
        "calls_saved": max(0, len(results) - 1),
    }


# ============================================================================
# Idea 2: Enhanced search_symbols with alias map + file path + fuzzy matching
# ============================================================================

def search_symbols_enhanced(query: str, limit: int = 20, search_files: bool = True, fuzzy: bool = True,
                            repo: str = "") -> dict[str, object]:
    """Enhanced symbol search with file path matching and fuzzy name resolution. Use this when search_symbols returns 0 matches — it searches file paths, short names, and partial matches. Provide a partial name or file path (e.g. 'deactivate_account', 'activity_report.rs', 'account_controller'). Optional repo: restrict to one indexed repository."""
    limit = max(1, min(limit, 50))
    repo_name, err = _repo_filter(repo)
    if err:
        return {**err, "query": query}
    results = _filter_noise(_graph_search(query, max(limit * 2, 50), repo_name))[:limit]

    def _snapshot_chunks(snapshot) -> list:
        return _chunks_of(snapshot.chunks, repo_name) if repo_name else snapshot.chunks

    # Multi-word queries ("notification sms") match nothing as a single
    # substring — try each term and intersect/rank instead.
    terms = [t for t in query.lower().split() if len(t) >= 2]
    if not results and len(terms) > 1:
        try:
            from app.core.index_store import index_metadata_store
            snapshot = index_metadata_store.load_snapshot()
            if snapshot:
                term_sets: list[set[str]] = []
                for term in terms:
                    term_hits = {
                        c.symbol_id for c in _snapshot_chunks(snapshot)
                        if term in c.symbol_id.lower()
                    }
                    if term_hits:
                        term_sets.append(term_hits)
                if term_sets:
                    from functools import reduce
                    matches = sorted(reduce(set.intersection, term_sets))[:limit]
                    results = [
                        {"symbol_id": sid, "short_name": sid.split("::")[-1],
                         "match_type": "multi_term_intersection"}
                        for sid in matches
                    ]
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)

    if not results and fuzzy:
        try:
            from app.core.index_store import index_metadata_store
            snapshot = index_metadata_store.load_snapshot()
            if snapshot:
                query_lower = query.lower()
                seen = set()
                for chunk in _snapshot_chunks(snapshot):
                    sid = chunk.symbol_id
                    if sid in seen or _is_noise_symbol(sid):
                        continue
                    if chunk.kind in ("module", "file_summary", "module_exports"):
                        continue  # pseudo-chunks outranked real symbols on filename queries
                    short_name = sid.split("::")[-1].lower()
                    if query_lower in short_name or short_name in query_lower:
                        seen.add(sid)
                        results.append({
                            "symbol_id": sid,
                            "short_name": sid.split("::")[-1],
                            "has_calls": False,
                            "has_uses": False,
                            "has_callers": False,
                            "has_users": False,
                            "match_type": "fuzzy_name",
                        })
                        if len(results) >= limit:
                            break
                # typo tier last: 'wallte' never corrected to 'wallet' —
                # substring fuzzy can't see transpositions
                if len(results) < limit:
                    import difflib as _dl
                    shorts = {}
                    for chunk in _snapshot_chunks(snapshot):
                        if not _is_noise_symbol(chunk.symbol_id) and chunk.kind not in ("module", "file_summary", "module_exports"):
                            shorts.setdefault(chunk.symbol_id.split("::")[-1].lower(), chunk.symbol_id)
                    for match in _dl.get_close_matches(query_lower, list(shorts), n=limit, cutoff=0.8):
                        sid = shorts[match]
                        if sid not in seen:
                            seen.add(sid)
                            results.append({
                                "symbol_id": sid,
                                "short_name": sid.split("::")[-1],
                                "match_type": "typo_correction",
                            })
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)

    if search_files:
        try:
            from app.core.index_store import index_metadata_store
            snapshot = index_metadata_store.load_snapshot()
            if snapshot:
                query_lower = query.lower().replace(".rs", "")
                existing_sids = {r["symbol_id"] for r in results}
                for chunk in _snapshot_chunks(snapshot):
                    if chunk.symbol_id in existing_sids or _is_noise_symbol(chunk.symbol_id):
                        continue
                    if chunk.kind in ("module", "file_summary", "module_exports"):
                        continue
                    if query_lower in chunk.file_path.lower():
                        results.append({
                            "symbol_id": chunk.symbol_id,
                            "short_name": chunk.symbol_id.split("::")[-1],
                            "file_path": chunk.file_path,
                            "has_calls": False,
                            "has_uses": False,
                            "has_callers": False,
                            "has_users": False,
                            "match_type": "file_path",
                        })
                        existing_sids.add(chunk.symbol_id)
                        if len(results) >= limit:
                            break
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)

    # a filename-looking query wants the file's symbols first — fuzzy name
    # hits (module names, artifacts) ranked above file matches before
    looks_like_file = query.strip().endswith((".rs", ".py", ".java", ".ts", ".tsx", ".js", ".jsx")) or "/" in query
    if looks_like_file:
        results.sort(key=lambda r: 0 if r.get("match_type") == "file_path" else 1)

    _annotate_repo(results)
    return {
        "query": query,
        "matches": len(results),
        "symbols": results,
    }


# ============================================================================
# Idea 4: Semantic search with timeout + fallback
# ============================================================================

def _rerank_via_sidecar(query: str, documents: list[str], timeout: float = 4.0) -> dict | None:
    """Ask the cross-encoder sidecar to score query-doc relevance. Returns
    {"order": [...], ...} or None — never raises into the search path."""
    try:
        import httpx

        url = getattr(_settings, "reranker_url", "") or "http://reranker:8001"
        r = httpx.post(
            f"{url}/rerank",
            json={"query": query, "documents": documents},
            timeout=timeout,
        )
        if r.status_code == 200:
            data = r.json()
            return data
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)
    return None


def semantic_search(query: str, limit: int = 10, repo: str = "") -> dict[str, object]:
    """Search the codebase by meaning, not just by name. Use this to find all code related to a concept (e.g. 'payment validation', 'account closure logic', 'authentication flow'). Returns matching symbols with relevance scores. Includes hybrid BM25+vector search, timeout protection, and automatic fallback to graph search if Weaviate is slow. Optional repo: restrict to one indexed repository (multi-repo servers). After reviewing the results, call submit_search_feedback to indicate which results were helpful."""
    import time as _t

    from app.core.prom_metrics import SEMANTIC_SEARCH_LATENCY_MS

    _search_start = _t.monotonic()
    limit = max(1, min(limit, 25))
    repo_name, err = _repo_filter(repo)
    if err:
        return {**err, "query": query}
    # single-repo mode never filters (nothing else is indexed)
    semantic_repo = repo_name if _id_prefix(repo_name) else None

    try:
        from app.rag.reinforcement import feedback_store
        global_boosts = feedback_store.get_boost_weights()
        expansions = feedback_store.get_query_expansions(query)
        # Query-conditioned boosts: symbols helpful for SIMILAR past queries
        # replace the global weights — a payment-helpful symbol must not be
        # boosted for an inactivity query. Global weights are the cold-start
        # fallback for query shapes never seen before.
        similar_boosts = feedback_store.get_similar_query_boosts(query, limit=5)
        if similar_boosts:
            boost_weights = similar_boosts
        else:
            boost_weights = global_boosts
    except Exception:
        boost_weights = {}
        expansions = []

    expanded_query = query
    if expansions:
        expanded_query = query + " " + " ".join(term for term, _ in expansions)

    timed_out = False
    matches = []

    import concurrent.futures
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            # limit by keyword: the in-memory backend's is keyword-only
            if semantic_repo:
                future = executor.submit(semantic_index.query_chunks, expanded_query, limit=limit * 2,
                                         repo=semantic_repo)
            else:
                future = executor.submit(semantic_index.query_chunks, expanded_query, limit=limit * 2)
            matches = future.result(timeout=30)
            if semantic_repo:  # belt and braces: objects written before the repo property
                matches = [m for m in matches if _in_repo(m.symbol_id, semantic_repo)]
    except concurrent.futures.TimeoutError:
        timed_out = True
        logger.warning("Semantic search timed out for query: %s — falling back to graph search", query[:60])
    except Exception:
        timed_out = True
        logger.warning("Semantic search failed for query: %s — falling back to graph search", query[:60])

    if timed_out or not matches:
        graph_results = _graph_search(query, limit, semantic_repo)
        return _attach_stale_warning({
            "query": query,
            "query_id": uuid.uuid4().hex[:12],
            "matches": len(graph_results),
            "timed_out": timed_out,
            "fallback_used": "graph_search",
            "results": _annotate_repo([
                {
                    "symbol_id": r["symbol_id"],
                    "score": 0.0,
                    "match_type": "graph_fallback",
                    "file_path": r.get("file_path", ""),
                }
                for r in graph_results
            ]),
        })

    reranked = []
    for m in matches:
        if _is_noise_symbol(m.symbol_id):
            continue  # pseudo-symbols are not rankable code — never surface them
        boost = boost_weights.get(m.symbol_id, 0.0)
        adjusted = m.score + _BOOST_ALPHA * boost
        reranked.append((m, adjusted, boost))

    reranked.sort(key=lambda x: x[1], reverse=True)
    reranked = reranked[:limit]

    # Cross-encoder rerank: reorder the top hits by direct query-doc
    # relevance. Strict budget — the CPU box cannot let this dominate
    # latency; any failure keeps the hybrid ordering.
    rerank_info: dict[str, object] | None = None
    if reranked and getattr(_settings, "reranker_enabled", False):
        try:
            import concurrent.futures as _fut

            docs = [f"{m.symbol_id}\n{m.content[:400]}" for m, _, _ in reranked[:8]]
            with _fut.ThreadPoolExecutor(max_workers=1) as _ex:
                _rr = _ex.submit(
                    _rerank_via_sidecar, query, docs, timeout=3.5
                )
                rerank_info = _rr.result(timeout=4.0)
            if rerank_info and rerank_info.get("reranked_order"):
                order = rerank_info["reranked_order"][: len(reranked)]
                reranked = [reranked[i] for i in order if i < len(reranked)]
                rerank_info = {k: v for k, v in rerank_info.items() if k != "reranked_order"}
        except Exception:
            rerank_info = None

    query_id = uuid.uuid4().hex[:12]

    # Implicit-feedback mining: remember which symbols this search served.
    # A later get_symbol_content on one of them is a click-through — the
    # agent voted with its attention, no explicit feedback needed.
    try:
        _remember_search(query_id, query, [m.symbol_id for m, _, _ in reranked])
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)

    try:
        from app.rag.reinforcement.feedback_store import record_query_pattern
        # per-row boost — `boost` alone was the leaked loop variable from the
        # rerank loop above, so the filter applied the LAST match's boost to all
        record_query_pattern(query, [m.symbol_id for m, _, b in reranked if b > 0])
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)

    SEMANTIC_SEARCH_LATENCY_MS.observe((_t.monotonic() - _search_start) * 1000)
    # Low-relevance signal: the TOP hit sitting at the 0.5 fallback floor
    # means the hybrid search found nothing real — agents trusted those hits
    # (a nonsense query returned "matches" headed by a floor-scored entry).
    # Top-only, not all-top-5: real results under a floor-scored leader are
    # still noise-ranked, but mixed lists with a genuine leader are fine.
    low_relevance = bool(reranked) and 0.49 <= reranked[0][1] <= 0.51
    response = _attach_stale_warning({
        "query": query,
        "query_id": query_id,
        "matches": len(reranked),
        "expansion_applied": bool(expansions),
        "reranked": rerank_info,
        "timed_out": False,
        "low_relevance": low_relevance,
        "low_relevance_note": (
            "all top scores sit at the scoring floor (~0.5) — the index likely has nothing "
            "for this query; treat these results as unranked filler, not matches"
        ) if low_relevance else None,
        "results": _annotate_repo([
            {
                "symbol_id": m.symbol_id,
                "score": round(adj, 4),
                "original_score": round(m.score, 4),
                "boost": round(boost, 4),
                "file_path": m.source,
                "content_preview": m.content[:300],
            }
            for m, adj, boost in reranked
        ]),
    })
    return response


# ============================================================================
# Consolidated entry point — dispatches to the per-mode tools above, which stay
# registered under their own names as aliases (contract-tested).
# ============================================================================

_SEARCH_MODES = ("name", "batch", "fuzzy", "semantic")


def search(query: str = "", mode: str = "name", queries: list[str] | None = None, limit: int | None = None,
           repo: str = "") -> dict[str, object]:
    """Consolidated symbol search — one tool, four modes; each mode returns exactly what its dedicated tool returns. mode='name' (default): partial-name match, same as search_symbols — USE FIRST when you don't know the exact symbol_id. mode='batch': resolve many names in one call via 'queries' (list), same as search_symbols_batch. mode='fuzzy': file paths, short names, multi-term and typo-tolerant matching when 'name' returns 0, same as search_symbols_enhanced. mode='semantic': find code by meaning with hybrid BM25+vector search, same as semantic_search. 'limit' defaults to the dedicated tool's default (name/fuzzy 20, batch 5, semantic 10). Optional 'repo' restricts any mode to one indexed repository (multi-repo servers). Read-only, safe to call anytime."""
    if mode not in _SEARCH_MODES:
        return {"error": f"unknown mode '{mode}' — expected one of: {', '.join(_SEARCH_MODES)}", "mode": mode}
    extra = {"repo": repo} if repo else {}
    if mode == "batch":
        names = queries if queries else ([query] if query else [])
        return search_symbols_batch(names, limit=5 if limit is None else limit, **extra)
    if queries:
        return {"error": "'queries' is only valid with mode='batch' — pass 'query' for this mode", "mode": mode}
    if mode == "fuzzy":
        return search_symbols_enhanced(query, limit=20 if limit is None else limit, **extra)
    if mode == "semantic":
        return semantic_search(query, limit=10 if limit is None else limit, **extra)
    return search_symbols(query, limit=20 if limit is None else limit, **extra)
