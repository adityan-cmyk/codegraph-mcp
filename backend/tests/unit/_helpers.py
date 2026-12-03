"""Shared helpers for the unit test modules (not a conftest: the isolation
guard in conftest.py stays untouched)."""


def _REBUILD_MUTEX_LOCKED() -> bool:
    from app.rag import indexing_service

    return indexing_service._REBUILD_MUTEX.locked()
