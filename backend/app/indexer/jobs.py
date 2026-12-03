"""Index job queue: enqueue (API process) and execute (indexer process)."""

import logging
import time
from collections.abc import Callable

from app.core.config import settings
from app.core.repositories.index_control_repository import IndexJob

logger = logging.getLogger(__name__)


def _store():
    from app.core.index_store import index_control_store

    return index_control_store


def indexer_alive(store=None) -> bool | None:
    """True if a live indexer heartbeat exists; None when unknown."""
    try:
        reports = (store or _store()).live_reports(settings.index_heartbeat_ttl_seconds)
    except Exception:
        logger.warning("Could not read heartbeats", exc_info=True)
        return None
    return any(r.role == "indexer" for r in reports)


def enqueue_index_job(kind: str, args: dict | None = None, *, requested_by: str | None = None,
                      store=None) -> dict:
    """Queue a job for the external indexer. The response says whether an
    indexer is alive — a queue nobody consumes must be visible, not silent."""
    store = store or _store()
    job = store.enqueue_job(kind, args or {}, requested_by=requested_by)
    from app.core import audit
    audit.record("index_job.enqueue", f"job:{job.id}", {"kind": kind, "args": args or {}, "requested_by": requested_by, "deduplicated": job.deduplicated})
    alive = indexer_alive(store)
    if alive is False:
        logger.error("Index job %s (%s) queued but NO live indexer heartbeat — is the indexer service running?",
                     job.id, kind)
    else:
        logger.info("Index job %s (%s) queued%s", job.id, kind, " (deduplicated)" if job.deduplicated else "")
    return {
        "job_id": job.id,
        "kind": job.kind,
        "status": job.status,
        "deduplicated": job.deduplicated,
        "indexer_alive": alive,
        "status_url": f"/api/index/jobs/{job.id}",
    }


def _result_dict(result) -> dict:
    if result is None:
        return {"result": None}
    if hasattr(result, "model_dump"):
        return result.model_dump()
    if isinstance(result, dict):
        return result
    return {"result": str(result)}


def _wait_for_semantic_rebuild(poll: float = 5.0, sleep: Callable[[float], None] = time.sleep) -> None:
    from app.rag.indexing_service import semantic_rebuild_is_in_progress

    while semantic_rebuild_is_in_progress():
        sleep(poll)


def run_job(job: IndexJob) -> dict:
    """Execute one job in THIS (writer) process. Raises on failure."""
    from app.rag import indexing_service

    args = job.args or {}
    if job.kind == "full_rebuild":
        return _result_dict(indexing_service.index_rust_repository(args.get("repository_path")))
    if job.kind == "replay":
        result = indexing_service.replay_indexes_from_storage()
        if result is None:
            raise RuntimeError("No persisted index snapshot was found.")
        return _result_dict(result)
    if job.kind == "semantic_rebuild":
        result = indexing_service.reindex_semantic_only()
        if result is None:
            raise RuntimeError("No persisted index snapshot was found.")
        # the embed runs on a background thread — the job is done when the
        # shadow is committed (or failed), not when it was started
        _wait_for_semantic_rebuild()
        return _result_dict(result)
    if job.kind == "incremental_ingest":
        from app.rag.ingestion.git_ingestor import ingest_incremental

        result = (ingest_incremental(args.get("repository_path"), repo=args["repo"]) if args.get("repo")
                  else ingest_incremental(args.get("repository_path")))
        if isinstance(result, dict) and result.get("status") == "error":
            raise RuntimeError(str(result.get("error")))
        return _result_dict(result)
    if job.kind == "rollback":
        result = indexing_service.rollback_last_build(reason=args.get("reason") or "manual rollback")
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError(str(result["error"]))
        return _result_dict(result)
    if job.kind == "rotate_keys":
        # encryption key rotation (app/security/rotate.py): re-encrypt rows
        # under old key ids, recompute blind indexes, refresh the
        # encrypted_values_by_key gauge
        from app.security.rotate import run_rotation

        result = run_rotation(batch=int(args.get("batch") or 500), dry_run=bool(args.get("dry_run")),
                              report_only=bool(args.get("report_only")))
        if result.get("failed"):
            raise RuntimeError(f"{result['failed']} value(s) could not be decrypted with the current keyring")
        return result
    raise ValueError(f"unknown job kind {job.kind!r}")


def _audit_job(worker: str, job: IndexJob, status: str, error: str | None = None) -> None:
    """index rebuild / replay / rollback / rotate_keys outcomes (indexer process)."""
    from app.core import audit

    details = {"kind": job.kind, "status": status, **({"error": error} if error else {})}
    audit.record(f"index_job.{job.kind}", f"job:{job.id}", details, actor=f"indexer:{worker}")


def process_one(worker: str, store=None, runner: Callable[[IndexJob], dict] = run_job) -> IndexJob | None:
    """Claim and run at most one job. Returns the claimed job (or None)."""
    store = store or _store()
    job = store.claim_job(worker)
    if job is None:
        return None
    logger.info("Index job %s (%s) started: %s", job.id, job.kind, job.args)
    started = time.monotonic()
    try:
        result = runner(job)
    except Exception as exc:
        logger.exception("Index job %s (%s) FAILED", job.id, job.kind)
        store.fail_job(job.id, f"{type(exc).__name__}: {exc}")
        _audit_job(worker, job, "failed", f"{type(exc).__name__}: {exc}"[:500])
        return job
    store.complete_job(job.id, result)
    _audit_job(worker, job, "done")
    logger.info("Index job %s (%s) done in %.0fs", job.id, job.kind, time.monotonic() - started)
    return job
