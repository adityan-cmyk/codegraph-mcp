"""Active-build pointer: publish (writer) and startup resolution (everyone)."""

import logging
from datetime import datetime

from app.core.repositories.index_control_repository import ActiveBuildPointer

logger = logging.getLogger(__name__)

# A mirror (Neo4j marker / index_meta_kv row) must be newer than the pointer
# by more than this to win — absorbs clock skew between containers.
_MIRROR_SKEW_SECONDS = 2.0


def _store():
    from app.core.index_store import index_control_store

    return index_control_store


def read_pointer_safe(store=None) -> ActiveBuildPointer | None:
    try:
        return (store or _store()).read_pointer()
    except Exception:
        logger.warning("Could not read the active-build pointer — falling back to mirrors", exc_info=True)
        return None


def choose_startup_value(pointer_value, pointer_updated_at: datetime | None,
                         mirror_value, mirror_updated_at: datetime | None, *, what: str):
    """Pointer first; the mirror wins only when it disagrees AND was written
    clearly later — i.e. an image that predates the pointer (auto-deploy
    rollback to last-good) moved the mirror and left the pointer stale."""
    if pointer_value is None:
        return mirror_value
    if mirror_value is None or mirror_value == pointer_value:
        return pointer_value
    if pointer_updated_at is not None and mirror_updated_at is not None:
        if mirror_updated_at.timestamp() > pointer_updated_at.timestamp() + _MIRROR_SKEW_SECONDS:
            logger.warning(
                "Active-build pointer says %s=%s but the newer mirror says %s — using the mirror "
                "(an image without the pointer swapped last); the next swap rewrites the pointer",
                what, pointer_value, mirror_value,
            )
            return mirror_value
    logger.warning("Active-build pointer %s=%s disagrees with mirror %s — pointer wins", what, pointer_value, mirror_value)
    return pointer_value


def local_pointer(build_id: str | None = None, updated_by: str | None = None,
                  snapshot_id: str | None = None) -> ActiveBuildPointer:
    """The pointer describing what THIS (writer) process is serving.
    `snapshot_id` overrides the active snapshot — a promotion names the
    candidate it is activating in the same transaction."""
    from app.core.index_store import index_metadata_store
    from app.rag.retrieval.graph import graph_index
    from app.rag.retrieval.semantic import semantic_index

    getter = getattr(semantic_index, "get_active_collection_name", None)
    if snapshot_id is None:
        try:
            snapshot_id = index_metadata_store.get_active_snapshot_id()
        except Exception:
            logger.warning("Could not read the active snapshot id", exc_info=True)
            snapshot_id = None
    if updated_by is None:
        from app.indexer.role import process_id, process_role

        updated_by = f"{process_role()}@{process_id()}"
    return ActiveBuildPointer(
        build_id=build_id,
        neo4j_gen=graph_index.serving_gen(),
        weaviate_collection=getter() if getter else None,
        snapshot_id=snapshot_id,
        updated_by=updated_by,
    )


def _active_build_id() -> str | None:
    try:
        from app.rag.reinforcement import build_registry

        active = build_registry.get_active_build()
        return active["build_id"] if active else None
    except Exception:
        return None


def publish_active_pointer(build_id: str | None = None, *, store=None) -> ActiveBuildPointer | None:
    """Write the pointer from this writer process's serving state. Never
    raises — the mirrors were already written by the swap itself, and a
    follower that misses one update catches up on the next write."""
    from app.indexer.role import is_index_writer

    if not is_index_writer():
        logger.error("publish_active_pointer called in a non-writer process — ignored")
        return None
    try:
        pointer = local_pointer(build_id or _active_build_id())
        written = (store or _store()).write_pointer(pointer)
        logger.info(
            "Active-build pointer -> build=%s gen=%s collection=%s (v%s)",
            written.build_id, written.neo4j_gen, written.weaviate_collection, written.version,
        )
        return written
    except Exception:
        logger.error("Failed to write the active-build pointer", exc_info=True)
        return None


def _activate_snapshot_safe(snapshot_id: str | None) -> None:
    if not snapshot_id:
        return
    try:
        from app.core.index_store import index_metadata_store

        if not index_metadata_store.activate_snapshot(snapshot_id):
            logger.error("Candidate snapshot %s not found — the active snapshot was NOT switched", snapshot_id)
    except Exception:
        logger.error("Failed to activate snapshot %s", snapshot_id, exc_info=True)


def complete_build_and_publish(build_id: str | None, *, metadata: dict | None = None, store=None,
                               snapshot_id: str | None = None, **counts) -> ActiveBuildPointer | None:
    """Promotion: build_registry.complete_build + candidate snapshot
    activation + pointer write in ONE Postgres transaction when they live in
    the same database; otherwise (in-memory store, registry unavailable) the
    snapshot is activated and the pointer written on their own.

    `snapshot_id`: the snapshot this build was made from (a full build's
    staged candidate, or the snapshot a replay rebuilt) — it becomes active
    and is recorded on the build row (rollback restores the parent's)."""
    store = store or _store()
    if snapshot_id:
        metadata = {**(metadata or {}), "snapshot_id": snapshot_id}
    if build_id:
        from app.rag.reinforcement import build_registry

        pointer = None
        try:
            if getattr(store, "supports_registry_transaction", False):
                pointer = local_pointer(build_id, snapshot_id=snapshot_id)
                build_registry.complete_build(build_id, pointer=pointer, metadata=metadata,
                                              activate_snapshot_id=snapshot_id, **counts)
                logger.info("Build %s active; pointer -> gen=%s collection=%s snapshot=%s",
                            build_id, pointer.neo4j_gen, pointer.weaviate_collection, pointer.snapshot_id)
                return pointer
            build_registry.complete_build(build_id, metadata=metadata, **counts)
        except Exception:
            logger.warning("Failed to register build completion", exc_info=True)
    _activate_snapshot_safe(snapshot_id)
    return publish_active_pointer(build_id, store=store)
