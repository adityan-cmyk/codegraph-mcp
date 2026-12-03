"""`python -m app.indexer` — the single index-writer process.

Runs (in this order): writer lock, orphaned-job cleanup, pointer seeding,
startup replay/index (INDEX_REPLAY_ON_STARTUP / INDEX_ON_STARTUP), the
reinforcement agent loop, and the index_jobs consumer. Only meaningful with
INDEXER_MODE=external and INDEX_METADATA_BACKEND=postgres (the queue, the
pointer and the heartbeats must be shared with the API process).
"""

import logging
import signal
import subprocess
import sys
import threading
import time

from app.core.config import settings

logger = logging.getLogger("app.indexer")

_LOCK_RETRY_SECONDS = 30
_SPLIT_BRAIN_RETRY_SECONDS = 60


def _preflight() -> int | None:
    if settings.indexer_mode != "external":
        logger.error(
            "Refusing to start: INDEXER_MODE=%s. The indexer only runs with INDEXER_MODE=external "
            "(set it for BOTH the backend and the indexer) — an embedded API is already a writer.",
            settings.indexer_mode,
        )
        return 2
    if settings.index_metadata_backend != "postgres":
        logger.error("Refusing to start: INDEX_METADATA_BACKEND must be postgres (shared job queue + pointer).")
        return 2
    from app.core.scopes import api_shared_tokens

    if settings.environment != "local" and not api_shared_tokens():
        logger.warning("API_AUTH_TOKEN is unset — the API that enqueues jobs accepts unauthenticated requests")
    # Encryption at rest: same fail-closed boot check as the API lifespan —
    # the indexer writes encrypted chunk content and feedback rows.
    from app.security.crypto import EncryptionConfigError, check_boot

    try:
        check_boot()
    except EncryptionConfigError as exc:
        logger.error("%s", exc)
        return 2
    return None


def _acquire_writer_lock(store, stop: threading.Event):
    while not stop.is_set():
        try:
            lock = store.try_acquire_writer_lock()
        except Exception:
            logger.warning("Writer lock attempt failed (Postgres unreachable?) — retrying", exc_info=True)
            lock = None
        if lock is not None:
            logger.info("Index writer lock acquired — this process is the only index writer")
            return lock
        logger.warning("Another indexer holds the writer lock — waiting %ds", _LOCK_RETRY_SECONDS)
        stop.wait(_LOCK_RETRY_SECONDS)
    return None


def _wait_for_no_embedded_writer(store, stop: threading.Event) -> bool:
    """A live API process in embedded mode is ALSO a writer. Concurrent
    rebuilds corrupt each other (2026-10-06) — wait until it is gone."""
    while not stop.is_set():
        try:
            embedded = [
                r.process_id for r in store.live_reports(settings.index_heartbeat_ttl_seconds)
                if r.role == "api" and r.indexer_mode == "embedded"
            ]
        except Exception:
            logger.warning("Could not read heartbeats — retrying", exc_info=True)
            embedded = ["<unknown>"]
        if not embedded:
            return True
        logger.error(
            "Live API process(es) %s run INDEXER_MODE=embedded and are index writers — NOT starting. "
            "Set INDEXER_MODE=external on the backend and restart it.", embedded,
        )
        stop.wait(_SPLIT_BRAIN_RETRY_SECONDS)
    return False


def _repo_dirs() -> list[str]:
    """Checkouts to index: every CODEGRAPH_REPOS path, else CODEBASE_ROOT_PATH."""
    from app.core.repos import configured_repos, is_multi_repo

    if is_multi_repo():
        return [r.path for r in configured_repos() if r.path]
    return [settings.codebase_root_path] if settings.codebase_root_path else []


def _git_safe_directory() -> None:
    for repo_dir in _repo_dirs():
        try:
            # fixed argv, shell=False (same call as app/main.py)
            subprocess.run(  # noqa: S603
                ["git", "config", "--global", "--add", "safe.directory", repo_dir],  # noqa: S607
                capture_output=True, check=False, timeout=5,
            )
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)


def _startup_index() -> None:
    from app.rag.indexing_service import index_rust_repository, replay_indexes_from_storage

    try:
        if settings.index_on_startup and _repo_dirs():
            logger.info("Auto-indexing repository on startup: %s", ", ".join(_repo_dirs()))
            index_rust_repository(None)
        elif settings.index_replay_on_startup:
            logger.info("Replaying indexes from storage on startup (INDEX_REPLAY_ON_STARTUP)")
            replay_indexes_from_storage()
    except Exception:
        logger.exception("Startup index/replay failed — continuing with the job loop")


def main() -> int:
    from app.core.structured_logging import setup_structured_logging

    setup_structured_logging()
    code = _preflight()
    if code is not None:
        return code

    from app.indexer.role import mark_indexer_process, process_id

    mark_indexer_process()
    from app.core.index_store import index_control_store as store
    from app.indexer import jobs
    from app.indexer.follower import PointerFollower
    from app.indexer.pointer import publish_active_pointer, read_pointer_safe

    stop = threading.Event()

    def _on_signal(signum, _frame):
        logger.warning("Signal %s — stopping after the current job", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    # heartbeat first (role=indexer): the API reports indexer_alive from it
    heartbeat = PointerFollower(role="indexer", mode="external")
    heartbeat.start()

    lock = _acquire_writer_lock(store, stop)
    if lock is None:
        return 0
    try:
        if not _wait_for_no_embedded_writer(store, stop):
            return 0
        orphans = store.fail_orphaned_jobs("indexer restarted while the job was running")
        if orphans:
            logger.warning("Marked %d orphaned running job(s) failed", orphans)
        _git_safe_directory()

        if read_pointer_safe(store) is None:
            # first external start on a store that never had a pointer:
            # seed it from what the mirrors say is serving
            publish_active_pointer()

        _startup_index()

        try:
            from app.rag.reinforcement.agent import start_agent

            start_agent()
        except Exception:
            logger.warning("Failed to start reinforcement agent", exc_info=True)

        worker = process_id()
        logger.info("Indexer job loop started (worker %s)", worker)
        while not stop.is_set():
            if not lock.alive():
                logger.error("Writer lock lost — exiting so the supervisor restarts a clean indexer")
                return 3
            try:
                job = jobs.process_one(worker, store)
            except Exception:
                logger.warning("Job queue unavailable — retrying", exc_info=True)
                job = None
            if job is None:
                stop.wait(max(0.5, settings.indexer_job_poll_seconds))
        return 0
    finally:
        try:
            from app.rag.reinforcement.agent import stop_agent

            stop_agent()
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)
        heartbeat.stop()
        lock.release()
        # let in-flight daemon cleanup threads log before exit
        time.sleep(0.1)


if __name__ == "__main__":
    sys.exit(main())
