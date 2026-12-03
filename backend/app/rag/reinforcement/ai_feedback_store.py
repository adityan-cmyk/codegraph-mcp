"""Postgres-backed store for AI agent feedback from external opencode clients.

When an external opencode agent completes a PR analysis using our MCP tools,
it POSTs a feedback summary to our feedback endpoint. We store it here
with a 'pending' status — it is NOT consumed immediately. A quality-gating
mechanism later evaluates which feedback is valuable and accepts only those.

Accepted feedback is used to:
  1. Adjust per-symbol boost/penalty weights (reranking layer)
  2. Identify query expansion opportunities
  3. Trigger new builds with improved parameters
  4. Evaluate build quality for rollback decisions

Encryption at rest: the free-text columns (pr_context, results_expected,
improvement_suggestions, feedback_issues.summary) and the JSONB payloads
(tools_called, results_used, tool_wins) are encrypted per value
(app.security.registry); every reader decrypts via decrypt_rows().
"""

import json
import logging
import threading
import uuid
from datetime import UTC, datetime

import psycopg
from psycopg.rows import dict_row

from app.core.config import settings
from app.security.registry import decrypt_row, decrypt_rows, encrypt_value

logger = logging.getLogger(__name__)

_DSN = settings.postgres_dsn
_schema_lock = threading.Lock()
_schema_ready = False

# One evaluation pass at a time per process — the agent tick and the
# /api/feedback/evaluate endpoint share this. Across processes, rows are
# claimed atomically (pending -> evaluating, SKIP LOCKED), so two passes
# never judge the same entry.
EVALUATION_LOCK = threading.Lock()

# Cited symbols beyond this are ignored at submission — an unbounded list
# inflates the gate prompt and the per-symbol signal fan-out.
MAX_RESULTS_USED = 20

# When the decision model is configured but unavailable, entries stay
# pending (retried each tick) instead of falling through to the gameable
# heuristic gate. Past this age they are rejected so the queue can't grow
# forever during a long outage.
PENDING_MAX_AGE_DAYS = 7

# A claimed ('evaluating') row whose pass crashed is released back to
# pending after this long.
CLAIM_TIMEOUT_MINUTES = 30

# Submissions per caller identity per rolling 24h. Each accepted entry moves
# symbol weights and counts toward the auto-rebuild trigger, so one caller
# must not be able to flood the gate.
AI_FEEDBACK_DAILY_CAP = 50


def _count_rejection(reason: str) -> None:
    try:
        from app.core.prom_metrics import FEEDBACK_REJECTED

        FEEDBACK_REJECTED.labels(kind="ai_feedback", reason=reason).inc()
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)


def _connect():
    return psycopg.connect(_DSN, row_factory=dict_row)


def _ensure_schema():
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ai_feedback (
                        id                    SERIAL PRIMARY KEY,
                        feedback_id           TEXT UNIQUE NOT NULL,
                        client_id             TEXT,
                        pr_context            TEXT,
                        tools_called           JSONB NOT NULL DEFAULT '[]',
                        results_used          JSONB NOT NULL DEFAULT '[]',
                        results_expected      TEXT,
                        quality_rating         SMALLINT,
                        improvement_suggestions TEXT,
                        status                TEXT NOT NULL DEFAULT 'pending',
                        quality_score         DOUBLE PRECISION,
                        rejection_reason       TEXT,
                        created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        evaluated_at          TIMESTAMPTZ,
                        consumed_at           TIMESTAMPTZ,
                        consumed_by_build     TEXT,
                        boost_applied_at      TIMESTAMPTZ
                    )
                    """
                )
                cur.execute(
                    "ALTER TABLE ai_feedback ADD COLUMN IF NOT EXISTS boost_applied_at TIMESTAMPTZ"
                )
                # Per-tool win attribution: which tool directly produced each
                # finding — per-tool value, not just one overall rating.
                cur.execute(
                    "ALTER TABLE ai_feedback ADD COLUMN IF NOT EXISTS tool_wins JSONB NOT NULL DEFAULT '[]'"
                )
                cur.execute(
                    "ALTER TABLE ai_feedback ADD COLUMN IF NOT EXISTS feedback_type TEXT"
                )
                cur.execute(
                    "ALTER TABLE ai_feedback ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ"
                )
                # Server-derived caller identity (per-user key id or client
                # IP) — the attribution / rate-limit key. client_id is only a
                # free-text label the caller chooses.
                cur.execute(
                    "ALTER TABLE ai_feedback ADD COLUMN IF NOT EXISTS identity TEXT"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS ai_fb_identity_idx ON ai_feedback(identity, created_at)"
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS feedback_issues (
                        id          SERIAL PRIMARY KEY,
                        feedback_id TEXT,
                        issue_type  TEXT NOT NULL,
                        summary     TEXT NOT NULL,
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        resolved_at TIMESTAMPTZ
                    )
                    """
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS feedback_issues_created_idx ON feedback_issues(created_at)"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS ai_fb_status_idx ON ai_feedback(status)"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS ai_fb_created_idx ON ai_feedback(created_at)"
                )
            conn.commit()
        _schema_ready = True
        logger.info("AI feedback schema ready")


def _validate_results_used(results_used: list[dict]) -> tuple[list[str], list[str]]:
    """Deterministic validation — cited symbols must exist in the index.
    Hallucinated symbol ids in feedback poison the reinforcement loop.

    Returns (fabricated, unverified): fabricated = the index says they don't
    exist; unverified = the index check itself failed. Unverified ids are
    NOT treated as existing — the caller drops them so they can never turn
    into weight signals."""
    fabricated: list[str] = []
    unverified: list[str] = []
    for item in results_used or []:
        sid = (item or {}).get("symbol_id") if isinstance(item, dict) else None
        if not sid:
            continue
        try:
            from app.rag.retrieval.graph import graph_index
            exists = graph_index.has_symbol(sid)
        except Exception:
            logger.debug("symbol existence check failed for %s", sid, exc_info=True)
            unverified.append(sid)
            continue
        if not exists:
            fabricated.append(sid)
    return fabricated, unverified


def submit_feedback(
    client_id: str | None,
    pr_context: str | None,
    tools_called: list[dict],
    results_used: list[dict],
    results_expected: str | None,
    quality_rating: int | None,
    improvement_suggestions: str | None,
    tool_wins: list[dict] | None = None,
    *,
    identity: str | None = None,
) -> dict[str, object]:
    """Store a new AI feedback entry with status='pending'.

    identity: the SERVER-derived caller identity (REST: per-user key id or
    client IP). Defaults to request_context.current_identity() — the MCP
    server sets it per tool call; unset means the shared 'anonymous' bucket.
    Stored in the identity column and keyed for AI_FEEDBACK_DAILY_CAP.
    client_id is a self-asserted free-text label only; it attributes nothing.

    tool_wins: [{tool, finding, symbol_id?}] — attribute each finding to the
    tool that produced it so per-tool value can be measured across reviews.
    """
    if not identity:
        from app.core.request_context import current_identity

        identity = current_identity()
    client_id = (client_id or "")[:200] or None
    results_used = list(results_used or [])[:MAX_RESULTS_USED]
    fabricated, unverified = _validate_results_used(results_used)
    if unverified:
        logger.warning(
            "Dropping %d results_used entries whose symbols could not be verified (index unavailable)",
            len(unverified),
        )
        dropped = set(unverified)
        results_used = [
            r for r in results_used
            if not (isinstance(r, dict) and r.get("symbol_id") in dropped)
        ]
    if fabricated:
        _count_rejection("fabricated_symbols")
        return {
            "status": "rejected",
            "reason": (
                "results_used cites symbol ids that do not exist in the index "
                f"({len(fabricated)} fabricated): {', '.join(fabricated[:5])}. "
                "Only cite symbol ids returned by search/blast-radius tools."
            ),
            "fabricated_symbols": fabricated[:20],
        }

    _ensure_schema()
    feedback_id = uuid.uuid4().hex[:16]

    with _connect() as conn:
        with conn.cursor() as cur:
            # Serialize this identity's submissions so count-then-insert is
            # atomic — concurrent requests can't all slip under the cap.
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"ai_feedback:{identity}",))
            cur.execute(
                """
                SELECT COUNT(*) AS n FROM ai_feedback
                WHERE identity = %s AND created_at > NOW() - INTERVAL '24 hours'
                """,
                (identity,),
            )
            if cur.fetchone()["n"] >= AI_FEEDBACK_DAILY_CAP:
                logger.warning("AI feedback cap reached for identity=%s — dropping submission", identity)
                _count_rejection("rate_limited")
                return {
                    "status": "rejected",
                    "reason": (
                        f"daily limit of {AI_FEEDBACK_DAILY_CAP} feedback submissions per caller "
                        "reached — retry after 24h"
                    ),
                }
            cur.execute(
                """
                INSERT INTO ai_feedback (
                    feedback_id, client_id, identity, pr_context, tools_called,
                    results_used, results_expected, quality_rating,
                    improvement_suggestions, status, created_at, tool_wins
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s)
                RETURNING id
                """,
                (
                    feedback_id,
                    client_id,
                    identity,
                    encrypt_value("ai_feedback", "pr_context", pr_context),
                    encrypt_value("ai_feedback", "tools_called", tools_called),
                    encrypt_value("ai_feedback", "results_used", results_used),
                    encrypt_value("ai_feedback", "results_expected", results_expected),
                    quality_rating,
                    encrypt_value("ai_feedback", "improvement_suggestions", improvement_suggestions),
                    datetime.now(UTC),
                    encrypt_value("ai_feedback", "tool_wins", tool_wins or []),
                ),
            )
            row = cur.fetchone()
        conn.commit()

    try:
        from app.core.prom_metrics import FEEDBACK_SUBMISSIONS
        FEEDBACK_SUBMISSIONS.inc()
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)
    logger.info(
        "AI feedback submitted: id=%s identity=%s label=%s rating=%s tools=%d",
        feedback_id, identity, client_id, quality_rating, len(tools_called),
    )
    return {
        "feedback_id": feedback_id,
        "status": "pending",
        "db_id": row["id"],
        "message": (
            "Feedback recorded. It will be quality-gated in the background by a local "
            "decision model (judges whether the feedback is specific and actionable, "
            "~30s, no waiting required here) and, if accepted, applied to search ranking "
            "within 5 minutes. Accepted feedback also counts toward index rebuild triggers."
        ),
    }


def _evaluate_quality(feedback_row: dict) -> tuple[float, str | None]:
    """Quality gate — returns (score 0.0-1.0, rejection_reason or None).

    Only feedback with score > 0.5 is accepted. The rest is rejected.
    """
    score = 0.0
    reasons = []

    tools = feedback_row.get("tools_called") or []
    if isinstance(tools, str):
        tools = json.loads(tools)

    results_used = feedback_row.get("results_used") or []
    if isinstance(results_used, str):
        results_used = json.loads(results_used)

    suggestions = feedback_row.get("improvement_suggestions") or ""
    expected = feedback_row.get("results_expected") or ""
    rating = feedback_row.get("quality_rating")

    # 1. Tool usage check — did the agent actually use tools?
    if tools and len(tools) > 0:
        score += 0.15
    else:
        reasons.append("no tools were called")

    # 2. Specificity check — does feedback mention specific symbols/files?
    specific_mentions = 0
    for r in results_used:
        if isinstance(r, dict) and (r.get("symbol_id") or r.get("file_path")):
            specific_mentions += 1
    if specific_mentions > 0:
        score += min(0.20, 0.05 * specific_mentions)
    else:
        reasons.append("no specific symbol or file references")

    # 3. Constructiveness check — does it provide improvement suggestions?
    if suggestions and len(suggestions.strip()) > 30:
        score += 0.20
    elif suggestions and len(suggestions.strip()) > 10:
        score += 0.10
    else:
        reasons.append("no actionable improvement suggestions")

    # 4. Expected-results check — does it say what was missing?
    if expected and len(expected.strip()) > 20:
        score += 0.15
    else:
        reasons.append("no expected-results description")

    # 5. Rating consistency — does the rating match the feedback content?
    if rating is not None:
        if 1 <= rating <= 5:
            score += 0.10
            # Low rating with specific suggestions = high-value feedback
            if rating <= 2 and specific_mentions > 0 and suggestions:
                score += 0.10
        else:
            reasons.append("rating out of range")
    else:
        score += 0.05  # missing rating is OK but not great

    # 6. Length check — very short feedback is usually low quality
    total_text = (suggestions or "") + (expected or "")
    if len(total_text) > 200:
        score += 0.10
    elif len(total_text) < 50:
        reasons.append("feedback too short")
        score -= 0.05

    score = max(0.0, min(1.0, score))
    rejection_reason = "; ".join(reasons) if score <= 0.5 else None
    return score, rejection_reason


def _claim_pending(limit: int) -> list[dict]:
    """Atomically claim up to `limit` pending rows (pending -> evaluating).

    Short transaction: expire over-age pending rows, release stale claims,
    claim with FOR UPDATE SKIP LOCKED, commit. No transaction stays open
    while the model runs (~30s per entry)."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ai_feedback
                SET status = 'pending', claimed_at = NULL
                WHERE status = 'evaluating'
                  AND claimed_at < NOW() - make_interval(mins => %s)
                """,
                (CLAIM_TIMEOUT_MINUTES,),
            )
            cur.execute(
                """
                UPDATE ai_feedback
                SET status = 'rejected', evaluated_at = NOW(),
                    rejection_reason = %s
                WHERE status = 'pending'
                  AND created_at < NOW() - make_interval(days => %s)
                """,
                (
                    f"quality gate unavailable for more than {PENDING_MAX_AGE_DAYS} days — expired unevaluated",
                    PENDING_MAX_AGE_DAYS,
                ),
            )
            if cur.rowcount:
                logger.warning("Expired %d pending feedback entries past max age", cur.rowcount)
            cur.execute(
                """
                UPDATE ai_feedback
                SET status = 'evaluating', claimed_at = NOW()
                WHERE id IN (
                    SELECT id FROM ai_feedback
                    WHERE status = 'pending'
                    ORDER BY created_at ASC
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING *
                """,
                (limit,),
            )
            rows = cur.fetchall()
        conn.commit()
    rows = decrypt_rows("ai_feedback", rows)
    rows.sort(key=lambda r: r["created_at"])
    return rows


def _release_claims(row_ids: list[int]) -> None:
    """Return claimed-but-unjudged rows to pending for the next pass."""
    if not row_ids:
        return
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ai_feedback SET status = 'pending', claimed_at = NULL
                WHERE id = ANY(%s) AND status = 'evaluating'
                """,
                (row_ids,),
            )
        conn.commit()


def _record_verdict(row: dict, score: float, reason: str | None, fb_type: str | None) -> None:
    """Persist one gate verdict in its own short transaction.
    reason None = accepted (as fb_type); otherwise rejected with reason."""
    with _connect() as conn:
        with conn.cursor() as cur:
            if reason is None:
                cur.execute(
                    """
                    UPDATE ai_feedback
                    SET status = 'accepted', quality_score = %s, evaluated_at = %s,
                        feedback_type = %s, claimed_at = NULL
                    WHERE id = %s AND status = 'evaluating'
                    """,
                    (score, datetime.now(UTC), fb_type, row["id"]),
                )
                if fb_type != "ranking":
                    summary = " ".join(filter(None, [
                        (row.get("results_expected") or "")[:400],
                        (row.get("improvement_suggestions") or "")[:400],
                    ])) or f"(no detail; rating {row.get('quality_rating')})"
                    cur.execute(
                        """
                        INSERT INTO feedback_issues (feedback_id, issue_type, summary)
                        VALUES (%s, %s, %s)
                        """,
                        (row.get("feedback_id"), fb_type, encrypt_value("feedback_issues", "summary", summary)),
                    )
            else:
                cur.execute(
                    """
                    UPDATE ai_feedback
                    SET status = 'rejected', quality_score = %s,
                        rejection_reason = %s, evaluated_at = %s, claimed_at = NULL
                    WHERE id = %s AND status = 'evaluating'
                    """,
                    (score, reason, datetime.now(UTC), row["id"]),
                )
        conn.commit()


def evaluate_pending_feedback(limit: int = 50) -> dict[str, int]:
    """Run quality gating on pending AI feedback. Returns counts.

    Gate: local decision model (Ollama systemone, ~30s per entry — capped at
    5 entries per call so one call stays under ~3 min). When the model is
    configured but unavailable (down, busy, crashed), entries stay pending
    and are retried next tick — the heuristic gate is form-only and accepts
    gamed payloads, so it is NOT a fallback. Entries pending longer than
    PENDING_MAX_AGE_DAYS are rejected. The heuristic gate is used only when
    no decision model is configured at all (explicit operator choice).

    Concurrency: EVALUATION_LOCK serializes passes in-process; rows are
    claimed atomically so other processes skip them. Returns busy=True when
    another pass holds the lock.
    """
    if not EVALUATION_LOCK.acquire(blocking=False):
        return {"accepted": 0, "rejected": 0, "evaluated": 0, "deferred": 0, "busy": True}
    try:
        return _evaluate_pending_locked(limit)
    finally:
        EVALUATION_LOCK.release()


def _evaluate_pending_locked(limit: int) -> dict[str, int]:
    _ensure_schema()
    accepted = 0
    rejected = 0

    import time as _t

    from app.core import systemone
    from app.core.prom_metrics import GATE_LATENCY_MS, GATE_VERDICTS

    use_decision_model = bool(settings.systemone_url)
    effective_limit = min(limit, 5) if use_decision_model else limit

    rows = _claim_pending(effective_limit)
    unjudged = [r["id"] for r in rows]
    try:
        for row in rows:
            # Interactive decisions outrank the gate: if an agent-facing
            # make_decision is waiting on the model, defer remaining
            # entries to the next cycle instead of queueing another
            # ~30s inference in front of a reviewer.
            if use_decision_model and systemone.interactive_waiters() > 0:
                logger.info(
                    "Gate deferring %d remaining entries — interactive decision waiting on the model",
                    len(unjudged),
                )
                break

            fb_type: str | None = "ranking"
            try:
                if use_decision_model:
                    _gate_start = _t.monotonic()
                    judged = systemone.judge_feedback(row)
                    if judged is None:
                        # Model unavailable — leave pending, retry next tick.
                        GATE_VERDICTS.labels(verdict="deferred_unavailable").inc()
                        logger.info(
                            "Decision model unavailable — leaving feedback %s pending",
                            row.get("feedback_id"),
                        )
                        break
                    GATE_LATENCY_MS.observe((_t.monotonic() - _gate_start) * 1000)
                    score, reason = systemone.gate_feedback(judged)
                    GATE_VERDICTS.labels(verdict="decision_model").inc()
                else:
                    score, reason = _evaluate_quality(row)
                    GATE_VERDICTS.labels(verdict="heuristic").inc()
            except Exception as exc:
                # Infrastructure failure is NOT a quality judgment — leave
                # the entry pending rather than accept or reject it.
                logger.warning(
                    "Gate crashed on feedback %s (%s: %s) — leaving pending",
                    row.get("feedback_id"), type(exc).__name__, exc,
                )
                break

            if score > 0.5:
                # Classify what the feedback is ABOUT before routing:
                # only ranking feedback may adjust symbol weights; bug
                # reports go to the issues backlog instead.
                if use_decision_model:
                    fb_type = systemone.classify_feedback(row)
                    if fb_type is None:
                        logger.info(
                            "Classification unavailable — leaving feedback %s pending",
                            row.get("feedback_id"),
                        )
                        break
                try:
                    from app.core.prom_metrics import FEEDBACK_CLASSIFICATIONS
                    FEEDBACK_CLASSIFICATIONS.labels(type=fb_type).inc()
                except Exception:
                    logger.debug("non-fatal error swallowed", exc_info=True)
                _record_verdict(row, score, None, fb_type)
                accepted += 1
            else:
                _record_verdict(row, score, reason or f"score {score:.2f} <= 0.5", None)
                rejected += 1
            unjudged.remove(row["id"])
    finally:
        _release_claims(unjudged)

    gate = "decision-model" if use_decision_model else "heuristic"
    logger.info(
        "Feedback evaluation (%s gate): %d accepted, %d rejected, %d deferred (of %d claimed)",
        gate, accepted, rejected, len(unjudged), len(rows),
    )
    return {
        "accepted": accepted,
        "rejected": rejected,
        "evaluated": accepted + rejected,
        "deferred": len(unjudged),
    }


def get_accepted_feedback(limit: int = 100) -> list[dict]:
    """Get accepted feedback that hasn't been consumed by a build yet."""
    _ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT feedback_id, client_id, pr_context, tools_called,
                       results_used, results_expected, quality_rating,
                       improvement_suggestions, quality_score, feedback_type, created_at
                FROM ai_feedback
                WHERE status = 'accepted' AND consumed_at IS NULL
                ORDER BY quality_score DESC, created_at ASC
                LIMIT %s
                """,
                (limit,),
            )
            return decrypt_rows("ai_feedback", cur.fetchall())


def get_unsynced_accepted_feedback(limit: int = 100) -> list[dict]:
    """Get accepted feedback whose symbol signals haven't been applied to
    boost weights yet. Each entry is returned at most once — the caller must
    mark it applied via mark_boost_applied() after processing."""
    _ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT feedback_id, client_id, pr_context, tools_called,
                       results_used, results_expected, quality_rating,
                       improvement_suggestions, quality_score, feedback_type, created_at
                FROM ai_feedback
                WHERE status = 'accepted' AND boost_applied_at IS NULL
                ORDER BY quality_score DESC, created_at ASC
                LIMIT %s
                """,
                (limit,),
            )
            return decrypt_rows("ai_feedback", cur.fetchall())


def mark_boost_applied(feedback_ids: list[str]) -> None:
    """Mark feedback entries as applied to boost weights (idempotency watermark)."""
    _ensure_schema()
    if not feedback_ids:
        return
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ai_feedback
                SET boost_applied_at = %s
                WHERE feedback_id = ANY(%s) AND boost_applied_at IS NULL
                """,
                (datetime.now(UTC), feedback_ids),
            )
        conn.commit()
    logger.info("Marked %d feedback entries as boost-applied", len(feedback_ids))


def mark_feedback_consumed(feedback_ids: list[str], build_id: str) -> None:
    """Mark feedback as consumed by a specific build."""
    _ensure_schema()
    if not feedback_ids:
        return
    with _connect() as conn:
        with conn.cursor() as cur:
            for fid in feedback_ids:
                cur.execute(
                    """
                    UPDATE ai_feedback
                    SET status = 'consumed', consumed_at = %s, consumed_by_build = %s
                    WHERE feedback_id = %s AND status = 'accepted'
                    """,
                    (datetime.now(UTC), build_id, fid),
                )
        conn.commit()
    logger.info("Marked %d feedback entries as consumed by build %s", len(feedback_ids), build_id)


def get_feedback_stats() -> dict[str, object]:
    _ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, COUNT(*) AS n FROM ai_feedback GROUP BY status")
            counts = {row["status"]: row["n"] for row in cur.fetchall()}
            cur.execute(
                """
                SELECT AVG(quality_score) AS avg_score
                FROM ai_feedback WHERE quality_score IS NOT NULL
                """
            )
            avg_row = cur.fetchone()
            cur.execute(
                """
                SELECT AVG(quality_rating) AS avg_rating
                FROM ai_feedback WHERE quality_rating IS NOT NULL
                """
            )
            rating_row = cur.fetchone()
            cur.execute(
                """
                SELECT feedback_id, quality_rating, quality_score,
                       improvement_suggestions, results_expected, created_at
                FROM ai_feedback
                WHERE status = 'accepted' AND consumed_at IS NULL
                ORDER BY quality_score DESC LIMIT 5
                """
            )
            top_pending = decrypt_rows("ai_feedback", cur.fetchall())
            # The real backlog size — top_pending is LIMIT 5, so counting it
            # capped this at 5 and the >= 10 autobuild could never fire.
            cur.execute(
                """
                SELECT COUNT(*) AS n FROM ai_feedback
                WHERE status = 'accepted' AND consumed_at IS NULL
                """
            )
            unconsumed = cur.fetchone()["n"]
    return {
        "pending": counts.get("pending", 0),
        "accepted": counts.get("accepted", 0),
        "rejected": counts.get("rejected", 0),
        "consumed": counts.get("consumed", 0),
        "total_feedback": sum(counts.values()),
        "avg_quality_score": round(float(avg_row["avg_score"] or 0), 4),
        "avg_quality_rating": round(float(rating_row["avg_rating"] or 0), 2),
        "unconsumed_accepted": int(unconsumed or 0),
        "top_unconsumed": [
            {
                "feedback_id": r["feedback_id"],
                "quality_rating": r["quality_rating"],
                "quality_score": round(float(r["quality_score"] or 0), 4),
                "improvement_suggestions": (r["improvement_suggestions"] or "")[:200],
                "results_expected": (r["results_expected"] or "")[:200],
            }
            for r in top_pending
        ],
    }


def extract_symbol_signals_from_feedback(feedback: list[dict]) -> dict[str, float]:
    """Extract per-symbol boost/penalty signals from accepted feedback.

    Returns {symbol_id: weight} where weight is in [-1, 1].
    """
    weights: dict[str, list[float]] = {}

    for entry in feedback:
        results_used = entry.get("results_used") or []
        if isinstance(results_used, str):
            results_used = json.loads(results_used)

        rating = entry.get("quality_rating") or 3
        # rating 1-2 = negative (results were bad), 4-5 = positive, 3 = neutral
        signal = (rating - 3) / 2.0  # -1 to +1
        quality_score = entry.get("quality_score") or 0.5
        weighted_signal = signal * quality_score

        for r in results_used:
            if not isinstance(r, dict):
                continue
            symbol_id = r.get("symbol_id")
            if not symbol_id:
                continue
            # If the agent marked a result as "helpful", boost it
            helpful = r.get("helpful")
            if helpful is True:
                weights.setdefault(symbol_id, []).append(weighted_signal + 0.3)
            elif helpful is False:
                weights.setdefault(symbol_id, []).append(weighted_signal - 0.3)
            else:
                weights.setdefault(symbol_id, []).append(weighted_signal)

    return {sid: sum(vals) / len(vals) for sid, vals in weights.items() if vals}


def get_recent_suggestions(hours: int = 24, limit: int = 10) -> list[dict]:
    """Recent accepted improvement suggestions — the actionable text agents
    submitted with their feedback. Surfaced in the daily digest."""
    _ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT feedback_id, feedback_type, client_id,
                       improvement_suggestions, created_at
                FROM ai_feedback
                WHERE status = 'accepted'
                  AND created_at > NOW() - (%s || ' hours')::interval
                  AND improvement_suggestions IS NOT NULL
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (str(hours), limit * 3),
            )
            rows = decrypt_rows("ai_feedback", cur.fetchall())
    # blank-text filter runs after decryption (ciphertext is never blank)
    return [r for r in rows if str(r.get("improvement_suggestions") or "").strip()][:limit]


def get_recent_issues(hours: int = 24) -> list[dict]:
    """Recent feedback-routed issues (tool bugs, index gaps, search gaps)."""
    _ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT issue_type, summary, created_at
                FROM feedback_issues
                WHERE created_at > NOW() - (%s || ' hours')::interval
                ORDER BY created_at DESC
                LIMIT 20
                """,
                (str(hours),),
            )
            return decrypt_rows("feedback_issues", cur.fetchall())


def get_tool_win_stats() -> dict[str, object]:
    """Per-tool win aggregation across accepted feedback — which tool directly
    produced each finding, so value is measured per tool instead of one overall
    rating per review."""
    _ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT tool_wins FROM ai_feedback WHERE status = 'accepted' AND tool_wins IS NOT NULL"
            )
            counts: dict[str, int] = {}
            sample_findings: dict[str, list[str]] = {}
            reviews_with_wins = 0
            for row in cur.fetchall():
                wins = decrypt_row("ai_feedback", row)["tool_wins"] or []
                if not wins:
                    continue
                reviews_with_wins += 1
                for win in wins:
                    if not isinstance(win, dict):
                        continue
                    tool = str(win.get("tool") or "unknown")
                    counts[tool] = counts.get(tool, 0) + 1
                    finding = str(win.get("finding") or "")[:120]
                    if finding and len(sample_findings.setdefault(tool, [])) < 3:
                        sample_findings[tool].append(finding)
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    return {
        "reviews_with_tool_wins": reviews_with_wins,
        "total_wins": sum(counts.values()),
        "wins_by_tool": dict(ranked),
        "top_tool": ranked[0][0] if ranked else None,
        "sample_findings": sample_findings,
    }


def get_recent_feedback(hours: int = 24, limit: int = 20) -> list[dict]:
    """Every AI-feedback entry in the window regardless of gate status —
    what agents actually sent, not just what passed the gate. Digest fuel."""
    _ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT feedback_id, client_id, pr_context, quality_rating, status,
                       results_expected, improvement_suggestions, created_at
                FROM ai_feedback
                WHERE created_at > NOW() - (%s || ' hours')::interval
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (str(hours), limit),
            )
            return decrypt_rows("ai_feedback", cur.fetchall())


def prune_old_rows(retention_days: int = 180) -> int:
    """Retention: delete rejected/consumed AI feedback older than the window.
    Pending/accepted rows are live state and never pruned here."""
    _ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM ai_feedback
                WHERE status IN ('rejected', 'consumed')
                  AND created_at < NOW() - make_interval(days => %s)
                """,
                (retention_days,),
            )
            deleted = cur.rowcount
        conn.commit()
    logger.info("AI feedback retention prune: %d rows", deleted)
    return deleted
