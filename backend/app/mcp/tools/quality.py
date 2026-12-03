"""Code-quality tools: tests, hotspots, cycles, dead code, module drift, warnings.

Read-only: no write, index, file, cargo, or mutation operations
(the submit_* feedback tools write only to the feedback tables).
"""

import logging

from app.mcp.tools._common import (
    _BOILERPLATE_SYMBOL_NAMES,
    _callers_of,
    _get_symbol_metadata,
    _is_noise_symbol,
    _repo_filter,
    _sccs,
    _short_name,
)
from app.rag.retrieval.graph import graph_index

logger = logging.getLogger(__name__)


def get_tests_for_symbol(symbol_id: str, depth: int = 1, include_assertions: bool = True) -> dict[str, object]:
    """Find the tests that cover a symbol — test fns that CALL it or reference its type (USES), from symbols flagged is_test (Rust #[test]/#[tokio::test]/#[cfg(test)] modules; Python test_*.py/*_test.py files and unittest.TestCase classes; Java src/test/** and @Test methods; TS/JS *.test.*/*.spec.*/__tests__ files, one symbol per top-level describe/it/test block). Use this before changing a symbol to see if existing tests will catch regressions. Transitive coverage matters: a symbol may only be exercised through a wrapper (depth=2 finds tests of its callers). Assertion lines from each matched test are returned so you can see WHAT is verified, not just that a test exists. Provide the full symbol_id (e.g. 'crates::billing::settle::process_payment'). Optional: depth=1..3 (default 1 — direct tests only; 2 includes tests of direct callers, 3 one more hop), include_assertions=false to skip reading test bodies. Read-only, safe to call anytime."""
    symbol_id = symbol_id.strip()
    if not symbol_id:
        return {"error": "symbol_id is required"}
    depth = max(1, min(int(depth or 1), 3))

    test_rows = graph_index.get_tests_for(symbol_id)
    direct = [t for t in test_rows if t["relation"] == "calls"]
    mention_only = [t for t in test_rows if t["relation"] == "type_reference"]

    # Transitive coverage: tests that exercise this symbol through a caller
    # (vehicle_registration_tests -> process_transaction -> fetch_transaction_id
    # showed zero tests at depth 1 while the suite DID cover it).
    transitive: list[dict[str, object]] = []
    seen_targets = {symbol_id}
    frontier = set(_callers_of(symbol_id))
    for hop in range(2, depth + 1):
        if not frontier:
            break
        next_frontier: set[str] = set()
        for mid in sorted(frontier):
            for t in graph_index.get_tests_for(mid):
                if t["relation"] != "calls":
                    continue
                transitive.append({
                    "symbol_id": t["symbol_id"],
                    "relation": "calls",
                    "file_path": t.get("file_path", ""),
                    "start_line": t.get("start_line", 0),
                    "end_line": t.get("end_line", 0),
                    "depth": hop,
                    "via_chain": [mid],
                })
            next_frontier |= _callers_of(mid)
        seen_targets |= frontier
        frontier = next_frontier - seen_targets

    matched = direct + mention_only + transitive
    files = sorted({t["file_path"] for t in matched if t["file_path"]})

    # Assertion lines: the no-MCP reviewer beat the graph run because it READ
    # the assertion (RefId.eq(&unsettled_txn.ref_id)) — surface them here.
    assertions: list[dict[str, object]] = []
    if include_assertions:
        chain_names = _short_name(symbol_id)
        for m in transitive:
            for mid in m.get("via_chain", []):
                chain_names |= _short_name(mid)
        for t in matched:
            for line_info in _extract_assertions(t):
                mentions = any(name and name in line_info["code"] for name in chain_names)
                line_info["mentions_chain"] = mentions
                line_info["test_symbol_id"] = t["symbol_id"]
                assertions.append(line_info)

    all_direct = len(direct) > 0
    any_transitive = len(transitive) > 0
    if all_direct:
        note = "direct test callers exist — regressions here are likely caught"
    elif any_transitive:
        note = (
            "no test calls this symbol directly, but tests exercise it through its callers "
            f"(depth<= {depth}) — read the assertions to confirm they cover your change"
        )
    else:
        note = "no test directly calls this symbol — changes are unverified by the suite"

    return {
        "symbol_id": symbol_id,
        "depth_used": depth,
        "tests_calling": direct,
        "tests_referencing_type": mention_only,
        "tests_transitive": transitive,
        "test_count": len(matched),
        "test_files": files,
        "assertions": assertions[:30],
        "assertions_truncated": max(0, len(assertions) - 30),
        "coverage_note": note,
    }


_ASSERT_RE = None
# python assert / unittest self.assertX / pytest.raises; JUnit assertX /
# assertThat / verify; jest/vitest expect(...)
import re as _re_mod  # noqa: E402

_NON_RUST_ASSERT_RE = _re_mod.compile(
    r"(^\s*assert\b|\bself\.assert\w*\(|\bpytest\.raises\(|\bassert[A-Z]\w*\(|\bassertThat\(|"
    r"\bverify\(|\bexpect\(|\bfail\()"
)


def _extract_assertions(test_row: dict) -> list[dict[str, object]]:
    """assert/expect/panic lines from a test symbol's source span on disk."""
    global _ASSERT_RE
    if _ASSERT_RE is None:
        import re as _re

        _ASSERT_RE = _re.compile(
            r"\b(assert!|assert_eq!|assert_ne!|assert_matches!|debug_assert|should_panic|expect\(|\.unwrap\(|panic!)"
        )

    meta = _get_symbol_metadata(test_row["symbol_id"]) or {}
    file_path = meta.get("file_path") or test_row.get("file_path") or ""
    start = int(meta.get("start_line") or test_row.get("start_line") or 0)
    end = int(meta.get("end_line") or test_row.get("end_line") or 0)
    if not file_path or not start:
        return []
    assert_re = _ASSERT_RE if file_path.endswith(".rs") else _NON_RUST_ASSERT_RE

    from pathlib import Path

    from app.core.config import settings

    root = Path(settings.codebase_root_path or "/repos/codebase").resolve()
    from app.core.repos import get_repo, is_multi_repo, repo_of

    if is_multi_repo():
        root = Path(get_repo(repo_of(test_row["symbol_id"])).path).resolve()
    try:
        target = (root / file_path).resolve()
        # file_path comes from the index, not the client — still refuse any
        # resolved path that escapes the repo root (defense in depth).
        if not target.is_relative_to(root):
            return []
        lines = target.read_text(errors="replace").splitlines()
    except OSError:
        return []

    out: list[dict[str, object]] = []
    for lineno in range(max(start, 1), min(end, len(lines)) + 1):
        raw = lines[lineno - 1]
        if assert_re.search(raw):
            out.append({
                "file_path": file_path,
                "line": lineno,
                "code": raw.strip()[:240],
            })
    return out


def find_hotspots(days: int = 30, limit: int = 15, min_churn: int = 3, module_prefix: str = "",
                  repo: str = "") -> dict[str, object]:
    """Rank files by combined risk: git churn (commits in last N days) x graph connectivity x missing test coverage. High churn + highly connected + untested = change hotspot — where regressions are most likely and review effort is best spent. Use this to prioritize review and test-writing. Multi-repo servers: each repo's own git history; optional repo restricts to one repository (hotspots then carry a repo field). Read-only, safe to call anytime."""
    limit = max(1, min(limit, 50))
    days = max(1, min(days, 365))
    repo_name, err = _repo_filter(repo)
    if err:
        return err

    from app.core.query_cache import cache_get, cache_set
    from app.core.repos import configured_repos, is_multi_repo

    cache_args = {"days": days, "limit": limit, "min_churn": min_churn, "module_prefix": module_prefix}
    if repo_name:
        cache_args["repo"] = repo_name
    cached = cache_get("hotspots", cache_args)
    if cached is not None:
        return cached

    from app.core.index_store import index_metadata_store

    if not is_multi_repo():
        try:
            from app.rag.ingestion.git_ingestor import get_file_churn
            churn = get_file_churn(days)
        except Exception as exc:
            return {"error": f"git history unavailable: {exc}"}
        snapshot = index_metadata_store.load_snapshot()
        if not snapshot:
            return {"error": "index snapshot unavailable — trigger a reindex"}
        hotspots = _repo_hotspots(None, snapshot.chunks, churn, days, min_churn, module_prefix)
    else:
        snapshot = index_metadata_store.load_snapshot()
        if not snapshot:
            return {"error": "index snapshot unavailable — trigger a reindex"}
        from app.core.repos import chunks_of
        from app.rag.ingestion.git_ingestor import get_file_churn

        hotspots = []
        errors: dict[str, str] = {}
        for cfg in configured_repos():
            if repo_name and cfg.name != repo_name:
                continue
            try:
                churn = get_file_churn(days, cfg.path)
            except Exception as exc:
                errors[cfg.name] = f"git history unavailable: {exc}"
                continue
            hotspots.extend(_repo_hotspots(cfg, chunks_of(snapshot.chunks, cfg.name), churn, days, min_churn,
                                           module_prefix))
        if errors and not hotspots and len(errors) == (1 if repo_name else len(configured_repos())):
            return {"error": "; ".join(f"{k}: {v}" for k, v in errors.items())}

    hotspots.sort(key=lambda h: h["score"], reverse=True)
    payload = {
        "window_days": days,
        "min_churn": min_churn,
        "hotspot_count": len(hotspots),
        "hotspots": hotspots[:limit],
        "method": "score = commits x min(top-symbol connections,100)/10 x test penalty (1.5/1.25/1.0) x incident factor (1 + 0.05 x fix-or-revert commits, capped 1.5)",
    }
    if repo_name and is_multi_repo():
        payload["repo"] = repo_name
    cache_set("hotspots", cache_args, payload, ttl=4*3600, tags=["graph", "git", "tests"])
    return payload


def _repo_hotspots(cfg, chunks: list, churn: dict[str, int], days: int, min_churn: int,
                   module_prefix: str) -> list[dict[str, object]]:
    """Hotspots of one repo (cfg None = single-repo mode: the historical
    calls, no repo arguments). File paths are repo-relative on both sides."""
    from app.core.repos import qualify

    repo_path = cfg.path if cfg is not None else None
    # Accept crate NAMES as prefixes: 'au-client' translates to the symbol-id
    # prefix 'crates::au::client' via the crate graph — name-built filters
    # silently matched nothing before
    if module_prefix:
        try:
            from app.rag.ingestion.crate_graph import load_crate_graph

            for info in (load_crate_graph(repo_path) if repo_path else load_crate_graph()).values():
                if module_prefix in (info.get("path"), info.get("path", "").removesuffix("/src")) or module_prefix == info.get("module_prefix"):
                    module_prefix = info["module_prefix"]
                    break
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)
        if cfg is not None:
            # stored ids are '<repo>//<id>': accept a prefix given either way
            module_prefix = qualify(cfg.name, module_prefix)

    file_symbols: dict[str, list] = {}
    for c in chunks:
        if not c.file_path or c.is_test or _is_noise_symbol(c.symbol_id):
            continue
        if c.kind not in ("fn", "impl"):
            continue
        if module_prefix and not c.symbol_id.startswith(module_prefix):
            continue
        file_symbols.setdefault(c.file_path, []).append(c)

    degrees = graph_index.get_symbol_degrees()
    test_counts = graph_index.get_test_caller_counts()

    # Incident history: commits whose subject says fix/hotfix/revert are
    # proven incident markers — files that keep needing them are riskier
    # than churn alone suggests.
    fix_counts: dict[str, int] = {}
    try:
        from app.rag.ingestion.git_ingestor import get_recent_history
        import re as _re
        _FIX_RE = _re.compile(r"\b(fix|hotfix|revert)\b", _re.IGNORECASE)
        for commit in (get_recent_history(days, repo_path) if repo_path else get_recent_history(days)):
            if _FIX_RE.search(commit.get("subject") or ""):
                for f in commit.get("files") or []:
                    fix_counts[f] = fix_counts.get(f, 0) + 1
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)

    # Ownership concentration: churn funneled through one author is a
    # bus-factor signal on top of raw churn.
    ownership: dict[str, dict] = {}
    try:
        from app.rag.ingestion.git_ingestor import get_ownership
        ownership = get_ownership(days, repo_path) if repo_path else get_ownership(days)
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)

    hotspots: list[dict[str, object]] = []
    for file_path, commit_count in churn.items():
        if commit_count < min_churn:
            continue
        symbols = file_symbols.get(file_path)
        if not symbols:
            continue
        max_sym = max(symbols, key=lambda c: degrees.get(c.symbol_id, 0))
        max_degree = degrees.get(max_sym.symbol_id, 0)
        file_degree = sum(degrees.get(c.symbol_id, 0) for c in symbols)
        anchor_tests = test_counts.get(max_sym.symbol_id, 0)
        untested_syms = sum(1 for c in symbols if test_counts.get(c.symbol_id, 0) == 0)
        untested_ratio = untested_syms / len(symbols)
        fix_commits = fix_counts.get(file_path, 0)
        own = ownership.get(file_path, {})
        top_author = own.get("top_author", "")
        top_author_share = own.get("top_author_share", 0.0)
        degree_factor = min(max_degree, 100) / 10
        # no floor: a zero-connection file must score zero — flooring at 1.0
        # made disconnected files rank as hotspots (mis/au/models.rs scored
        # 23.6 with zero connections, contradicting the method description)
        test_factor = 1.5 if anchor_tests == 0 else (1.25 if untested_ratio > 0.8 else 1.0)
        incident_factor = 1.0 + min(fix_commits, 10) * 0.05
        owner_factor = 1.1 if (top_author_share >= 0.8 and commit_count >= 5) else 1.0
        score = commit_count * max(degree_factor, 0.1) * test_factor * incident_factor * owner_factor
        entry: dict[str, object] = {
            "file_path": file_path,
            "score": round(score, 1),
            "components": {
                "commits": commit_count,
                "fix_or_revert_commits": fix_commits,
                "top_symbol_connections": max_degree,
                "file_total_connections": file_degree,
                "untested_symbol_ratio": round(untested_ratio, 2),
                "top_author": top_author,
                "top_author_share": top_author_share,
                "bus_factor": top_author_share >= 0.8 and commit_count >= 5,
            },
            "anchor_symbol": {
                "symbol_id": max_sym.symbol_id,
                "connections": max_degree,
                "test_callers": anchor_tests,
                "line_range": [max_sym.start_line, max_sym.end_line],
            },
            "symbol_count": len(symbols),
        }
        if cfg is not None:
            entry["repo"] = cfg.name
        hotspots.append(entry)
    return hotspots


def find_cycles(min_size: int = 2, limit: int = 10, repo: str = "") -> dict[str, object]:
    """Find dependency cycles between modules — strongly connected components in the module-level call/type graph. Circular dependencies make changes ripple unpredictably and block clean testing; use this to find refactoring targets. Optional repo: only modules of one indexed repository (multi-repo servers). Read-only, safe to call anytime."""
    limit = max(1, min(limit, 30))
    repo_name, err = _repo_filter(repo)
    if err:
        return err

    edges = graph_index.get_module_edges()
    from app.core.repos import id_prefix

    prefix = id_prefix(repo_name)
    if prefix:
        edges = [(a, b) for a, b in edges if a.startswith(prefix) and b.startswith(prefix)]
    if not edges:
        return {"cycles": [], "cycle_count": 0, "note": "no cross-module edges in the graph"}

    sccs = _sccs(edges, min_size)

    def cycle_score(comp: list[str]) -> int:
        comp_set = set(comp)
        return sum(1 for s, d in edges if s in comp_set and d in comp_set)

    sccs.sort(key=lambda c: (-cycle_score(c), c))
    cycles = [
        {
            "modules": comp,
            "module_count": len(comp),
            "internal_edges": cycle_score(comp),
        }
        for comp in sccs[:limit]
    ]
    return {
        "cycle_count": len(sccs),
        "cycles": cycles,
        "note": (
            f"{len(sccs)} strongly connected module group(s); largest has "
            f"{max((len(c) for c in sccs), default=0)} modules"
        ) if sccs else "no module-level cycles found — the dependency graph is acyclic at module level",
    }


def find_dead_code(limit: int = 50, module_prefix: str = "", repo: str = "") -> dict[str, object]:
    """Find symbols with zero inbound callers or type-references in the index — cleanup candidates and a parser-accuracy check (false positives usually point to missed edges from dynamic dispatch, macros, or trait objects). Excludes test files, pseudo-symbols, and main/entry functions. Optional: module_prefix to scope, limit (default 50), repo to restrict to one indexed repository (multi-repo servers; module_prefix is then relative to the repo)."""
    limit = max(1, min(limit, 200))
    repo_name, err = _repo_filter(repo)
    if err:
        return err
    from app.core.repos import configured_repos, has_repo_prefix, is_multi_repo, qualify

    # stored ids are '<repo>//<id>' with several repos: a plain module_prefix
    # applies inside the chosen repo (or every repo when none is given)
    if not is_multi_repo() or has_repo_prefix(module_prefix):
        prefixes = [module_prefix]
    elif repo_name:
        prefixes = [qualify(repo_name, module_prefix) if module_prefix else f"{repo_name}//"]
    else:
        prefixes = [f"{r.name}//{module_prefix}" for r in configured_repos()]
    with graph_index._active()._get_driver().session() as session:
        result = session.run(
            """
            MATCH (s:Symbol {gen: $gen})
            WHERE any(p IN $prefixes WHERE s.id STARTS WITH p)
              AND NOT EXISTS { ()-[:CALLS]->(s) }
              AND NOT EXISTS { ()-[:USES]->(s) }
              AND NOT s.id ENDS WITH '::file_summary'
              AND NOT s.id ENDS WITH '::module_exports'
              AND NOT s.id ENDS WITH '::main'
              AND NOT s.id CONTAINS 'test'
              AND NOT s.id ENDS WITH '::fn'
            RETURN s.id AS symbol_id,
                   [(s)-[:CALLS|USES]->(t) | t.id][0..5] AS calls_out
            ORDER BY size(calls_out) DESC
            LIMIT $limit
            """,
            gen=graph_index._active()._gen,
            prefixes=prefixes,
            limit=limit,
        )
        dead = [
            {
                "symbol_id": r["symbol_id"],
                "outgoing_connections": len(r["calls_out"]),
                "caveat": "no inbound edges in the index — verify against dynamic dispatch / macro callers before deleting",
            }
            for r in result
        ]
    from app.core.repos import annotate

    annotate(dead)
    return {
        "dead_symbols": dead,
        "count": len(dead),
        "caveat": "the index has no visibility into dyn-dispatch, macro-generated calls, or external crate consumers — treat as cleanup candidates, not a deletion list",
    }


def diff_modules(module_a: str, module_b: str) -> dict[str, object]:
    """Diff the symbol sets of two modules — finds drift between counterparts (e.g. a sync report generator vs its async version, a handler and its mirror). Returns symbols present in A but missing from B and vice versa, matched by short name. Use this to catch sync/async implementations that have drifted apart (fields or functions added to one but not the other). Provide module prefixes, e.g. 'dashboard::product::mis_report' and 'dashboard::product::generators'."""
    try:
        from app.core.index_store import index_metadata_store
        snapshot = index_metadata_store.load_snapshot()
    except Exception:
        return {"error": "index metadata store unavailable"}
    if not snapshot:
        return {"error": "no snapshot loaded"}

    def _symbols_for(prefix: str) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        p = prefix.strip().strip(":")
        for c in snapshot.chunks:
            sid = c.symbol_id
            if sid == p or sid.startswith(p + "::"):
                if c.kind in ("file_summary", "module_exports"):
                    continue
                # boilerplate exclusion: std trait impls (From, Display,
                # Serialize...) and per-module helper clones appear in every
                # module and dominated the drift score without meaning
                # anything — a 0.70 "drift" was 20x ist_day_start_utc +
                # From/from impls. Case-insensitive: Rust impls are TitleCase.
                short = sid.split("::")[-1]
                if short.lower() in _BOILERPLATE_SYMBOL_NAMES:
                    continue
                out.setdefault(short, []).append(sid)
        return out

    a = _symbols_for(module_a)
    b = _symbols_for(module_b)
    if not a:
        return {"error": f"no symbols found under '{module_a}' — check the prefix with search_symbols"}
    if not b:
        return {"error": f"no symbols found under '{module_b}' — check the prefix with search_symbols"}

    only_a = sorted({sid for name, sids in a.items() if name not in b for sid in sids})
    only_b = sorted({sid for name, sids in b.items() if name not in a for sid in sids})
    shared = sorted(set(a) & set(b))

    return {
        "module_a": module_a,
        "module_b": module_b,
        "symbols_a": len(a),
        "symbols_b": len(b),
        "shared_symbol_names": len(shared),
        "only_in_a": only_a[:100],
        "only_in_a_count": len(only_a),
        "only_in_b": only_b[:100],
        "only_in_b_count": len(only_b),
        "drift_score": round(len(only_a) + len(only_b)) / max(1, len(shared) + len(only_a) + len(only_b)),
        "boilerplate_excluded": sorted(_BOILERPLATE_SYMBOL_NAMES),
        "note": "only_in_a / only_in_b are the drift — counterparts missing from one side; std trait impls and common helper names are excluded from the score",
    }


def find_warnings_in_blast_radius(symbol_id: str, radius: int = 2, kinds: list[str] | None = None) -> dict[str, object]:
    """Find code warnings (TODO/FIXME/HACK comments, swallowed errors, stub functions, commented-out code, fail-open defaults) in a symbol's blast radius. This is the metal detector: bugs live in comments, dead code, and discarded Results — none visible in the dependency graph. Use during PR review or incident triage on hotspots. Detector kinds include 'dropped_future' (let _ = …await — result discarded), 'error_mask' (map_err(|_e| …) — the error is erased), and 'constant_return' (decision fns that always return the same value, like is_enabled -> true). Non-Rust languages (CODEGRAPH_LANGUAGES) add: 'broad_except' (bare except / except BaseException, catch Throwable), 'suppressed_warning' (@SuppressWarnings, @ts-ignore, eslint-disable, # type: ignore, # noqa), 'type_escape' (TS `as any`); 'error_swallow' covers except…: pass and empty catch blocks. Provide the full symbol_id. Optional: radius (default 2, max 3 — how many dependency hops to include), kinds=['todo','fixme','hack','xxx','commented_code','error_swallow','fail_open','stub_fn','unsafe_block','ffi_boundary','panic_path','unwrap_density','dropped_future','error_mask','constant_return','broad_except','suppressed_warning','type_escape'] to filter."""
    if not graph_index.has_symbol(symbol_id):
        return {"error": f"Symbol '{symbol_id}' not found in the graph index.", "symbol_id": symbol_id, "hint": "Use search_symbols to find the correct symbol_id."}
    radius = max(1, min(int(radius), 3))

    # Collect the neighborhood up to `radius` hops, both directions.
    frontier = {symbol_id}
    seen = {symbol_id}
    for _ in range(radius):
        next_frontier: set[str] = set()
        for sym in frontier:
            neighborhood = (
                graph_index.get_blast_radius(sym)
                if hasattr(graph_index, "get_blast_radius")
                else graph_index.get_neighbors(sym)
            )
            result = neighborhood.model_dump() if hasattr(neighborhood, "model_dump") else neighborhood
            for group in ("upstream", "downstream", "used_by", "uses"):
                for entry in result.get(group, []):
                    target = entry.get("symbol_id") if isinstance(entry, dict) else entry
                    if target and target not in seen:
                        seen.add(target)
                        next_frontier.add(target)
        frontier = next_frontier
        if not frontier:
            break

    try:
        from app.rag.ingestion import observation_store
        observations = observation_store.get_observations_for_symbols(sorted(seen), kinds=kinds)
    except Exception:
        return {"error": "observation store unavailable", "symbol_id": symbol_id, "hint": "Postgres may be down"}

    by_symbol: dict[str, list[dict]] = {}
    for o in observations:
        by_symbol.setdefault(o["symbol_id"], []).append(
            {"kind": o["kind"], "file_path": o["file_path"], "line": o["line"], "detail": o["detail"]}
        )
    kind_counts: dict[str, int] = {}
    for o in observations:
        kind_counts[o["kind"]] = kind_counts.get(o["kind"], 0) + 1

    return {
        "symbol_id": symbol_id,
        "radius": radius,
        "symbols_scanned": len(seen),
        "warnings_total": len(observations),
        "warnings_by_kind": kind_counts,
        "warnings": by_symbol,
    }
