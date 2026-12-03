from abc import ABC, abstractmethod

from app.schemas.codebase import CodeChunk, GraphEdge, IndexSnapshot


class IndexMetadataRepository(ABC):
    @abstractmethod
    def reset(self) -> None:
        raise NotImplementedError

    @abstractmethod
    def replace_snapshot(self, snapshot: IndexSnapshot) -> None:
        """Stage + activate in one go (tests, tools). Full builds use
        stage_snapshot / activate_snapshot so a failed build never replaces
        the snapshot the serving build was made from."""
        raise NotImplementedError

    @abstractmethod
    def load_snapshot(self, snapshot_id: str | None = None) -> IndexSnapshot | None:
        """The snapshot `snapshot_id` (e.g. the one the active-build pointer
        names) when it exists and is not an unpromoted candidate; otherwise
        the active one; otherwise the latest promoted one."""
        raise NotImplementedError

    # ---- snapshot lifecycle: candidate -> active -> previous ----
    def stage_snapshot(self, snapshot: IndexSnapshot) -> str | None:
        """Persist `snapshot` as a CANDIDATE (not served, not replayed) and
        return its id. Backends without a lifecycle replace in place."""
        self.replace_snapshot(snapshot)
        return self.get_active_snapshot_id()

    def activate_snapshot(self, snapshot_id: str) -> bool:
        """Promote a candidate: it becomes active, the replaced one is kept
        as 'previous' (rollback target), older ones are deleted. Idempotent."""
        return True

    def discard_snapshot(self, snapshot_id: str) -> None:
        """Delete an unpromoted candidate (failed / refused build). Never
        touches the active or previous snapshot."""
        return None

    def has_snapshot(self, snapshot_id: str) -> bool:
        """True when `snapshot_id` exists and is not an unpromoted candidate
        (i.e. load_snapshot(snapshot_id) returns exactly it)."""
        return bool(snapshot_id) and snapshot_id == self.get_active_snapshot_id()

    def restore_previous_snapshot(self, snapshot_id: str | None = None) -> str | None:
        """Rollback: re-activate `snapshot_id` (or the retained previous
        snapshot); the current one is marked rolled_back. Returns the id
        now active, or None when nothing changed."""
        return None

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
        """repo_commits (multi-repo): {repo: commit} merged into the active
        snapshot's per-repo commit map."""
        raise NotImplementedError

    def update_last_indexed_commit(self, commit: str) -> None:
        """Move the active snapshot's commit pointer without rewriting it."""
        raise NotImplementedError

    def update_repo_commit(self, repo: str, commit: str, *, mirror_legacy: bool = False) -> None:
        """Move one repo's commit pointer (multi-repo); mirror_legacy also
        moves last_indexed_commit (which mirrors the first repo)."""
        raise NotImplementedError

    # Durable serving pointers (active Weaviate collection, ...). Backends
    # without persistence return None and callers fall back to heuristics.
    def get_meta(self, key: str) -> str | None:
        return None

    def set_meta(self, key: str, value: str) -> None:
        return None

    def get_active_snapshot_id(self) -> str | None:
        """Id of the active snapshot (recorded in the active-build pointer)."""
        return None

    def get_meta_entry(self, key: str) -> tuple[str, object] | None:
        """(value, updated_at) — updated_at None when the backend has no
        timestamps. Lets startup tell a mirror written AFTER the active-build
        pointer (an older image that only writes mirrors) from a stale one."""
        value = self.get_meta(key)
        return (value, None) if value is not None else None
