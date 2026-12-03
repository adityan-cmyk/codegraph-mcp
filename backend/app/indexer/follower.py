"""API-process side of the control plane: follow the active-build pointer
and heartbeat what this process serves.

External mode: every INDEX_POINTER_POLL_SECONDS the API re-reads the
singleton active_build row (one indexed SELECT) and, when the indexer moved
it, rebinds its graph proxy to the new gen and its Weaviate reads to the new
collection. The follower never writes indexes, mirrors or the pointer — the
indexer never touches API memory. The previous graph backend stays in the
proxy history with its driver open, so queries in flight on the old gen
finish normally; the indexer keeps that gen (N-1) and deletes older ones
only once no heartbeat reports them (app/indexer/retention.py).

Embedded mode: heartbeat only (the indexer refuses to write while a live
embedded API exists — two writers would corrupt each other), plus seeding
the pointer once when it does not exist yet.
"""

import logging
import threading

from app.core.config import settings
from app.core.repositories.index_control_repository import ServingReport

logger = logging.getLogger(__name__)


class PointerFollower:
    def __init__(self, *, store=None, graph_proxy=None, semantic=None, build_graph=None,
                 mode: str | None = None, role: str = "api", process_id: str | None = None) -> None:
        if store is None:
            from app.core.index_store import index_control_store as store
        if graph_proxy is None:
            from app.rag.retrieval.graph import graph_index as graph_proxy
        if semantic is None:
            from app.rag.retrieval.semantic import semantic_index as semantic
        if build_graph is None:
            from app.rag.retrieval.graph import _build_graph_index as build_graph
        if process_id is None:
            from app.indexer.role import process_id as _pid

            process_id = _pid()
        self._store = store
        self._graph = graph_proxy
        self._semantic = semantic
        self._build_graph = build_graph
        self._mode = mode or settings.indexer_mode
        self._role = role
        self._process_id = process_id
        self._last_version: int | None = None
        self._seeded = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- one iteration (unit-tested) ----

    def _serving_gen(self):
        try:
            return self._graph.serving_gen()
        except Exception:
            logger.debug("serving gen unavailable", exc_info=True)
            return None

    def _serving_collection(self):
        getter = getattr(self._semantic, "get_active_collection_name", None)
        return getter() if getter else None

    def _rebind_graph(self, gen: int) -> bool:
        backend = self._build_graph(gen=gen)
        try:
            nodes = backend.get_stats().get("graph_nodes", 0)
        except Exception:
            logger.warning("Pointer gen %s: stats probe failed — not rebinding", gen, exc_info=True)
            nodes = 0
        if not nodes:
            logger.error("Active-build pointer names gen %s but it has no nodes — keeping the current gen", gen)
            if hasattr(backend, "close"):
                backend.close()
            return False
        # swap, not restore: the previous backend stays open in history so
        # queries already running on it complete
        self._graph.swap(backend)
        return True

    def sync_once(self) -> dict:
        changes: dict = {}
        try:
            pointer = self._store.read_pointer()
        except Exception:
            logger.warning("Active-build pointer read failed — keeping current binding", exc_info=True)
            pointer = None

        # Only an API process follows. The indexer is the writer: its local
        # state IS the pointer's source, and "following" between its own swap
        # and its pointer write would rebind it back to the old gen.
        follows = self._role == "api"

        if follows and pointer is None and not self._seeded and self._mode == "embedded":
            # first start of a store that predates the pointer: the writer
            # (this process, embedded) seeds it from what it serves
            from app.indexer.pointer import publish_active_pointer

            self._seeded = True
            pointer = publish_active_pointer()
            if pointer is not None:
                changes["seeded"] = True

        if follows and pointer is not None and self._mode == "external":
            current_gen = self._serving_gen()
            if pointer.neo4j_gen is not None and pointer.neo4j_gen != current_gen:
                try:
                    if self._rebind_graph(pointer.neo4j_gen):
                        changes["neo4j_gen"] = (current_gen, pointer.neo4j_gen)
                except Exception:
                    logger.error("Rebinding graph to gen %s failed", pointer.neo4j_gen, exc_info=True)
            follow = getattr(self._semantic, "follow_collection", None)
            current_col = self._serving_collection()
            if follow and pointer.weaviate_collection and pointer.weaviate_collection != current_col:
                try:
                    if follow(pointer.weaviate_collection):
                        changes["weaviate_collection"] = (current_col, pointer.weaviate_collection)
                except Exception:
                    logger.error("Following collection %s failed", pointer.weaviate_collection, exc_info=True)
            if self._last_version is not None and pointer.version != self._last_version:
                changes.setdefault("version", (self._last_version, pointer.version))
            if changes:
                logger.warning("Followed active-build pointer v%s (build %s): %s", pointer.version, pointer.build_id, changes)
                try:
                    from app.core.query_cache import invalidate_tags

                    invalidate_tags("graph")
                except Exception:
                    logger.debug("non-fatal error swallowed", exc_info=True)
        if pointer is not None:
            self._last_version = pointer.version

        try:
            self._store.report_serving(ServingReport(
                process_id=self._process_id,
                role=self._role,
                indexer_mode=self._mode,
                neo4j_gen=self._serving_gen(),
                weaviate_collection=self._serving_collection(),
                pointer_version=pointer.version if pointer is not None else None,
            ))
        except Exception:
            logger.warning("Serving heartbeat failed", exc_info=True)
        return changes

    # ---- thread ----

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.sync_once()
            except Exception:
                logger.warning("Pointer follower iteration failed", exc_info=True)
            self._stop.wait(max(1.0, settings.index_pointer_poll_seconds))

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, daemon=True, name=f"pointer-follower-{self._role}")
        self._thread.start()
        logger.info("Active-build pointer follower started (mode=%s, role=%s, every %.0fs)",
                    self._mode, self._role, settings.index_pointer_poll_seconds)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)


_FOLLOWER: PointerFollower | None = None


def start_follower(role: str = "api") -> PointerFollower:
    global _FOLLOWER
    if _FOLLOWER is None:
        _FOLLOWER = PointerFollower(role=role)
    _FOLLOWER.start()
    return _FOLLOWER
