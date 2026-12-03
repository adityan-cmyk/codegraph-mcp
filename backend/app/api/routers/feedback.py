"""Feedback API router — endpoints for external opencode clients.

External opencode agents that use our MCP tools can POST their post-analysis
feedback here. The feedback is stored in Postgres (not consumed immediately)
and later evaluated by the reinforcement agent's quality gate.

Handlers are plain `def`: the stores use synchronous psycopg, and FastAPI
runs sync handlers in its threadpool instead of blocking the event loop.
"""

import logging

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.rag.reinforcement import ai_feedback_store, build_registry, feedback_store

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/feedback", tags=["feedback"])


class ToolCallSummary(BaseModel):
    tool: str
    args: dict = Field(default_factory=dict)
    result_summary: str = ""


class ResultUsedSummary(BaseModel):
    symbol_id: str = ""
    file_path: str = ""
    helpful: bool | None = None
    notes: str = ""


class AIFeedbackRequest(BaseModel):
    client_id: str | None = None
    pr_context: str | None = None
    tools_called: list[ToolCallSummary] = Field(default_factory=list)
    results_used: list[ResultUsedSummary] = Field(default_factory=list)
    results_expected: str | None = None
    quality_rating: int | None = Field(default=None, ge=1, le=5)
    improvement_suggestions: str | None = None


class SimpleFeedbackRequest(BaseModel):
    query_text: str
    symbol_id: str
    feedback: int = Field(ge=-1, le=1)
    original_score: float = 0.0
    reason: str = ""


def _caller_identity(request: Request) -> str:
    """Vote attribution: the per-user key id when the request carries one,
    else the client address. Never the self-asserted client_id."""
    user = getattr(request.state, "user", None)
    if isinstance(user, dict) and user.get("id") is not None:
        return f"rest-user-{user['id']}"
    from app.core.client_ip import client_ip

    return f"rest-ip-{client_ip(request)}"


@router.post("/ai")
def submit_ai_feedback(req: AIFeedbackRequest, request: Request) -> dict[str, object]:
    """Submit post-analysis feedback from an external AI agent.

    This is the main endpoint for opencode clients to report what they thought
    of the MCP tool outputs after completing a PR review. The feedback is stored
    with status='pending' and later evaluated by the quality gate.

    Fields:
    - client_id: free-text label for the opencode client (optional) — NOT an
      identity; attribution and the per-caller daily cap use the per-user key
      id or client address
    - pr_context: PR title or URL being reviewed (optional)
    - tools_called: list of {tool, args, result_summary} — what was called
    - results_used: list of {symbol_id, file_path, helpful, notes} — what was used
    - results_expected: what the agent expected but didn't find
    - quality_rating: 1-5 overall rating of MCP tool output quality
    - improvement_suggestions: what could be better
    """
    return ai_feedback_store.submit_feedback(
        client_id=req.client_id,
        identity=_caller_identity(request),
        pr_context=req.pr_context,
        tools_called=[t.model_dump() for t in req.tools_called],
        results_used=[r.model_dump() for r in req.results_used],
        results_expected=req.results_expected,
        quality_rating=req.quality_rating,
        improvement_suggestions=req.improvement_suggestions,
    )


@router.post("/simple")
def submit_simple_feedback(req: SimpleFeedbackRequest, request: Request) -> dict[str, object]:
    """Submit simple per-symbol feedback (lightweight version).

    Votes must name a symbol in the graph index, and are deduped / capped per
    caller identity (see feedback_store.record_feedback)."""
    if req.feedback == 0:
        return {"status": "rejected", "reason": "feedback must be 1 or -1"}
    if not feedback_store.is_known_symbol(req.symbol_id):
        return {
            "status": "rejected",
            "reason": f"symbol_id '{req.symbol_id[:200]}' is not in the index",
            "symbol_id": req.symbol_id,
        }
    status = feedback_store.record_feedback(
        query_text=req.query_text,
        symbol_id=req.symbol_id,
        original_score=req.original_score,
        feedback=req.feedback,
        reason=req.reason[:500] or None,
        identity=_caller_identity(request),
    )
    return {"status": status, "query_text": req.query_text[:200], "symbol_id": req.symbol_id}


@router.get("/ai/stats")
def get_ai_feedback_stats() -> dict[str, object]:
    """Get AI feedback statistics — counts by status, average scores."""
    return ai_feedback_store.get_feedback_stats()


@router.get("/build/stats")
def get_build_stats() -> dict[str, object]:
    """Get build registry statistics — active builds, rollbacks, quality scores."""
    return build_registry.get_build_stats()


@router.get("/build/history")
def get_build_history() -> list[dict]:
    """Get build history — all builds with their status and quality scores."""
    return build_registry.get_build_history()


@router.post("/evaluate")
def evaluate_pending_feedback() -> dict[str, object]:
    """Run quality gating on pending AI feedback. Accepts or rejects each entry.

    Shares ai_feedback_store.EVALUATION_LOCK with the reinforcement agent's
    tick, so a manual run never overlaps the background one."""
    result = ai_feedback_store.evaluate_pending_feedback()
    if result.get("busy"):
        return {"error": "evaluation already in progress — the decision model processes one entry at a time; wait for the current batch"}
    return result


@router.get("/reinforcement/stats")
def get_reinforcement_stats() -> dict[str, object]:
    """Get reinforcement learning statistics — boost weights, query expansions."""
    return feedback_store.get_reinforcement_stats()


@router.post("/build/rollback")
def rollback_build(reason: str = "manual rollback") -> dict[str, object]:
    """Rollback to the previous build — restores old Weaviate collection and Neo4j gen.

    This is the idempotency mechanism: if a new build produces worse results,
    we revert to the previous build's data without re-indexing.
    """
    from app.core import audit
    from app.indexer.role import is_index_writer
    from app.rag.indexing_service import rollback_last_build
    # One audit event per request: when this process is not the index writer
    # (INDEXER_MODE=external) rollback_last_build enqueues the job, and
    # enqueue_index_job records index_job.enqueue with kind=rollback and the
    # reason — recording index.rollback here too double-counted it.
    if is_index_writer():
        audit.record("index.rollback", "", {"reason": reason})
    return rollback_last_build(reason=reason)
