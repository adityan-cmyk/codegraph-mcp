"""Diff-aware symbol extraction — parse git diffs to find changed symbols.

Takes a unified git diff and extracts:
- Changed file paths
- Added/modified/deleted function and struct names
- Classifies change types (new, signature change, body-only, trait impl, struct field)
- Matches them against the graph index to resolve full symbol_ids
- Returns categorized lists: changed_symbols, new_symbols, deleted_symbols
"""

import difflib
import re
import logging

logger = logging.getLogger(__name__)

_DIFF_FILE_PATTERN = re.compile(r"^\+\+\+ b/(.+)$", re.MULTILINE)
_DIFF_HUNK_PATTERN = re.compile(r"^@@.*@@(.*)$", re.MULTILINE)

_RUST_FN_PATTERN = re.compile(
    r"^\s*(?:pub\s+)?(?:async\s+)?(?:unsafe\s+)?(?:extern\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_RUST_STRUCT_PATTERN = re.compile(
    r"^\s*(?:pub\s+)?struct\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_RUST_ENUM_PATTERN = re.compile(
    r"^\s*(?:pub\s+)?enum\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_RUST_TRAIT_PATTERN = re.compile(
    r"^\s*(?:pub\s+)?trait\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_RUST_IMPL_PATTERN = re.compile(
    r"^\s*impl(?:<[^>]+>)?\s+([A-Za-z_][A-Za-z0-9_<>\s,]*)\s*(?:for\s+([A-Za-z_][A-Za-z0-9_<>\s,]*))?\s*\{",
    re.MULTILINE,
)
_RUST_FN_SIGNATURE_PATTERN = re.compile(
    r"^\s*(?:pub\s+)?(?:async\s+)?(?:unsafe\s+)?(?:extern\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]*>)?\s*\([^)]*\)",
    re.MULTILINE,
)
_RUST_STRUCT_FIELD_PATTERN = re.compile(
    r"^\s*(?:pub\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([A-Za-z_][A-Za-z0-9_<>&\s,]*)",
    re.MULTILINE,
)
_RUST_TRAIT_IMPL_PATTERN = re.compile(
    r"^\s*impl(?:<[^>]+>)?\s+([A-Za-z_][A-Za-z0-9_<>\s,]*)\s+for\s+([A-Za-z_][A-Za-z0-9_<>\s,]*)",
    re.MULTILINE,
)

_ADDED_LINE = re.compile(r"^\+(?!\+)")
_DELETED_LINE = re.compile(r"^-(?!-)")


def _language_adapters() -> list:
    """Non-Rust adapters of the active languages (CODEGRAPH_LANGUAGES).
    Empty for the default rust-only setting, so Rust diffs parse exactly as
    before and non-.rs files stay ignored."""
    try:
        from app.rag.languages import active_languages, get_adapter

        return [get_adapter(lang) for lang in active_languages() if lang != "rust"]
    except Exception:
        logger.debug("language adapters unavailable for diff parsing", exc_info=True)
        return []


def _adapter_for(path: str | None, adapters: list):
    if not path:
        return None
    for adapter in adapters:
        if adapter.handles(path):
            return adapter
    return None


_GENERIC_TYPE_WORDS = re.compile(r"\b(class|interface|enum|record|type|struct|trait)\s+[A-Za-z_$]")


def _generic_symbol_type(decl_line: str) -> str:
    m = _GENERIC_TYPE_WORDS.search(decl_line or "")
    if not m:
        return "function"
    return "struct" if m.group(1) == "record" else m.group(1)


def _classify_generic(name: str, added_decl: str | None, deleted_decl: str | None, in_body: bool) -> dict[str, object]:
    """Change classification for adapter languages from declaration lines."""
    symbol_type = _generic_symbol_type(added_decl or deleted_decl or "")
    if added_decl and not deleted_decl:
        return {"change_type": "new", "symbol_type": symbol_type, "details": f"New {symbol_type} '{name}' added"}
    if deleted_decl and not added_decl:
        return {"change_type": "deleted", "symbol_type": symbol_type,
                "details": f"{symbol_type.capitalize()} '{name}' removed"}
    if added_decl and deleted_decl and " ".join(added_decl.split()) != " ".join(deleted_decl.split()):
        return {
            "change_type": "signature_change",
            "symbol_type": symbol_type,
            "details": f"Declaration changed — callers may need updating. Old: {deleted_decl[:100]} → New: {added_decl[:100]}",
        }
    return {"change_type": "body_only", "symbol_type": symbol_type,
            "details": f"{symbol_type.capitalize()} '{name}' body modified (no signature change)"}


def _classify_change(symbol_name: str, added_lines: list[str], deleted_lines: list[str], symbol_type: str) -> dict[str, object]:
    """Classify what kind of change happened to a symbol.

    Returns:
        {
            "change_type": "new" | "signature_change" | "body_only" | "trait_impl" | "struct_field" | "deleted" | "modified",
            "symbol_type": "function" | "struct" | "enum" | "trait" | "impl",
            "details": str,
        }
    """
    added_sig = any(_RUST_FN_SIGNATURE_PATTERN.search(l) and symbol_name in l for l in added_lines)
    deleted_sig = any(_RUST_FN_SIGNATURE_PATTERN.search(l) and symbol_name in l for l in deleted_lines)

    added_decl = any(
        p.search(l) and symbol_name in l
        for l in added_lines
        for p in [_RUST_FN_PATTERN, _RUST_STRUCT_PATTERN, _RUST_ENUM_PATTERN, _RUST_TRAIT_PATTERN]
    )
    deleted_decl = any(
        p.search(l) and symbol_name in l
        for l in deleted_lines
        for p in [_RUST_FN_PATTERN, _RUST_STRUCT_PATTERN, _RUST_ENUM_PATTERN, _RUST_TRAIT_PATTERN]
    )

    trait_impl_added = any(_RUST_TRAIT_IMPL_PATTERN.search(l) for l in added_lines)
    trait_impl_deleted = any(_RUST_TRAIT_IMPL_PATTERN.search(l) for l in deleted_lines)

    if trait_impl_added or trait_impl_deleted:
        impl_match = None
        for l in added_lines + deleted_lines:
            m = _RUST_TRAIT_IMPL_PATTERN.search(l)
            if m:
                impl_match = m
                break
        trait_name = impl_match.group(1).strip() if impl_match else "unknown"
        type_name = impl_match.group(2).strip() if impl_match and impl_match.lastindex >= 2 else "unknown"
        return {
            "change_type": "trait_impl",
            "symbol_type": "impl",
            "details": f"Trait impl {trait_name} for {type_name} modified — all consumers of this trait get the new behavior transitively",
        }

    if added_decl and not deleted_decl:
        return {
            "change_type": "new",
            "symbol_type": symbol_type,
            "details": f"New {symbol_type} '{symbol_name}' added",
        }

    if deleted_decl and not added_decl:
        return {
            "change_type": "deleted",
            "symbol_type": symbol_type,
            "details": f"{symbol_type.capitalize()} '{symbol_name}' removed",
        }

    if added_sig and deleted_sig:
        added_sigs = [_RUST_FN_SIGNATURE_PATTERN.search(l).group(0) for l in added_lines if _RUST_FN_SIGNATURE_PATTERN.search(l) and symbol_name in l]
        deleted_sigs = [_RUST_FN_SIGNATURE_PATTERN.search(l).group(0) for l in deleted_lines if _RUST_FN_SIGNATURE_PATTERN.search(l) and symbol_name in l]
        sig_changed = added_sigs != deleted_sigs
        if sig_changed:
            return {
                "change_type": "signature_change",
                "symbol_type": symbol_type,
                "details": f"Function signature changed — callers may need updating. Old: {deleted_sigs[0][:100] if deleted_sigs else '?'} → New: {added_sigs[0][:100] if added_sigs else '?'}",
            }

    if symbol_type == "struct":
        added_fields = [m.group(1) for l in added_lines for m in [_RUST_STRUCT_FIELD_PATTERN.search(l)] if m and symbol_name not in l]
        deleted_fields = [m.group(1) for l in deleted_lines for m in [_RUST_STRUCT_FIELD_PATTERN.search(l)] if m and symbol_name not in l]
        if added_fields or deleted_fields:
            parts = []
            if added_fields:
                parts.append(f"added fields: {', '.join(added_fields[:5])}")
            if deleted_fields:
                parts.append(f"removed fields: {', '.join(deleted_fields[:5])}")
            return {
                "change_type": "struct_field",
                "symbol_type": "struct",
                "details": f"Struct fields changed — {'; '.join(parts)}",
            }

    return {
        "change_type": "body_only",
        "symbol_type": symbol_type,
        "details": f"{symbol_type.capitalize()} '{symbol_name}' body modified (no signature change)",
    }


def _scan_generic_line(line, current_file, adapter, hunk_context_fn, body_modified,
                       added_symbols, deleted_symbols, added_by_file, deleted_by_file, decl_lines,
                       generic_names, generic_added_decl, generic_deleted_decl) -> None:
    """One diff line of an adapter-language file: declarations via the
    adapter's diff_decl_patterns, in-body edits via the hunk header."""
    is_add = bool(_ADDED_LINE.match(line))
    is_del = bool(_DELETED_LINE.match(line))
    if not (is_add or is_del):
        return
    content = line[1:]
    names = []
    for pattern in adapter.diff_decl_patterns:
        m = pattern.search(content)
        if m:
            name = next((g for g in m.groups() if g), None)
            if name and name not in names:
                names.append(name)
    if hunk_context_fn and hunk_context_fn not in names:
        body_modified.add(hunk_context_fn)
        generic_names.add(hunk_context_fn)
    for name in names:
        generic_names.add(name)
        decl_lines.setdefault((current_file, name), content.strip())
        if is_add:
            added_symbols.add(name)
            added_by_file.setdefault(current_file, set()).add(name)
            generic_added_decl.setdefault(name, content.strip())
        else:
            deleted_symbols.add(name)
            deleted_by_file.setdefault(current_file, set()).add(name)
            generic_deleted_decl.setdefault(name, content.strip())


def extract_symbols_from_diff(diff_text: str) -> dict[str, object]:
    """Parse a unified git diff and extract symbol names with change classification.

    Returns:
        {
            "changed_files": ["src/foo.rs", ...],
            "added_symbols": ["new_function", "NewStruct", ...],
            "modified_symbols": ["existing_fn", ...],
            "deleted_symbols": ["removed_fn", ...],
            "change_details": {symbol_name: {change_type, symbol_type, details}, ...},
        }
    """
    changed_files = _DIFF_FILE_PATTERN.findall(diff_text)

    added_symbols: set[str] = set()
    deleted_symbols: set[str] = set()
    modified_symbols: set[str] = set()
    body_modified: set[str] = set()
    # File-level renames (git 'rename from/to' headers) and fn-level renames
    # (similar signature, one old + one new name) — the PR-mode reviewer hit:
    # "you have to know to query the old names".
    renamed_files: dict[str, str] = {}
    renamed_by_file: dict[str, dict[str, str]] = {}
    decl_lines: dict[tuple[str, str], str] = {}
    added_by_file: dict[str, set[str]] = {}
    deleted_by_file: dict[str, set[str]] = {}

    lines = diff_text.split("\n")
    current_file = None
    in_hunk = False
    hunk_context_fn: str | None = None
    pending_rename_from: str | None = None

    added_lines_by_file: dict[str, list[str]] = {}
    deleted_lines_by_file: dict[str, list[str]] = {}

    # non-Rust languages (only when CODEGRAPH_LANGUAGES enables them)
    lang_adapters = _language_adapters()
    file_adapter = None
    generic_names: set[str] = set()
    generic_added_decl: dict[str, str] = {}
    generic_deleted_decl: dict[str, str] = {}

    for line in lines:
        if line.startswith("--- a/"):
            pending_rename_from = line[6:]
            continue
        if line.startswith("rename from "):
            pending_rename_from = line[len("rename from "):]
            continue
        if line.startswith("rename to "):
            new_path = line[len("rename to "):]
            if pending_rename_from:
                renamed_files[pending_rename_from] = new_path
            pending_rename_from = None
            continue
        if line.startswith("+++ /dev/null"):
            # Pure deletion — the pending --- a/ path IS the file.
            current_file = pending_rename_from
            file_adapter = _adapter_for(current_file, lang_adapters) if lang_adapters else None
            pending_rename_from = None
            in_hunk = False
            continue
        if line.startswith("+++ b/"):
            new_path = line[6:]
            if pending_rename_from and new_path not in ("/dev/null",) and pending_rename_from != new_path and pending_rename_from.endswith(".rs"):
                renamed_files[pending_rename_from] = new_path
            pending_rename_from = None
            current_file = new_path
            file_adapter = _adapter_for(current_file, lang_adapters) if lang_adapters else None
            in_hunk = False
            continue
        if line.startswith("@@"):
            in_hunk = True
            # git puts the enclosing fn in the hunk header: '@@ -12,7 +12,8 @@ pub async fn process_x('
            m = _DIFF_HUNK_PATTERN.match(line)
            ctx = (m.group(1).strip() if m and m.group(1) else "")
            # extract the fn NAME from whatever signature prefix it carries
            # (pub, pub(crate), async, const, unsafe...) — matching only a
            # bare 'fn ' prefix silently dropped every in-body edit inside
            # pub/async fns, which is most of a Rust codebase
            fn_match = re.search(r"\bfn\s+([A-Za-z_][A-Za-z0-9_]*)", ctx)
            hunk_context_fn = fn_match.group(1) if fn_match else None
            if file_adapter is not None:
                hunk_context_fn = None
                if file_adapter.hunk_context_pattern is not None:
                    cm = file_adapter.hunk_context_pattern.search(ctx)
                    if cm:
                        hunk_context_fn = next((g for g in cm.groups() if g), None)
            continue
        if not in_hunk:
            continue
        if file_adapter is not None:
            _scan_generic_line(line, current_file, file_adapter, hunk_context_fn, body_modified,
                               added_symbols, deleted_symbols, added_by_file, deleted_by_file, decl_lines,
                               generic_names, generic_added_decl, generic_deleted_decl)
            continue
        if current_file and not current_file.endswith(".rs"):
            continue

        # In-body modification: +/- lines inside a fn whose signature didn't
        # change — attribute to the enclosing fn from the hunk header.
        if hunk_context_fn and (_ADDED_LINE.match(line) or _DELETED_LINE.match(line)):
            if not re.search(rf"\bfn\s+{re.escape(hunk_context_fn)}\b", line):
                body_modified.add(hunk_context_fn)

        if _ADDED_LINE.match(line):
            content = line[1:]
            added_lines_by_file.setdefault(current_file, []).append(content)
            for pattern in [_RUST_FN_PATTERN, _RUST_STRUCT_PATTERN, _RUST_ENUM_PATTERN, _RUST_TRAIT_PATTERN]:
                for match in pattern.finditer(content):
                    name = match.group(1).strip()
                    added_symbols.add(name)
                    added_by_file.setdefault(current_file, set()).add(name)
                    decl_lines.setdefault((current_file, name), content.strip())

        elif _DELETED_LINE.match(line):
            content = line[1:]
            deleted_lines_by_file.setdefault(current_file, []).append(content)
            for pattern in [_RUST_FN_PATTERN, _RUST_STRUCT_PATTERN, _RUST_ENUM_PATTERN, _RUST_TRAIT_PATTERN]:
                for match in pattern.finditer(content):
                    name = match.group(1).strip()
                    deleted_symbols.add(name)
                    deleted_by_file.setdefault(current_file, set()).add(name)
                    decl_lines.setdefault((current_file, name), content.strip())

    modified_symbols = added_symbols & deleted_symbols
    added_symbols -= modified_symbols
    deleted_symbols -= modified_symbols
    rust_names = {name for (f, name) in decl_lines if not (f and _adapter_for(f, lang_adapters))} if generic_names else set()

    # Fn-level renames: pair a deleted decl with an added decl in the same
    # file — one-old-one-new is the common case; otherwise greedily match by
    # signature similarity.
    for f, del_names in deleted_by_file.items():
        add_names = added_by_file.get(f, set()) - modified_symbols
        del_names = del_names - modified_symbols
        if not del_names or not add_names:
            continue
        pairs: list[tuple[float, str, str]] = []
        for d in del_names:
            for a in add_names:
                dsig = decl_lines.get((f, d), d)
                asig = decl_lines.get((f, a), a)
                ratio = difflib.SequenceMatcher(None, dsig, asig).ratio()
                name_tie = sorted(d.split("_")) == sorted(a.split("_"))
                if name_tie:
                    ratio = max(ratio, 0.75)
                if ratio > 0.55:
                    pairs.append((ratio, d, a))
        used_d: set[str] = set()
        used_a: set[str] = set()
        for _ratio, d, a in sorted(pairs, reverse=True):
            if d in used_d or a in used_a:
                continue
            used_d.add(d)
            used_a.add(a)
            renamed_by_file.setdefault(f, {})[d] = a
        for d in used_d:
            deleted_symbols.discard(d)
        for a in used_a:
            added_symbols.discard(a)

    # in-body changes (signature untouched) — detected via hunk headers
    modified_symbols |= body_modified

    all_added = added_symbols | modified_symbols
    all_added_lines: list[str] = []
    all_deleted_lines: list[str] = []
    for flist in added_lines_by_file.values():
        all_added_lines.extend(flist)
    for flist in deleted_lines_by_file.values():
        all_deleted_lines.extend(flist)

    change_details: dict[str, dict] = {}
    for name in all_added:
        if name in generic_names and name not in rust_names:
            change_details[name] = _classify_generic(
                name, generic_added_decl.get(name), generic_deleted_decl.get(name), name in body_modified)
            continue
        symbol_type = "function"
        for l in all_added_lines + all_deleted_lines:
            if _RUST_STRUCT_PATTERN.search(l) and name in l:
                symbol_type = "struct"
                break
            elif _RUST_ENUM_PATTERN.search(l) and name in l:
                symbol_type = "enum"
                break
            elif _RUST_TRAIT_PATTERN.search(l) and name in l:
                symbol_type = "trait"
                break

        change_details[name] = _classify_change(name, all_added_lines, all_deleted_lines, symbol_type)

    for name in deleted_symbols:
        change_details[name] = {
            "change_type": "deleted",
            "symbol_type": _generic_symbol_type(generic_deleted_decl.get(name, "")) if name in generic_names else "unknown",
            "details": f"Symbol '{name}' appears to be fully removed from the diff",
        }

    renamed_symbols: dict[str, str] = {}
    for f, mapping in renamed_by_file.items():
        for old_name, new_name in mapping.items():
            renamed_symbols[old_name] = new_name
            change_details[old_name] = {
                "change_type": "renamed",
                "symbol_type": "function",
                "details": f"'{old_name}' renamed to '{new_name}' in {f} — resolve callers against the OLD name",
                "renamed_to": new_name,
                "file_path": f,
            }

    return {
        "changed_files": changed_files,
        "added_symbols": sorted(added_symbols),
        "modified_symbols": sorted(modified_symbols),
        "deleted_symbols": sorted(deleted_symbols),
        "renamed_symbols": renamed_symbols,
        "renamed_files": renamed_files,
        "change_details": change_details,
    }


def resolve_diff_symbols(diff_text: str, graph_index) -> dict[str, object]:
    """Parse diff and resolve symbols against the graph index.

    Returns categorized symbol_ids that exist in the graph vs new ones that don't.
    Each resolved symbol includes change classification details.
    """
    extraction = extract_symbols_from_diff(diff_text)

    changed_symbols: list[dict] = []
    new_symbols: list[dict] = []
    deleted_symbols: list[dict] = []

    all_names = set(extraction["added_symbols"] + extraction["modified_symbols"])
    change_details = extraction.get("change_details", {})

    # Diff-scoped resolution: a symbol name resolves ONLY against modules that
    # the diff actually touches. Resolving globally attached 5 same-named
    # symbols from unrelated files to every diff — pure phantom impact.
    lang_adapters = _language_adapters()

    def _file_to_module(f: str) -> str:
        adapter = _adapter_for(f, lang_adapters) if not f.endswith(".rs") else None
        if adapter is not None:
            return adapter.module_path_for(f)
        parts = [p for p in f.removesuffix(".rs").split("/") if p != "src"]
        return "::".join(parts)

    def _is_indexed(f: str) -> bool:
        return f.endswith(".rs") or (bool(lang_adapters) and _adapter_for(f, lang_adapters) is not None)

    changed_modules_set = {
        _file_to_module(f) for f in extraction.get("changed_files", []) if _is_indexed(f)
    }
    # Renamed files: the index holds the OLD path's symbol ids — scope to
    # both modules so resolution hits master, not phantom "new" symbols.
    renamed_files = extraction.get("renamed_files", {}) or {}
    for old_path in renamed_files:
        if _is_indexed(old_path):
            changed_modules_set.add(_file_to_module(old_path))

    def _in_changed_module(symbol_id: str) -> bool:
        return any(
            symbol_id == m or symbol_id.startswith(m + "::")
            for m in changed_modules_set
        )

    def _diff_scoped(name: str, limit: int) -> list[dict]:
        results = graph_index.search_symbols(name, limit=limit * 4)
        scoped = [r for r in results if _in_changed_module(r["symbol_id"])]
        if not scoped and changed_modules_set:
            # Symbol may be defined outside the diff's files (the diff calls
            # into it) — fall back to global results, capped tight.
            scoped = results[:limit]
        return scoped[:limit]

    for name in all_names:
        results = _diff_scoped(name, 5)
        cd = change_details.get(name, {"change_type": "modified", "symbol_type": "function", "details": ""})
        if results:
            for r in results:
                changed_symbols.append({
                    "symbol_id": r["symbol_id"],
                    "short_name": name,
                    "status": "modified" if name in extraction["modified_symbols"] else "added_in_diff",
                    "found_in_graph": True,
                    "change_type": cd["change_type"],
                    "symbol_type": cd["symbol_type"],
                    "change_details": cd["details"],
                })
        else:
            new_symbols.append({
                "short_name": name,
                "status": "new" if name in extraction["added_symbols"] else "modified",
                "found_in_graph": False,
                "change_type": cd["change_type"],
                "symbol_type": cd["symbol_type"],
                "change_details": cd["details"],
                "note": "Symbol not in master index — likely a branch-only addition",
            })

    for name in extraction["deleted_symbols"]:
        results = _diff_scoped(name, 3)
        cd = change_details.get(name, {"change_type": "deleted", "symbol_type": "unknown", "details": ""})
        for r in results:
            deleted_symbols.append({
                "symbol_id": r["symbol_id"],
                "short_name": name,
                "status": "deleted",
                "found_in_graph": True,
                "change_type": cd["change_type"],
                "symbol_type": cd["symbol_type"],
                "change_details": cd["details"],
            })

    # Renames: resolve the OLD name against master (it lives in the index),
    # attach the new name — callers of the old id are the blast radius.
    renamed_out: list[dict] = []
    for old_name, new_name in (extraction.get("renamed_symbols") or {}).items():
        results = _diff_scoped(old_name, 3)
        cd = change_details.get(old_name, {})
        if results:
            for r in results:
                renamed_out.append({
                    "symbol_id": r["symbol_id"],
                    "short_name": old_name,
                    "renamed_to": new_name,
                    "status": "renamed",
                    "found_in_graph": True,
                    "change_type": "renamed",
                    "symbol_type": cd.get("symbol_type", "function"),
                    "change_details": cd.get("details", ""),
                })
        else:
            renamed_out.append({
                "short_name": old_name,
                "renamed_to": new_name,
                "status": "renamed",
                "found_in_graph": False,
                "change_type": "renamed",
                "symbol_type": cd.get("symbol_type", "function"),
                "change_details": cd.get("details", ""),
                "note": "old name not in master index either — rename of a branch-only symbol",
            })

    return {
        "changed_files": extraction["changed_files"],
        "changed_symbols": changed_symbols,
        "new_symbols": new_symbols,
        "deleted_symbols": deleted_symbols,
        "renamed_symbols": renamed_out,
        "renamed_files": renamed_files,
        "summary": {
            "files_changed": len(extraction["changed_files"]),
            "files_renamed": len(renamed_files),
            "symbols_resolved": len(changed_symbols),
            "new_symbols_not_in_index": len(new_symbols),
            "deleted_symbols": len(deleted_symbols),
            "renamed_symbols": len(renamed_out),
            "change_type_breakdown": _count_change_types(changed_symbols + new_symbols),
        },
    }


def _count_change_types(symbols: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for s in symbols:
        ct = s.get("change_type", "unknown")
        counts[ct] = counts.get(ct, 0) + 1
    return counts


# ============================================================================
# Structured unified-diff parsing + a strict pure-Python hunk applier — the
# PR overlay (app/rag/overlay.py) reconstructs post-PR file contents with it.
# ============================================================================

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# how far (in lines) a hunk may drift from its stated position, like
# `git apply` tolerating line offsets — never fuzz: every context and
# deleted line must still match exactly
_MAX_HUNK_OFFSET = 200


class PatchApplyError(ValueError):
    """A hunk's context/deleted lines do not match the base file."""


class Hunk:
    __slots__ = ("old_start", "old_count", "new_start", "new_count", "lines")

    def __init__(self, old_start: int, old_count: int, new_start: int, new_count: int) -> None:
        self.old_start = old_start
        self.old_count = old_count
        self.new_start = new_start
        self.new_count = new_count
        # (op, text): op is ' ' context, '-' deleted, '+' added
        self.lines: list[tuple[str, str]] = []

    def old_lines(self) -> list[str]:
        return [t for op, t in self.lines if op != "+"]

    def new_lines(self) -> list[str]:
        return [t for op, t in self.lines if op != "-"]


class FilePatch:
    __slots__ = ("old_path", "new_path", "hunks", "is_binary", "is_new", "is_deleted")

    def __init__(self) -> None:
        self.old_path: str | None = None  # None: file created by the diff
        self.new_path: str | None = None  # None: file deleted by the diff
        self.hunks: list[Hunk] = []
        self.is_binary = False
        self.is_new = False
        self.is_deleted = False

    @property
    def path(self) -> str:
        return self.new_path or self.old_path or ""


def _diff_path(raw: str, prefix: str) -> str | None:
    raw = raw.split("\t", 1)[0].strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        raw = raw[1:-1]
    if raw == "/dev/null":
        return None
    return raw[len(prefix):] if raw.startswith(prefix) else raw


def parse_unified_diff(diff_text: str) -> list[FilePatch]:
    """`git diff` / unified-diff text -> one FilePatch per file. Hunk bodies
    are consumed by their header counts, so a deleted line that starts with
    '-- ' is never mistaken for a file header."""
    patches: list[FilePatch] = []
    current: FilePatch | None = None
    hunk: Hunk | None = None
    old_left = new_left = 0

    def _start() -> FilePatch:
        p = FilePatch()
        patches.append(p)
        return p

    for line in diff_text.split("\n"):
        line = line.rstrip("\r")
        if hunk is not None and (old_left > 0 or new_left > 0):
            if line.startswith("\\"):
                continue  # '\ No newline at end of file'
            op = line[:1] or " "  # an empty line is context whose space was stripped
            if op not in (" ", "-", "+"):
                hunk = None  # truncated hunk — fall through to header parsing
            else:
                hunk.lines.append((op, line[1:]))
                if op != "+":
                    old_left -= 1
                if op != "-":
                    new_left -= 1
                continue
        if line.startswith("\\"):
            continue
        if line.startswith("diff --git "):
            current = _start()
            hunk = None
            rest = line[len("diff --git "):]
            if " b/" in rest:
                a_part, b_part = rest.rsplit(" b/", 1)
                current.old_path = _diff_path(a_part, "a/")
                current.new_path = b_part.strip()
            continue
        if line.startswith("--- "):  # an in-progress hunk body was consumed above
            if current is None or current.hunks:
                current = _start()
            current.old_path = _diff_path(line[4:], "a/")
            if current.old_path is None:
                current.is_new = True
            hunk = None
            continue
        if line.startswith("+++ "):
            if current is None:
                current = _start()
            current.new_path = _diff_path(line[4:], "b/")
            if current.new_path is None:
                current.is_deleted = True
            continue
        if current is None:
            continue
        if line.startswith("new file mode"):
            current.is_new = True
            current.old_path = None
        elif line.startswith("deleted file mode"):
            current.is_deleted = True
        elif line.startswith("rename from "):
            current.old_path = line[len("rename from "):].strip()
        elif line.startswith("rename to "):
            current.new_path = line[len("rename to "):].strip()
        elif line.startswith("Binary files ") or line.startswith("GIT binary patch"):
            current.is_binary = True
        elif line.startswith("@@"):
            m = _HUNK_HEADER.match(line)
            if not m:
                continue
            hunk = Hunk(int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1),
                        int(m.group(3)), int(m.group(4) if m.group(4) is not None else 1))
            current.hunks.append(hunk)
            old_left, new_left = hunk.old_count, hunk.new_count
    for p in patches:
        if p.is_deleted:
            p.new_path = None
        if p.is_new:
            p.old_path = None
    return [p for p in patches if p.old_path or p.new_path]


def _lines_match(src: list[str], pos: int, want: list[str]) -> bool:
    if pos < 0 or pos + len(want) > len(src):
        return False
    return all(src[pos + i].rstrip("\r") == w.rstrip("\r") for i, w in enumerate(want))


def apply_hunks(base_text: str, hunks: list[Hunk]) -> tuple[str, int]:
    """Apply hunks to base_text -> (post_text, max |line offset| used).
    Raises PatchApplyError when a hunk's context/deleted lines are not found
    within _MAX_HUNK_OFFSET lines of where the header says they are."""
    src = base_text.split("\n")
    if src and src[-1] == "":
        src.pop()
    out: list[str] = []
    cursor = 0
    drift = 0
    max_offset = 0
    for h in hunks:
        old = h.old_lines()
        if len(old) != h.old_count or len(h.new_lines()) != h.new_count:
            raise PatchApplyError(f"hunk @@ -{h.old_start},{h.old_count} is truncated")
        expected = (h.old_start - 1 if h.old_count > 0 else h.old_start) + drift
        pos = None
        for delta in range(_MAX_HUNK_OFFSET + 1):
            for cand in ((expected,) if delta == 0 else (expected - delta, expected + delta)):
                if cand >= cursor and _lines_match(src, cand, old):
                    pos = cand
                    break
            if pos is not None:
                break
        if pos is None:
            raise PatchApplyError(
                f"hunk @@ -{h.old_start},{h.old_count} +{h.new_start},{h.new_count} @@ does not match "
                "the base file (context mismatch — checkout is not the PR's base)"
            )
        drift += pos - expected
        max_offset = max(max_offset, abs(pos - (h.old_start - 1 if h.old_count > 0 else h.old_start)))
        out.extend(src[cursor:pos])
        out.extend(h.new_lines())
        cursor = pos + len(old)
    out.extend(src[cursor:])
    return ("\n".join(out) + "\n") if out else "", max_offset
