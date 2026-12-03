"""Index control plane: the active-build pointer, serving heartbeats, the
index job queue and the single-writer lock.

The pointer is the ONE source of truth for what is serving: build_id, Neo4j
gen, Weaviate collection and snapshot, written in one statement at swap /
rollback time by the (single) index writer. Serving processes follow it;
they never write it. The Neo4j (:IndexMeta) marker and the index_meta_kv
collection row are kept as mirrors/fallbacks for stores predating the
pointer (and for a downgrade to an image that does not write it).

Heartbeats let the writer's retention see what every live server is
actually serving, so it never deletes a gen/collection a lagging server is
still reading (see docs/operations.md "Indexer process").
"""

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime

JOB_KINDS = ("full_rebuild", "semantic_rebuild", "incremental_ingest", "replay", "rollback", "rotate_keys")
JOB_STATUSES = ("queued", "running", "done", "failed")


@dataclass(frozen=True)
class ActiveBuildPointer:
    build_id: str | None = None
    neo4j_gen: int | None = None
    weaviate_collection: str | None = None
    snapshot_id: str | None = None
    # bumped on every write — a pointer rewrite with the same gen/collection
    # (incremental ingest, semantic-only build) still tells followers that
    # the serving data changed
    version: int = 0
    updated_at: datetime | None = None
    updated_by: str | None = None


@dataclass(frozen=True)
class ServingReport:
    process_id: str
    role: str  # "api" | "indexer"
    indexer_mode: str
    neo4j_gen: int | None = None
    weaviate_collection: str | None = None
    pointer_version: int | None = None
    last_seen: datetime | None = None


@dataclass
class IndexJob:
    id: int
    kind: str
    args: dict = field(default_factory=dict)
    status: str = "queued"
    created_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: dict | None = None
    error: str | None = None
    worker: str | None = None
    requested_by: str | None = None
    deduplicated: bool = False

    def to_dict(self) -> dict:
        out = asdict(self)
        for key in ("created_at", "started_at", "finished_at"):
            if out[key] is not None:
                out[key] = out[key].isoformat()
        return out


class WriterLock(ABC):
    """Held for the whole life of the indexer process."""

    @abstractmethod
    def alive(self) -> bool:
        raise NotImplementedError

    @abstractmethod
    def release(self) -> None:
        raise NotImplementedError


class IndexControlRepository(ABC):
    # True when build_registry can write the pointer inside its own
    # Postgres transaction (complete_build) — same database, same txn.
    supports_registry_transaction = False

    # ---- active-build pointer ----
    @abstractmethod
    def read_pointer(self) -> ActiveBuildPointer | None:
        raise NotImplementedError

    @abstractmethod
    def write_pointer(self, pointer: ActiveBuildPointer) -> ActiveBuildPointer:
        """Upsert the singleton row in one statement. A None build_id /
        snapshot_id keeps the stored value; version is bumped."""
        raise NotImplementedError

    # ---- serving heartbeats ----
    @abstractmethod
    def report_serving(self, report: ServingReport) -> None:
        raise NotImplementedError

    @abstractmethod
    def live_reports(self, ttl_seconds: int) -> list[ServingReport]:
        raise NotImplementedError

    # ---- job queue ----
    @abstractmethod
    def enqueue_job(self, kind: str, args: dict | None = None, requested_by: str | None = None) -> IndexJob:
        """Queue a job. An identical job (kind + args) still QUEUED is
        returned instead of a duplicate (deduplicated=True)."""
        raise NotImplementedError

    @abstractmethod
    def claim_job(self, worker: str) -> IndexJob | None:
        """Atomically move the oldest queued job to running (SKIP LOCKED)."""
        raise NotImplementedError

    @abstractmethod
    def complete_job(self, job_id: int, result: dict | None = None) -> None:
        raise NotImplementedError

    @abstractmethod
    def fail_job(self, job_id: int, error: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def get_job(self, job_id: int) -> IndexJob | None:
        raise NotImplementedError

    @abstractmethod
    def has_running_job(self, kinds: tuple[str, ...] | None = None) -> bool:
        raise NotImplementedError

    @abstractmethod
    def fail_orphaned_jobs(self, reason: str) -> int:
        """Mark every 'running' job failed. Called by the indexer right after
        it takes the writer lock: nobody else can be running them, so they
        are leftovers of a crashed indexer. Never auto-retried — a full
        rebuild that died halfway is re-requested deliberately."""
        raise NotImplementedError

    # ---- single writer ----
    @abstractmethod
    def try_acquire_writer_lock(self) -> WriterLock | None:
        raise NotImplementedError


def validate_job_kind(kind: str) -> None:
    if kind not in JOB_KINDS:
        raise ValueError(f"unknown index job kind {kind!r} (expected one of {', '.join(JOB_KINDS)})")
