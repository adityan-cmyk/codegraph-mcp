from threading import RLock
from uuid import uuid4

from app.core.repositories.index_metadata_repository import IndexMetadataRepository
from app.schemas.codebase import CodeChunk, GraphEdge, IndexSnapshot


class InMemoryIndexMetadataRepository(IndexMetadataRepository):
    """Process-local snapshot store with the same candidate/active/previous
    lifecycle as Postgres: a full build STAGES its snapshot as a candidate;
    promotion activates it (the replaced one is kept as 'previous' for
    rollback, everything older is dropped); a failed build discards it."""

    def __init__(self) -> None:
        self._store: dict[str, IndexSnapshot] = {}
        self._states: dict[str, str] = {}  # candidate | active | previous | rolled_back
        self._order: dict[str, int] = {}
        self._seq = 0
        self._active_id: str | None = None
        self._meta: dict[str, str] = {}
        self._lock = RLock()

    # The active snapshot, as the incremental helpers below read/replace it.
    @property
    def _snapshot(self) -> IndexSnapshot | None:
        return self._store.get(self._active_id) if self._active_id else None

    @_snapshot.setter
    def _snapshot(self, value: IndexSnapshot | None) -> None:
        if value is None:
            return
        if self._active_id is None:
            self._active_id = self._new_id()
            self._states[self._active_id] = "active"
        self._store[self._active_id] = value

    def _new_id(self) -> str:
        self._seq += 1
        sid = uuid4().hex
        self._order[sid] = self._seq
        return sid

    def reset(self) -> None:
        with self._lock:
            self._store.clear()
            self._states.clear()
            self._order.clear()
            self._active_id = None
            self._meta.clear()

    def replace_snapshot(self, snapshot: IndexSnapshot) -> None:
        with self._lock:
            self.activate_snapshot(self.stage_snapshot(snapshot))

    def stage_snapshot(self, snapshot: IndexSnapshot) -> str:
        with self._lock:
            sid = self._new_id()
            self._store[sid] = snapshot
            self._states[sid] = "candidate"
            return sid

    def activate_snapshot(self, snapshot_id: str) -> bool:
        with self._lock:
            if snapshot_id not in self._store:
                return False
            if snapshot_id == self._active_id:
                return True
            previous = self._active_id
            if previous is not None:
                self._states[previous] = "previous"
            self._active_id = snapshot_id
            self._states[snapshot_id] = "active"
            # retention: the new active + the one it replaced (rollback target)
            for sid in list(self._store):
                if sid not in (snapshot_id, previous):
                    self._drop(sid)
            return True

    def discard_snapshot(self, snapshot_id: str) -> None:
        with self._lock:
            if self._states.get(snapshot_id) == "candidate":
                self._drop(snapshot_id)

    def has_snapshot(self, snapshot_id: str) -> bool:
        with self._lock:
            return snapshot_id in self._store and self._states.get(snapshot_id) != "candidate"

    def restore_previous_snapshot(self, snapshot_id: str | None = None) -> str | None:
        with self._lock:
            target = snapshot_id if snapshot_id in self._store and self._states.get(snapshot_id) != "candidate" else None
            if target is None:
                previous = [s for s, st in self._states.items() if st == "previous"]
                target = max(previous, key=lambda s: self._order[s]) if previous else None
            if target is None or target == self._active_id:
                return None
            if self._active_id is not None:
                self._states[self._active_id] = "rolled_back"
            self._active_id = target
            self._states[target] = "active"
            return target

    def _drop(self, sid: str) -> None:
        self._store.pop(sid, None)
        self._states.pop(sid, None)
        self._order.pop(sid, None)

    def snapshot_states(self) -> dict[str, str]:
        with self._lock:
            return dict(self._states)

    def load_snapshot(self, snapshot_id: str | None = None) -> IndexSnapshot | None:
        with self._lock:
            if snapshot_id and snapshot_id in self._store and self._states.get(snapshot_id) != "candidate":
                return self._store[snapshot_id]
            if self._active_id is not None:
                return self._store[self._active_id]
            # no active one: the latest promoted snapshot, never a candidate
            usable = [s for s, st in self._states.items() if st == "previous"]
            return self._store[max(usable, key=lambda s: self._order[s])] if usable else None

    def get_active_snapshot_id(self) -> str | None:
        with self._lock:
            return self._active_id

    def update_incremental(
        self,
        modified_chunks: list[CodeChunk],
        removed_symbols: list[tuple[str, str]],
        modified_edges: list[GraphEdge],
        removed_edge_keys: list[tuple[str, str]],
        last_indexed_commit: str = "",
        symbol_set_hash: str = "",
        repo_commits: dict[str, str] | None = None,
    ) -> None:
        with self._lock:
            if self._snapshot is None:
                return
            # Mirror the Postgres contract: modified rows replace themselves
            # by (symbol_id, file_path) / (source, target, relation)
            # delete-before-insert. removed_edge_keys drop every relation.
            # Append-only here produced duplicate rows on every re-extraction
            # (4 chunks + 3 re-extracted = 7) while Postgres stayed at 5.
            removed_set = set(removed_symbols)
            modified_pairs = {(c.symbol_id, c.file_path) for c in modified_chunks}
            seen: set[tuple[str, str, int]] = set()
            unique_chunks: list[CodeChunk] = []
            for chunk in modified_chunks:
                key = (chunk.symbol_id, chunk.file_path, chunk.start_line)
                if key not in seen:
                    seen.add(key)
                    unique_chunks.append(chunk)
            self._snapshot.chunks = [
                c for c in self._snapshot.chunks
                if (c.symbol_id, c.file_path) not in removed_set
                and (c.symbol_id, c.file_path) not in modified_pairs
            ] + unique_chunks
            removed_edge_set = set(removed_edge_keys)
            # Keyed with relation: a CALLS and a USES edge between the same
            # pair are distinct (deduping on the pair dropped the USES edge).
            modified_edge_keys = {(e.source_symbol_id, e.target_symbol_id, e.relation) for e in modified_edges}
            seen_e: set[tuple[str, str, str]] = set()
            unique_edges: list[GraphEdge] = []
            for edge in modified_edges:
                key = (edge.source_symbol_id, edge.target_symbol_id, edge.relation)
                if key not in seen_e:
                    seen_e.add(key)
                    unique_edges.append(edge)
            self._snapshot.graph_edges = [
                e for e in self._snapshot.graph_edges
                if (e.source_symbol_id, e.target_symbol_id) not in removed_edge_set
                and (e.source_symbol_id, e.target_symbol_id, e.relation) not in modified_edge_keys
            ] + unique_edges
            if last_indexed_commit or symbol_set_hash:
                from datetime import UTC, datetime

                self._snapshot = self._snapshot.model_copy(
                    update={
                        "last_indexed_commit": last_indexed_commit or self._snapshot.last_indexed_commit,
                        "symbol_set_hash": symbol_set_hash or self._snapshot.symbol_set_hash,
                        # incremental writes stamp time too — a frozen
                        # created_at hid mutating updates behind a stale label
                        "created_at": datetime.now(UTC),
                    }
                )
            if repo_commits:
                merged = dict(self._snapshot.repo_commits)
                merged.update({k: v for k, v in repo_commits.items() if v})
                self._snapshot = self._snapshot.model_copy(update={"repo_commits": merged})

    def update_last_indexed_commit(self, commit: str) -> None:
        with self._lock:
            if self._snapshot is None:
                return
            self._snapshot = self._snapshot.model_copy(update={"last_indexed_commit": commit})

    def update_repo_commit(self, repo: str, commit: str, *, mirror_legacy: bool = False) -> None:
        with self._lock:
            if self._snapshot is None:
                return
            update: dict = {"repo_commits": {**self._snapshot.repo_commits, repo: commit}}
            if mirror_legacy:
                update["last_indexed_commit"] = commit
            self._snapshot = self._snapshot.model_copy(update=update)

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            return self._meta.get(key)

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._meta[key] = value
