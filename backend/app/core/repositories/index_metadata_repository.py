from abc import ABC, abstractmethod

from app.schemas.codebase import CodeChunk, GraphEdge, IndexSnapshot


class IndexMetadataRepository(ABC):
    @abstractmethod
    def reset(self) -> None:
        raise NotImplementedError

    @abstractmethod
    def replace_snapshot(self, snapshot: IndexSnapshot) -> None:
        raise NotImplementedError

    @abstractmethod
    def load_snapshot(self) -> IndexSnapshot | None:
        raise NotImplementedError

    def update_incremental(
        self,
        modified_chunks: list[CodeChunk],
        removed_symbols: list[tuple[str, str]],
        modified_edges: list[GraphEdge],
        removed_edge_keys: list[tuple[str, str]],
        last_indexed_commit: str = "",
        symbol_set_hash: str = "",
    ) -> None:
        raise NotImplementedError

    def update_last_indexed_commit(self, commit: str) -> None:
        """Move the active snapshot's commit pointer without rewriting it."""
        raise NotImplementedError

    # Durable serving pointers (active Weaviate collection, ...). Backends
    # without persistence return None and callers fall back to heuristics.
    def get_meta(self, key: str) -> str | None:
        return None

    def set_meta(self, key: str, value: str) -> None:
        return None
