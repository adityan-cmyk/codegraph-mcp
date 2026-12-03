import itertools
import json
import threading
from datetime import UTC, datetime, timedelta

from app.core.repositories.index_control_repository import (
    ActiveBuildPointer,
    IndexControlRepository,
    IndexJob,
    ServingReport,
    WriterLock,
    validate_job_kind,
)


class _InMemoryWriterLock(WriterLock):
    def __init__(self, owner: "InMemoryIndexControlRepository") -> None:
        self._owner = owner
        self._held = True

    def alive(self) -> bool:
        return self._held

    def release(self) -> None:
        if self._held:
            self._held = False
            self._owner._writer_lock.release()


class InMemoryIndexControlRepository(IndexControlRepository):
    """Process-local fake: tests and INDEX_METADATA_BACKEND=memory. Nothing
    is shared between processes, so an external indexer needs Postgres."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._writer_lock = threading.Lock()
        self._pointer: ActiveBuildPointer | None = None
        self._reports: dict[str, ServingReport] = {}
        self._jobs: dict[int, IndexJob] = {}
        self._ids = itertools.count(1)

    def reset(self) -> None:
        with self._lock:
            self._pointer = None
            self._reports.clear()
            self._jobs.clear()

    def read_pointer(self) -> ActiveBuildPointer | None:
        with self._lock:
            return self._pointer

    def write_pointer(self, pointer: ActiveBuildPointer) -> ActiveBuildPointer:
        with self._lock:
            prev = self._pointer
            self._pointer = ActiveBuildPointer(
                build_id=pointer.build_id if pointer.build_id is not None else (prev.build_id if prev else None),
                neo4j_gen=pointer.neo4j_gen,
                weaviate_collection=pointer.weaviate_collection,
                snapshot_id=pointer.snapshot_id if pointer.snapshot_id is not None else (prev.snapshot_id if prev else None),
                version=(prev.version if prev else 0) + 1,
                updated_at=datetime.now(UTC),
                updated_by=pointer.updated_by,
            )
            return self._pointer

    def report_serving(self, report: ServingReport) -> None:
        with self._lock:
            self._reports[report.process_id] = ServingReport(
                **{**report.__dict__, "last_seen": report.last_seen or datetime.now(UTC)}
            )

    def live_reports(self, ttl_seconds: int) -> list[ServingReport]:
        cutoff = datetime.now(UTC) - timedelta(seconds=ttl_seconds)
        with self._lock:
            return [r for r in self._reports.values() if r.last_seen and r.last_seen >= cutoff]

    def enqueue_job(self, kind: str, args: dict | None = None, requested_by: str | None = None) -> IndexJob:
        validate_job_kind(kind)
        args = dict(args or {})
        canonical = json.dumps(args, sort_keys=True)
        with self._lock:
            for job in self._jobs.values():
                if job.status == "queued" and job.kind == kind and json.dumps(job.args, sort_keys=True) == canonical:
                    return IndexJob(**{**job.__dict__, "deduplicated": True})
            job = IndexJob(id=next(self._ids), kind=kind, args=args, created_at=datetime.now(UTC),
                           requested_by=requested_by)
            self._jobs[job.id] = job
            return IndexJob(**job.__dict__)

    def claim_job(self, worker: str) -> IndexJob | None:
        with self._lock:
            queued = sorted((j for j in self._jobs.values() if j.status == "queued"), key=lambda j: j.id)
            if not queued:
                return None
            job = queued[0]
            job.status = "running"
            job.started_at = datetime.now(UTC)
            job.worker = worker
            return IndexJob(**job.__dict__)

    def _finish(self, job_id: int, status: str, result: dict | None, error: str | None) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "running":
                return
            job.status = status
            job.finished_at = datetime.now(UTC)
            job.result = result
            job.error = error

    def complete_job(self, job_id: int, result: dict | None = None) -> None:
        self._finish(job_id, "done", result, None)

    def fail_job(self, job_id: int, error: str) -> None:
        self._finish(job_id, "failed", None, error[:2000])

    def get_job(self, job_id: int) -> IndexJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return IndexJob(**job.__dict__) if job else None

    def has_running_job(self, kinds: tuple[str, ...] | None = None) -> bool:
        with self._lock:
            return any(j.status == "running" and (kinds is None or j.kind in kinds) for j in self._jobs.values())

    def fail_orphaned_jobs(self, reason: str) -> int:
        with self._lock:
            orphans = [j for j in self._jobs.values() if j.status == "running"]
            for job in orphans:
                job.status = "failed"
                job.finished_at = datetime.now(UTC)
                job.error = reason
            return len(orphans)

    def try_acquire_writer_lock(self) -> WriterLock | None:
        if not self._writer_lock.acquire(blocking=False):
            return None
        return _InMemoryWriterLock(self)
