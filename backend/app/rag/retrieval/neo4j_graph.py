from neo4j import GraphDatabase

from app.schemas.codebase import GraphNeighborhood


class Neo4jGraphIndex:
    def __init__(self, uri: str = "bolt://localhost:7687", username: str = "neo4j", password: str = "", gen: int = 0) -> None:
        self._uri = uri
        self._username = username
        self._password = password
        self._gen = gen
        self._driver = None

    def _get_driver(self):
        if self._driver is None:
            self._driver = GraphDatabase.driver(
                self._uri,
                auth=(self._username, self._password),
                max_connection_pool_size=50,
                connection_acquisition_timeout=30,
            )
            self._ensure_constraints()
        return self._driver

    def _ensure_constraints(self) -> None:
        if self._driver is None:
            return
        with self._driver.session() as session:
            session.run(
                "CREATE INDEX IF NOT EXISTS FOR (s:Symbol) ON (s.gen)"
            )
            # Composite uniqueness on (id, gen): correctness for MERGE and an
            # index for every id-scoped lookup (blast radius, tests, degrees).
            # Nameless form — the named form rejected by this Neo4j version.
            session.run(
                "CREATE CONSTRAINT IF NOT EXISTS FOR (s:Symbol) REQUIRE (s.id, s.gen) IS UNIQUE"
            )
            session.run(
                "CREATE INDEX IF NOT EXISTS FOR (s:Symbol) ON (s.is_test)"
            )
            # multi-repo: every indexed symbol carries its repository
            session.run(
                "CREATE INDEX IF NOT EXISTS FOR (s:Symbol) ON (s.repo)"
            )

    def reset(self) -> None:
        from app.core.test_guard import refuse_reset_under_pytest
        refuse_reset_under_pytest("Neo4j graph")
        with self._get_driver().session() as session:
            session.run(
                "MATCH (n:Symbol {gen: $gen}) DETACH DELETE n",
                gen=self._gen,
            )

    def list_gens(self) -> list[int]:
        """Every generation that currently has Symbol nodes."""
        with self._get_driver().session() as session:
            result = session.run("MATCH (n:Symbol) RETURN DISTINCT n.gen AS gen")
            return sorted(row["gen"] for row in result if row["gen"] is not None)

    def cleanup_gens(self, gens: list[int]) -> None:
        """Delete exactly the listed generations — never this backend's own.

        The caller snapshots the gen list at swap time (under the rebuild
        mutex). The old `n.gen <> current` form ran after the mutex was
        released and could delete the NEXT build's in-flight nodes. Leaked
        gens from restarts mid-build are still collected: they exist at the
        next swap and land in that build's list."""
        doomed = sorted({int(g) for g in gens if g is not None and int(g) != self._gen})
        if not doomed:
            return
        with self._get_driver().session() as session:
            for gen in doomed:
                session.run(
                    "MATCH (n:Symbol {gen: $gen}) DETACH DELETE n",
                    gen=gen,
                )

    def set_active_gen(self) -> None:
        """Persist this backend's gen as the serving generation. Startup binds
        to this marker — max(gen) picked up half-built gens after a restart
        mid-build. IndexMeta is not a :Symbol, so gen cleanup never hits it."""
        with self._get_driver().session() as session:
            session.run(
                "MERGE (m:IndexMeta {key: 'graph'}) SET m.active_gen = $gen, m.updated_at = timestamp()",
                gen=self._gen,
            )

    def remove_symbols(self, symbol_ids: list[str]) -> None:
        """Delete symbols deleted from source and every edge touching them."""
        if not symbol_ids:
            return
        with self._get_driver().session() as session:
            session.run(
                "MATCH (n:Symbol {gen: $gen}) WHERE n.id IN $ids DETACH DELETE n",
                gen=self._gen,
                ids=list(symbol_ids),
            )

    def get_symbol_ids(self) -> set[str]:
        with self._get_driver().session() as session:
            result = session.run(
                # kind IS NOT NULL = real extracted symbols; bare edge-target
                # MERGE nodes would poison the symbol-set hash.
                "MATCH (n:Symbol {gen: $gen}) WHERE n.kind IS NOT NULL RETURN n.id AS id",
                gen=self._gen,
            )
            return {row["id"] for row in result}

    def upsert_symbol(self, symbol_id: str, calls: list[str] | None = None, uses: list[str] | None = None, uses_with_modes: list[tuple[str, list[str]]] | None = None, metadata: dict | None = None, edge_source: str = "regex", call_modes: dict[str, list[str]] | None = None) -> None:
        # One transaction per symbol with UNWIND-batched edges — the full
        # build used to issue 2 round trips per edge (~10^5 auto-commit
        # queries). Same semantics: MERGE the node, drop its outgoing
        # CALLS/USES, MERGE targets (bare scaffolding if unknown) and edges.
        if uses_with_modes:
            use_rows = [{"target": target, "modes": list(modes)} for target, modes in uses_with_modes]
        else:
            use_rows = [{"target": target, "modes": None} for target in uses or []]
        # CALLS edges carry usage_modes like USES (http_route links:
        # ["http_route", "route:GET /x"]); null for a plain call — the edge is
        # fresh (deleted below), so the property stays unset.
        call_rows = [{"target": target, "modes": list((call_modes or {}).get(target) or []) or None}
                     for target in calls or []]
        gen = self._gen

        def _write(tx) -> None:
            if metadata:
                tx.run(
                    """
                    MERGE (s:Symbol {id: $symbol_id, gen: $gen})
                    SET s.gen = $gen,
                        s.kind = $kind,
                        s.file_path = $file_path,
                        s.start_line = $start_line,
                        s.end_line = $end_line,
                        s.module = $module,
                        s.is_test = $is_test,
                        s.visibility = $visibility,
                        s.repo = $repo
                    """,
                    symbol_id=symbol_id,
                    gen=gen,
                    kind=metadata.get("kind", ""),
                    file_path=metadata.get("file_path", ""),
                    start_line=metadata.get("start_line", 0),
                    end_line=metadata.get("end_line", 0),
                    module=metadata.get("module", ""),
                    is_test=metadata.get("is_test", False),
                    visibility=metadata.get("visibility", "private"),
                    repo=metadata.get("repo") or _default_repo(),
                )
            else:
                tx.run(
                    """
                    MERGE (s:Symbol {id: $symbol_id, gen: $gen})
                    SET s.gen = $gen
                    """,
                    symbol_id=symbol_id,
                    gen=gen,
                )

            tx.run(
                """
                MATCH (s:Symbol {id: $symbol_id, gen: $gen})
                OPTIONAL MATCH (s)-[r:CALLS|USES]->()
                DELETE r
                """,
                symbol_id=symbol_id,
                gen=gen,
            )

            if call_rows:
                tx.run(
                    """
                    MATCH (s:Symbol {id: $symbol_id, gen: $gen})
                    UNWIND $rows AS row
                    MERGE (t:Symbol {id: row.target, gen: $gen})
                    MERGE (s)-[r:CALLS]->(t)
                    SET r.source = $edge_source, r.usage_modes = row.modes
                    """,
                    symbol_id=symbol_id,
                    gen=gen,
                    rows=call_rows,
                    edge_source=edge_source,
                )

            if use_rows:
                # modes is null for the legacy plain `uses` form — the edge
                # is fresh (deleted above), so usage_modes stays unset there.
                tx.run(
                    """
                    MATCH (s:Symbol {id: $symbol_id, gen: $gen})
                    UNWIND $rows AS row
                    MERGE (t:Symbol {id: row.target, gen: $gen})
                    MERGE (s)-[r:USES]->(t)
                    SET r.source = $edge_source, r.usage_modes = row.modes
                    """,
                    symbol_id=symbol_id,
                    gen=gen,
                    rows=use_rows,
                    edge_source=edge_source,
                )

        with self._get_driver().session() as session:
            session.execute_write(_write)

    def get_neighbors(self, symbol_id: str, depth: int = 1) -> GraphNeighborhood:
        # depth is interpolated into Cypher — clamp here, not just at the
        # call sites, or one new tool forwarding raw depth is an injection.
        try:
            depth = int(depth)
        except (TypeError, ValueError):
            depth = 1
        depth = max(1, min(depth, 5))
        gen = self._gen
        with self._get_driver().session() as session:
            upstream_result = session.run(
                f"""
                MATCH (s:Symbol {{id: $symbol_id, gen: $gen}})<-[r:CALLS*1..{depth}]-(upstream:Symbol)
                WHERE upstream.gen = $gen
                RETURN upstream.id AS id, head(collect(r[0].usage_modes)) AS modes
                """,
                symbol_id=symbol_id,
                gen=gen,
            )
            # grouped by id (one row per caller); modes only for CALLS edges
            # that carry them (http_route links) — plain calls have none
            upstream_records = list(upstream_result)
            upstream = [record["id"] for record in upstream_records]
            upstream_modes = {record["id"]: list(record["modes"]) for record in upstream_records if record["modes"]}

            downstream_result = session.run(
                f"""
                MATCH (s:Symbol {{id: $symbol_id, gen: $gen}})-[r:CALLS*1..{depth}]->(downstream:Symbol)
                WHERE downstream.gen = $gen
                RETURN downstream.id AS id, head(collect(r[0].usage_modes)) AS modes
                """,
                symbol_id=symbol_id,
                gen=gen,
            )
            downstream_records = list(downstream_result)
            downstream = [record["id"] for record in downstream_records]
            downstream_modes = {record["id"]: list(record["modes"]) for record in downstream_records if record["modes"]}

            used_by_result = session.run(
                f"""
                MATCH (s:Symbol {{id: $symbol_id, gen: $gen}})<-[r:USES*1..{depth}]-(user:Symbol)
                WHERE user.gen = $gen
                RETURN user.id AS id, head(collect(r[0].usage_modes)) AS modes
                """,
                symbol_id=symbol_id,
                gen=gen,
            )
            # Grouped by id (one row per user, like DISTINCT on the CALLS
            # queries) — multi-hop USES paths returned the same symbol once
            # per path.
            used_by_records = list(used_by_result)
            used_by = [record["id"] for record in used_by_records]
            _fallback_modes = ["reference"]
            used_by_modes = {record["id"]: (record["modes"] or _fallback_modes) for record in used_by_records}

            uses_result = session.run(
                f"""
                MATCH (s:Symbol {{id: $symbol_id, gen: $gen}})-[r:USES*1..{depth}]->(used:Symbol)
                WHERE used.gen = $gen
                RETURN used.id AS id, head(collect(r[0].usage_modes)) AS modes
                """,
                symbol_id=symbol_id,
                gen=gen,
            )
            uses_records = list(uses_result)
            uses = [record["id"] for record in uses_records]
            uses_modes = {record["id"]: (record["modes"] or _fallback_modes) for record in uses_records}

        return GraphNeighborhood(
            symbol_id=symbol_id,
            upstream=upstream,
            downstream=downstream,
            used_by=used_by,
            uses=uses,
            used_by_modes=used_by_modes,
            uses_modes=uses_modes,
            upstream_modes=upstream_modes,
            downstream_modes=downstream_modes,
        )

    def get_blast_radius(self, symbol_id: str) -> GraphNeighborhood:
        # DIRECT callers/callees only — depth must be 1. Delegating at
        # depth=2 flattened callers-of-callers into the "direct" lists
        # (fetch_transaction_id showed 8 'callers' of which 6 were 2-hop
        # or siblings; count_semantics promises direct only).
        return self.get_neighbors(symbol_id, depth=1)

    def traverse(self, symbol_id: str, depth: int = 2, max_neighborhoods: int = 100, exclude: set[str] | None = None) -> list[GraphNeighborhood]:
        neighborhoods: list[GraphNeighborhood] = []
        blocked = exclude or set()
        # Direction-LOCKED expansion: the upstream cone walks only reverse
        # edges, the downstream cone only forward. A shared helper reachable
        # up-then-down (a sibling) is not a member of either cone — the old
        # all-directions queue pulled siblings in as 'callers' at hop 2.
        queue: list[tuple[str, int, str]] = [(symbol_id, 0, "up"), (symbol_id, 0, "down")]
        visited: set[tuple[str, str]] = {(symbol_id, "up"), (symbol_id, "down")}
        emitted: set[str] = set()

        while queue and len(neighborhoods) < max_neighborhoods:
            current, current_depth, direction = queue.pop(0)
            if current in blocked and current != symbol_id:
                continue
            # Always 1-hop neighborhoods: querying the seed at full `depth`
            # flattened multi-hop neighbors into hop 1, collapsing the level
            # structure (traverse reported depth-1 hops systematically).
            if current not in emitted:
                neighborhood = self.get_neighbors(current, depth=1)
                neighborhoods.append(neighborhood)
                emitted.add(current)

            if current_depth < depth:
                neighborhood = neighborhood if current in emitted else self.get_neighbors(current, depth=1)
                forward = neighborhood.downstream + neighborhood.uses if direction == "down" else neighborhood.upstream + neighborhood.used_by
                for neighbor in forward:
                    if (neighbor, direction) not in visited:
                        visited.add((neighbor, direction))
                        queue.append((neighbor, current_depth + 1, direction))

        return neighborhoods

    def has_symbol(self, symbol_id: str) -> bool:
        with self._get_driver().session() as session:
            result = session.run(
                "MATCH (s:Symbol {id: $symbol_id, gen: $gen}) RETURN count(s) AS count",
                symbol_id=symbol_id,
                gen=self._gen,
            )
            return result.single()["count"] > 0

    def search_symbols(self, query: str, limit: int = 20, repo_prefix: str | None = None) -> list[dict[str, object]]:
        with self._get_driver().session() as session:
            result = session.run(
                """
                MATCH (s:Symbol {gen: $gen})
                WHERE ($repo_prefix IS NULL OR s.id STARTS WITH $repo_prefix)
                  AND (toLower(s.id) CONTAINS toLower($search_term)
                   OR toLower(replace(s.id, '_', '')) CONTAINS toLower(replace($search_term, '_', '')))
                RETURN s.id AS symbol_id,
                       [(s)-[r:CALLS]->() | r][0..1] AS has_calls,
                       [(s)-[r:USES]->() | r][0..1] AS has_uses,
                       [()-[r:CALLS]->(s) | r][0..1] AS has_callers,
                       [()-[r:USES]->(s) | r][0..1] AS has_users
                LIMIT $max_results
                """,
                search_term=query,
                gen=self._gen,
                max_results=limit,
                repo_prefix=repo_prefix or None,
            )
            results: list[dict[str, object]] = []
            for record in result:
                sid = record["symbol_id"]
                results.append({
                    "symbol_id": sid,
                    "short_name": sid.split("::")[-1],
                    "has_calls": len(record["has_calls"]) > 0,
                    "has_uses": len(record["has_uses"]) > 0,
                    "has_callers": len(record["has_callers"]) > 0,
                    "has_users": len(record["has_users"]) > 0,
                })
            return results

    def get_tests_for(self, symbol_id: str) -> list[dict[str, object]]:
        with self._get_driver().session() as session:
            result = session.run(
                """
                MATCH (t:Symbol)-[r]->(s:Symbol {id: $symbol_id, gen: $gen})
                WHERE t.gen = $gen AND t.is_test = true AND type(r) IN ['CALLS', 'USES']
                RETURN t.id AS id, t.file_path AS file_path,
                       t.start_line AS start_line, t.end_line AS end_line,
                       type(r) AS rel
                ORDER BY t.id
                """,
                symbol_id=symbol_id,
                gen=self._gen,
            )
            return [
                {
                    "symbol_id": row["id"],
                    "relation": "calls" if row["rel"] == "CALLS" else "type_reference",
                    "file_path": row["file_path"] or "",
                    "start_line": row["start_line"] or 0,
                    "end_line": row["end_line"] or 0,
                }
                for row in result
            ]

    def get_test_symbol_ids(self) -> set[str]:
        with self._get_driver().session() as session:
            result = session.run(
                "MATCH (t:Symbol {is_test: true}) WHERE t.gen = $gen RETURN t.id AS id",
                gen=self._gen,
            )
            return {row["id"] for row in result}

    def get_symbol_degrees(self) -> dict[str, int]:
        with self._get_driver().session() as session:
            result = session.run(
                """
                MATCH (n:Symbol {gen: $gen})
                OPTIONAL MATCH (n)-[r]-()
                RETURN n.id AS id, count(r) AS degree
                """,
                gen=self._gen,
            )
            return {row["id"]: row["degree"] for row in result}

    def get_module_edges(self) -> list[tuple[str, str]]:
        """All directed (source_module -> target_module) pairs from CALLS+USES
        edges, deduped — the input for cycle detection."""
        with self._get_driver().session() as session:
            result = session.run(
                """
                MATCH (a:Symbol {gen: $gen})-[r:CALLS|USES]->(b:Symbol {gen: $gen})
                RETURN a.id AS src, b.id AS dst
                """,
                gen=self._gen,
            )
            pairs: set[tuple[str, str]] = set()
            for row in result:
                src_mod = "::".join(row["src"].split("::")[:-1])
                dst_mod = "::".join(row["dst"].split("::")[:-1])
                if src_mod and dst_mod and src_mod != dst_mod:
                    pairs.add((src_mod, dst_mod))
            return sorted(pairs)

    def get_test_caller_counts(self) -> dict[str, int]:
        with self._get_driver().session() as session:
            result = session.run(
                """
                MATCH (t:Symbol {is_test: true, gen: $gen})-[:CALLS]->(x:Symbol {gen: $gen})
                RETURN x.id AS id, count(t) AS n
                """,
                gen=self._gen,
            )
            return {row["id"]: row["n"] for row in result}

    def get_stats(self) -> dict[str, int]:
        with self._get_driver().session() as session:
            node_result = session.run(
                """
                MATCH (n:Symbol {gen: $gen})
                RETURN count(n) AS total,
                       count(CASE WHEN n.kind IS NOT NULL THEN 1 END) AS real,
                       count(CASE WHEN n.kind IS NULL THEN 1 END) AS bare
                """,
                gen=self._gen,
            )
            counts = node_result.single()
            node_count = counts["total"]

            edge_result = session.run(
                """
                MATCH (s:Symbol {gen: $gen})-[r:CALLS|USES]->(t:Symbol {gen: $gen})
                RETURN count(r) AS count
                """,
                gen=self._gen,
            )
            edge_count = edge_result.single()["count"]

            provenance_result = session.run(
                """
                MATCH (s:Symbol {gen: $gen})-[r:CALLS|USES]->(t:Symbol {gen: $gen})
                RETURN coalesce(r.source, 'regex') AS source, count(r) AS count
                """,
                gen=self._gen,
            )
            provenance = {record["source"]: record["count"] for record in provenance_result}

        return {
            "graph_nodes": node_count,
            "graph_edges": edge_count,
            "real_symbols": counts["real"],
            "bare_target_nodes": counts["bare"],
            "scip_edges": provenance.get("scip", 0),
            "regex_edges": provenance.get("regex", 0),
        }

    def get_edge_provenance(self, symbol_id: str) -> dict[str, str]:
        """{neighbor_id: "scip"|"regex"} for every 1-hop edge touching the symbol.

        An edge's provenance is its source symbol's extractor (SCIP refinement
        replaces a covered source's edges wholesale). Inbound edges carry the
        CALLER's provenance. Edges from gens built before provenance existed
        coalesce to "regex".
        """
        with self._get_driver().session() as session:
            result = session.run(
                """
                MATCH (s:Symbol {id: $symbol_id, gen: $gen})-[r:CALLS|USES]-(t:Symbol)
                WHERE t.gen = $gen
                RETURN t.id AS neighbor,
                       coalesce(r.source, 'regex') AS source
                """,
                symbol_id=symbol_id,
                gen=self._gen,
            )
            return {record["neighbor"]: record["source"] for record in result}

    def close(self) -> None:
        # Drop the reference so a later call (e.g. after a rollback restores
        # this backend) lazily opens a fresh driver instead of using a
        # closed one.
        driver, self._driver = self._driver, None
        if driver is not None:
            driver.close()


def _default_repo() -> str:
    """Repo name for nodes whose metadata has none (single-repo mode)."""
    try:
        from app.core.repos import default_repo_name

        return default_repo_name()
    except Exception:
        return "default"
