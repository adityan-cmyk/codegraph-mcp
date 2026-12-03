"""PR overlay — an in-memory, post-PR view of the files a diff touches.

analyze_pr_diff on its own resolves changed names against the main-branch
index, so anything the PR introduces (new symbols, NEW callers of existing
symbols, changed signatures) is invisible. The overlay closes that gap
without touching the live indexes:

1. Reconstruct each changed file's post-PR content: the base file comes from
   the server checkout (settings.codebase_root_path) and the diff hunks are
   applied by the strict applier in diff_parser (context must match exactly;
   line offsets are tolerated, fuzz is not). New files come entirely from the
   diff; deleted files' base comes from the diff's '-' lines. A file whose
   base is missing or whose context does not match falls back to the
   hunk-only parsing analyze_pr_diff already does — reported per file.
2. Run the language adapter (CODEGRAPH_LANGUAGES / file extension) on BOTH
   the base and the post-PR content, then resolve references with the same
   resolvers the indexer uses (Rust regex builder; tree-sitter resolver for
   the other languages) against (overlay symbols ∪ indexed symbols of every
   untouched file). Running the identical resolver on both sides means the
   base→post edge delta is the PR's own effect, not resolver drift.
3. Report added / removed symbols, signature changes, body-only changes,
   new and removed CALLS/USES edges, and per changed symbol:
   blast radius = indexed callers ∪ PR-new callers − PR-removed callers.

Bounded (files, bytes per file, total bytes, list sizes) and read-only: it
reads source files under the checkout root and the index snapshot, and never
writes anything.

Limits come from Settings (app/core/config.py), env-overridable:
  CODEGRAPH_PR_OVERLAY_MAX_FILES        default 50
  CODEGRAPH_PR_OVERLAY_MAX_FILE_BYTES   default 1_000_000
  CODEGRAPH_PR_OVERLAY_MAX_TOTAL_BYTES  default 8_000_000
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from app.rag.diff_parser import FilePatch, PatchApplyError, apply_hunks, parse_unified_diff
from app.schemas.codebase import GRAPH_SKIP_KINDS, CodeChunk, is_graph_eligible

logger = logging.getLogger(__name__)

_MAX_LIST = 50


def _positive(value, default: int) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def overlay_limits() -> dict[str, int]:
    from app.core.config import settings

    return {
        "max_files": _positive(settings.codegraph_pr_overlay_max_files, 50),
        "max_file_bytes": _positive(settings.codegraph_pr_overlay_max_file_bytes, 1_000_000),
        "max_total_bytes": _positive(settings.codegraph_pr_overlay_max_total_bytes, 8_000_000),
        "max_list": _MAX_LIST,
    }


@dataclass
class _Side:
    path: str
    adapter: object
    fx: object  # FileExtraction
    source: str


# --- signatures ---------------------------------------------------------------

_LEADING_NOISE = ("//", "#", "/*", "*", "@")


def signature_of(chunk: CodeChunk) -> str:
    """The declaration head of a symbol, whitespace-normalized: leading
    comments / attributes / decorators dropped, cut at the body opener
    (':' at bracket depth 0 for Python, '{' or ';' otherwise)."""
    lines = chunk.content.split("\n")
    i = 0
    while i < len(lines) and (not lines[i].strip() or lines[i].strip().startswith(_LEADING_NOISE)):
        i += 1
    text = "\n".join(lines[i:])
    python = chunk.language == "python"
    depth = 0
    end = len(text)
    for idx, ch in enumerate(text):
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif depth <= 0:
            if python and ch == ":":
                end = idx + 1
                break
            if not python and ch in "{;":
                end = idx
                break
    return " ".join(text[:end].split())[:400]


def _normalized(content: str) -> str:
    return " ".join(content.split())


# --- base / post reconstruction -------------------------------------------------


def _read_base(root: str | None, rel: str, max_bytes: int) -> tuple[str | None, str | None]:
    """(text, None) or (None, reason). Only paths strictly inside the root."""
    if not root:
        return None, "no server checkout configured (CODEBASE_ROOT_PATH) — cannot reconstruct the post-PR file"
    parts = rel.split("/")
    if rel.startswith("/") or "\\" in rel or any(p in ("", ".", "..") for p in parts):
        return None, "unsafe path in diff — refused"
    try:
        root_r = Path(root).resolve()
        target = (root_r / rel).resolve()
        if not target.is_relative_to(root_r):
            return None, "path escapes the checkout root — refused"
        if not target.is_file():
            return None, "base file not found in server checkout"
        if target.stat().st_size > max_bytes:
            return None, f"base file larger than {max_bytes} bytes"
        return target.read_text(encoding="utf-8", errors="replace"), None
    except OSError as exc:
        return None, f"base file unreadable: {exc.__class__.__name__}"


def _reconstruct(patch: FilePatch, root: str | None, max_bytes: int) -> tuple[str, str, str, int, str | None]:
    """(mode, base_text, post_text, offset, fallback_reason)."""
    if patch.is_new or patch.old_path is None:
        try:
            post, _ = apply_hunks("", patch.hunks)
        except PatchApplyError as exc:
            return "hunk_only", "", "", 0, str(exc)
        return "new_file", "", post, 0, None
    if patch.is_deleted or patch.new_path is None:
        base = "\n".join(line for h in patch.hunks for line in h.old_lines())
        if patch.hunks and patch.hunks[0].old_start <= 1:
            return "deleted_file", base + ("\n" if base else ""), "", 0, None
        text, reason = _read_base(root, patch.old_path, max_bytes)
        if text is None:
            return "hunk_only", "", "", 0, reason
        return "deleted_file", text, "", 0, None
    base, reason = _read_base(root, patch.old_path, max_bytes)
    if base is None:
        return "hunk_only", "", "", 0, reason
    if not patch.hunks:  # pure rename
        return "reconstructed", base, base, 0, None
    try:
        post, offset = apply_hunks(base, patch.hunks)
    except PatchApplyError as exc:
        return "hunk_only", "", "", 0, str(exc)
    return "reconstructed", base, post, offset, None


# --- edges --------------------------------------------------------------------


def _rust_edges(sides: list[_Side], universe: list[CodeChunk]) -> set[tuple[str, str, str]]:
    """The indexer's own Rust regex edge builder, over the given universe."""
    if not sides:
        return set()
    from app.rag import indexing_service as ix
    from app.rag.ingestion.tree_sitter import _extract_use_statements

    legacy = [c for c in universe if c.language in ("rust", "sql")]
    name_index = ix._build_name_index(legacy)
    path_index = ix._build_path_index(legacy)
    edges: set[tuple[str, str, str]] = set()
    for side in sides:
        import_map = ix._build_import_map(_extract_use_statements(side.source))
        for chunk in side.fx.chunks:
            if ix._should_skip_edge_extraction(chunk):
                continue
            for target in ix._extract_call_targets(chunk, name_index, path_index, import_map):
                edges.add((chunk.symbol_id, target, "calls"))
            for target, _modes in ix._extract_type_references_with_modes(chunk, name_index, import_map):
                edges.add((chunk.symbol_id, target, "uses"))
    return edges


def _adapter_edges(sides: list[_Side], universe: list[CodeChunk]) -> set[tuple[str, str, str]]:
    if not sides:
        return set()
    from app.rag.languages.resolve import resolve_edges

    extractions = {s.path: s.fx for s in sides}
    adapters = {s.adapter.name: s.adapter for s in sides}
    return {
        (e.source_symbol_id, e.target_symbol_id, e.relation)
        for e in resolve_edges(extractions, universe, adapters)
    }


def _side_edges(sides: list[_Side], universe: list[CodeChunk]) -> tuple[set[tuple[str, str, str]], list[str]]:
    errors: list[str] = []
    edges: set[tuple[str, str, str]] = set()
    rust = [s for s in sides if s.fx.refs is None]
    other = [s for s in sides if s.fx.refs is not None]
    for label, fn, group in (("rust", _rust_edges, rust), ("adapter", _adapter_edges, other)):
        try:
            edges |= fn(group, universe)
        except Exception as exc:  # never fail the whole tool over edge resolution
            logger.warning("PR overlay: %s edge resolution failed", label, exc_info=True)
            errors.append(f"{label} edge resolution failed: {exc.__class__.__name__}")
    return edges, errors


def _symbols(sides: list[_Side]) -> dict[str, CodeChunk]:
    out: dict[str, CodeChunk] = {}
    for side in sides:
        for c in side.fx.chunks:
            if c.kind in GRAPH_SKIP_KINDS or not is_graph_eligible(c):
                continue
            out.setdefault(c.symbol_id, c)
    return out


def _indexed_dependents(graph_index, symbol_id: str) -> set[str]:
    try:
        n = graph_index.get_blast_radius(symbol_id)
    except Exception:
        logger.debug("PR overlay: blast radius unavailable for %s", symbol_id, exc_info=True)
        return set()
    return set(n.upstream) | set(n.used_by)


# --- entry point ----------------------------------------------------------------


def build_pr_overlay(diff_text: str, graph_index, *, max_symbols: int = 10, root: str | None = None,
                     repo: str | None = None) -> dict[str, object]:
    """Post-PR overlay for a unified diff. See the module docstring.

    repo (multi-repo): the repository the diff belongs to — its checkout is
    `root`, its languages are used, and the overlay runs in its LOCAL id
    space (app.rag.repo_view); every id in the result is then repo-prefixed."""
    from app.core.repos import id_prefix

    if repo and id_prefix(repo):
        from app.rag.repo_view import RepoGraphView

        result = _build_pr_overlay(diff_text, RepoGraphView(graph_index, repo), max_symbols=max_symbols,
                                   root=root, repo=repo)
        return _qualify_overlay(result, repo)
    return _build_pr_overlay(diff_text, graph_index, max_symbols=max_symbols, root=root)


def _qualify_overlay(result: dict[str, object], repo: str) -> dict[str, object]:
    from app.core.repos import qualify

    def q(sid):
        return qualify(repo, sid) if isinstance(sid, str) else sid

    for key in ("added_symbols", "removed_symbols", "signature_changes", "body_changes"):
        for item in result.get(key) or []:
            item["symbol_id"] = q(item.get("symbol_id"))
    for key in ("new_call_edges", "removed_call_edges", "new_uses_edges", "removed_uses_edges"):
        for item in result.get(key) or []:
            item["source"], item["target"] = q(item.get("source")), q(item.get("target"))
    callers = result.get("new_callers_of_existing_symbols")
    if isinstance(callers, dict):
        result["new_callers_of_existing_symbols"] = {q(k): [q(v) for v in vals] for k, vals in callers.items()}
    for item in result.get("blast_radius") or []:
        item["symbol_id"] = q(item.get("symbol_id"))
        for key in ("pr_new_callers", "pr_removed_callers", "callers", "callers_not_touched_by_pr"):
            item[key] = [q(v) for v in item.get(key) or []]
    result["repo"] = repo
    return result


def _build_pr_overlay(diff_text: str, graph_index, *, max_symbols: int = 10, root: str | None = None,
                      repo: str | None = None) -> dict[str, object]:
    from app.rag.languages import active_languages, adapter_for_path, configured_languages, get_adapter

    limits = overlay_limits()
    result: dict[str, object] = {"enabled": True, "limits": limits}
    if len(diff_text.encode("utf-8", errors="replace")) > limits["max_total_bytes"]:
        result.update(status="skipped", note=f"diff larger than {limits['max_total_bytes']} bytes — overlay skipped")
        return result

    if root is None:
        from app.core.config import settings

        root = getattr(settings, "codebase_root_path", None)

    adapters = []
    unavailable: dict[str, str] = {}
    if repo:
        from app.core.repos import get_repo

        try:
            languages = configured_languages(root, get_repo(repo).languages)
        except Exception:
            languages = active_languages()
    else:
        languages = active_languages()
    for lang in languages:
        try:
            adapter = get_adapter(lang)
            if lang in ("python", "java", "typescript"):
                from app.rag.languages._treesitter import ensure_available

                ensure_available(lang)
            adapters.append(adapter)
        except Exception as exc:
            unavailable[lang] = exc.__class__.__name__

    files: list[dict[str, object]] = []
    base_sides: list[_Side] = []
    post_sides: list[_Side] = []
    touched_paths: set[str] = set()
    total_bytes = 0
    source_files = 0
    for patch in parse_unified_diff(diff_text):
        entry: dict[str, object] = {"path": patch.path}
        if patch.old_path and patch.new_path and patch.old_path != patch.new_path:
            entry["old_path"] = patch.old_path
        new_adapter = adapter_for_path(patch.new_path, adapters) if patch.new_path else None
        old_adapter = adapter_for_path(patch.old_path, adapters) if patch.old_path else None
        adapter = new_adapter or old_adapter
        if patch.is_binary or adapter is None:
            entry.update(mode="skipped", reason="binary file" if patch.is_binary
                         else "not a source file of an enabled language (CODEGRAPH_LANGUAGES)")
            files.append(entry)
            continue
        entry["language"] = adapter.name
        source_files += 1
        if source_files > limits["max_files"]:
            entry.update(mode="hunk_only", reason=f"overlay file limit ({limits['max_files']}) reached")
            files.append(entry)
            continue
        mode, base, post, offset, reason = _reconstruct(patch, root, limits["max_file_bytes"])
        size = len(base.encode("utf-8", errors="replace")) + len(post.encode("utf-8", errors="replace"))
        if reason is None and len(post.encode("utf-8", errors="replace")) > limits["max_file_bytes"]:
            mode, reason = "hunk_only", f"post-PR file larger than {limits['max_file_bytes']} bytes"
        if reason is None and total_bytes + size > limits["max_total_bytes"]:
            mode, reason = "hunk_only", f"overlay byte budget ({limits['max_total_bytes']}) exhausted"
        if reason is not None:
            entry.update(mode="hunk_only", reason=reason)
            files.append(entry)
            continue
        try:
            if patch.old_path and base and old_adapter is not None:
                base_sides.append(_Side(patch.old_path, old_adapter, old_adapter.extract(patch.old_path, base), base))
            if patch.new_path and post and new_adapter is not None:
                post_sides.append(_Side(patch.new_path, new_adapter, new_adapter.extract(patch.new_path, post), post))
        except Exception as exc:
            logger.warning("PR overlay: extraction failed for %s", patch.path, exc_info=True)
            entry.update(mode="hunk_only", reason=f"parse failed: {exc.__class__.__name__}")
            files.append(entry)
            continue
        total_bytes += size
        touched_paths.update(p for p in (patch.old_path, patch.new_path) if p)
        entry["mode"] = mode
        if offset:
            entry["applied_with_offset"] = offset
        files.append(entry)

    fallback = [f for f in files if f.get("mode") == "hunk_only"]
    overlaid = [f for f in files if f.get("mode") in ("reconstructed", "new_file", "deleted_file")]
    result["files"] = files
    result["fallback_files"] = [{"path": f["path"], "reason": f["reason"]} for f in fallback]
    if unavailable:
        result["languages_unavailable"] = unavailable
    if not overlaid:
        result["status"] = "fallback" if fallback else "empty"
        result["note"] = (
            "no file could be reconstructed — only the hunk-only analysis above applies"
            if fallback else "the diff touches no source files of an enabled language"
        )
        return result

    # --- universes: untouched indexed files + one side of the overlay ------
    try:
        from app.core.index_store import index_metadata_store

        snapshot = index_metadata_store.load_snapshot()
        indexed_chunks = list(snapshot.chunks) if snapshot else []
        if repo:
            from app.core.repos import chunks_of, localize_chunk

            indexed_chunks = [localize_chunk(c) for c in chunks_of(indexed_chunks, repo)]
    except Exception:
        logger.warning("PR overlay: index snapshot unavailable", exc_info=True)
        indexed_chunks = []
    indexed_ids = {c.symbol_id for c in indexed_chunks}
    untouched = [c for c in indexed_chunks if c.file_path not in touched_paths]
    base_universe = untouched + [c for s in base_sides for c in s.fx.chunks]
    post_universe = untouched + [c for s in post_sides for c in s.fx.chunks]

    base_edges, errors_b = _side_edges(base_sides, base_universe)
    post_edges, errors_p = _side_edges(post_sides, post_universe)
    errors = sorted(set(errors_b + errors_p))

    base_syms = _symbols(base_sides)
    post_syms = _symbols(post_sides)
    added = sorted(set(post_syms) - set(base_syms))
    removed = sorted(set(base_syms) - set(post_syms))
    sig_changes: list[dict[str, object]] = []
    body_changes: list[dict[str, object]] = []
    for sid in sorted(set(base_syms) & set(post_syms)):
        old_c, new_c = base_syms[sid], post_syms[sid]
        old_sig, new_sig = signature_of(old_c), signature_of(new_c)
        if old_sig != new_sig:
            sig_changes.append({"symbol_id": sid, "kind": new_c.kind, "file_path": new_c.file_path,
                                "old_signature": old_sig, "new_signature": new_sig})
        elif _normalized(old_c.content) != _normalized(new_c.content):
            body_changes.append({"symbol_id": sid, "kind": new_c.kind, "file_path": new_c.file_path})

    new_edges = post_edges - base_edges
    gone_edges = base_edges - post_edges
    added_set = set(added)

    def _edge(e: tuple[str, str, str]) -> dict[str, object]:
        return {"source": e[0], "target": e[1], "relation": e[2],
                "source_is_new": e[0] in added_set, "target_in_index": e[1] in indexed_ids}

    new_callers_of_existing: dict[str, list[str]] = {}
    for src, dst, _rel in sorted(new_edges):
        if dst in indexed_ids and dst not in added_set:
            new_callers_of_existing.setdefault(dst, []).append(src)

    # --- blast radius per changed symbol ------------------------------------
    file_of = {c.symbol_id: c.file_path for c in post_universe}
    file_of.update({c.symbol_id: c.file_path for c in base_universe if c.symbol_id not in file_of})
    removed_set = set(removed)
    priority = (
        [(s["symbol_id"], "signature_change") for s in sig_changes]
        + [(sid, "removed") for sid in removed]
        + [(s["symbol_id"], "body_change") for s in body_changes]
        + [(sid, "added") for sid in added]
    )
    blast: list[dict[str, object]] = []
    for sid, change in priority[:max(1, max_symbols)]:
        indexed = _indexed_dependents(graph_index, sid) if sid in indexed_ids or graph_index.has_symbol(sid) else set()
        pr_new = {s for s, d, _r in new_edges if d == sid}
        pr_removed = {s for s, d, _r in gone_edges if d == sid}
        final = ((indexed | pr_new) - pr_removed - removed_set) - {sid}
        untouched_callers = sorted(c for c in final if file_of.get(c) not in touched_paths)
        entry = {
            "symbol_id": sid,
            "change": change,
            "indexed_callers": len(indexed),
            "pr_new_callers": sorted(pr_new)[:_MAX_LIST],
            "pr_removed_callers": sorted(pr_removed)[:_MAX_LIST],
            "callers": sorted(final)[:_MAX_LIST],
            "caller_count": len(final),
            "callers_not_touched_by_pr": untouched_callers[:_MAX_LIST],
        }
        if change in ("signature_change", "removed") and untouched_callers:
            entry["warning"] = (
                f"{len(untouched_callers)} caller(s) outside the PR still reference this symbol — "
                + ("they may not compile against the new signature" if change == "signature_change"
                   else "they will break when it is removed")
            )
        blast.append(entry)

    def _sym(c: CodeChunk) -> dict[str, object]:
        return {"symbol_id": c.symbol_id, "kind": c.kind, "file_path": c.file_path, "signature": signature_of(c)}

    truncated = {
        name: n for name, n in (
            ("added_symbols", len(added)), ("removed_symbols", len(removed)),
            ("signature_changes", len(sig_changes)), ("body_changes", len(body_changes)),
            ("new_edges", len(new_edges)), ("removed_edges", len(gone_edges)),
            ("blast_radius", len(priority)),
        ) if n > (_MAX_LIST if name != "blast_radius" else max(1, max_symbols))
    }
    result.update({
        "status": "partial" if fallback else "ok",
        "added_symbols": [_sym(post_syms[s]) for s in added[:_MAX_LIST]],
        "removed_symbols": [_sym(base_syms[s]) for s in removed[:_MAX_LIST]],
        "signature_changes": sig_changes[:_MAX_LIST],
        "body_changes": body_changes[:_MAX_LIST],
        "new_call_edges": [_edge(e) for e in sorted(new_edges) if e[2] == "calls"][:_MAX_LIST],
        "removed_call_edges": [_edge(e) for e in sorted(gone_edges) if e[2] == "calls"][:_MAX_LIST],
        "new_uses_edges": [_edge(e) for e in sorted(new_edges) if e[2] == "uses"][:_MAX_LIST],
        "removed_uses_edges": [_edge(e) for e in sorted(gone_edges) if e[2] == "uses"][:_MAX_LIST],
        "new_callers_of_existing_symbols": {k: v[:_MAX_LIST] for k, v in list(new_callers_of_existing.items())[:_MAX_LIST]},
        "blast_radius": blast,
        "summary": {
            "files_overlaid": len(overlaid),
            "files_hunk_only": len(fallback),
            "added": len(added),
            "removed": len(removed),
            "signature_changes": len(sig_changes),
            "body_changes": len(body_changes),
            "new_edges": len(new_edges),
            "removed_edges": len(gone_edges),
        },
        "note": (
            "post-PR view built in memory from the checkout + diff; blast radius = indexed callers "
            "∪ PR-new callers − PR-removed callers (CALLS and USES edges)"
            + (f"; {len(fallback)} file(s) fell back to hunk-only parsing — see fallback_files" if fallback else "")
        ),
    })
    if truncated:
        result["truncated"] = truncated
    if errors:
        result["errors"] = errors
    return result
