"""Reinforcement agent — improves embedding search quality over time.

Runs a background loop that:
1. Evaluates pending AI feedback through quality gating
2. Aggregates accepted feedback into per-symbol boost/penalty weights
3. Auto-triggers a new build when 10+ accepted feedbacks accumulate
4. Monitors active build quality vs parent build quality
5. Triggers rollback if build quality regresses
6. Logs quality metrics
7. Prunes old feedback/email rows (retention), at most once a day

The agent does NOT retrain the embedding model. Instead it applies
a reranking layer on top of Weaviate results using learned weights,
which means every search gets smarter as more feedback accumulates.
"""

import logging
import threading
import time

from app.rag.reinforcement import ai_feedback_store, build_registry, feedback_store

logger = logging.getLogger(__name__)

_AGENT_INTERVAL = 300  # 5 minutes
_ROLLBACK_THRESHOLD = 0.15  # if new build score is 15%+ worse than parent, rollback
_AUTOBUILD_THRESHOLD = 10  # trigger full rebuild at 10 accepted feedbacks
_REBUILD_LOCK = threading.Lock()
_RUNNING = False
_THREAD: threading.Thread | None = None

# Retention: raw vote rows and terminal AI feedback are kept 180 days, the
# email audit log 90. Run at most once a day (first tick after start, then
# daily) — the DELETEs are idempotent so a restart re-running one is harmless.
_PRUNE_INTERVAL_SEC = 24 * 3600
_FEEDBACK_RETENTION_DAYS = 180
_EMAIL_LOG_RETENTION_DAYS = 90
_last_prune_at: float | None = None


_AUTOBUILD_COOLDOWN_SEC = 6 * 3600


def _autobuild_on_cooldown() -> bool:
    """True if the last registered build is younger than the cooldown."""
    try:
        from app.rag.reinforcement import build_registry
        import time as _time

        history = build_registry.get_build_history(limit=1)
        if not history:
            return False
        last = history[0]
        created = last.get("created_at")
        if created is None:
            return False
        age = _time.time() - created.timestamp()
        return 0 <= age < _AUTOBUILD_COOLDOWN_SEC
    except Exception:
        # Fail safe: if we can't tell when the last build ran, don't start
        # a ~100-minute rebuild on a guess.
        logger.warning("Auto-build cooldown check failed — treating as on cooldown", exc_info=True)
        return True


def _trigger_rebuild(feedback_entries: list[dict]) -> None:
    """Trigger a zero-downtime rebuild, consuming the given feedback."""
    if not _REBUILD_LOCK.acquire(blocking=False):
        logger.info("Rebuild already in progress, skipping auto-trigger")
        return
    try:
        feedback_ids = [f["feedback_id"] for f in feedback_entries]
        logger.info("Auto-triggering rebuild with %d feedback entries: %s", len(feedback_ids), feedback_ids)

        from app.core.notifications import notify_build_started, notify_build_completed, notify_build_failed
        notify_build_started(
            "semantic-rebuild",
            total_symbols=len(feedback_entries) * 100,  # rough proxy
            trigger="reinforcement_autobuild",
        )

        import time as _time
        _start = _time.time()

        from app.rag.indexing_service import reindex_semantic_only
        result = reindex_semantic_only()

        if result is None:
            # No build happened (skipped / refused) — the feedback was not
            # consumed by anything; leave it accepted for the next trigger.
            logger.warning("Auto-triggered rebuild returned no result — feedback left unconsumed")
            return

        notify_build_completed(
            "semantic-rebuild",
            graph_nodes=result.graph_nodes,
            graph_edges=result.graph_edges,
            semantic_documents=result.symbols_indexed,
            duration_sec=_time.time() - _start,
            trigger="reinforcement_autobuild",
        )

        from app.rag.reinforcement import build_registry
        active = build_registry.get_active_build()
        if active:
            ai_feedback_store.mark_feedback_consumed(feedback_ids, active["build_id"])
            logger.info("Marked %d feedback entries as consumed by build %s", len(feedback_ids), active["build_id"])
    except Exception as exc:
        from app.core.notifications import notify_build_failed
        notify_build_failed("semantic-rebuild", str(exc), trigger="reinforcement_autobuild")
        logger.exception("Auto-triggered rebuild failed")
    finally:
        _REBUILD_LOCK.release()


def _agent_tick():
    """Single iteration of the reinforcement loop."""
    # 1. Evaluate pending AI feedback through quality gate
    try:
        result = ai_feedback_store.evaluate_pending_feedback()
        if result.get("evaluated", 0) > 0:
            logger.info(
                "Reinforcement: evaluated %d feedback entries (%d accepted, %d rejected)",
                result["evaluated"], result.get("accepted", 0), result.get("rejected", 0),
            )
    except Exception:
        logger.warning("Feedback evaluation failed", exc_info=True)

    # 1b. Publish observability gauges (index freshness, graph size)
    try:
        import time as _t

        from app.core.prom_metrics import GRAPH_EDGES, GRAPH_NODES, INDEX_STALE_HOURS
        from app.rag.ingestion.git_ingestor import get_current_head, get_last_indexed_commit

        head = get_current_head()
        last = get_last_indexed_commit()
        if head and last and head != last:
            import subprocess

            out = subprocess.run(
                ["git", "merge-base", "--is-ancestor", last, head],
                capture_output=True, cwd="/repos/codebase",
            )
            if out.returncode == 0:
                when = subprocess.run(
                    ["git", "show", "-s", "--format=%ct", head],
                    capture_output=True, text=True, cwd="/repos/codebase",
                )
                if when.returncode == 0 and when.stdout.strip().isdigit():
                    INDEX_STALE_HOURS.set(max(0.0, (_t.time() - int(when.stdout.strip())) / 3600))
        else:
            INDEX_STALE_HOURS.set(0.0)
        from app.rag.retrieval.graph import graph_index
        stats = graph_index.get_stats()
        GRAPH_NODES.set(stats.get("graph_nodes", 0))
        GRAPH_EDGES.set(stats.get("graph_edges", 0))
    except Exception:
        logger.warning("Gauge publish failed", exc_info=True)

    # 2. Sync accepted AI feedback into per-symbol boost weights (idempotent —
    #    each entry is applied exactly once via boost_applied_at watermark).
    #    ONLY ranking feedback adjusts weights; tool_bug/index_gap/search_gap
    #    entries are bug reports — they live in feedback_issues, not boosts.
    try:
        accepted = ai_feedback_store.get_unsynced_accepted_feedback(limit=50)
        if accepted:
            ranking = [e for e in accepted if (e.get("feedback_type") or "ranking") == "ranking"]
            rerouted = len(accepted) - len(ranking)
            if rerouted:
                logger.info(
                    "Reinforcement: %d feedback entries rerouted to issues backlog (no weight changes)", rerouted
                )
            if ranking:
                signals = ai_feedback_store.extract_symbol_signals_from_feedback(ranking)
                if signals:
                    for symbol_id, weight in signals.items():
                        feedback_store.record_feedback(
                            query_text="_ai_feedback",
                            symbol_id=symbol_id,
                            original_score=0.5,
                            feedback=1 if weight > 0 else -1,
                            reason=f"AI feedback signal (weight={weight:.3f})",
                            update_expansion=False,
                        )
                    logger.info("Reinforcement: applied %d symbol signals from AI feedback", len(signals))
            ai_feedback_store.mark_boost_applied([e["feedback_id"] for e in accepted])
    except Exception:
        logger.warning("Signal extraction failed", exc_info=True)

    # 3. Incremental feedback consumption (Idea 5)
    #    There is deliberately no separate "rerank refresh" step: step 2
    #    already applies each accepted entry's signals exactly once (DB
    #    watermark), and semantic_search reads boost weights live on every
    #    query — the re-sort is always current. The old 5-threshold refresh
    #    re-recorded the same votes (and again after every restart, since its
    #    counter lived in-process), double-counting them.
    try:
        stats = ai_feedback_store.get_feedback_stats()
        unconsumed = stats.get("unconsumed_accepted", 0)

        # At 10: full rebuild — with a cooldown: active reviewer-agent testing
        # can submit feedback faster than the ~100-minute semantic phase
        # completes, which meant near-continuous indexing (gen 9 -> 14 in a
        # day) and deployer deferral the whole time. Feedback queues up; a
        # build every 6h max consumes it just as well.
        if unconsumed >= _AUTOBUILD_THRESHOLD:
            if _autobuild_on_cooldown():
                logger.info("Reinforcement: %d unconsumed accepted feedbacks, but auto-build is on cooldown", unconsumed)
            else:
                logger.info("Reinforcement: %d unconsumed accepted feedbacks >= threshold %d — triggering full rebuild", unconsumed, _AUTOBUILD_THRESHOLD)
                accepted_entries = ai_feedback_store.get_accepted_feedback(limit=unconsumed)
                _trigger_rebuild(accepted_entries)
    except Exception:
        logger.warning("Auto-build check failed", exc_info=True)

    # 4. Check if active build quality has regressed
    try:
        active = build_registry.get_active_build()
        if active and active.get("quality_score") is not None and active.get("parent_quality_score") is not None:
            current_score = float(active["quality_score"])
            parent_score = float(active["parent_quality_score"])
            if parent_score > 0 and current_score < parent_score - _ROLLBACK_THRESHOLD:
                logger.warning(
                    "Build quality regression detected: current=%.3f parent=%.3f — triggering rollback",
                    current_score, parent_score,
                )
                from app.rag.indexing_service import rollback_last_build
                rollback_last_build(reason=f"quality score {current_score:.3f} < parent {parent_score:.3f}")
    except Exception:
        logger.warning("Build quality check failed", exc_info=True)

    # 5. Log stats
    try:
        fb_stats = ai_feedback_store.get_feedback_stats()
        build_stats = build_registry.get_build_stats()
        if fb_stats.get("total_feedback", 0) > 0 or build_stats.get("total_builds", 0) > 0:
            logger.info(
                "Reinforcement stats: feedback(pending=%d accepted=%d rejected=%d consumed=%d) builds(active=%d rolled_back=%d) autobuild_threshold=%d",
                fb_stats["pending"], fb_stats["accepted"],
                fb_stats["rejected"], fb_stats["consumed"],
                build_stats["active"], build_stats["rolled_back"],
                _AUTOBUILD_THRESHOLD,
            )
    except Exception:
        logger.warning("Stats logging failed", exc_info=True)

    # 6. Retention prune, at most daily
    _maybe_prune()


def _maybe_prune() -> None:
    global _last_prune_at
    import os

    if os.environ.get("PYTEST_CURRENT_TEST"):
        return  # never DELETE from a tick driven by tests
    now = time.monotonic()
    if _last_prune_at is not None and now - _last_prune_at < _PRUNE_INTERVAL_SEC:
        return
    _last_prune_at = now
    try:
        feedback_store.prune_old_rows(retention_days=_FEEDBACK_RETENTION_DAYS)
    except Exception:
        logger.warning("Search feedback prune failed", exc_info=True)
    try:
        ai_feedback_store.prune_old_rows(retention_days=_FEEDBACK_RETENTION_DAYS)
    except Exception:
        logger.warning("AI feedback prune failed", exc_info=True)
    try:
        from app.core.notifications import prune_email_log

        prune_email_log(retention_days=_EMAIL_LOG_RETENTION_DAYS)
    except Exception:
        logger.warning("Email log prune failed", exc_info=True)
    try:
        from app.rag.embedding_cache import prune_embedding_cache

        prune_embedding_cache()  # EMBED_CACHE_TTL_DAYS (default 30) since last use
    except Exception:
        logger.warning("Embedding cache prune failed", exc_info=True)
    try:
        from app.core.notifications import notify_expiring_keys

        notify_expiring_keys(within_days=7)  # per-user keys expiring within a week
    except Exception:
        logger.warning("Expiring-key notification failed", exc_info=True)


def _agent_loop():
    while _RUNNING:
        _agent_tick()
        for _ in range(_AGENT_INTERVAL):
            if not _RUNNING:
                break
            time.sleep(1)


def start_agent():
    """Start the reinforcement agent in a daemon thread."""
    global _RUNNING, _THREAD
    if _RUNNING:
        return
    _RUNNING = True
    _THREAD = threading.Thread(target=_agent_loop, daemon=True, name="reinforcement-agent")
    _THREAD.start()
    logger.info("Reinforcement agent started (interval=%ds)", _AGENT_INTERVAL)


def stop_agent():
    global _RUNNING
    _RUNNING = False
    if _THREAD:
        _THREAD.join(timeout=10)
