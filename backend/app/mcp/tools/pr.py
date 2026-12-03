"""PR-review tools: diff analysis, recent changes, stacktrace resolution.

Read-only: no write, index, file, cargo, or mutation operations
(the submit_* feedback tools write only to the feedback tables).
"""

import logging

from app.mcp.tools._common import _attach_stale_warning, _symbol_chunk
from app.mcp.tools.blast_radius import _upstream_count_for, get_blast_radius
from app.rag.retrieval.graph import graph_index

logger = logging.getLogger(__name__)


def recent_changes_near(symbol_id: str, days: int = 14, include_blast_radius: bool = True) -> dict[str, object]:
    """Commits from the last N days touching a symbol — directly (same file) or through its blast radius (files of 1-hop callers/callees/type-referencers). Use this before changing a symbol to see recent activity and who else has been working nearby. Provide the full symbol_id. Default window: 14 days. Read-only, safe to call anytime."""
    symbol_id = symbol_id.strip()
    if not symbol_id:
        return {"error": "symbol_id is required"}
    days = max(1, min(days, 180))

    chunk = _symbol_chunk(symbol_id)
    if chunk is None:
        return {"error": f"unknown symbol_id: {symbol_id} — call search_symbols first for the exact id"}

    # multi-repo: git history, co-change and neighbor files are the symbol's
    # own repository's (paths are repo-relative)
    from app.core.repos import get_repo, in_repo, is_multi_repo, repo_of

    repo_name = repo_of(symbol_id) if is_multi_repo() else None
    repo_path = get_repo(repo_name).path if repo_name else None

    direct_files = {chunk.file_path}
    neighbor_files: set[str] = set()
    if include_blast_radius:
        neighborhood = graph_index.get_blast_radius(symbol_id)
        for nid in list(neighborhood.upstream) + list(neighborhood.downstream) + list(neighborhood.used_by) + list(neighborhood.uses):
            if repo_name and not in_repo(nid, repo_name):
                continue  # another repo's file (HTTP link) — not in this history
            nchunk = _symbol_chunk(nid)
            if nchunk and nchunk.file_path not in direct_files:
                neighbor_files.add(nchunk.file_path)

    try:
        from app.rag.ingestion.git_ingestor import get_recent_history
        history = get_recent_history(days, repo_path) if repo_path else get_recent_history(days)
    except Exception as exc:
        return {"error": f"git history unavailable: {exc}"}

    direct_commits: list[dict[str, object]] = []
    nearby_commits: list[dict[str, object]] = []
    seen: set[str] = set()
    for commit in history:
        files = set(commit.get("files") or [])
        hit_direct = files & direct_files
        hit_nearby = files & neighbor_files
        if not (hit_direct or hit_nearby) or commit["hash"] in seen:
            continue
        seen.add(commit["hash"])
        entry = {
            "hash": commit["hash"][:12],
            "date": str(commit["date"])[:10],
            "author": commit["author"],
            "subject": commit["subject"],
        }
        if hit_direct:
            entry["touched"] = sorted(hit_direct)
            direct_commits.append(entry)
        else:
            entry["touched"] = sorted(hit_nearby)
            nearby_commits.append(entry)

    direct_commits.sort(key=lambda c: c["date"], reverse=True)
    nearby_commits.sort(key=lambda c: c["date"], reverse=True)
    result: dict[str, object] = {
        "symbol_id": symbol_id,
        "file_path": chunk.file_path,
        "line_range": [chunk.start_line, chunk.end_line],
        "window_days": days,
        "direct_commits": direct_commits[:25],
        "direct_commit_count": len(direct_commits),
        "blast_radius_commits": nearby_commits[:25],
        "blast_radius_commit_count": len(nearby_commits),
        "blast_radius_files_checked": len(neighbor_files),
        "note": (
            "recent activity on this symbol's file — coordinate before changing"
            if direct_commits
            else "no direct commits in window; blast-radius activity only"
        ),
    }
    if repo_name:
        result["repo"] = repo_name

    # Co-change partners: files that ship with this one — review them together.
    try:
        from app.rag.ingestion.git_ingestor import get_co_change_pairs
        pairs = get_co_change_pairs(days, repo_path) if repo_path else get_co_change_pairs(days)
        partners: dict[str, int] = {}
        for (a, b), n in pairs.items():
            if a == chunk.file_path:
                partners[b] = n
            elif b == chunk.file_path:
                partners[a] = n
        if partners:
            top = sorted(partners.items(), key=lambda kv: -kv[1])[:3]
            result["co_change_partners"] = [
                {"file_path": f, "shared_commits": n} for f, n in top
            ]
            result["co_change_note"] = (
                "these files changed together with this one — review them in the same pass"
            )
    except Exception:
        logger.debug("co-change partner lookup failed for %s", symbol_id, exc_info=True)

    return result


# ============================================================================
# Idea 6: MCP tool chaining — analyze_pr_diff
# ============================================================================

def _infer_diff_repo(diff_text: str) -> tuple[str | None, dict | None]:
    """Multi-repo: which repository a diff belongs to — the repo where most
    of its paths exist (indexed or in the checkout). (name, None) or
    (None, error payload)."""
    from app.core.index_store import index_metadata_store
    from app.core.repos import chunk_repo, repo_for_paths, repo_names
    from app.rag.diff_parser import parse_unified_diff

    paths: list[str] = []
    for patch in parse_unified_diff(diff_text):
        for p in (patch.old_path, patch.new_path):
            if p and p not in paths:
                paths.append(p)
    indexed: dict[str, set[str]] = {}
    try:
        snapshot = index_metadata_store.load_snapshot()
        for c in (snapshot.chunks if snapshot else []):
            indexed.setdefault(chunk_repo(c), set()).add(c.file_path)
    except Exception:
        logger.debug("diff repo inference: snapshot unavailable", exc_info=True)
    name, scores = repo_for_paths(paths, snapshot_files=indexed)
    if name:
        return name, None
    return None, {
        "error": "cannot tell which repository this diff belongs to"
                 + (" — its paths match several repos equally" if any(scores.values()) else " — no repo has its paths"),
        "hint": f"pass repo=<name>; configured repos: {', '.join(repo_names())}",
        "repo_match_scores": scores,
    }


def analyze_pr_diff(diff_text: str, max_symbols: int = 10, pr_mode: bool = True, overlay: bool = True,
                    repo: str = "") -> dict[str, object]:
    """Analyze a git diff and return changed symbols with blast radius in one call. This is a chained tool that: (1) parses the diff for function/struct/trait names, (2) resolves them against the graph, (3) gets blast radius for each resolved symbol, (4) returns a combined impact report. PR mode (default) classifies every symbol as removed/added/renamed/modified: removed and renamed symbols are resolved against the master index (renames report old_symbol_id + renamed_to so you query callers of the OLD name), added symbols are listed as 'not in index'. Overlay (default on) rebuilds the post-PR version of each changed file in memory (server checkout + diff) and adds an `overlay` section: added/removed symbols, signature changes, NEW call edges the PR introduces (including new callers of existing symbols), removed edges, and per-symbol blast radius = indexed callers + PR-new callers - PR-removed callers; files whose base does not match fall back to hunk-only parsing and are listed in overlay.fallback_files. Multi-repo servers: pass repo (the repository the diff belongs to); when omitted it is inferred from the diff's paths, and an ambiguous diff is an error with a hint. Use this instead of calling search_symbols + get_blast_radius separately. Provide the full git diff text."""
    from app.core.repos import is_multi_repo
    from app.mcp.tools._common import _repo_filter
    from app.rag.diff_parser import resolve_diff_symbols

    repo_name, err = _repo_filter(repo)
    if err:
        return err
    if not is_multi_repo():
        resolved = resolve_diff_symbols(diff_text, graph_index)
        repo_name = None
    else:
        if not repo_name:
            repo_name, err = _infer_diff_repo(diff_text)
            if err:
                return err
        from app.rag.repo_view import RepoGraphView, qualify_resolved

        resolved = qualify_resolved(resolve_diff_symbols(diff_text, RepoGraphView(graph_index, repo_name)), repo_name)

    renamed = resolved.get("renamed_symbols", [])
    blast_radius_results: list[dict] = []
    for sym in resolved["changed_symbols"][:max_symbols]:
        sid = sym["symbol_id"]
        br = get_blast_radius(sid)
        if "error" not in br:
            blast_radius_results.append({
                "symbol_id": sid,
                "short_name": sym["short_name"],
                "status": sym["status"],
                "change_type": sym.get("change_type", "unknown"),
                "symbol_type": sym.get("symbol_type", "unknown"),
                "change_details": sym.get("change_details", ""),
                "risk_score": br.get("risk_score", "unknown"),
                "risk_factors": br.get("risk_factors", {}),
                "total_connections": br.get("total_connections", 0),
                "upstream_count": br.get("total_upstream", 0),
                "downstream_count": br.get("total_downstream", 0),
                "file_path": br.get("file_path", ""),
            })

    # Renamed symbols: the blast radius lives on the OLD id — that's what
    # callers still reference until this PR merges.
    renamed_blast: list[dict] = []
    for sym in renamed[:max_symbols]:
        sid = sym.get("symbol_id", "")
        if not sid:
            renamed_blast.append({**sym, "risk_score": "unknown"})
            continue
        br = get_blast_radius(sid)
        renamed_blast.append({
            **sym,
            "risk_score": br.get("risk_score", "unknown"),
            "total_connections": br.get("total_connections", 0),
            "upstream_count": br.get("total_upstream", 0),
        })

    pr_breakdown = None
    if pr_mode:
        pr_breakdown = {
            "removed_from_master": [
                {"symbol_id": s.get("symbol_id"), "short_name": s.get("short_name"),
                 "upstream_count": _upstream_count_for(s.get("symbol_id", ""))}
                for s in resolved.get("deleted_symbols", [])
            ],
            "renamed": [
                {"old_symbol_id": s.get("symbol_id"), "renamed_to": s.get("renamed_to"),
                 "found_in_master": s.get("found_in_graph", False),
                 "upstream_count": _upstream_count_for(s.get("symbol_id", ""))}
                for s in renamed
            ],
            "added_not_in_index": [
                {"short_name": s.get("short_name"), "note": "new symbol — no callers in master"}
                for s in resolved.get("new_symbols", [])
            ],
            "modified_in_master": [
                {"symbol_id": r.get("symbol_id"), "short_name": r.get("short_name"),
                 "change_type": r.get("change_type")}
                for r in blast_radius_results
            ],
        }

    overlay_section: dict[str, object] | None = None
    if overlay:
        try:
            from app.rag.overlay import build_pr_overlay

            if repo_name:
                from app.core.repos import get_repo

                overlay_section = build_pr_overlay(diff_text, graph_index, max_symbols=max_symbols,
                                                   root=get_repo(repo_name).path or None, repo=repo_name)
            else:
                overlay_section = build_pr_overlay(diff_text, graph_index, max_symbols=max_symbols)
        except Exception as exc:  # the overlay is additive — never fail the tool over it
            logger.warning("PR overlay failed", exc_info=True)
            overlay_section = {"enabled": True, "status": "error", "note": f"overlay failed: {exc.__class__.__name__}"}

    out = {
        "overlay": overlay_section if overlay else {"enabled": False},
        "changed_files": resolved["changed_files"],
        "resolved_symbols": blast_radius_results,
        "renamed_symbols": renamed_blast,
        "new_symbols_not_in_index": resolved["new_symbols"],
        "deleted_symbols": resolved["deleted_symbols"],
        "pr_breakdown": pr_breakdown,
        "summary": resolved["summary"],
        "high_risk_symbols": [r for r in blast_radius_results if r.get("risk_score") in ("high", "critical")],
        "change_type_breakdown": resolved.get("summary", {}).get("change_type_breakdown", {}),
    }
    if repo_name:
        out["repo"] = repo_name
        return _attach_stale_warning(out, repo=repo_name)
    return _attach_stale_warning(out)


def resolve_stacktrace(stacktrace: str, include_neighborhood: bool = False) -> dict[str, object]:
    """Map crash stacktraces or file:line log entries to graph symbols. Provide raw stacktrace text — every frame found is resolved to the innermost enclosing symbol with its location. Formats: Rust panic backtraces ('path/to/file.rs:LINE'); when the language is indexed (CODEGRAPH_LANGUAGES), Python tracebacks ('File "x.py", line N, in f'), Java ('at com.x.Foo.bar(Foo.java:42)'), and JS/TS ('at fn (src/x.ts:10:5)'). Use this during incidents to go from a crash to the code neighborhood in one call. Optional: include_neighborhood=true adds a compact blast-radius summary per frame."""
    import re as _re

    from app.core.index_store import index_metadata_store

    # strip './' prefixes — Rust panic output uses them, and the exact-match
    # against indexed paths (never ./-prefixed) silently failed (regression
    # from the path-strictness fix)
    frames = [
        (f.removeprefix("./").removeprefix("/"), ln)
        for f, ln in _re.findall(r"([A-Za-z0-9_./-]+\.rs):(\d+)", stacktrace)
    ]
    # other indexed languages (CODEGRAPH_LANGUAGES) — empty for rust-only
    lang_frames: list[tuple[object, object]] = []
    lang_names: list[str] = []
    try:
        from app.rag.languages import active_languages, get_adapter

        for lang in active_languages():
            if lang == "rust":
                continue
            adapter = get_adapter(lang)
            if not adapter.supports_stacktrace:
                continue
            lang_names.append(lang)
            lang_frames.extend((adapter, fr) for fr in adapter.parse_stack_frames(stacktrace))
    except Exception:
        logger.debug("language stack-frame parsing unavailable", exc_info=True)
    if not frames and not lang_frames:
        if lang_names:
            return {"error": "no stack frames found in the stacktrace text — looked for rust 'file.rs:line'"
                             + "".join(f", {n}" for n in lang_names) + " frame formats"}
        return {"error": "no 'file.rs:line' frames found in the stacktrace text"}

    snapshot = index_metadata_store.load_snapshot()
    if not snapshot:
        return {"error": "no index snapshot loaded"}

    by_file: dict[str, list] = {}
    for c in snapshot.chunks:
        by_file.setdefault(c.file_path, []).append(c)

    resolved: list[dict] = []
    seen: set[str] = set()
    for file_path, line_str in frames:
        line = int(line_str)
        candidates = [
            c for c in by_file.get(file_path, [])
            if c.start_line <= line <= c.end_line and c.kind in ("fn", "method", "struct", "enum", "trait", "impl", "module")
        ]
        if not candidates:
            # tolerate path prefix differences (leading crates/, src/) — but
            # only on full path-segment boundaries: a bare endswith made a
            # nonexistent 'tag_generation.rs' resolve into
            # process_tag_generation_file.rs (a fabricated frame match)
            suffix = file_path.rsplit("/", 2)[-1] if "/" in file_path else None
            if suffix and "/" in suffix:
                candidates = [
                    c for c in snapshot.chunks
                    if c.file_path.endswith("/" + suffix) and c.start_line <= line <= c.end_line
                ]
        if not candidates:
            resolved.append({"file_path": file_path, "line": line, "symbol_id": None,
                             "note": "no enclosing symbol in the index"})
            continue
        innermost = max(candidates, key=lambda c: c.start_line)
        key = f"{innermost.symbol_id}:{line}"
        if key in seen:
            continue
        seen.add(key)
        entry = {
            "file_path": file_path,
            "line": line,
            "symbol_id": innermost.symbol_id,
            "kind": innermost.kind,
            "symbol_lines": [innermost.start_line, innermost.end_line],
        }
        if include_neighborhood and graph_index.has_symbol(innermost.symbol_id):
            br = get_blast_radius(innermost.symbol_id, summary_only=True)
            entry["callers"] = br.get("callers_direct_count", 0)
            entry["type_references"] = br.get("type_reference_count", 0)
            entry["risk_score"] = br.get("risk_score", "unknown")
        resolved.append(entry)

    for adapter, frame in lang_frames:
        entry = _resolve_language_frame(adapter, frame, by_file, snapshot)
        if entry.get("symbol_id"):
            key = f"{entry['symbol_id']}:{entry['line']}"
            if key in seen:
                continue
            seen.add(key)
            if include_neighborhood and graph_index.has_symbol(entry["symbol_id"]):
                br = get_blast_radius(entry["symbol_id"], summary_only=True)
                entry["callers"] = br.get("callers_direct_count", 0)
                entry["type_references"] = br.get("type_reference_count", 0)
                entry["risk_score"] = br.get("risk_score", "unknown")
        resolved.append(entry)

    return {
        "frames_found": len(frames) + len(lang_frames),
        "resolved": len([r for r in resolved if r.get("symbol_id")]),
        "frames": resolved,
    }


def _resolve_language_frame(adapter, frame, by_file: dict, snapshot) -> dict:
    """One non-Rust frame -> innermost enclosing symbol. Paths in tracebacks
    are often absolute (/srv/app/src/x.py) or package-relative (com/x/Foo.java):
    match indexed paths on full segment boundaries, longest match wins, and
    an ambiguous tie resolves to nothing rather than a guess."""
    path = frame.file_path.replace("\\", "/")
    line = frame.line
    entry: dict[str, object] = {"file_path": path, "line": line, "language": adapter.name}
    if frame.function:
        entry["function"] = frame.function
    lang_files = [f for f, cs in by_file.items() if cs and cs[0].language == adapter.name]
    matched = path if path in by_file else None
    if matched is None:
        stripped = path.lstrip("/")
        hits = [f for f in lang_files if stripped.endswith("/" + f) or f.endswith("/" + stripped) or f == stripped]
        if hits:
            best = max(len(f) for f in hits)
            top = [f for f in hits if len(f) == best]
            if len(top) == 1:
                matched = top[0]
            else:
                entry["symbol_id"] = None
                entry["note"] = f"ambiguous file match: {sorted(top)[:5]}"
                return entry
    if matched is None:
        entry["symbol_id"] = None
        entry["note"] = "no indexed file matches this frame"
        return entry
    entry["file_path"] = matched
    kinds = adapter.body_kinds | adapter.type_kinds
    candidates = [c for c in by_file.get(matched, []) if c.start_line <= line <= c.end_line and c.kind in kinds]
    if not candidates:
        entry["symbol_id"] = None
        entry["note"] = "no enclosing symbol in the index"
        return entry
    innermost = max(candidates, key=lambda c: (c.start_line, -c.end_line))
    entry.update({
        "symbol_id": innermost.symbol_id,
        "kind": innermost.kind,
        "symbol_lines": [innermost.start_line, innermost.end_line],
    })
    return entry
