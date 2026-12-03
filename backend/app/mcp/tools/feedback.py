"""Feedback tools: search/AI feedback submission, reinforcement stats, click-through.

Read-only: no write, index, file, cargo, or mutation operations
(the submit_* feedback tools write only to the feedback tables).
"""

import logging
import threading
import time
from collections import OrderedDict

logger = logging.getLogger(__name__)


# query_id -> {query, at, results}. Tool handlers run on worker threads, so
# every access goes through _RECENT_SEARCHES_LOCK. Insertion-ordered: the
# oldest entry is evicted first once the cap is hit.
_RECENT_SEARCHES: "OrderedDict[str, dict]" = OrderedDict()
_RECENT_SEARCHES_LOCK = threading.Lock()
_RECENT_SEARCHES_MAX = 500
_CLICK_THROUGH_WINDOW_SEC = 600


def _remember_search(query_id: str, query: str, results: list[str]) -> None:
    with _RECENT_SEARCHES_LOCK:
        _RECENT_SEARCHES[query_id] = {"query": query, "at": time.monotonic(), "results": results}
        while len(_RECENT_SEARCHES) > _RECENT_SEARCHES_MAX:
            _RECENT_SEARCHES.popitem(last=False)


def _record_click_through(symbol_id: str) -> None:
    """A get_symbol_content call on a recently-served search result is an
    implicit positive signal — mine it into the feedback store. Attributed to
    the calling identity, so the per-identity dedupe and daily cap apply."""
    now = time.monotonic()
    hit = None
    with _RECENT_SEARCHES_LOCK:
        for key, entry in list(_RECENT_SEARCHES.items()):
            if now - entry["at"] > _CLICK_THROUGH_WINDOW_SEC:
                continue
            if symbol_id in entry["results"][:10]:
                hit = _RECENT_SEARCHES.pop(key)
                break
    if hit is None:
        return
    try:
        from app.core.request_context import current_identity
        from app.rag.reinforcement.feedback_store import record_feedback
        record_feedback(
            query_text=hit["query"],
            symbol_id=symbol_id,
            feedback=1,
            reason="implicit: content lookup on search result (click-through)",
            original_score=0.5,
            identity=current_identity(),
        )
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)




def submit_search_feedback(query_text: str, symbol_id: str = "", feedback: int = 0, original_score: float = 0.0, reason: str = "") -> dict[str, object]:
    """Submit feedback on semantic search results to improve future search quality. Call this after reviewing results from semantic_search. Two modes: (1) Per-symbol: provide symbol_id + feedback (1=helpful, -1=not helpful) to boost/penalize that specific symbol. (2) Query-level: provide only query_text + reason (no symbol_id) to signal that the overall search results for that query were poor — the system logs this as a gap. Always provide query_text. After your full PR review, also submit a summary via submit_ai_feedback."""
    if feedback not in (1, -1, 0):
        return {"error": "feedback must be 1 (helpful), -1 (not helpful), or 0 (query-level only)"}

    if not (query_text or "").strip():
        return {"error": "query_text is required"}
    reason = (reason or "")[:500]

    try:
        from app.core.request_context import current_identity
        from app.rag.reinforcement import feedback_store

        # Identity comes from the authenticated request (per-user key or
        # client IP), never from the payload — it keys dedupe and the cap.
        identity = current_identity()
        if symbol_id and feedback in (1, -1):
            if not feedback_store.is_known_symbol(symbol_id):
                return {
                    "status": "rejected",
                    "mode": "per_symbol",
                    "reason": f"symbol_id '{symbol_id[:200]}' is not in the index — only vote on ids returned by search tools",
                    "symbol_id": symbol_id,
                }
            status = feedback_store.record_feedback(
                query_text=query_text,
                symbol_id=symbol_id,
                original_score=original_score,
                feedback=feedback,
                reason=reason or None,
                identity=identity,
            )
            return {
                "status": status,
                "mode": "per_symbol",
                "query_text": query_text[:feedback_store.QUERY_TEXT_MAX],
                "symbol_id": symbol_id,
                "feedback": feedback,
            }
        else:
            status = feedback_store.record_feedback(
                query_text=feedback_store.normalize_query(query_text),
                symbol_id=feedback_store.query_level_symbol_id(query_text),
                original_score=0.0,
                feedback=-1,
                reason=f"Query-level negative feedback: {reason}" if reason else "Query-level negative feedback (no specific symbol)",
                identity=identity,
            )
            return {
                "status": status,
                "mode": "query_level",
                "query_text": query_text[:feedback_store.QUERY_TEXT_MAX],
                "note": "Logged as query-level gap. Also POST to /api/feedback/ai with full analysis for build-triggering feedback.",
            }
    except Exception as exc:
        return {"error": str(exc)}


def get_reinforcement_stats() -> dict[str, object]:
    """Get statistics about the reinforcement learning system — how much feedback has been collected, which symbols are boosted or penalized, query expansion count, and per-tool win attribution (which tool directly produced each finding across accepted reviews). Read-only, safe to call anytime."""
    try:
        from app.rag.reinforcement import feedback_store
        stats = feedback_store.get_reinforcement_stats()
        try:
            from app.rag.reinforcement.ai_feedback_store import get_tool_win_stats

            stats["tool_wins"] = get_tool_win_stats()
        except Exception:
            stats["tool_wins"] = {"error": "tool win stats unavailable"}
        return stats
    except Exception as exc:
        return {"error": str(exc)}


def submit_ai_feedback(
    client_id: str = "",
    pr_context: str = "",
    tools_called: list[dict] | None = None,
    results_used: list[dict] | None = None,
    results_expected: str = "",
    quality_rating: int = 0,
    improvement_suggestions: str = "",
    tool_wins: list[dict] | None = None,
) -> dict[str, object]:
    """Submit a full post-analysis feedback summary after completing a PR review. This is the PRIMARY feedback mechanism — call this after your entire review is done with all tools you called, which results were helpful, what you expected but didn't find, a quality rating (1-5), and improvement suggestions. Also pass tool_wins: [{tool, finding, symbol_id?}] — attribute each review finding to the tool that directly produced it, so per-tool value can be measured across reviews (an overall rating can't tell which tool earned it). The feedback goes through a quality gate (only specific, actionable feedback is accepted) and at 10 accepted feedbacks, a new build is auto-triggered. This tool replaces the HTTP POST to /api/feedback/ai — use this MCP tool instead."""
    try:
        from app.core.request_context import current_identity
        from app.rag.reinforcement import ai_feedback_store
        # identity is server-derived (per-user key / client IP set by the MCP
        # server); client_id is stored as a free-text label only.
        return ai_feedback_store.submit_feedback(
            client_id=client_id or None,
            identity=current_identity(),
            pr_context=pr_context or None,
            tools_called=tools_called or [],
            results_used=results_used or [],
            results_expected=results_expected or None,
            quality_rating=quality_rating if 1 <= quality_rating <= 5 else None,
            improvement_suggestions=improvement_suggestions or None,
            tool_wins=tool_wins or [],
        )
    except Exception as exc:
        return {"error": str(exc)}
