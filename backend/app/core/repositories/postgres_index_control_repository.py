import json
import logging
import threading

import psycopg
from psycopg.rows import dict_row

from app.core.repositories.index_control_repository import (
    ActiveBuildPointer,
    IndexControlRepository,
    IndexJob,
    ServingReport,
    WriterLock,
    validate_job_kind,
)

logger = logging.getLogger(__name__)

# Session-level advisory lock key held by the one indexer process.
_WRITER_LOCK_SQL = "SELECT pg_try_advisory_lock(hashtext('codegraph_index_writer')) AS ok"

_SCHEMA_SQL = (
    # Singleton row: the CHECK makes a second row impossible.
    """
    CREATE TABLE IF NOT EXISTS active_build (
        singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
        build_id TEXT,
        neo4j_gen INTEGER,
        weaviate_collection TEXT,
        snapshot_id TEXT,
        version BIGINT NOT NULL DEFAULT 0,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_by TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS index_serving_heartbeat (
        process_id TEXT PRIMARY KEY,
        role TEXT NOT NULL,
        indexer_mode TEXT NOT NULL,
        neo4j_gen INTEGER,
        weaviate_collection TEXT,
        pointer_version BIGINT,
        last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS index_jobs (
        id BIGSERIAL PRIMARY KEY,
        kind TEXT NOT NULL,
        args JSONB NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'queued'
            CHECK (status IN ('queued', 'running', 'done', 'failed')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        started_at TIMESTAMPTZ,
        finished_at TIMESTAMPTZ,
        result JSONB,
        error TEXT,
        worker TEXT,
        requested_by TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS index_jobs_queued_idx ON index_jobs(id) WHERE status = 'queued'",
    "CREATE INDEX IF NOT EXISTS index_jobs_running_idx ON index_jobs(kind) WHERE status = 'running'",
)

_UPSERT_POINTER_SQL = """
    INSERT INTO active_build (singleton, build_id, neo4j_gen, weaviate_collection, snapshot_id, version, updated_at, updated_by)
    VALUES (TRUE, %s, %s, %s, %s, 1, NOW(), %s)
    ON CONFLICT (singleton) DO UPDATE SET
        build_id = COALESCE(EXCLUDED.build_id, active_build.build_id),
        neo4j_gen = EXCLUDED.neo4j_gen,
        weaviate_collection = EXCLUDED.weaviate_collection,
        snapshot_id = COALESCE(EXCLUDED.snapshot_id, active_build.snapshot_id),
        version = active_build.version + 1,
        updated_at = NOW(),
        updated_by = EXCLUDED.updated_by
    RETURNING build_id, neo4j_gen, weaviate_collection, snapshot_id, version, updated_at, updated_by
"""


def ensure_control_schema(cursor) -> None:
    cursor.execute("SELECT pg_advisory_xact_lock(hashtext('index_control_schema'))")
    for statement in _SCHEMA_SQL:
        cursor.execute(statement)


def upsert_pointer(cursor, pointer: ActiveBuildPointer) -> ActiveBuildPointer:
    """Write the pointer with the CALLER's cursor — build_registry uses this
    to flip the registry row to active and move the pointer in one txn."""
    cursor.execute(
        _UPSERT_POINTER_SQL,
        (pointer.build_id, pointer.neo4j_gen, pointer.weaviate_collection, pointer.snapshot_id, pointer.updated_by),
    )
    return _pointer_from_row(cursor.fetchone())


def _pointer_from_row(row) -> ActiveBuildPointer | None:
    if not row:
        return None
    return ActiveBuildPointer(
        build_id=row["build_id"],
        neo4j_gen=row["neo4j_gen"],
        weaviate_collection=row["weaviate_collection"],
        snapshot_id=row["snapshot_id"],
        version=int(row["version"] or 0),
        updated_at=row["updated_at"],
        updated_by=row["updated_by"],
    )


def _job_from_row(row, deduplicated: bool = False) -> IndexJob | None:
    if not row:
        return None
    return IndexJob(
        id=int(row["id"]),
        kind=row["kind"],
        args=row["args"] or {},
        status=row["status"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        result=row["result"],
        error=row["error"],
        worker=row["worker"],
        requested_by=row["requested_by"],
        deduplicated=deduplicated,
    )


class _PostgresWriterLock(WriterLock):
    """Session advisory lock on a dedicated connection — released by
    Postgres the moment the connection (i.e. the indexer) dies."""

    def __init__(self, connection: psycopg.Connection) -> None:
        self._connection = connection

    def alive(self) -> bool:
        try:
            with self._connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            return True
        except Exception:
            logger.error("Index writer lock connection lost", exc_info=True)
            return False

    def release(self) -> None:
        try:
            self._connection.close()
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)


class PostgresIndexControlRepository(IndexControlRepository):
    supports_registry_transaction = True

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._schema_lock = threading.Lock()
        self._schema_ready = False

    def _connect(self) -> psycopg.Connection:
        connection = psycopg.connect(self._dsn, row_factory=dict_row)
        if not self._schema_ready:
            with self._schema_lock:
                if not self._schema_ready:
                    with connection.cursor() as cursor:
                        ensure_control_schema(cursor)
                    connection.commit()
                    self._schema_ready = True
        return connection

    # ---- pointer ----
    def read_pointer(self) -> ActiveBuildPointer | None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT build_id, neo4j_gen, weaviate_collection, snapshot_id, version, updated_at, updated_by "
                    "FROM active_build WHERE singleton"
                )
                return _pointer_from_row(cursor.fetchone())

    def write_pointer(self, pointer: ActiveBuildPointer) -> ActiveBuildPointer:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                written = upsert_pointer(cursor, pointer)
            connection.commit()
        return written

    # ---- heartbeats ----
    def report_serving(self, report: ServingReport) -> None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO index_serving_heartbeat
                        (process_id, role, indexer_mode, neo4j_gen, weaviate_collection, pointer_version, last_seen)
                    VALUES (%s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (process_id) DO UPDATE SET
                        role = EXCLUDED.role, indexer_mode = EXCLUDED.indexer_mode,
                        neo4j_gen = EXCLUDED.neo4j_gen, weaviate_collection = EXCLUDED.weaviate_collection,
                        pointer_version = EXCLUDED.pointer_version, last_seen = NOW()
                    """,
                    (report.process_id, report.role, report.indexer_mode, report.neo4j_gen,
                     report.weaviate_collection, report.pointer_version),
                )
                # dead processes' rows: harmless (TTL-filtered) but unbounded
                cursor.execute("DELETE FROM index_serving_heartbeat WHERE last_seen < NOW() - INTERVAL '1 day'")
            connection.commit()

    def live_reports(self, ttl_seconds: int) -> list[ServingReport]:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT * FROM index_serving_heartbeat WHERE last_seen >= NOW() - make_interval(secs => %s)",
                    (float(ttl_seconds),),
                )
                rows = cursor.fetchall()
        return [
            ServingReport(
                process_id=r["process_id"], role=r["role"], indexer_mode=r["indexer_mode"],
                neo4j_gen=r["neo4j_gen"], weaviate_collection=r["weaviate_collection"],
                pointer_version=r["pointer_version"], last_seen=r["last_seen"],
            )
            for r in rows
        ]

    # ---- jobs ----
    def enqueue_job(self, kind: str, args: dict | None = None, requested_by: str | None = None) -> IndexJob:
        validate_job_kind(kind)
        payload = json.dumps(args or {}, sort_keys=True)
        with self._connect() as connection:
            with connection.cursor() as cursor:
                # serialize enqueues so the dedupe check can't race
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext('index_jobs_enqueue'))")
                cursor.execute(
                    "SELECT * FROM index_jobs WHERE status = 'queued' AND kind = %s AND args = %s::jsonb "
                    "ORDER BY id LIMIT 1",
                    (kind, payload),
                )
                existing = cursor.fetchone()
                if existing:
                    return _job_from_row(existing, deduplicated=True)
                cursor.execute(
                    "INSERT INTO index_jobs (kind, args, requested_by) VALUES (%s, %s::jsonb, %s) RETURNING *",
                    (kind, payload, requested_by),
                )
                row = cursor.fetchone()
            connection.commit()
        return _job_from_row(row)

    def claim_job(self, worker: str) -> IndexJob | None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE index_jobs SET status = 'running', started_at = NOW(), worker = %s
                    WHERE id = (
                        SELECT id FROM index_jobs WHERE status = 'queued'
                        ORDER BY id LIMIT 1
                        FOR UPDATE SKIP LOCKED
                    )
                    RETURNING *
                    """,
                    (worker,),
                )
                row = cursor.fetchone()
            connection.commit()
        return _job_from_row(row)

    def _finish(self, job_id: int, status: str, result: dict | None, error: str | None) -> None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE index_jobs SET status = %s, finished_at = NOW(), result = %s::jsonb, error = %s
                    WHERE id = %s AND status = 'running'
                    """,
                    (status, json.dumps(result, default=str) if result is not None else None, error, job_id),
                )
            connection.commit()

    def complete_job(self, job_id: int, result: dict | None = None) -> None:
        self._finish(job_id, "done", result, None)

    def fail_job(self, job_id: int, error: str) -> None:
        self._finish(job_id, "failed", None, error[:2000])

    def get_job(self, job_id: int) -> IndexJob | None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM index_jobs WHERE id = %s", (job_id,))
                return _job_from_row(cursor.fetchone())

    def has_running_job(self, kinds: tuple[str, ...] | None = None) -> bool:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                if kinds:
                    cursor.execute(
                        "SELECT 1 FROM index_jobs WHERE status = 'running' AND kind = ANY(%s) LIMIT 1", (list(kinds),)
                    )
                else:
                    cursor.execute("SELECT 1 FROM index_jobs WHERE status = 'running' LIMIT 1")
                return cursor.fetchone() is not None

    def fail_orphaned_jobs(self, reason: str) -> int:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE index_jobs SET status = 'failed', finished_at = NOW(), error = %s WHERE status = 'running'",
                    (reason,),
                )
                count = cursor.rowcount
            connection.commit()
        return count

    def try_acquire_writer_lock(self) -> WriterLock | None:
        connection = psycopg.connect(self._dsn, row_factory=dict_row, autocommit=True)
        try:
            with connection.cursor() as cursor:
                cursor.execute(_WRITER_LOCK_SQL)
                row = cursor.fetchone()
        except Exception:
            connection.close()
            raise
        if not row or not row["ok"]:
            connection.close()
            return None
        return _PostgresWriterLock(connection)
