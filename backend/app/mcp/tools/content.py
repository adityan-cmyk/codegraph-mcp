"""Symbol content tools: source, per-file symbols, field access, string producers.

Read-only: no write, index, file, cargo, or mutation operations
(the submit_* feedback tools write only to the feedback tables).
"""

import logging

from app.mcp.tools._common import _get_symbol_metadata, _iter_snapshot_chunks
from app.mcp.tools.feedback import _record_click_through

logger = logging.getLogger(__name__)


def find_field_access(struct_name: str, field: str) -> dict[str, object]:
    """Find readers and writers of a struct field — 'who reads LedgerEntry.external_ref_id' without grep. Scans every indexed symbol body for field accesses: readers touch `.field`, writers assign `.field =` or construct `field: value`. Provide struct_name (e.g. 'LedgerEntry' — '' to scan all structs) and field (e.g. 'external_ref_id'). Returns per-site symbol_id/file/line/snippet so you can jump to the exact access. Read-only, safe to call anytime."""
    field = (field or "").strip()
    if not field:
        return {"error": "field is required"}
    struct_name = (struct_name or "").strip()

    import re as _re

    reader_re = _re.compile(rf"\.\s*{_re.escape(field)}\b(?!\s*[:=])")
    writer_re = _re.compile(rf"\.\s*{_re.escape(field)}\s*=")
    # struct-literal init `field: value` — but NOT a type-annotation decl
    # (`field: String`), which is the field declaration itself.
    init_re = _re.compile(rf"\b{_re.escape(field)}\s*:\s*(?:self\b|&[a-z]|[a-z0-9_\"'{{])")
    decl_re = _re.compile(rf"\b{_re.escape(field)}\s*:\s*(?:[A-Z]|&[A-Z]|Option<|Vec<|Box<|HashMap|HashSet|dyn )")

    readers: list[dict[str, object]] = []
    writers: list[dict[str, object]] = []
    for chunk in _iter_snapshot_chunks():
        if struct_name and struct_name not in chunk.symbol_id and struct_name not in chunk.content[:2000]:
            continue
        lines = chunk.content.split("\n")
        for offset, line in enumerate(lines):
            if field not in line:
                continue
            lineno = chunk.start_line + offset
            base = {
                "symbol_id": chunk.symbol_id,
                "file_path": chunk.file_path,
                "line": lineno,
                "snippet": line.strip()[:200],
            }
            if writer_re.search(line):
                writers.append({**base, "access": "write"})
            elif decl_re.search(line) and not init_re.search(line):
                continue  # the field declaration itself
            elif init_re.search(line):
                writers.append({**base, "access": "construct"})
            elif reader_re.search(line):
                readers.append({**base, "access": "read"})

    return {
        "struct_name": struct_name or "(any)",
        "field": field,
        "readers_count": len(readers),
        "writers_count": len(writers),
        "readers": readers[:40],
        "writers": writers[:40],
        "truncated": max(0, len(readers) + len(writers) - 80),
    }


def find_string_producers(pattern: str, limit: int = 30) -> dict[str, object]:
    """Find every symbol that produces a string literal containing the given prefix/fragment — catches two producers of the same format disagreeing (a Rust format!("EXT-REF-…") vs a SQL 'REF-…' literal is exactly the bug class that ships). Searches Rust format!/string literals AND SQL chunks (tables, migrations). Provide pattern (e.g. 'REF-', 'EXT-REF'). Returns producing symbol_id, the literal, and whether it sits inside format!. Read-only, safe to call anytime."""
    pattern = (pattern or "").strip()
    if not pattern:
        return {"error": "pattern is required"}
    import re as _re

    # Double-quoted literals FIRST, single-quoted only outside their spans —
    # a Rust &'static lifetime otherwise swallows the string that follows it
    # (`-> &'static str { "…REF-…" }` matched as one bogus '…' literal).
    dq_re = _re.compile(r"b?\"(?:[^\"\\]|\\.)*\"")
    sq_re = _re.compile(r"'(?:[^'\\]|\\.)*'")

    def _literals(content: str) -> list[tuple[int, str]]:
        spans: list[tuple[int, str]] = []
        covered: list[tuple[int, int]] = []
        for m in dq_re.finditer(content):
            spans.append((m.start(), m.group(0)))
            covered.append((m.start(), m.end()))
        for m in sq_re.finditer(content):
            if any(s <= m.start() < e for s, e in covered):
                continue
            spans.append((m.start(), m.group(0)))
        return spans

    producers: list[dict[str, object]] = []
    limit = max(1, min(int(limit or 30), 100))
    for chunk in _iter_snapshot_chunks():
        for start, literal in _literals(chunk.content):
            if pattern not in literal:
                continue
            line = chunk.start_line + chunk.content[:start].count("\n")
            prefix = chunk.content[max(0, start - 120): start]
            producers.append({
                "symbol_id": chunk.symbol_id,
                "kind": chunk.kind,
                "file_path": chunk.file_path,
                "line": line,
                "literal": literal[:160],
                "in_format_macro": "format!" in prefix,
            })
            if len(producers) >= limit:
                break
        if len(producers) >= limit:
            break

    distinct = {(p["symbol_id"], p["literal"]) for p in producers}
    return {
        "pattern": pattern,
        "producers_count": len(producers),
        "distinct_symbol_literal_pairs": len(distinct),
        "producers": producers,
        "note": (
            "multiple distinct literals for one prefix usually means two producers disagree — "
            "compare them before shipping"
            if len({p["literal"] for p in producers}) > 1
            else "single literal form across all producers"
        ),
    }


def get_symbol_content(symbol_id: str, start_line: int | None = None, end_line: int | None = None) -> dict[str, object]:
    """Get the source code content of a symbol — its full implementation, file path, and line range. Use this after get_blast_radius to understand what a symbol actually does. For 500+ line symbols the content is truncated — the response tells you the total line span, so re-call with start_line/end_line (absolute file line numbers within the symbol's range) to page through the rest."""
    meta = _get_symbol_metadata(symbol_id)
    if not meta:
        return {"error": f"Symbol '{symbol_id}' not found in the index.", "symbol_id": symbol_id, "hint": "Use search_symbols to find the correct symbol_id."}

    _record_click_through(symbol_id)

    from app.core.index_store import index_metadata_store
    snapshot = index_metadata_store.load_snapshot()
    if snapshot:
        for chunk in snapshot.chunks:
            if chunk.symbol_id == symbol_id:
                # chunk.content carries an index-time enrichment prefix
                # ('// summary', '// Imports: ...') that is NOT source — an
                # agent pasting content back as code would be wrong. Split it
                # into its own field; also fixes line-offset paging, which the
                # prefix's extra lines silently shifted.
                src_lines = chunk.content.split("\n")
                enrich_lines: list[str] = []
                while src_lines and src_lines[0].startswith("// "):
                    enrich_lines.append(src_lines.pop(0))
                if src_lines and src_lines[0] == "":
                    src_lines.pop(0)
                enrichment = "\n".join(enrich_lines) or None
                content = "\n".join(src_lines)
                if start_line is not None or end_line is not None:
                    lo = max(start_line or chunk.start_line, chunk.start_line)
                    hi = min(end_line or chunk.end_line, chunk.end_line)
                    if lo > hi:
                        return {"error": f"line range [{lo}, {hi}] outside symbol range [{chunk.start_line}, {chunk.end_line}]", "symbol_id": symbol_id}
                    page_lines = content.split("\n")[(lo - chunk.start_line):(hi - chunk.start_line + 1)]
                    return {
                        "symbol_id": chunk.symbol_id,
                        "kind": chunk.kind,
                        "file_path": chunk.file_path,
                        "start_line": lo,
                        "end_line": hi,
                        "symbol_span": [chunk.start_line, chunk.end_line],
                        "total_lines": chunk.end_line - chunk.start_line + 1,
                        "content": "\n".join(page_lines)[:16000],
                        "enrichment_summary": enrichment,
                        "truncated": (hi - lo + 1) > 16000 // 40,
                    }
                return {
                    "symbol_id": chunk.symbol_id,
                    "kind": chunk.kind,
                    "file_path": chunk.file_path,
                    "start_line": chunk.start_line,
                    "end_line": chunk.end_line,
                    "total_lines": chunk.end_line - chunk.start_line + 1,
                    "content": content[:8000],
                    "enrichment_summary": enrichment,
                    "truncated": len(content) > 8000,
                    "hint": "content truncated — re-call with start_line/end_line to page" if len(content) > 8000 else None,
                }

    return {"error": f"Symbol '{symbol_id}' found in metadata but content not available.", "symbol_id": symbol_id}


# ============================================================================
# Idea 9: File path → symbols inverse lookup
# ============================================================================

def get_symbols_in_file(file_path: str, repo: str = "") -> dict[str, object]:
    """List all symbols defined in a given file. Use this to resolve a diff's file path to the exact symbols that changed — avoids guessing symbol names. Provide a file path like 'crates/common/src/redis/wrapper.rs'. Multi-repo servers: paths are repo-relative, so pass repo when the same path exists in several repositories (otherwise the repo is inferred and reported)."""
    from app.core.index_store import index_metadata_store
    from app.core.repos import chunk_repo, is_multi_repo
    from app.mcp.tools._common import _repo_filter

    repo_name, err = _repo_filter(repo)
    if err:
        return {**err, "file_path": file_path}
    snapshot = index_metadata_store.load_snapshot()
    if snapshot is None:
        return {"error": "No index snapshot found.", "file_path": file_path}

    multi = is_multi_repo()
    normalized = file_path.lstrip("/").strip()
    matched: list = []
    for chunk in snapshot.chunks:
        if chunk.file_path == normalized or chunk.file_path.endswith(normalized) or normalized.endswith(chunk.file_path):
            if multi and repo_name and chunk_repo(chunk) != repo_name:
                continue
            matched.append(chunk)

    inferred = None
    if multi:
        repos = sorted({chunk_repo(c) for c in matched})
        if len(repos) > 1:
            return {
                "error": f"file path {file_path!r} matches files in several repos: {', '.join(repos)}",
                "hint": "pass repo=<name> to pick one",
                "file_path": file_path,
                "repos": repos,
            }
        inferred = repos[0] if repos else repo_name

    symbols: list[dict] = []
    for chunk in matched:
        symbols.append({
            "symbol_id": chunk.symbol_id,
            "kind": chunk.kind,
            "start_line": chunk.start_line,
            "end_line": chunk.end_line,
        })

    symbols.sort(key=lambda s: s["start_line"])
    out: dict[str, object] = {
        "file_path": file_path,
        "symbols_found": len(symbols),
        "symbols": symbols,
    }
    if multi and inferred:
        out["repo"] = inferred
    return out
