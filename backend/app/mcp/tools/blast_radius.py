"""Blast-radius tools: callers/callees, batch, detailed, traversal, dependency path.

Read-only: no write, index, file, cargo, or mutation operations
(the submit_* feedback tools write only to the feedback tables).
"""

import logging

from app.mcp.tools._common import (
    _MAX_PER_DIRECTION,
    _MAX_TRAVERSE_NEIGHBORHOODS,
    _attach_stale_warning,
    _compute_risk_factors,
    _compute_risk_score,
    _filter_noise,
    _get_symbol_metadata,
    _god_type_blocklist,
    _symbol_chunk,
    _test_symbol_ids,
)
from app.rag.retrieval.graph import graph_index

logger = logging.getLogger(__name__)


def get_blast_radius(symbol_id: str, usage_modes_filter: list[str] | None = None, summary_only: bool = False, exclude_shared_state_types: bool = True) -> dict[str, object]:
    """Get the immediate blast radius of a symbol — direct callers (CALLS edges), callees, type-references (USES edges), and used types. Callers are functions that CALL this symbol; type-references are symbols that merely mention the type (fields, params) — they are reported separately and never conflated. Use this during PR review to understand the impact of changing a symbol. Provide the full symbol_id (e.g. 'crates::catalog::client::CatalogClient'). Optional: usage_modes_filter=['pattern_match', 'construction'] to return only callers that pattern-match or construct this type; summary_only=true for counts grouped by module + risk score; exclude_shared_state_types=true (default) filters god-types (GlobalState-like, >50 type-references) from the type expansion — set false to see them."""
    if not graph_index.has_symbol(symbol_id):
        return {"error": f"Symbol '{symbol_id}' not found in the graph index.", "symbol_id": symbol_id, "hint": "Use search_symbols to find the correct symbol_id."}

    from app.core.query_cache import cache_get, cache_set

    cache_args = {"symbol_id": symbol_id, "usage_modes_filter": usage_modes_filter,
                  "summary_only": summary_only, "exclude_shared_state_types": exclude_shared_state_types}
    cached = cache_get("blast_radius", cache_args)
    if cached is not None:
        cached["cache"] = "hit"
        return cached

    neighborhood = (
        graph_index.get_blast_radius(symbol_id)
        if hasattr(graph_index, "get_blast_radius")
        else graph_index.get_neighbors(symbol_id)
    )
    result = neighborhood.model_dump() if hasattr(neighborhood, "model_dump") else neighborhood

    upstream = result.get("upstream", [])
    downstream = result.get("downstream", [])
    used_by = result.get("used_by", [])
    uses = result.get("uses", [])

    # God-type filter: drop shared-state types from the USES expansion.
    if exclude_shared_state_types:
        blocked = _god_type_blocklist()
        if blocked:
            used_by = [s for s in used_by if s not in blocked]
            uses = [s for s in uses if s not in blocked]

    # Explicit semantics: direct callers vs type references, never conflated.
    result["callers_direct_count"] = len(upstream)
    result["type_reference_count"] = len(used_by)
    result["connection_breakdown"] = {
        "callers_of_this_symbol": len(upstream),
        "called_by_this_symbol": len(downstream),
        "type_references_to_this_symbol": len(used_by),
        "types_used_by_this_symbol": len(uses),
    }
    # the same symbol legitimately shows different counts in different tools —
    # label what each measures so nobody has to guess which is "right"
    result["count_semantics"] = {
        "total_connections": "raw union of all four edge directions (test callers included, unweighted)",
        "connection_breakdown": "raw count per edge direction",
        "risk_factors": "EFFECTIVE counts: test callers excluded, visibility-weighted (private 0.4x, pub(crate) 0.7x, pub 1.0x)",
        "traverse_graph_hop1_hotspots": "unique 1-hop neighbors, deduplicated across edge kinds",
    }

    result["total_upstream"] = len(upstream)
    result["total_downstream"] = len(downstream)
    result["total_used_by"] = len(used_by)
    result["total_uses"] = len(uses)
    result["total_connections"] = len(upstream) + len(downstream) + len(used_by) + len(uses)
    # Risk is a PRODUCTION-blast-radius measure: test callers break loudly and
    # on purpose — they must not inflate the risk of the code under test.
    tests = _test_symbol_ids()
    result["test_caller_count"] = sum(1 for u in upstream if u in tests)
    prod_upstream = [u for u in upstream if u not in tests]
    prod_used_by = [u for u in used_by if u not in tests]
    # Visibility weighting: a private symbol's blast radius is contained by
    # its module; a pub symbol's is not. Scale effective callers accordingly.
    chunk = _symbol_chunk(symbol_id)
    visibility = getattr(chunk, "visibility", "pub") if chunk else "pub"
    result["visibility"] = visibility
    vis_factor = {"private": 0.4, "pub_crate": 0.7, "pub": 1.0}.get(visibility, 1.0)
    eff_upstream = round(len(prod_upstream) * vis_factor)
    eff_used_by = round(len(prod_used_by) * vis_factor)
    result["risk_score"] = _compute_risk_score(
        ["x"] * eff_upstream, downstream, ["x"] * eff_used_by, uses
    )
    result["risk_factors"] = _compute_risk_factors(
        ["x"] * eff_upstream, downstream, ["x"] * eff_used_by, uses
    )
    if vis_factor < 1.0:
        result["risk_factors"]["visibility_relief"] = (
            f"{visibility} symbol — blast radius contained by its module "
            f"(effective callers {eff_upstream + eff_used_by} of {len(prod_upstream) + len(prod_used_by)})"
        )

    meta = _get_symbol_metadata(symbol_id)
    if meta:
        result["kind"] = meta["kind"]
        result["file_path"] = meta["file_path"]
        result["start_line"] = meta["start_line"]
        result["end_line"] = meta["end_line"]

    if summary_only:
        def _by_module(ids: list[str]) -> dict[str, int]:
            counts: dict[str, int] = {}
            for sid in ids:
                parts = sid.split("::")
                mod = "::".join(parts[:3]) if len(parts) > 3 else ("::".join(parts[:-1]) or sid)
                counts[mod] = counts.get(mod, 0) + 1
            return dict(sorted(counts.items(), key=lambda kv: -kv[1])[:12])

        result["upstream_by_module"] = _by_module(upstream)
        result["downstream_by_module"] = _by_module(downstream)
        result["used_by_by_module"] = _by_module(used_by)
        result["uses_by_module"] = _by_module(uses)
        for key in ("upstream", "downstream", "used_by", "uses", "used_by_modes", "uses_modes",
                    "upstream_modes", "downstream_modes"):
            result.pop(key, None)
        summary = _attach_stale_warning(result)
        cache_set("blast_radius", cache_args, summary, ttl=3600, tags=["graph"])
        return summary

    # Dedup preserving order — parallel edges (same target, different usage
    # modes) must not produce duplicate entries in the flat lists
    result["upstream"] = list(dict.fromkeys(upstream))[:_MAX_PER_DIRECTION]
    result["downstream"] = list(dict.fromkeys(downstream))[:_MAX_PER_DIRECTION]
    result["used_by"] = list(dict.fromkeys(used_by))[:_MAX_PER_DIRECTION]
    result["uses"] = list(dict.fromkeys(uses))[:_MAX_PER_DIRECTION]
    result["used_by_modes"] = result.get("used_by_modes", {})
    result["uses_modes"] = result.get("uses_modes", {})
    # usage modes on CALLS edges (http_route links: ["http_route",
    # "route:GET /x"]) — only callers/callees whose edge carries modes
    kept_up, kept_down = set(result["upstream"]), set(result["downstream"])
    result["upstream_modes"] = {s: m for s, m in (result.get("upstream_modes") or {}).items() if s in kept_up}
    result["downstream_modes"] = {s: m for s, m in (result.get("downstream_modes") or {}).items() if s in kept_down}

    if usage_modes_filter:
        used_by_modes = result.get("used_by_modes", {})
        uses_modes = result.get("uses_modes", {})
        # Filter from the FULL mode maps (not the truncated top-N lists) so
        # the filter actually narrows to matching edges across the whole
        # neighborhood, and keep the maps consistent with the flat lists.
        result["used_by"] = sorted(
            s for s, modes in used_by_modes.items()
            if any(m in modes for m in usage_modes_filter)
        )[:_MAX_PER_DIRECTION]
        result["uses"] = sorted(
            s for s, modes in uses_modes.items()
            if any(m in modes for m in usage_modes_filter)
        )[:_MAX_PER_DIRECTION]
        result["used_by_modes"] = {s: m for s, m in used_by_modes.items() if s in set(result["used_by"])}
        result["uses_modes"] = {s: m for s, m in uses_modes.items() if s in set(result["uses"])}
        result["filtered_by_usage_modes"] = {
            "requested": usage_modes_filter,
            "used_by_matches": sum(
                1 for s, m in used_by_modes.items() if any(x in m for x in usage_modes_filter)
            ),
            "uses_matches": sum(
                1 for s, m in uses_modes.items() if any(x in m for x in usage_modes_filter)
            ),
            # CALLS edges are reported, not removed: the caller lists keep
            # their meaning; these count callers/callees whose CALLS edge
            # carries a requested mode (e.g. http_route)
            "upstream_matches": sum(
                1 for s, m in result["upstream_modes"].items() if any(x in m for x in usage_modes_filter)
            ),
            "downstream_matches": sum(
                1 for s, m in result["downstream_modes"].items() if any(x in m for x in usage_modes_filter)
            ),
        }
        result["upstream_modes"] = {
            s: m for s, m in result["upstream_modes"].items() if any(x in m for x in usage_modes_filter)
        }
        result["downstream_modes"] = {
            s: m for s, m in result["downstream_modes"].items() if any(x in m for x in usage_modes_filter)
        }

    usage_modes: dict[str, int] = {}
    for mode_list in (list(result.get("used_by_modes", {}).values()) + list(result.get("uses_modes", {}).values())
                      + list(result.get("upstream_modes", {}).values())
                      + list(result.get("downstream_modes", {}).values())):
        for mode in mode_list:
            usage_modes[mode] = usage_modes.get(mode, 0) + 1
    result["usage_mode_summary"] = usage_modes

    final = _attach_stale_warning(result)
    cache_set("blast_radius", cache_args, final, ttl=3600, tags=["graph"])
    return final


def batch_blast_radius(symbol_ids: list[str], summary_only: bool = False, resolve_names: bool = False) -> dict[str, object]:
    """Get blast radius for multiple symbols in a single call. Use this when a PR changes several symbols and you need the combined impact. Provide a list of symbol_ids (e.g. ['crates::billing::transfer', 'crates::billing::validate']). Optional: summary_only=true returns counts + risk per symbol WITHOUT the full neighbor lists (use when you only need sizes — full lists for 15+ symbols are huge); resolve_names=true accepts partial names and resolves each via search first (saves a separate search_symbols call per name)."""
    results: list[dict[str, object]] = []
    all_downstream: set[str] = set()
    all_upstream: set[str] = set()
    all_uses: set[str] = set()
    all_used_by: set[str] = set()
    resolved_names: dict[str, str] = {}

    for sid in symbol_ids:
        if resolve_names and not graph_index.has_symbol(sid):
            hits = _filter_noise(graph_index.search_symbols(sid, limit=10))
            if hits:
                resolved_names[sid] = hits[0]["symbol_id"]
                sid = hits[0]["symbol_id"]
        br = get_blast_radius(sid)
        if "error" in br:
            results.append(br)
            continue
        for direction_key in ("upstream", "downstream", "used_by", "uses"):
            for edge in br.get(direction_key, []):
                # Lists carry plain symbol_id strings; tolerate dict form too
                edge_sid = edge["symbol_id"] if isinstance(edge, dict) else edge
                if not edge_sid:
                    continue
                target_set = {"upstream": all_upstream, "downstream": all_downstream, "uses": all_uses, "used_by": all_used_by}[direction_key]
                target_set.add(edge_sid)
        if summary_only:
            results.append({
                "symbol_id": br["symbol_id"],
                "risk_score": br["risk_score"],
                "risk_factors": br.get("risk_factors", {}),
                "total_connections": br["total_connections"],
                "connection_breakdown": br.get("connection_breakdown", {}),
                "usage_mode_summary": br.get("usage_mode_summary", {}),
            })
        else:
            results.append({
                "symbol_id": br["symbol_id"],
                "risk_score": br["risk_score"],
                "risk_factors": br.get("risk_factors", {}),
                "total_connections": br["total_connections"],
                "usage_mode_summary": br.get("usage_mode_summary", {}),
                "upstream": br["upstream"],
                "downstream": br["downstream"],
                "used_by": br["used_by"],
                "uses": br["uses"],
            })

    changed_set = set(symbol_ids) | set(resolved_names.values())
    combined_downstream = all_downstream - changed_set
    combined_upstream = all_upstream - changed_set
    combined_uses = all_uses - changed_set
    combined_used_by = all_used_by - changed_set

    combined: dict[str, object] = {
        "total_unique_callers": len(combined_upstream),
        "total_unique_callees": len(combined_downstream),
        "total_unique_type_users": len(combined_used_by),
        "total_unique_types_used": len(combined_uses),
        "combined_risk_score": _compute_risk_score(
            list(combined_upstream), list(combined_downstream),
            list(combined_used_by), list(combined_uses),
        ),
    }
    if not summary_only:
        combined.update({
            "all_callers": sorted(combined_upstream)[:_MAX_PER_DIRECTION],
            "all_callees": sorted(combined_downstream)[:_MAX_PER_DIRECTION],
            "all_type_users": sorted(combined_used_by)[:_MAX_PER_DIRECTION],
            "all_types_used": sorted(combined_uses)[:_MAX_PER_DIRECTION],
        })

    out: dict[str, object] = {
        "queried_symbols": len(symbol_ids),
        "summary_only": summary_only,
        "results": results,
        "combined_impact": combined,
    }
    if resolved_names:
        out["resolved_names"] = resolved_names
    return out


_PATH_FILTER_SUFFIXES = ("GlobalState", "FastagGlobalState", "AppState", "Config", "Settings", "State", "Arc")

def _is_config_type(symbol_id: str) -> bool:
    short = symbol_id.split("::")[-1]
    return any(short == s or short.endswith(s) for s in _PATH_FILTER_SUFFIXES)


def find_dependency_path(from_symbol: str, to_symbol: str, max_depth: int = 5) -> dict[str, object]:
    """Find the shortest dependency path between two symbols in the graph. Use this to understand how a change to one symbol could affect another. Provide from_symbol and to_symbol (full symbol_ids), and optional max_depth (default 5, max 10)."""
    max_depth = max(1, min(max_depth, 10))

    if not graph_index.has_symbol(from_symbol):
        return {"error": f"Symbol '{from_symbol}' not found.", "hint": "Use search_symbols to find the correct symbol_id."}
    if not graph_index.has_symbol(to_symbol):
        return {"error": f"Symbol '{to_symbol}' not found.", "hint": "Use search_symbols to find the correct symbol_id."}

    backend = graph_index._active()
    if not hasattr(backend, "_get_driver"):
        paths = _find_path_bfs(from_symbol, to_symbol, max_depth)
        if not paths:
            return {"from": from_symbol, "to": to_symbol, "path_found": False, "message": "No path found within max_depth."}
        return {
            "from": from_symbol,
            "to": to_symbol,
            "path_found": True,
            "path_length": len(paths) - 1,
            "path": paths,
        }

    gen = backend._gen
    driver = backend._get_driver()
    with driver.session() as session:
        # DIRECTED traversal only — the undirected '-' form routed paths
        # backwards through call edges, making distant pairs "reachable"
        # via reversed hops (three independent reviewer instances).
        # Direction 1: from_symbol's dependency chain reaches to_symbol
        # (from calls ... calls to).
        result = session.run(
            f"""
            MATCH path = shortestPath(
                (start:Symbol {{id: $from_id, gen: $gen}})-[:CALLS*1..{max_depth}]->(end:Symbol {{id: $to_id, gen: $gen}})
            )
            RETURN [node in nodes(path) | node.id] AS symbol_path,
                   [rel in relationships(path) | type(rel)] AS edge_types
            """,
            from_id=from_symbol,
            to_id=to_symbol,
            gen=gen,
        )
        record = result.single()
        direction = "forward"  # from_symbol depends (transitively) on to_symbol

        if not record:
            # Direction 2: to_symbol's dependency chain reaches from_symbol
            # (a change to from_symbol affects to_symbol's callers).
            result = session.run(
                f"""
                MATCH path = shortestPath(
                    (start:Symbol {{id: $to_id, gen: $gen}})-[:CALLS*1..{max_depth}]->(end:Symbol {{id: $from_id, gen: $gen}})
                )
                RETURN [node in nodes(path) | node.id] AS symbol_path,
                       [rel in relationships(path) | type(rel)] AS edge_types
                """,
                from_id=from_symbol,
                to_id=to_symbol,
                gen=gen,
            )
            record = result.single()
            direction = "reverse"  # to_symbol depends on from_symbol

        if not record:
            result = session.run(
                f"""
                MATCH path = shortestPath(
                    (start:Symbol {{id: $from_id, gen: $gen}})-[:CALLS|USES*1..{max_depth}]->(end:Symbol {{id: $to_id, gen: $gen}})
                )
                WHERE ALL(n IN nodes(path) WHERE NOT n.id ENDS WITH 'GlobalState' AND NOT n.id ENDS WITH 'FastagGlobalState' AND NOT n.id ENDS WITH 'AppState')
                RETURN [node in nodes(path) | node.id] AS symbol_path,
                       [rel in relationships(path) | type(rel)] AS edge_types
                """,
                from_id=from_symbol,
                to_id=to_symbol,
                gen=gen,
            )
            record = result.single()
            direction = "forward"

    if not record:
        # A dead end should still point somewhere: reverse-direction and
        # nearest-common-neighbor hints turn "no path" into a lead (e.g. a
        # job queue sits between the two symbols — no synchronous path).
        # Hints are garnish: exhaustive shortestPath exploration on
        # DISCONNECTED pairs can take minutes — never let garnish block the
        # no-path answer (regression: dead ends timed out at any depth).
        import concurrent.futures as _fut

        try:
            with _fut.ThreadPoolExecutor(max_workers=1) as _ex:
                hints = _ex.submit(_dependency_dead_end_hints, from_symbol, to_symbol, max_depth).result(timeout=5.0)
        except Exception:
            hints = {}
        return {
            "from": from_symbol,
            "to": to_symbol,
            "path_found": False,
            "message": f"No path found within {max_depth} hops.",
            **hints,
        }

    symbol_path = record["symbol_path"]
    edge_types = record["edge_types"]

    return {
        "from": from_symbol,
        "to": to_symbol,
        "path_found": True,
        "direction": direction,
        "direction_meaning": (
            "forward: from_symbol's call chain reaches to_symbol (from depends on to)"
            if direction == "forward"
            else "reverse: to_symbol's call chain reaches from_symbol (to depends on from — a change to from affects to)"
        ),
        "path_length": len(symbol_path) - 1,
        "path": symbol_path,
        "edge_types": edge_types,
        "readable_path": " -> ".join(symbol_path),
    }


def _dependency_dead_end_hints(from_symbol: str, to_symbol: str, max_depth: int) -> dict[str, object]:
    """Reverse-path existence + nearest common neighbor for failed lookups."""
    hints: dict[str, object] = {}
    try:
        backend = graph_index._active()
        if not hasattr(backend, "_get_driver"):
            return hints
        gen = backend._gen
        with backend._get_driver().session() as session:
            rev = session.run(
                f"""
                MATCH path = shortestPath(
                    (start:Symbol {{id: $to_id, gen: $gen}})-[:CALLS*1..{max_depth + 3}]->(end:Symbol {{id: $from_id, gen: $gen}})
                )
                RETURN count(path) AS n
                """,
                to_id=to_symbol, from_id=from_symbol, gen=gen,
            ).single()
            if rev and rev["n"]:
                hints["reverse_path_exists"] = (
                    f"'{to_symbol.split('::')[-1]}' reaches '{from_symbol.split('::')[-1]}' — the dependency "
                    "runs opposite to the queried direction"
                )
            # nearest common neighbor: two BOUNDED 2-hop neighborhoods
            # intersected in memory — the single undirected 3+3-hop cartesian
            # pattern took 237s on the live graph (unacceptable on a tool path)
            def _call_neighborhood(sid: str) -> set[str]:
                rows = session.run(
                    """
                    MATCH (s:Symbol {id: $sid, gen: $gen})-[:CALLS*1..2]-(n:Symbol)
                    WHERE n.gen = $gen AND n.id <> $sid
                      AND NOT n.id ENDS WITH 'GlobalState' AND NOT n.id ENDS WITH 'FastagGlobalState'
                    RETURN DISTINCT n.id AS id LIMIT 400
                    """,
                    sid=sid, gen=gen,
                )
                return {r["id"] for r in rows}

            near = sorted(_call_neighborhood(from_symbol) & _call_neighborhood(to_symbol))[:3]
            if near:
                hints["nearest_common_neighbors"] = near
                hints["note"] = "no direct path — these shared neighbors are where the two flows meet (async boundaries like job queues commonly sit between them)"
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)
    return hints


def _find_path_bfs(from_symbol: str, to_symbol: str, max_depth: int) -> list[str] | None:
    """BFS pathfinding for in-memory graph backends."""
    from collections import deque
    queue = deque([(from_symbol, [from_symbol])])
    visited = {from_symbol}
    while queue:
        current, path = queue.popleft()
        if len(path) - 1 >= max_depth:
            continue
        neighborhood = graph_index.get_blast_radius(current)
        neighbors = neighborhood.upstream + neighborhood.downstream + neighborhood.used_by + neighborhood.uses
        for neighbor in neighbors:
            if neighbor == to_symbol:
                return path + [neighbor]
            if neighbor not in visited:
                visited.add(neighbor)
                queue.append((neighbor, path + [neighbor]))
    return None


def traverse_graph(symbol_id: str, depth: int = 1, summary_only: bool = False, exclude_shared_state_types: bool = True) -> dict[str, object]:
    """Traverse the dependency graph from a symbol up to N hops, returning neighborhoods for every reachable symbol. Use this to map the full impact radius of a change across the codebase. Provide symbol_id and optional depth (default 1, max 5). Set summary_only=true for a compact response with just counts per hop — use this when you only need the blast radius size, not the full symbol lists. exclude_shared_state_types=true (default, same as get_blast_radius) filters god-types (GlobalState-like, >50 type-references) from every hop — without it a depth-3 traversal reaches ~40% of the graph through shared-state types and stops meaning anything."""
    depth = max(1, min(depth, 5))

    if not graph_index.has_symbol(symbol_id):
        return {"error": f"Symbol '{symbol_id}' not found in the graph index.", "symbol_id": symbol_id, "hint": "Use search_symbols to find the correct symbol_id."}

    # summary_only only needs counts, not full neighborhoods — allow a much
    # larger traversal than the payload-protecting default cap.
    max_hoods = 1000 if summary_only else _MAX_TRAVERSE_NEIGHBORHOODS
    # God-type filter (same default as get_blast_radius): shared-state types
    # connect to half the graph through USES edges — without it a depth-3
    # traversal from close_tag reached 3,065 symbols (40% of the graph),
    # 2,248 arriving at hop 2 via used_by. Blocked nodes are not expanded,
    # so paths THROUGH god types don't silently leak symbols into the hops.
    blocked = _god_type_blocklist() if exclude_shared_state_types else set()
    neighborhoods = graph_index.traverse(symbol_id, depth=depth, max_neighborhoods=max_hoods, exclude=blocked)

    all_symbols: set[str] = set()
    capped_neighborhoods: list[dict] = []
    for n in neighborhoods[:_MAX_TRAVERSE_NEIGHBORHOODS]:
        nb = n.model_dump() if hasattr(n, "model_dump") else n
        if blocked:
            for k in ("upstream", "downstream", "used_by", "uses"):
                nb[k] = [s for s in nb.get(k, []) if s not in blocked]
        all_symbols.update(nb.get("upstream", []))
        all_symbols.update(nb.get("downstream", []))
        all_symbols.update(nb.get("used_by", []))
        all_symbols.update(nb.get("uses", []))
        nb["upstream"] = nb.get("upstream", [])[:_MAX_PER_DIRECTION]
        nb["downstream"] = nb.get("downstream", [])[:_MAX_PER_DIRECTION]
        nb["used_by"] = nb.get("used_by", [])[:_MAX_PER_DIRECTION]
        nb["uses"] = nb.get("uses", [])[:_MAX_PER_DIRECTION]
        # per-edge usage modes (USES and mode-carrying CALLS, e.g.
        # http_route) restricted to the neighbors actually returned
        for key, listed in (("upstream_modes", "upstream"), ("downstream_modes", "downstream"),
                            ("used_by_modes", "used_by"), ("uses_modes", "uses")):
            kept = set(nb[listed])
            nb[key] = {s: m for s, m in (nb.get(key) or {}).items() if s in kept}
        capped_neighborhoods.append(nb)

    total_neighborhoods = len(neighborhoods)
    # >= not >: the BFS loop stops at exactly the cap with a possibly
    # non-empty queue — that state IS truncated.
    truncated = total_neighborhoods >= max_hoods

    if summary_only:
        # Counts per BFS hop level (the doc contract): rebuild levels from
        # the full neighborhood adjacency. new_symbols is deduplicated per
        # level; discoveries_by_relation counts edge discoveries (a symbol
        # reachable via two relations from the frontier counts once in
        # new_symbols, twice in discoveries).
        adjacency: dict[str, dict[str, list[str]]] = {}
        for n in neighborhoods:
            nb = n.model_dump() if hasattr(n, "model_dump") else n
            adjacency[nb.get("symbol_id", "")] = {
                "upstream": nb.get("upstream", []),
                "downstream": nb.get("downstream", []),
                "used_by": nb.get("used_by", []),
                "uses": nb.get("uses", []),
            }
        frontier = {symbol_id}
        visited = {symbol_id}
        levels: list[dict] = []
        for level in range(1, depth + 1):
            next_frontier: set[str] = set()
            discoveries = {"upstream": 0, "downstream": 0, "used_by": 0, "uses": 0}
            for sym in frontier:
                rels = adjacency.get(sym) or {}
                for rel, targets in rels.items():
                    fresh = [t for t in targets if t not in visited]
                    discoveries[rel] += len(fresh)
                    next_frontier.update(fresh)
            visited |= next_frontier
            levels.append({
                "hop": level,
                "new_symbols": len(next_frontier),
                "cumulative_reachable": len(visited) - 1,
                "discoveries_by_relation": discoveries,
            })
            frontier = next_frontier
            if not frontier:
                break
        return {
            "root_symbol": symbol_id,
            "depth": depth,
            "symbols_visited": total_neighborhoods,
            "total_reachable_symbols": len(visited) - 1,
            "truncated": truncated,
            "count_definitions": {
                "symbols_visited": "symbols whose neighborhoods were traversed (capped)",
                "total_reachable_symbols": "unique symbols reachable within depth, excluding the root (lower bound when truncated=true)",
            },
            "summary": levels,
        }

    return {
        "root_symbol": symbol_id,
        "depth": depth,
        "symbols_visited": total_neighborhoods,
        "total_reachable_symbols": len(all_symbols),
        "neighborhoods_returned": len(capped_neighborhoods),
        "truncated": truncated,
        "neighborhoods": capped_neighborhoods,
    }


def _upstream_count_for(symbol_id: str) -> int:
    if not symbol_id:
        return 0
    br = get_blast_radius(symbol_id, summary_only=True)
    return int(br.get("total_upstream", 0)) if "error" not in br else 0


# ============================================================================
# Idea 7: Confidence scoring on blast radius edges
# ============================================================================

def get_blast_radius_detailed(symbol_id: str) -> dict[str, object]:
    """Get blast radius with confidence scores on each edge. Confidence: 'high' = direct caller/callee, 'medium' = type reference, 'low' = inferred. Use this when you need to know how reliable each connection is. Provide the full symbol_id."""
    br = get_blast_radius(symbol_id)
    if "error" in br:
        return br

    detailed = {
        "symbol_id": br["symbol_id"],
        "risk_score": br.get("risk_score"),
        "total_connections": br.get("total_connections", 0),
        "upstream": [],
        "downstream": [],
        "used_by": [],
        "uses": [],
    }

    used_by_modes = br.get("used_by_modes", {})
    uses_modes = br.get("uses_modes", {})
    upstream_modes = br.get("upstream_modes", {})
    downstream_modes = br.get("downstream_modes", {})

    try:
        from app.rag.retrieval.graph import graph_index as _gi

        provenance = _gi.get_edge_provenance(symbol_id)
    except Exception:
        provenance = {}

    def _call_entry(sym: str, modes_map: dict) -> dict:
        entry = {"symbol_id": sym, "confidence": "high", "edge_type": "calls", "via": provenance.get(sym, "regex")}
        if modes_map.get(sym):
            # CALLS edges carry modes only when meaningful (http_route links)
            entry["usage_modes"] = modes_map[sym]
        return entry

    for sym in br.get("upstream", []):
        detailed["upstream"].append(_call_entry(sym, upstream_modes))
    for sym in br.get("downstream", []):
        detailed["downstream"].append(_call_entry(sym, downstream_modes))
    for sym in br.get("used_by", []):
        modes = used_by_modes.get(sym, ["reference"])
        detailed["used_by"].append({"symbol_id": sym, "confidence": "medium", "edge_type": "type_reference", "usage_modes": modes, "via": provenance.get(sym, "regex")})
    for sym in br.get("uses", []):
        modes = uses_modes.get(sym, ["reference"])
        detailed["uses"].append({"symbol_id": sym, "confidence": "medium", "edge_type": "type_reference", "usage_modes": modes, "via": provenance.get(sym, "regex")})

    total_high = len(detailed["upstream"]) + len(detailed["downstream"])
    total_medium = len(detailed["used_by"]) + len(detailed["uses"])
    detailed["confidence_summary"] = {
        "high_confidence_edges": total_high,
        "medium_confidence_edges": total_medium,
        "overall_confidence": "high" if total_high > total_medium else "medium" if total_medium > 0 else "low",
    }

    meta = _get_symbol_metadata(symbol_id)
    if meta:
        detailed["kind"] = meta["kind"]
        detailed["file_path"] = meta["file_path"]
        detailed["start_line"] = meta["start_line"]
        detailed["end_line"] = meta["end_line"]

    return detailed


# ============================================================================
# Consolidated entry point — dispatches to get_blast_radius /
# get_blast_radius_detailed / batch_blast_radius, which stay registered under
# their own names as aliases (contract-tested).
# ============================================================================


def blast_radius(
    symbol_id: str = "",
    symbol_ids: list[str] | None = None,
    detailed: bool = False,
    summary_only: bool = False,
    usage_modes_filter: list[str] | None = None,
    exclude_shared_state_types: bool = True,
    resolve_names: bool = False,
) -> dict[str, object]:
    """Consolidated blast radius — callers, callees, type-references, used types and risk score for one symbol or many; each form returns exactly what its dedicated tool returns. Pass symbol_id for one symbol (same as get_blast_radius: supports usage_modes_filter, summary_only, exclude_shared_state_types), add detailed=true for per-edge confidence scores and usage modes (same as get_blast_radius_detailed), or pass symbol_ids (list) for several changed symbols at once with a shared-dependency summary (same as batch_blast_radius: supports summary_only and resolve_names for partial names). Provide exactly one of symbol_id / symbol_ids. Read-only, safe to call anytime."""
    if bool(symbol_id) == bool(symbol_ids):
        return {"error": "provide exactly one of 'symbol_id' (one symbol) or 'symbol_ids' (several)",
                "hint": "Use search to find the correct symbol_id."}
    if symbol_ids:
        if detailed or usage_modes_filter:
            return {"error": "'detailed' and 'usage_modes_filter' apply to a single symbol_id, not symbol_ids"}
        return batch_blast_radius(symbol_ids, summary_only=summary_only, resolve_names=resolve_names)
    if resolve_names:
        return {"error": "'resolve_names' applies to symbol_ids — resolve a single name with search first"}
    if detailed:
        if summary_only or usage_modes_filter or not exclude_shared_state_types:
            return {"error": "detailed=true takes no summary_only / usage_modes_filter / exclude_shared_state_types — "
                             "call it without them, or drop detailed"}
        return get_blast_radius_detailed(symbol_id)
    return get_blast_radius(
        symbol_id,
        usage_modes_filter=usage_modes_filter,
        summary_only=summary_only,
        exclude_shared_state_types=exclude_shared_state_types,
    )
