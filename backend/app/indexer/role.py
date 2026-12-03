"""Which process may write the indexes.

INDEXER_MODE=embedded: the API process is the writer (historical behavior).
INDEXER_MODE=external: only the `python -m app.indexer` process is; the API
process enqueues jobs and follows the active-build pointer. A side process
swapping gens behind the live server's back emptied every query on
2026-10-19 — this flag is what keeps the API process from ever doing that.
"""

import os
import socket

from app.core.config import settings

_ROLE = "api"


def mark_indexer_process() -> None:
    global _ROLE
    _ROLE = "indexer"


def process_role() -> str:
    return _ROLE


def is_index_writer() -> bool:
    return settings.indexer_mode == "embedded" or _ROLE == "indexer"


def process_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"
