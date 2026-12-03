"""One repository's view of a multi-repo graph, in that repo's LOCAL id space.

Diff resolution (diff_parser.resolve_diff_symbols) and the PR overlay derive
modules from repo-relative file paths and compare them with symbol ids —
they work on ids exactly as the extractor produced them. With several repos
the stored ids are ``<repo>//<id>``; this view strips the prefix of the
chosen repo on the way out and adds it on the way in. Ids of OTHER repos
(reachable only through http_route links) keep their prefix, so they can
never be confused with a local id.
"""

from __future__ import annotations

from app.core.repos import REPO_SEP, id_prefix, qualify, split_id
from app.schemas.codebase import GraphNeighborhood


class RepoGraphView:
    def __init__(self, graph, repo: str) -> None:
        self._graph = graph
        self.repo = repo
        self._prefix = id_prefix(repo)

    def _local(self, sid: str) -> str:
        repo, local = split_id(sid)
        return local if repo == self.repo else sid

    def _stored(self, sid: str) -> str:
        return sid if REPO_SEP in sid else qualify(self.repo, sid)

    def search_symbols(self, query: str, limit: int = 20) -> list[dict]:
        if self._prefix:
            rows = self._graph.search_symbols(query, limit=limit, repo_prefix=self._prefix)
        else:
            rows = self._graph.search_symbols(query, limit=limit)
        out = []
        for row in rows:
            local = dict(row)
            local["symbol_id"] = self._local(str(row.get("symbol_id", "")))
            out.append(local)
        return out

    def has_symbol(self, symbol_id: str) -> bool:
        return self._graph.has_symbol(self._stored(symbol_id))

    def get_blast_radius(self, symbol_id: str) -> GraphNeighborhood:
        n = self._graph.get_blast_radius(self._stored(symbol_id))

        def ids(values) -> list[str]:
            return [self._local(v) for v in values]

        def modes(mapping) -> dict[str, list[str]]:
            return {self._local(k): v for k, v in (mapping or {}).items()}

        return GraphNeighborhood(
            symbol_id=self._local(n.symbol_id),
            upstream=ids(n.upstream), downstream=ids(n.downstream),
            used_by=ids(n.used_by), uses=ids(n.uses),
            used_by_modes=modes(n.used_by_modes), uses_modes=modes(n.uses_modes),
            upstream_modes=modes(n.upstream_modes), downstream_modes=modes(n.downstream_modes),
        )

    def __getattr__(self, name):  # anything else: the underlying graph
        return getattr(self._graph, name)


def qualify_resolved(resolved: dict, repo: str) -> dict:
    """resolve_diff_symbols output (local ids) -> stored ids of `repo`."""
    for key in ("changed_symbols", "deleted_symbols", "renamed_symbols"):
        for sym in resolved.get(key) or []:
            if sym.get("symbol_id"):
                sym["symbol_id"] = qualify(repo, sym["symbol_id"])
    return resolved
