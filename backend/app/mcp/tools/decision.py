"""Decision tool: typed judgments from the local decision model.

Read-only: no write, index, file, cargo, or mutation operations
(the submit_* feedback tools write only to the feedback tables).
"""

import logging
import threading

logger = logging.getLogger(__name__)


# ============================================================================
# Idea 10: Decision model gateway — typed yes/no, score, choice judgments
# ============================================================================

_DECISION_LOCK = threading.Lock()


def make_decision(state: str, questions: dict) -> dict[str, object]:
    """Get fast, typed judgments from a local decision model (Jev-style System One). Sends your state text plus named questions and gets back a choice, a score, or a calibrated yes/no probability (noul) for each — NOT chat. Takes 10-35 seconds per call (local CPU model), so use it for decisions worth waiting on: PR risk assessment, triage routing, content gating — not for anything per-message. Provide 'state' (the text/JSON to judge, max 2000 chars). All questions are answered in ONE model pass (~10-60s total, not per question) — set client timeouts to at least 120s and 'questions': an object of up to 8 named questions, each {type: 'noul'|'score'|'choice', instructions: string, criteria: for choice — an object of allowed values; for score — an array of labels low to high}. Example: {"state": "PR changes 446 files in account closure", "questions": {"risk": {"type": "score", "instructions": "How risky?", "criteria": ["low", "medium", "high"]}, "needs_review": {"type": "noul", "instructions": "Needs senior review?"}}}"""
    import json as _json

    from app.core import systemone

    # Tolerate clients that stringify nested args (common with JSON-RPC).
    if isinstance(questions, str):
        try:
            questions = _json.loads(questions)
        except _json.JSONDecodeError:
            return {"error": "questions: received a string that is not valid JSON — send an object of named questions"}
    if not isinstance(state, str):
        if isinstance(state, dict):
            state = _json.dumps(state)
        else:
            state = str(state)
    if not state.strip():
        return {"error": "state must be a non-empty string"}
    if len(state) > systemone.MAX_STATE_CHARS:
        return {
            "error": f"state too long ({len(state)} chars, max {systemone.MAX_STATE_CHARS}) — truncate or summarize the state",
        }
    if not isinstance(questions, dict) or not questions:
        import logging as _logging

        _logging.getLogger(__name__).warning(
            "make_decision rejected questions: type=%s len=%s sample=%.80r",
            type(questions).__name__,
            len(questions) if hasattr(questions, "__len__") else "n/a",
            questions,
        )
        return {"error": "questions must be a non-empty object of named questions"}
    if len(questions) > systemone.MAX_QUESTIONS:
        return {"error": f"too many questions ({len(questions)}, max {systemone.MAX_QUESTIONS})"}
    for name, q in questions.items():
        if not isinstance(q, dict) or q.get("type") not in systemone._ALLOWED_TYPES:
            return {"error": f"question '{name}' must have type noul, score, or choice"}

    if not _DECISION_LOCK.acquire(blocking=False):
        return {
            "error": "decision model busy with another request — it processes one at a time (~30s); retry shortly"
        }
    try:
        answers = systemone.decide(state, questions)
        if isinstance(answers, dict) and answers.get("__busy__"):
            return {
                "error": "decision model busy with background feedback gating — it processes one request at a time; retry in ~30s",
            }
        if answers is None:
            return {
                "error": "decision model unavailable (service down or timed out)",
                "hint": "try again later or decide without the model",
            }
        return {"answers": answers, "model": "nimble"}
    finally:
        _DECISION_LOCK.release()
