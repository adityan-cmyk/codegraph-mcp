from app.core.config import settings
from app.core.database.postgres import get_postgres_index_metadata_repository
from app.core.repositories.in_memory_index_control_repository import InMemoryIndexControlRepository
from app.core.repositories.in_memory_index_metadata_repository import InMemoryIndexMetadataRepository
from app.core.repositories.index_control_repository import IndexControlRepository
from app.core.repositories.index_metadata_repository import IndexMetadataRepository


def _build_index_metadata_repository() -> IndexMetadataRepository:
    if settings.index_metadata_backend == "postgres":
        return get_postgres_index_metadata_repository()
    return InMemoryIndexMetadataRepository()


def _build_index_control_repository() -> IndexControlRepository:
    """Active-build pointer, heartbeats, job queue. Same backend selector as
    the snapshot store: the pointer lives next to the snapshots it names.
    Postgres schema is created lazily on first use (no I/O at import)."""
    if settings.index_metadata_backend == "postgres":
        from app.core.repositories.postgres_index_control_repository import PostgresIndexControlRepository

        return PostgresIndexControlRepository(settings.postgres_dsn)
    return InMemoryIndexControlRepository()


index_metadata_store = _build_index_metadata_repository()
index_control_store = _build_index_control_repository()
