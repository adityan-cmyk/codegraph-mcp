"""Retention vs. serving processes: never delete what a live server reads.

The writer decides WHAT may go (_gens_to_retire keeps N and N-1; Weaviate's
begin_rebuild reuses the previous collection's name). This module decides
WHEN: only once no live API process (heartbeat younger than
INDEX_HEARTBEAT_TTL_SECONDS) reports serving it. Servers move to the new
gen/collection within one pointer poll (~5s) of the swap, and N-1 is kept
anyway, so in practice the wait is zero; it matters when a server is stuck
(Postgres unreachable from it, wedged poller) — then deletion is postponed
up to INDEX_RETIRE_WAIT_SECONDS and, if still served, skipped (the next
build retries). Unknown (heartbeats unreadable) counts as served.
"""

import logging
import time
from collections.abc import Callable, Iterable

from app.core.config import settings

logger = logging.getLogger(__name__)


def served_by_live_servers(store=None, ttl_seconds: int | None = None) -> tuple[set[int], set[str]] | None:
    """(gens, collections) reported by live API processes; None = unknown."""
    if store is None:
        from app.core.index_store import index_control_store as store
    ttl = settings.index_heartbeat_ttl_seconds if ttl_seconds is None else ttl_seconds
    try:
        reports = store.live_reports(ttl)
    except Exception:
        logger.warning("Could not read serving heartbeats", exc_info=True)
        return None
    gens = {r.neo4j_gen for r in reports if r.role == "api" and r.neo4j_gen is not None}
    cols = {r.weaviate_collection for r in reports if r.role == "api" and r.weaviate_collection}
    return gens, cols


def wait_until_unserved(
    *,
    gens: Iterable[int] = (),
    collection: str | None = None,
    store=None,
    max_wait_seconds: float | None = None,
    poll_seconds: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[list[int], bool]:
    """Block until no live server serves any of `gens` / `collection`, or
    the wait expires. Returns (gens safe to delete, collection safe)."""
    wanted = sorted(set(gens))
    if not wanted and not collection:
        return [], True
    max_wait = settings.index_retire_wait_seconds if max_wait_seconds is None else max_wait_seconds
    deadline = clock() + max_wait
    while True:
        served = served_by_live_servers(store)
        if served is None:
            blocked_gens, col_blocked = set(wanted), bool(collection)
        else:
            served_gens, served_cols = served
            blocked_gens = set(wanted) & served_gens
            col_blocked = bool(collection) and collection in served_cols
        if not blocked_gens and not col_blocked:
            return wanted, True
        if clock() >= deadline:
            logger.warning(
                "Retention: still served after %.0fs — keeping gens %s%s (retried by the next build)",
                max_wait, sorted(blocked_gens), f", collection {collection}" if col_blocked else "",
            )
            return [g for g in wanted if g not in blocked_gens], not col_blocked
        logger.info(
            "Retention: waiting for servers to move off gens %s%s",
            sorted(blocked_gens), f" / collection {collection}" if col_blocked else "",
        )
        sleep(poll_seconds)
