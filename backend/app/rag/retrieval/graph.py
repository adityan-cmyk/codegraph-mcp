import threading

from app.core.config import settings
from app.schemas.codebase import GraphNeighborhood


class InMemoryGraphIndex:
    def __init__(self) -> None:
        self._upstream: dict[str, set[str]] = {}
        self._downstream: dict[str, set[str]] = {}
        self._used_by: dict[str, set[str]] = {}
        self._uses: dict[str, set[str]] = {}
        self._metadata: dict[str, dict] = {}
        # provenance of a symbol's outgoing edges: "scip" (type-resolved via
        # rust-analyzer) or "regex" (extractor-guessed). Per-source, because
        # SCIP refinement replaces a covered symbol's edges wholesale.
        self._edge_source: dict[str, str] = {}
        # usage modes on CALLS edges, keyed (caller, callee) — only edges
        # that carry modes (http_route links, ...)
        self._call_modes: dict[tuple[str, str], list[str]] = {}

    def reset(self) -> None:
        self._call_modes.clear()
        self._upstream.clear()
        self._downstream.clear()
        self._used_by.clear()
        self._uses.clear()
        self._metadata.clear()
        self._edge_source.clear()

    def reset_documents(self) -> None:
        self.reset()

    def remove_symbols(self, symbol_ids: list[str]) -> None:
        """Delete symbols and every edge touching them.

        Incremental updates used to upsert only — symbols deleted from source
        lingered in the graph forever (lookup_txn_for_advice et al. survived
        every sync while get_index_meta claimed the index was current).
        """
        if not symbol_ids:
            return
        gone = set(symbol_ids)
        for sid in gone:
            self._downstream.pop(sid, None)
            self._uses.pop(sid, None)
            self._upstream.pop(sid, None)
            self._used_by.pop(sid, None)
            self._metadata.pop(sid, None)
            self._edge_source.pop(sid, None)
        for key in [k for k in self._call_modes if k[0] in gone or k[1] in gone]:
            del self._call_modes[key]
        for targets in self._downstream.values():
            targets -= gone
        for targets in self._uses.values():
            targets -= gone
        for sources in self._upstream.values():
            sources -= gone
        for sources in self._used_by.values():
            sources -= gone

    def get_symbol_ids(self) -> set[str]:
        # Metadata-bearing symbols only — bare edge-target nodes (MERGE
        # scaffolding for unresolved callees) would poison the hash.
        return set(self._metadata)

    def upsert_symbol(self, symbol_id: str, *, calls: list[str] | None = None, called_by: list[str] | None = None, uses: list[str] | None = None, used_by: list[str] | None = None, uses_with_modes: list[tuple[str, list[str]]] | None = None, metadata: dict | None = None, edge_source: str = "regex", call_modes: dict[str, list[str]] | None = None) -> None:
        self._downstream.setdefault(symbol_id, set()).update(calls or [])
        for target in calls or []:
            modes = (call_modes or {}).get(target)
            if modes:
                self._call_modes[(symbol_id, target)] = list(modes)
        # Mirror CALLS into the callee's upstream, same as USES below —
        # Neo4j derives both directions from the stored edge.
        for target in calls or []:
            self._upstream.setdefault(target, set()).add(symbol_id)
        self._upstream.setdefault(symbol_id, set()).update(called_by or [])
        if uses_with_modes:
            for target, _modes in uses_with_modes:
                self._uses.setdefault(symbol_id, set()).add(target)
                self._used_by.setdefault(target, set()).add(symbol_id)
        else:
            self._uses.setdefault(symbol_id, set()).update(uses or [])
            for target in uses or []:
                self._used_by.setdefault(target, set()).add(symbol_id)
        self._used_by.setdefault(symbol_id, set()).update(used_by or [])
        if metadata:
            self._metadata[symbol_id] = metadata
        if edge_source:
            self._edge_source[symbol_id] = edge_source

    def get_edge_provenance(self, symbol_id: str) -> dict[str, str]:
        """{neighbor_id: "scip"|"regex"} for every 1-hop edge touching the symbol.

        An edge's provenance is the source symbol's extractor — SCIP refinement
        replaces a covered source's outgoing edges wholesale, so per-source is
        exact. Inbound edges carry the CALLER's provenance.
        """
        out: dict[str, str] = {}
        own = self._edge_source.get(symbol_id, "regex")
        for target in self._downstream.get(symbol_id, set()) | self._uses.get(symbol_id, set()):
            out[target] = own
        for caller in self._upstream.get(symbol_id, set()) | self._used_by.get(symbol_id, set()):
            out[caller] = self._edge_source.get(caller, "regex")
        return out

    def get_blast_radius(self, symbol_id: str) -> GraphNeighborhood:
        upstream = sorted(self._upstream.get(symbol_id, set()))
        downstream = sorted(self._downstream.get(symbol_id, set()))
        return GraphNeighborhood(
            symbol_id=symbol_id,
            upstream=upstream,
            downstream=downstream,
            used_by=sorted(self._used_by.get(symbol_id, set())),
            uses=sorted(self._uses.get(symbol_id, set())),
            upstream_modes={c: list(self._call_modes[(c, symbol_id)]) for c in upstream
                            if (c, symbol_id) in self._call_modes},
            downstream_modes={t: list(self._call_modes[(symbol_id, t)]) for t in downstream
                              if (symbol_id, t) in self._call_modes},
        )

    def get_neighbors(self, symbol_id: str, depth: int = 1) -> GraphNeighborhood:
        return self.get_blast_radius(symbol_id)

    def get_tests_for(self, symbol_id: str) -> list[dict[str, object]]:
        """Upstream callers + type-referencers flagged is_test in metadata."""
        out: list[dict[str, object]] = []
        seen: set[str] = set()
        for relation, sources in (("calls", self._upstream.get(symbol_id, set())),
                                   ("type_reference", self._used_by.get(symbol_id, set()))):
            for sid in sorted(sources):
                if sid in seen:
                    continue
                meta = self._metadata.get(sid, {})
                if not meta.get("is_test"):
                    continue
                seen.add(sid)
                out.append({
                    "symbol_id": sid,
                    "relation": relation,
                    "file_path": meta.get("file_path", ""),
                    "start_line": meta.get("start_line", 0),
                    "end_line": meta.get("end_line", 0),
                })
        return out

    def get_test_symbol_ids(self) -> set[str]:
        return {sid for sid, meta in self._metadata.items() if meta.get("is_test")}

    def get_symbol_degrees(self) -> dict[str, int]:
        """Total edge degree per symbol — one bulk query for hotspot ranking."""
        degrees: dict[str, int] = {}
        for source, targets in self._downstream.items():
            degrees[source] = degrees.get(source, 0) + len(targets)
        for source, targets in self._uses.items():
            degrees[source] = degrees.get(source, 0) + len(targets)
        for source, targets in self._upstream.items():
            degrees[source] = degrees.get(source, 0) + len(targets)
        for source, targets in self._used_by.items():
            degrees[source] = degrees.get(source, 0) + len(targets)
        return degrees

    def get_test_caller_counts(self) -> dict[str, int]:
        """Test-caller count per production symbol — bulk coverage map."""
        tests = self.get_test_symbol_ids()
        counts: dict[str, int] = {}
        for target, sources in self._upstream.items():
            n = len(sources & tests)
            if n:
                counts[target] = n
        return counts

    def get_module_edges(self) -> list[tuple[str, str]]:
        pairs: set[tuple[str, str]] = set()
        for source, targets in self._downstream.items():
            for t in targets:
                s, d = "::".join(source.split("::")[:-1]), "::".join(t.split("::")[:-1])
                if s and d and s != d:
                    pairs.add((s, d))
        for source, targets in self._uses.items():
            for t in targets:
                s, d = "::".join(source.split("::")[:-1]), "::".join(t.split("::")[:-1])
                if s and d and s != d:
                    pairs.add((s, d))
        return sorted(pairs)

    def get_stats(self) -> dict[str, int]:
        node_ids = set(self._upstream) | set(self._downstream) | set(self._used_by) | set(self._uses)
        edge_count = (
            sum(len(targets) for targets in self._downstream.values()) +
            sum(len(targets) for targets in self._uses.values())
        )
        real = len(self._metadata)
        return {
            "graph_nodes": len(node_ids),
            "graph_edges": edge_count,
            "real_symbols": real,
            "bare_target_nodes": len(node_ids) - real,
        }

    def has_symbol(self, symbol_id: str) -> bool:
        return symbol_id in self._upstream or symbol_id in self._downstream or symbol_id in self._used_by or symbol_id in self._uses

    def search_symbols(self, query: str, limit: int = 20, repo_prefix: str | None = None) -> list[dict[str, object]]:
        """repo_prefix ("<repo>//", multi-repo only) restricts to one repo."""
        query_lower = query.lower()
        # separator-insensitive secondary match: 'CloseTag' must find
        # 'close_tag' — a plain substring check fails on the underscore
        query_nosep = query_lower.replace("_", "")
        node_ids = set(self._upstream) | set(self._downstream) | set(self._used_by) | set(self._uses)
        results: list[dict[str, object]] = []
        for sid in node_ids:
            if repo_prefix and not sid.startswith(repo_prefix):
                continue
            if query_lower in sid.lower() or (query_nosep and query_nosep in sid.lower().replace("_", "")):
                meta = self._metadata.get(sid, {})
                results.append({
                    "symbol_id": sid,
                    "short_name": sid.split("::")[-1],
                    "kind": meta.get("kind"),
                    "file_path": meta.get("file_path"),
                    "start_line": meta.get("start_line"),
                    "end_line": meta.get("end_line"),
                    "module": meta.get("module"),
                    "has_calls": bool(self._downstream.get(sid)),
                    "has_uses": bool(self._uses.get(sid)),
                    "has_callers": bool(self._upstream.get(sid)),
                    "has_users": bool(self._used_by.get(sid)),
                })
                if len(results) >= limit:
                    break
        return results

    def traverse(self, symbol_id: str, depth: int = 1, exclude: set[str] | None = None) -> list[GraphNeighborhood]:
        if depth < 1:
            raise ValueError("Depth must be at least 1.")

        # Direction-LOCKED cones: upstream walks reverse edges only,
        # downstream forward only — siblings reachable up-then-down are not
        # members of either cone (they used to surface as 'callers' at hop 2).
        visited: set[tuple[str, str]] = {(symbol_id, "up"), (symbol_id, "down")}
        blocked = exclude or set()
        queue: list[tuple[str, int, str]] = [(symbol_id, 0, "up"), (symbol_id, 0, "down")]
        neighborhoods: list[GraphNeighborhood] = []
        emitted: set[str] = set()

        while queue:
            current, current_depth, direction = queue.pop(0)
            if current in blocked and current != symbol_id:
                continue
            if current not in emitted:
                neighborhood = self.get_blast_radius(current)
                neighborhoods.append(neighborhood)
                emitted.add(current)
            if current_depth < depth:
                neighborhood = neighborhood if current in emitted else self.get_blast_radius(current)
                forward = neighborhood.upstream + neighborhood.used_by if direction == "up" else neighborhood.downstream + neighborhood.uses
                for adjacent in forward:
                    if (adjacent, direction) not in visited:
                        visited.add((adjacent, direction))
                        queue.append((adjacent, current_depth + 1, direction))

        return neighborhoods

    def list_gens(self) -> list[int]:
        return []

    def cleanup_gens(self, gens: list[int]) -> None:
        pass

    def set_active_gen(self) -> None:
        pass

    def close(self) -> None:
        pass


# Previous backends kept for rollback. Neo4j retention keeps exactly the
# previous gen (N-1) until the next successful build; backends whose gen is
# retired are pruned (forget_gens) — only in-memory / still-present gens remain.
_HISTORY_LIMIT = 3


class GraphIndexProxy:
    """Thread-safe proxy that delegates to an active graph index backend.
    Supports atomic swap so a rebuild can construct a new graph in the
    background while the old one continues serving queries. Also keeps
    a bounded history of previous backends for rollback.

    The initial backend may be supplied lazily via `factory` — binding at
    import time blocked startup for up to 60s probing Neo4j and pinned the
    proxy to gen 0 forever if the probe failed. A lazy bind that fails is
    retried on the next call instead."""

    def __init__(self, backend=None, factory=None) -> None:
        self._lock = threading.Lock()
        self._init_lock = threading.Lock()
        self._backend = backend
        self._factory = factory
        self._history: list = []  # list of previous backends for rollback

    def swap(self, new_backend, build_id: str | None = None):
        """Atomically replace the active backend. Returns the old backend.
        The old backend is kept in (bounded) history for potential rollback."""
        self._active()  # force the lazy bind so history never holds None
        evicted: list = []
        with self._lock:
            old = self._backend
            self._history.append(old)
            if len(self._history) > _HISTORY_LIMIT:
                evicted = self._history[:-_HISTORY_LIMIT]
                self._history = self._history[-_HISTORY_LIMIT:]
            self._backend = new_backend
        for backend in evicted:
            if backend is not old and hasattr(backend, "close"):
                backend.close()
        return old

    def forget_gens(self, gens) -> list:
        """Drop history entries whose Neo4j gen was deleted — rolling back to
        them would serve an empty graph through a closed driver. Returns the
        removed backends (caller closes them)."""
        doomed = set(gens)
        with self._lock:
            removed = [b for b in self._history if getattr(b, "_gen", None) in doomed]
            self._history = [b for b in self._history if b not in removed]
        return removed

    def can_rollback(self) -> bool:
        with self._lock:
            return bool(self._history)

    def serving_gen(self) -> int | None:
        """Gen of the serving backend (None for in-memory backends)."""
        return getattr(self._active(), "_gen", None)

    def restore(self, backend):
        """Make `backend` the serving one WITHOUT pushing the current backend
        into history — rollback to a retained gen when the in-process history
        is empty (e.g. after a restart). Returns the replaced backend."""
        self._active()
        with self._lock:
            current = self._backend
            self._backend = backend
        return current

    def rollback(self):
        """Rollback to the previous backend. Returns (old, current) or None."""
        with self._lock:
            if not self._history:
                return None
            current = self._backend
            old = self._history.pop()
            self._backend = old
        return old, current

    def _active(self):
        with self._lock:
            backend = self._backend
        if backend is not None:
            return backend
        with self._init_lock:
            with self._lock:
                if self._backend is not None:
                    return self._backend
            built = self._factory()
            with self._lock:
                if self._backend is None:
                    self._backend = built
                return self._backend

    def reset(self) -> None:
        self._active().reset()

    def upsert_symbol(self, *args, **kwargs) -> None:
        self._active().upsert_symbol(*args, **kwargs)

    def remove_symbols(self, symbol_ids: list[str]) -> None:
        self._active().remove_symbols(symbol_ids)

    def get_symbol_ids(self) -> set[str]:
        return self._active().get_symbol_ids()

    def get_blast_radius(self, symbol_id: str) -> GraphNeighborhood:
        return self._active().get_blast_radius(symbol_id)

    def get_edge_provenance(self, symbol_id: str) -> dict[str, str]:
        backend = self._active()
        if hasattr(backend, "get_edge_provenance"):
            return backend.get_edge_provenance(symbol_id)
        return {}

    def get_neighbors(self, symbol_id: str, depth: int = 1) -> GraphNeighborhood:
        try:
            depth = int(depth)
        except (TypeError, ValueError):
            depth = 1
        depth = max(1, min(depth, 5))
        backend = self._active()
        if hasattr(backend, "get_neighbors"):
            return backend.get_neighbors(symbol_id, depth=depth)
        return backend.get_blast_radius(symbol_id)

    def traverse(self, symbol_id: str, depth: int = 2, max_neighborhoods: int = 100, exclude: set[str] | None = None) -> list[GraphNeighborhood]:
        backend = self._active()
        if hasattr(backend, "traverse"):
            try:
                return backend.traverse(symbol_id, depth=depth, max_neighborhoods=max_neighborhoods, exclude=exclude)
            except TypeError:
                return backend.traverse(symbol_id, depth=depth)
        return backend.get_blast_radius(symbol_id)

    def get_tests_for(self, symbol_id: str) -> list[dict[str, object]]:
        backend = self._active()
        if hasattr(backend, "get_tests_for"):
            return backend.get_tests_for(symbol_id)
        return []

    def get_test_symbol_ids(self) -> set[str]:
        backend = self._active()
        if hasattr(backend, "get_test_symbol_ids"):
            return backend.get_test_symbol_ids()
        return set()

    def get_symbol_degrees(self) -> dict[str, int]:
        backend = self._active()
        if hasattr(backend, "get_symbol_degrees"):
            return backend.get_symbol_degrees()
        return {}

    def get_test_caller_counts(self) -> dict[str, int]:
        backend = self._active()
        if hasattr(backend, "get_test_caller_counts"):
            return backend.get_test_caller_counts()
        return {}

    def get_module_edges(self) -> list[tuple[str, str]]:
        backend = self._active()
        if hasattr(backend, "get_module_edges"):
            return backend.get_module_edges()
        return []

    def get_stats(self) -> dict[str, int]:
        return self._active().get_stats()

    def has_symbol(self, symbol_id: str) -> bool:
        return self._active().has_symbol(symbol_id)

    def search_symbols(self, query: str, limit: int = 20, repo_prefix: str | None = None) -> list[dict[str, object]]:
        if repo_prefix:
            return self._active().search_symbols(query, limit=limit, repo_prefix=repo_prefix)
        return self._active().search_symbols(query, limit=limit)

    def close(self) -> None:
        backend = self._active()
        if hasattr(backend, "close"):
            backend.close()


def _build_graph_index(gen: int = 0):
    if settings.graph_index_backend == "neo4j":
        from app.rag.retrieval.neo4j_graph import Neo4jGraphIndex
        return Neo4jGraphIndex(
            uri=settings.neo4j_uri,
            username=settings.neo4j_username,
            password=settings.neo4j_password,
            gen=gen,
        )
    return InMemoryGraphIndex()


def _gen_has_nodes(session, gen) -> bool:
    return session.run("MATCH (n:Symbol {gen: $gen}) RETURN n.id AS id LIMIT 1", gen=gen).single() is not None


def _probe_gens(pointer_gen: int | None = None) -> tuple[int | None, int]:
    """One Neo4j probe: (serving gen or None, max Symbol gen or 0).

    Serving gen = the active-build pointer's gen (Postgres, passed in) when
    it still has nodes, else the (:IndexMeta) marker written at swap time
    (set_active_gen) — unless the marker was written clearly AFTER the
    pointer (an image predating the pointer swapped last). Either is ignored
    when its gen has no nodes left (manual cleanup) so we never bind to
    nothing. Always closes the probe driver — the old probe leaked it on
    failure."""
    from datetime import UTC, datetime

    from app.rag.retrieval.neo4j_graph import Neo4jGraphIndex

    pointer = None
    if pointer_gen is None:
        from app.indexer.pointer import read_pointer_safe

        pointer = read_pointer_safe()
        pointer_gen = pointer.neo4j_gen if pointer else None

    probe = Neo4jGraphIndex(
        uri=settings.neo4j_uri,
        username=settings.neo4j_username,
        password=settings.neo4j_password,
        gen=0,
    )
    try:
        with probe._get_driver().session() as session:
            record = session.run(
                "OPTIONAL MATCH (m:IndexMeta {key: 'graph'}) RETURN m.active_gen AS active_gen, m.updated_at AS updated_at"
            ).single()
            marker = record["active_gen"] if record else None
            marker_at = record["updated_at"] if record else None
            if marker is not None and not _gen_has_nodes(session, marker):
                marker = None
            if pointer_gen is not None and not _gen_has_nodes(session, pointer_gen):
                import logging

                logging.getLogger(__name__).error(
                    "Active-build pointer gen %s has no nodes — falling back to the IndexMeta marker", pointer_gen
                )
                pointer_gen = None
            record = session.run("MATCH (n:Symbol) RETURN max(n.gen) AS max_gen").single()
            max_gen = record["max_gen"] if record and record["max_gen"] is not None else 0
        from app.indexer.pointer import choose_startup_value

        active = choose_startup_value(
            pointer_gen, pointer.updated_at if pointer else None,
            marker, datetime.fromtimestamp(marker_at / 1000, UTC) if isinstance(marker_at, (int, float)) else None,
            what="neo4j_gen",
        )
        return active, max_gen
    finally:
        probe.close()


def _get_gen_state(attempts: int = 30, delay: float = 2.0) -> tuple[int, int]:
    """(serving gen, max existing gen). Raises after `attempts` failures.

    Serving gen = the active-build pointer / persisted marker (see
    _probe_gens); max(gen) only when neither exists (graphs built before the
    marker). Binding to max(gen) after a restart mid-build served a
    half-built generation."""
    if settings.graph_index_backend != "neo4j":
        return 0, 0

    import logging
    import time as _time

    logger = logging.getLogger(__name__)
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            active, max_gen = _probe_gens()
            if active is None:
                if max_gen:
                    logger.warning("No active-build pointer or active-gen marker — falling back to max(gen)=%d", max_gen)
                return max_gen, max_gen
            return active, max(active, max_gen)
        except Exception as exc:
            last_exc = exc
            if attempt < attempts:
                logger.warning(
                    "Neo4j gen probe failed (attempt %d/%d): %s — retrying in %.0fs",
                    attempt, attempts, exc, delay,
                )
                _time.sleep(delay)
    raise RuntimeError(f"Neo4j unreachable after {attempts} attempts: {last_exc}") from last_exc


def _get_current_gen() -> int:
    """The serving generation (see _get_gen_state).

    Retries with backoff — if Neo4j isn't ready and we silently return 0,
    callers act on an empty generation.
    """
    if settings.graph_index_backend != "neo4j":
        return 0
    try:
        return _get_gen_state()[0]
    except RuntimeError as exc:
        import logging

        logging.getLogger(__name__).error("Neo4j gen probe gave up — assuming gen 0. %s", exc)
        from app.core.notifications import send_email
        send_email(
            subject="[codegraph] WARNING — Neo4j gen probe failed",
            body_html=(
                "<div class='warn'>Neo4j was unreachable (30 retries failed) while resolving the "
                "active graph generation; gen 0 was assumed. Last error:</div>"
                f"<code>{exc}</code>"
                "<div class='footer'>Fix: check Neo4j health; docker compose restart backend once healthy</div>"
            ),
        )
        return 0


def _build_startup_graph_index():
    """Lazy initial bind. Short probe; on failure raise so the next graph
    call retries instead of pinning the proxy to an empty gen 0."""
    serving_gen, _max_gen = _get_gen_state(attempts=2, delay=1.0)
    return _build_graph_index(gen=serving_gen)


graph_index = GraphIndexProxy(factory=_build_startup_graph_index)


def get_blast_radius(symbol_id: str) -> dict[str, list[str]]:
    neighborhood = graph_index.get_blast_radius(symbol_id)
    return neighborhood.model_dump()
