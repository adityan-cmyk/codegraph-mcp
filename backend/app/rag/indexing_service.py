from pathlib import Path
import json
import logging
import os
import re
import subprocess
import threading
import time

from app.core.index_store import index_metadata_store
from app.core.config import ROOT_DIR, settings
from app.rag.ingestion.tree_sitter import DERIVE_TRAIT_NAMES, _extract_use_statements
from app.rag.retrieval.graph import graph_index
from app.rag.retrieval.semantic import semantic_index
from app.schemas.codebase import (
    GRAPH_SKIP_KINDS as _SCHEMA_GRAPH_SKIP_KINDS,
    CodeChunk,
    GraphEdge,
    IndexSnapshot,
    IndexingResult,
    compute_symbol_set_hash,
    is_graph_eligible,
)

logger = logging.getLogger(__name__)

_semantic_rebuild_lock = threading.Lock()
_semantic_rebuild_in_progress = False


CALL_PATTERN = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*(?:!\s*)?\(")
METHOD_CALL_PATTERN = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]*)\s*\(")
QUALIFIED_CALL_PATTERN = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)+)\s*(?:!\s*)?\(")

# Short names that must never resolve as call/type targets: pseudo-symbols,
# parser artifacts, and noise kinds.
_RESOLVE_SKIP_NAMES = frozenset(
    {"file_summary", "module_exports", "fn", "let", "match", "if", "Relation"}
)
# A short name mapping to more than this many symbols is a hub (new, from,
# generate...) — resolving it creates phantom edges to every same-named symbol.
HUB_LIMIT = 3
# Only these kinds may be CALL targets; type kinds resolve through USES.
_CALLABLE_KINDS = ("fn", "method", "impl")
_TYPE_KINDS = ("struct", "enum", "trait", "type", "impl", "fn", "method", "const", "static")


def _build_name_index(chunks: list[CodeChunk]) -> dict[str, list[tuple[str, str, str]]]:
    """short name -> [(symbol_id, file_path, kind)] — file info powers scoped
    resolution; kind powers call-vs-type disambiguation (constructing an enum
    variant or struct tuple is a USES edge, not a CALLS edge)."""
    idx: dict[str, list[tuple[str, str, str]]] = {}
    for c in chunks:
        idx.setdefault(_symbol_name(c.symbol_id), []).append((c.symbol_id, c.file_path, c.kind))
    return idx


def _build_path_index(chunks: list[CodeChunk]) -> dict[str, list[str]]:
    """'Impl::method' / 'module::fn' -> [symbol_ids] — precise qualified-call resolution."""
    idx: dict[str, list[str]] = {}
    for c in chunks:
        parts = c.symbol_id.split("::")
        if len(parts) >= 2:
            idx.setdefault(f"{parts[-2]}::{parts[-1]}", []).append(c.symbol_id)
    return idx


def _parent_dir(file_path: str) -> str:
    return file_path.rsplit("/", 1)[0] if "/" in file_path else ""


def _resolve_candidates(candidate: str, file_path: str, name_index: dict[str, list[tuple[str, str, str]]],
                        kinds: tuple[str, ...] | None = None,
                        import_map: dict[str, str] | None = None) -> list[str]:
    """Scoped short-name resolution, in priority order:
    imported-name exact match > same file > same directory > small ambiguity
    (<= HUB_LIMIT) > drop. Hub names (new/from/generate with dozens of
    same-named symbols) used to resolve to EVERY candidate — the phantom-edge
    problem. `kinds` restricts resolution to those symbol kinds (calls resolve
    only fns/methods; enum variants and struct tuple constructors are type
    constructions, not calls). `import_map` resolves renamed imports
    (`use foo::find_by_ref_id;`) to the exact symbol even when the short name
    is shared by several modules."""
    if candidate in _RESOLVE_SKIP_NAMES:
        return []
    if import_map and candidate in import_map:
        target = import_map[candidate]
        entries = name_index.get(target.split("::")[-1]) or []
        if kinds is not None:
            entries = [e for e in entries if e[2] in kinds]
        exact = [sid for sid, _f, _k in entries if sid.endswith(target)]
        if exact:
            return exact
        candidate = target.split("::")[-1]
    entries = name_index.get(candidate) or []
    if not entries:
        return []
    if kinds is not None:
        entries = [e for e in entries if e[2] in kinds]
        if not entries:
            return []
    same_file = [sid for sid, f, _ in entries if f == file_path]
    if same_file:
        return same_file
    same_dir = [sid for sid, f, _ in entries if _parent_dir(f) == _parent_dir(file_path)]
    if same_dir:
        return same_dir
    if len(entries) <= HUB_LIMIT:
        return [sid for sid, _, _ in entries]
    return []
TYPE_REF_PATTERN = re.compile(
    r"(?:"
    r"\b(?:impl|dyn|as|where|:\s*|->\s*|<|,\s*)"
    r"([A-Z][A-Za-z0-9_]*)"
    r")"
    r"|(?:"
    r"\b([A-Z][A-Za-z0-9_]*)\s*::\s*[A-Z][A-Za-z0-9_]*"
    r")"
)
RUST_EXTENSIONS = {".rs"}
RUST_KEYWORDS = {
    "if",
    "match",
    "loop",
    "while",
    "for",
    "return",
    "println",
    "format",
    "panic",
    "assert",
}
RUST_TYPE_KEYWORDS = {
    "Self",
    "Option",
    "Result",
    "Vec",
    "Box",
    "Rc",
    "Arc",
    "String",
    "Error",
    "Ok",
    "Err",
    "Some",
    "None",
    "True",
    "False",
    "BufReader",
    "BufWriter",
    "HashMap",
    "HashSet",
    "BTreeMap",
    "BTreeSet",
}

RUST_GENERIC_METHODS = {
    "new",
    "from",
    "into",
    "clone",
    "default",
    "drop",
    "as_ref",
    "as_mut",
    "from_str",
    "to_string",
    "into_inner",
    "is_empty",
    "len",
    "get",
    "set",
    "push",
    "pop",
    "insert",
    "remove",
    "contains",
    "iter",
    "next",
    "collect",
    "map",
    "filter",
    "unwrap",
    "unwrap_or",
    "unwrap_or_else",
    "unwrap_or_default",
    "expect",
    "ok",
    "err",
    "is_ok",
    "is_err",
    "is_some",
    "is_none",
    "as_str",
    "from_env",
    "success",
    "code",
    "limit",
    "spawn",
    "join",
    "lock",
    "unlock",
    "read",
    "write",
    "close",
    "open",
    "send",
    "recv",
    "connect",
    "bind",
    "listen",
    "accept",
    "handle",
    "init",
    "start",
    "stop",
    "run",
    "execute",
    "build",
    "parse",
    "serialize",
    "deserialize",
    "Err",
    "Ok",
    "Some",
    "None",
    "error",
    "validate",
    "fmt",
    "encode",
    "decode",
}


class IndexingSecurityError(ValueError):
    pass


def _allowed_root_paths() -> list[Path]:
    raw_roots = list(settings.indexing_allowed_roots)
    if settings.codebase_root_path:
        raw_roots.append(settings.codebase_root_path)
    if not raw_roots:
        raw_roots = [str(ROOT_DIR)]
    return [Path(root).expanduser().resolve() for root in raw_roots if Path(root).expanduser().resolve() != Path("/")]


def resolve_repository_path(repository_path: str | None) -> Path:
    target = Path(repository_path or settings.codebase_root_path or ROOT_DIR).expanduser().resolve()
    allowed_roots = _allowed_root_paths()
    if not any(root == target or root in target.parents for root in allowed_roots):
        raise IndexingSecurityError("Repository path is outside configured indexing roots.")
    return target


def _discover_rust_files(repository_path: Path) -> list[Path]:
    # Test files ARE indexed (is_test chunks) — get_tests_for_symbol and the
    # hand-checked ground truth need test call edges (e.g.
    # test_process_vehicle_registration_settles_unsettled_transactions ->
    # fetch_transaction_id). Excluding them hid coverage edges entirely.
    skip_dirs = {".git", "target", "node_modules", "__pycache__"}
    return sorted(
        path for path in repository_path.rglob("*")
        if path.suffix in RUST_EXTENSIONS
        and path.is_file()
        and not any(part in skip_dirs for part in path.relative_to(repository_path).parts)
    )


def _discover_sql_files(repository_path: Path) -> list[Path]:
    """db/schemas/*.sql + any alter_schema.sql — the DDL and the migration
    history the graph couldn't see (column drops, ref_id format changes)."""
    out: list[Path] = []
    schemas_dir = repository_path / "db" / "schemas"
    if schemas_dir.is_dir():
        out.extend(sorted(p for p in schemas_dir.glob("*.sql") if p.is_file()))
    out.extend(sorted(
        p for p in repository_path.rglob("alter_schema.sql")
        if p.is_file() and ".git" not in p.parts
    ))
    seen = set()
    unique = []
    for p in out:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            unique.append(p)
    return unique


def _discover_source_files(repository_path: Path, adapters: list | None = None) -> list[Path]:
    """Source files of every enabled language (CODEGRAPH_LANGUAGES). With the
    default rust-only setting this is exactly _discover_rust_files."""
    from app.rag.languages import enabled_adapters

    adapters = adapters if adapters is not None else enabled_adapters(repository_path)
    if [a.name for a in adapters] == ["rust"]:
        return _discover_rust_files(repository_path)
    found: set[Path] = set()
    for adapter in adapters:
        found.update(adapter.discover(repository_path))
    return sorted(found)


def _extract_file(relative_path: str, source: str, adapters: list | None = None):
    """Per-file extraction dispatcher -> FileExtraction. SQL via sql_schema
    (tables, columns, migration blocks); source files via the language
    adapter for their extension (Rust: the regex extractor in
    ingestion/tree_sitter.py, unchanged). `edges` are extractor-declared
    relations; `refs` (tree-sitter languages only) are resolved into
    call/type edges once every file is extracted."""
    from app.rag.languages import FileExtraction, adapter_for_path, get_adapter

    if relative_path.endswith(".sql"):
        from app.rag.ingestion.sql_schema import extract_sql_chunks

        chunks, edges = extract_sql_chunks(relative_path, source)
        return FileExtraction(chunks=chunks, edges=edges, refs=None)

    adapter = adapter_for_path(relative_path, adapters) or get_adapter("rust")
    return adapter.extract(relative_path, source)


def _extract_chunks_for_file(relative_path: str, source: str) -> tuple[list[CodeChunk], list[GraphEdge]]:
    """(chunks, extractor-declared edges) for one file — see _extract_file."""
    result = _extract_file(relative_path, source)
    return result.chunks, result.edges


def _language_edges(extractions: dict, all_chunks: list[CodeChunk]) -> list[GraphEdge]:
    """CALLS/USES edges for tree-sitter-language files (refs resolved against
    the full symbol universe). Empty for rust-only repos."""
    if not extractions:
        return []
    from app.rag.languages import get_adapter
    from app.rag.languages.resolve import resolve_edges

    langs = {c.language for fx in extractions.values() for c in fx.chunks}
    adapters = {lang: get_adapter(lang) for lang in langs if lang not in ("rust", "sql")}
    return resolve_edges(extractions, all_chunks, adapters)


def _build_directory_tree(repository_path: Path, max_depth: int = 3) -> str:
    lines: list[str] = []
    skip_dirs = {".git", "target", "node_modules", "__pycache__"}
    for dirpath, dirnames, filenames in os.walk(repository_path):
        dirnames[:] = [d for d in sorted(dirnames) if d not in skip_dirs]
        rel = os.path.relpath(dirpath, repository_path)
        depth = rel.count(os.sep) + (0 if rel == "." else 1)
        if depth > max_depth:
            dirnames.clear()
            continue
        indent = "  " * depth
        dirname = os.path.basename(dirpath) if rel != "." else str(repository_path.name)
        rs_files = sorted(f for f in filenames if f.endswith(".rs"))
        toml_files = sorted(f for f in filenames if f == "Cargo.toml")
        if toml_files or rs_files:
            lines.append(f"{indent}{dirname}/")
            for f in toml_files:
                lines.append(f"{indent}  {f}")
            if len(rs_files) <= 8:
                for f in rs_files:
                    lines.append(f"{indent}  {f}")
            else:
                for f in rs_files[:6]:
                    lines.append(f"{indent}  {f}")
                lines.append(f"{indent}  ... ({len(rs_files) - 6} more .rs files)")
    return "\n".join(lines[:60])


def _symbol_name(symbol_id: str) -> str:
    return symbol_id.split("::")[-1]


def _build_import_map(use_statements: list[str]) -> dict[str, str]:
    """Build a mapping from short imported name to full path."""
    import_map: dict[str, str] = {}
    for stmt in use_statements:
        stmt = stmt.strip()
        if "::" not in stmt:
            continue
        if " as " in stmt:
            parts = stmt.split(" as ")
            full_path = parts[0].strip()
            alias = parts[1].strip()
            import_map[alias] = full_path
        else:
            short_name = stmt.split("::")[-1].strip()
            if short_name == "*":
                continue
            import_map[short_name] = stmt
        if "::{" in stmt:
            inner = stmt.split("::{")[-1].rstrip("}")
            prefix = stmt.split("::{")[0]
            for item in inner.split(","):
                item = item.strip()
                if " as " in item:
                    parts = item.split(" as ")
                    import_map[parts[1].strip()] = f"{prefix}::{parts[0].strip()}"
                else:
                    short = item.split("::")[-1].strip()
                    import_map[short] = f"{prefix}::{item}"
    return import_map


# Mod chunks are containers, not callable units — their content duplicates
# every inner symbol's code, so edges from a mod node are pure phantoms (a
# mod re-export once showed 25 callers and a CRITICAL risk score).
GRAPH_SKIP_KINDS = _SCHEMA_GRAPH_SKIP_KINDS
# SQL symbols ARE graph nodes (searchable, blast-radiused) but their edges are
# declared by the SQL extractor — regex call/type extraction would fabricate
# nonsense from DDL text.
EDGE_EXTRACTION_SKIP_KINDS = GRAPH_SKIP_KINDS | frozenset({"sql_table", "sql_column", "migration_block"})


def _should_skip_for_graph(chunk: CodeChunk) -> bool:
    if not is_graph_eligible(chunk):
        return True
    short_name = _symbol_name(chunk.symbol_id)
    if short_name == "new" and chunk.kind == "fn" and len(chunk.content.strip()) < 50:
        return True
    return False


def _should_skip_edge_extraction(chunk: CodeChunk) -> bool:
    return chunk.kind in EDGE_EXTRACTION_SKIP_KINDS or _should_skip_for_graph(chunk)


def _chunk_graph_metadata(chunk: CodeChunk) -> dict:
    """Graph-node properties for a chunk — shared by full and incremental builds.
    Multi-repo chunks (repo set) also carry `repo` and a repo-qualified
    module; single-repo metadata is unchanged (stores fill in the name)."""
    meta = _chunk_graph_metadata_base(chunk)
    if chunk.repo:
        from app.core.repos import qualify

        meta["repo"] = chunk.repo
        meta["module"] = qualify(chunk.repo, meta["module"])
    return meta


def _chunk_graph_metadata_base(chunk: CodeChunk) -> dict:
    return {
        "kind": chunk.kind,
        "file_path": chunk.file_path,
        "start_line": chunk.start_line,
        "end_line": chunk.end_line,
        "module": chunk.file_path.removesuffix(".rs").replace("/", "::"),
        "is_test": chunk.is_test,
        "visibility": chunk.visibility,
    } if chunk.language in ("rust", "sql") else {
        "kind": chunk.kind,
        "file_path": chunk.file_path,
        "start_line": chunk.start_line,
        "end_line": chunk.end_line,
        # adapter ids are '<module>::<Name>...' with no '::' inside the module
        "module": chunk.symbol_id.split("::", 1)[0].rpartition("//")[2] if chunk.repo else chunk.symbol_id.split("::", 1)[0],
        "is_test": chunk.is_test,
        "visibility": chunk.visibility,
        "language": chunk.language,
    }


def _git_head_commit(target_path: Path) -> str:
    """HEAD of the indexed repo, or "" when unavailable (not a git checkout)."""
    try:
        head_result = subprocess.run(
            ["git", "rev-parse", "HEAD"],  # noqa: S607 — fixed argv, shell=False
            cwd=target_path,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if head_result.returncode == 0:
            return head_result.stdout.strip()
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)
    return ""


def _extract_call_targets(
    chunk: CodeChunk,
    name_index: dict[str, list[tuple[str, str]]],
    path_index: dict[str, list[str]] | None = None,
    import_map: dict[str, str] | None = None,
) -> list[str]:
    calls: list[str] = []
    # Qualified calls first (Foo::new, Type::method) — precise resolution by
    # path suffix, immune to hub-name ambiguity. Aliased prefixes
    # (`use wallet::queries::transactions as wallet_transaction_queries` then
    # `wallet_transaction_queries::find_by_ref_id`) are expanded through the
    # file's import map — the regex extractor cannot follow aliases on its own
    # and that exact shape hid fetch_transaction_id's wallet callee.
    qualified_name_spans: list[tuple[int, int]] = []
    for match in QUALIFIED_CALL_PATTERN.finditer(chunk.content):
        qualified_name_spans.append(match.span(1))
        if path_index is None:
            continue
        qual = match.group(1)
        parts = qual.split("::")
        if len(parts) < 2 or parts[-1] in _RESOLVE_SKIP_NAMES:
            continue
        if import_map and parts[0] in import_map:
            parts = (import_map[parts[0]] + "::" + "::".join(parts[1:])).split("::")
        key = f"{parts[-2]}::{parts[-1]}"
        for symbol_id in path_index.get(key, [])[:HUB_LIMIT]:
            if symbol_id != chunk.symbol_id and symbol_id not in calls:
                calls.append(symbol_id)
    for match in CALL_PATTERN.finditer(chunk.content):
        # The tail of a qualified call (…::find_by_ref_id() already resolved
        # above — re-resolving the bare name would pull in every same-named
        # symbol within HUB_LIMIT.
        name_start, name_end = match.span(1)
        if any(s <= name_start and name_end <= e for s, e in qualified_name_spans):
            continue
        candidate = match.group(1)
        if candidate in RUST_KEYWORDS or candidate in RUST_GENERIC_METHODS:
            continue
        if candidate in DERIVE_TRAIT_NAMES:
            continue
        for symbol_id in _resolve_candidates(candidate, chunk.file_path, name_index, kinds=_CALLABLE_KINDS,
                                             import_map=import_map):
            if symbol_id != chunk.symbol_id and symbol_id not in calls:
                calls.append(symbol_id)
    for match in METHOD_CALL_PATTERN.finditer(chunk.content):
        candidate = match.group(1)
        if candidate in RUST_KEYWORDS or candidate in RUST_GENERIC_METHODS:
            continue
        # Receiver-dispatched (.method()) — import_map is about path names,
        # not method resolution, so it is deliberately not consulted here.
        for symbol_id in _resolve_candidates(candidate, chunk.file_path, name_index, kinds=_CALLABLE_KINDS):
            if symbol_id != chunk.symbol_id and symbol_id not in calls:
                calls.append(symbol_id)
    return calls


def _classify_usage_modes(content: str, target_short_name: str) -> list[str]:
    """Classify how a symbol is referenced in the source content.

    Returns a list of usage modes: pattern_match, construction, field_declaration,
    trait_impl, type_param, import, type_reference.
    """
    if not target_short_name or target_short_name in RUST_TYPE_KEYWORDS:
        return ["reference"]

    modes: list[str] = []
    name = re.escape(target_short_name)

    if re.search(rf"\bmatch\s+\w+[^;]*\b{name}\b::", content, re.DOTALL):
        modes.append("pattern_match")
    if re.search(rf"\b{name}\s*::\s*\w+\s*\(", content):
        modes.append("construction")
    if re.search(rf"^\s*(?:pub\s+)?\w+\s*:\s*(?:Option<)?\s*\b{name}\b", content, re.MULTILINE):
        modes.append("field_declaration")
    if re.search(rf"\bimpl\b[^\n]*\b{name}\b\s+for\s+", content):
        modes.append("trait_impl")
    if re.search(rf"<\s*[^>]*\b{name}\b", content):
        modes.append("type_param")
    if re.search(rf"^\s*(?:pub\s+)?use\s+.*\b{name}\b", content, re.MULTILINE):
        modes.append("import")

    if re.search(rf"\b{name}\b", content) and not modes:
        modes.append("type_reference")

    return modes if modes else ["reference"]


def _extract_type_references_with_modes(chunk: CodeChunk, name_index: dict[str, list[str]],
                                        import_map: dict[str, str] | None = None) -> list[tuple[str, list[str]]]:
    """Extract type references with usage mode classification.

    Returns list of (symbol_id, usage_modes) tuples.
    """
    results: list[tuple[str, list[str]]] = []
    seen: set[str] = set()
    for match in TYPE_REF_PATTERN.finditer(chunk.content):
        candidate = match.group(1) or match.group(2)
        if not candidate:
            continue
        if candidate in RUST_TYPE_KEYWORDS or candidate in RUST_KEYWORDS:
            continue
        if candidate in DERIVE_TRAIT_NAMES:
            continue
        for symbol_id in _resolve_candidates(candidate, chunk.file_path, name_index, kinds=_TYPE_KINDS,
                                             import_map=import_map):
            if symbol_id != chunk.symbol_id and symbol_id not in seen and symbol_id not in chunk.symbol_id.split("::")[:-1]:
                seen.add(symbol_id)
                modes = _classify_usage_modes(chunk.content, candidate)
                results.append((symbol_id, modes))
    return results


def _call_modes_by_source(edges) -> dict[str, dict[str, list[str]]]:
    """{source: {target: usage_modes}} for CALLS edges that carry modes
    (http_route links, ...). Neo4j persists them on the CALLS relationship;
    dropping them lost every route label from the graph."""
    out: dict[str, dict[str, list[str]]] = {}
    for edge in edges:
        if edge.relation != "uses" and edge.usage_modes:
            out.setdefault(edge.source_symbol_id, {})[edge.target_symbol_id] = list(edge.usage_modes)
    return out


def _prepare_graph_edges(
    snapshot: IndexSnapshot,
) -> tuple[dict[str, list[str]], dict[str, list[tuple[str, list[str]]]], set[str]]:
    """(calls_by_source, uses_with_modes_by_source, scip_covered_files) for a
    full graph build — snapshot edges, refined by SCIP where available."""
    calls_by_source: dict[str, list[str]] = {}
    uses_with_modes_by_source: dict[str, list[tuple[str, list[str]]]] = {}
    for edge in snapshot.graph_edges:
        if edge.relation == "uses":
            uses_with_modes_by_source.setdefault(edge.source_symbol_id, []).append(
                (edge.target_symbol_id, edge.usage_modes or ["reference"]))
        else:
            calls_by_source.setdefault(edge.source_symbol_id, []).append(edge.target_symbol_id)

    # SCIP refinement: where a rust-analyzer index is available, its
    # type-resolved edges REPLACE the regex edges for files it covers —
    # precise beats approximate. Uncovered files keep regex edges.
    scip_refinement = _load_scip_refinement(snapshot)
    covered_files: set[str] = set()
    if scip_refinement is not None:
        scip_edges, covered_files, scip_stats = scip_refinement
        # A stale index that key-mismatches current symbols is strictly worse
        # than regex: it strips edges and re-adds nothing. Two guards:
        # (1) if under half the covered sources match the index, skip the
        #     refinement entirely — the index predates the code too far;
        # (2) per source, only replace regex edges when the index actually
        #     HAS edges for it. fetch_transaction_id went 3 callees -> 0 on
        #     exactly this hole (gen 16, 2026-10-19).
        covered_sources = [
            c.symbol_id for c in snapshot.chunks
            if _file_key_of(c) in covered_files and (c.symbol_id in calls_by_source or c.symbol_id in uses_with_modes_by_source)
        ]
        matched_sources = [sid for sid in covered_sources if scip_edges.get(sid)]
        if covered_sources and len(matched_sources) < len(covered_sources) * 0.5:
            logger.warning(
                "SCIP refinement SKIPPED: only %d/%d covered sources match the index — "
                "index is too stale for this tree; keeping regex edges",
                len(matched_sources), len(covered_sources),
            )
            covered_files = set()
        else:
            merged_sources = 0
            for chunk in snapshot.chunks:
                if _file_key_of(chunk) in covered_files:
                    sid = chunk.symbol_id
                    replacement = scip_edges.get(sid) or []
                    if not replacement:
                        continue
                    # UNION rule: a partial SCIP list must never replace the
                    # regex list outright (it erased real callers and callees).
                    # SCIP contributes its targets; where both resolve the same
                    # call name differently, SCIP's resolution wins — at list
                    # granularity that means its target is added and regex's
                    # same-short-name target is superseded only when the short
                    # names collide with different ids.
                    scip_calls = [t for t, r in replacement if r == "calls"]
                    scip_uses = [t for t, r in replacement if r != "calls"]
                    if scip_calls:
                        existing = calls_by_source.setdefault(sid, [])
                        scip_by_short: dict[str, str] = {t.split("::")[-1]: t for t in scip_calls}
                        kept = [t for t in existing if t.split("::")[-1] not in scip_by_short]
                        calls_by_source[sid] = kept + [t for t in scip_calls if t not in kept]
                        merged_sources += 1
                    if scip_uses:
                        existing_u = uses_with_modes_by_source.setdefault(sid, [])
                        have = {t for t, _ in existing_u}
                        for t in scip_uses:
                            if t not in have:
                                existing_u.append((t, ["reference"]))
            replaced_sources = merged_sources
            logger.info(
                "SCIP refinement: %d files covered, %d sources switched to type-resolved edges "
                "(%d calls, %d uses from SCIP)",
                len(covered_files), replaced_sources, scip_stats.get("edges_calls", 0),
                scip_stats.get("edges_uses", 0),
            )

    return calls_by_source, uses_with_modes_by_source, covered_files


def _record_build_collection(build_id: str | None, collection: str | None) -> None:
    if not build_id or not collection:
        return
    try:
        from app.rag.reinforcement import build_registry

        build_registry.set_weaviate_collection(build_id, collection)
    except Exception:
        logger.warning("Failed to record collection %s on build %s", collection, build_id, exc_info=True)


class _BuildCollectionRecorder:
    """Puts a full build's CANDIDATE collection on its registry row. The
    background embed thread learns the shadow name, the build thread the
    build_id — whichever arrives second writes the row."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._build_id: str | None = None
        self._collection: str | None = None

    def set_build_id(self, build_id: str | None) -> None:
        with self._lock:
            self._build_id = build_id
            _record_build_collection(build_id, self._collection)

    def set_collection(self, collection: str | None) -> None:
        with self._lock:
            self._collection = collection
            _record_build_collection(self._build_id, collection)


def _rebuild_graph_and_semantic_parallel(snapshot: IndexSnapshot, *, force: bool = False,
                                         snapshot_id: str | None = None,
                                         snapshot_staged: bool = False) -> dict[str, int]:
    """Build a new graph gen beside the serving one and swap atomically.

    Caller holds _REBUILD_MUTEX. `snapshot_id` names the persisted snapshot
    `snapshot` is (a full build's staged candidate, or the one a replay
    loaded): it is activated in the promotion transaction, never before.
    Returns graph stats plus "semantic_rebuild_started" (0 when a semantic
    rebuild was already running and this one was skipped)."""
    import time as _time
    _build_start = _time.time()

    from app.core.notifications import notify_build_started
    notify_build_started("graph+semantic", total_symbols=len(snapshot.chunks))

    # With the eval gate on (and a shadow-capable semantic backend) the
    # semantic shadow is built but NOT committed until the candidate has
    # been scored; the graph swap waits for it too, so both promote together
    # or not at all. Otherwise: historical behavior (semantic commits on its
    # own whenever its background embed finishes).
    deferred: _DeferredSemanticBuild | None = None
    recorder = _BuildCollectionRecorder()
    if _eval_gate_applies():
        deferred = _start_deferred_semantic_rebuild(snapshot, force=force)
        semantic_started = deferred is not None
    else:
        semantic_started = _start_semantic_rebuild_background(snapshot, force=force, recorder=recorder)

    from app.rag.retrieval.graph import _build_graph_index, _get_gen_state, graph_index

    build_id = None
    try:
        from app.rag.reinforcement import build_registry
        active_build = build_registry.get_active_build()
        parent_build_id = active_build["build_id"] if active_build else None
    except Exception:
        parent_build_id = None

    new_graph = None
    try:
        # Allocate above max(gen), not serving+1: a half-built gen left by a
        # crash mid-build may sit above the serving one.
        current_gen, max_gen = _get_gen_state()
        new_gen = max_gen + 1
        logger.info("Building new graph (gen %d) alongside existing (gen %d) — zero-downtime", new_gen, current_gen)
        try:
            from app.core.prom_metrics import INDEX_REBUILD_IN_PROGRESS
            INDEX_REBUILD_IN_PROGRESS.set(1)
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)

        if hasattr(semantic_index, 'get_active_collection_name'):
            weaviate_col = semantic_index.get_active_collection_name()
        else:
            weaviate_col = None

        try:
            # weaviate_col is what serves NOW; the candidate (shadow) name
            # replaces it on the row once known (recorder / gate below)
            build_id = build_registry.register_build(
                build_type="both",
                parent_build_id=parent_build_id,
                weaviate_collection=weaviate_col,
                neo4j_gen=new_gen,
            )
        except Exception:
            build_id = None
        recorder.set_build_id(build_id)

        new_graph = _build_graph_index(gen=new_gen)
        new_graph.reset()

        calls_by_source, uses_with_modes_by_source, covered_files = _prepare_graph_edges(snapshot)
        call_modes_by_source = _call_modes_by_source(snapshot.graph_edges)

        for chunk in snapshot.chunks:
            if _should_skip_for_graph(chunk):
                continue
            # covered files' edges come wholly from SCIP (regex was popped above);
            # everything else is extractor-guessed. Per-edge provenance for agents
            # and risk weighting — see get_edge_provenance / get_index_meta.
            new_graph.upsert_symbol(
                chunk.symbol_id,
                calls=calls_by_source.get(chunk.symbol_id, []),
                uses_with_modes=uses_with_modes_by_source.get(chunk.symbol_id, []),
                metadata=_chunk_graph_metadata(chunk),
                edge_source="scip" if _file_key_of(chunk) in covered_files else "regex",
                call_modes=call_modes_by_source.get(chunk.symbol_id),
            )

        new_stats = new_graph.get_stats()
        logger.info("New graph (gen %d) built: %d nodes, %d edges — swapping", new_gen, new_stats["graph_nodes"], new_stats["graph_edges"])

        # The gens to retire, fixed NOW while the rebuild mutex is held. The
        # cleanup thread runs after release; deleting "everything but mine"
        # there could take out the NEXT build's in-flight gen. The gen being
        # replaced (N-1) is RETAINED until the next successful build so
        # rollback_last_build can restore it.
        prev_gen = graph_index.serving_gen()
        old_gens = _gens_to_retire(new_graph.list_gens(), new_gen=new_gen, prev_gen=prev_gen)
    except Exception as exc:
        if deferred is not None:
            deferred.decide("abort")  # the thread discards the shadow when its embed ends
        _abort_graph_build(new_graph, build_id, exc)
        raise
    finally:
        try:
            from app.core.prom_metrics import INDEX_REBUILD_IN_PROGRESS
            INDEX_REBUILD_IN_PROGRESS.set(0)
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)

    gate_meta = _gate_skip_metadata(semantic_started)
    semantic_ready = False
    if deferred is not None:
        outcome = deferred.wait_ready()
        if outcome == "ready":
            _record_build_collection(build_id, deferred.shadow_collection)
            decision = _run_eval_gate(new_graph, deferred.shadow_collection)
            gate_meta = decision.to_metadata()
            if decision.refused:
                deferred.finish("abort")
                _refuse_promotion(new_graph, build_id, decision)
                raise EvalGateRefusedError(f"eval gate refused promotion: {decision.reason}")
            semantic_ready = True
        else:
            gate_meta = {"verdict": "skip", "reason": f"no semantic candidate (semantic rebuild {outcome})"}
            logger.warning("Eval gate SKIPPED: %s", gate_meta["reason"])

    old_graph = graph_index.swap(new_graph, build_id=build_id)
    # Persist the serving gen — startup binds to it instead of max(gen).
    try:
        new_graph.set_active_gen()
    except Exception:
        logger.warning("Failed to persist active graph gen %d", new_gen, exc_info=True)

    # New generation active — gen-keyed entries miss anyway, but tagged
    # graph answers (blast radius etc.) from the PREVIOUS gen still occupy
    # memory; drop them explicitly.
    try:
        from app.core.query_cache import invalidate_tags

        invalidate_tags("graph")
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)

    # Retired gens leave the rollback history NOW (still under the mutex), so
    # a rollback racing the cleanup thread can never pick a gen being
    # deleted. old_graph (gen N-1) stays in history with its driver OPEN —
    # closing it here made the retained gen unusable for rollback.
    stale_backends = graph_index.forget_gens(old_gens) if old_gens else []

    def _cleanup_old_gens():
        if old_gens:
            try:
                # never delete a gen a live API process still reports serving
                # (external indexer: a server lagging the pointer)
                from app.indexer.retention import wait_until_unserved

                doomed, _ = wait_until_unserved(gens=old_gens)
                if doomed:
                    new_graph.cleanup_gens(doomed)
                    logger.info(
                        "Cleaned up graph generations %s (serving gen %d, retained gen %s for rollback)",
                        doomed, new_gen, prev_gen,
                    )
            except Exception:
                logger.warning("Failed to clean up old graph generations %s", old_gens, exc_info=True)
        for stale in stale_backends:
            if stale is not old_graph and hasattr(stale, "close"):
                stale.close()

    threading.Thread(target=_cleanup_old_gens, daemon=True, name=f"graph-cleanup-gen{current_gen}").start()

    if semantic_ready:
        outcome = deferred.finish("commit")
        if outcome != "committed":
            logger.error("Semantic shadow commit did not complete (%s) — graph gen %d is live, "
                         "semantic stays on the previous collection", outcome, new_gen)
            gate_meta = {**gate_meta, "semantic_commit": outcome}
            _record_build_collection(build_id, getattr(semantic_index, "get_active_collection_name", lambda: None)())

    # registry row -> active and the active-build pointer, one transaction
    from app.indexer.pointer import complete_build_and_publish

    complete_build_and_publish(
        build_id,
        # snapshot_staged: this build promoted a NEW snapshot (full build) —
        # rollback must restore the one it replaced
        metadata={"eval_gate": gate_meta, "snapshot_staged": bool(snapshot_id and snapshot_staged)},
        snapshot_id=snapshot_id,
        chunk_count=len(snapshot.chunks),
        graph_nodes=new_stats["graph_nodes"],
        graph_edges=new_stats["graph_edges"],
    )

    if not semantic_started:
        logger.warning(
            "Graph gen %d built, but the semantic rebuild was SKIPPED (another one is in progress) — "
            "semantic_documents reported as 0", new_gen,
        )
    from app.core.notifications import notify_build_completed
    notify_build_completed(
        "graph+semantic",
        graph_nodes=new_stats["graph_nodes"],
        graph_edges=new_stats["graph_edges"],
        semantic_documents=len(snapshot.chunks) if semantic_started else 0,
        duration_sec=_time.time() - _build_start,
    )

    return {**new_stats, "semantic_rebuild_started": int(semantic_started)}


def _gens_to_retire(existing_gens, *, new_gen: int, prev_gen: int | None) -> list[int]:
    """Retention policy: keep the new gen (N) and the one it replaces (N-1,
    the rollback target) until the NEXT successful build; retire everything
    else — older gens and half-built gens left by crashed builds. Returns an
    explicit list (never "all but mine")."""
    keep = {new_gen} if prev_gen is None else {new_gen, prev_gen}
    return sorted(g for g in existing_gens if g is not None and g not in keep)


class EvalGateRefusedError(RuntimeError):
    """The golden-eval gate refused to promote a full build (MRR dropped by
    more than EVAL_GATE_MAX_DROP). The candidate gen and shadow collection
    were discarded; the serving build is untouched. HTTP 422."""


def _eval_gate_applies() -> bool:
    return bool(settings.eval_gate_enabled) and hasattr(semantic_index, "begin_rebuild") \
        and hasattr(semantic_index, "get_shadow_collection_name")


def _gate_skip_metadata(semantic_started: bool) -> dict:
    if not settings.eval_gate_enabled:
        reason = "eval gate disabled (EVAL_GATE_ENABLED=false)"
    elif not hasattr(semantic_index, "get_shadow_collection_name"):
        reason = "semantic backend has no shadow collections to evaluate"
    elif not semantic_started:
        reason = "semantic rebuild already in progress — no candidate collection"
    else:
        reason = "not evaluated"
    return {"verdict": "skip", "reason": reason}


def _run_eval_gate(new_graph, shadow_collection: str | None):
    """Score the candidate (shadow collection + new gen) against the serving
    build on the same golden set. Any unexpected error is a SKIP (fail-open
    on eval infrastructure), never a refusal."""
    from app.rag.reinforcement import eval_gate

    def _ids(matches) -> list[str]:
        return [m.symbol_id for m in matches]

    def candidate_search(query: str, limit: int) -> list[str]:
        return _ids(semantic_index.query_chunks(query, limit=limit, collection_name=shadow_collection))

    def baseline_search(query: str, limit: int) -> list[str]:
        return _ids(semantic_index.query_chunks(query, limit=limit))

    def has_symbol(symbol_id: str) -> bool:
        return new_graph.has_symbol(symbol_id) and graph_index.has_symbol(symbol_id)

    try:
        if not shadow_collection:
            raise RuntimeError("no shadow collection name")
        return eval_gate.evaluate_promotion(candidate_search, baseline_search, has_symbol)
    except Exception as exc:
        logger.warning("Eval gate SKIPPED — unexpected error", exc_info=True)
        return eval_gate.GateDecision(eval_gate.SKIP, f"eval gate error: {type(exc).__name__}: {exc}"[:300])


def _refuse_promotion(new_graph, build_id: str | None, decision) -> None:
    """Gate said no: record the verdict, discard the candidate gen, mark the
    build failed and alert. The shadow was already aborted by the caller."""
    from app.core import audit; audit.record("index.eval_gate_refused", build_id or "", decision.to_metadata())  # noqa: E702
    if build_id:
        try:
            from app.rag.reinforcement import build_registry

            build_registry.merge_metadata(build_id, {"eval_gate": decision.to_metadata()})
        except Exception:
            logger.warning("Failed to record eval-gate verdict on build %s", build_id, exc_info=True)
    _abort_graph_build(new_graph, build_id, EvalGateRefusedError(f"eval gate refused promotion: {decision.reason}"))


def _abort_graph_build(new_graph, build_id: str | None, exc: Exception) -> None:
    """A failed build must not leave a half-built gen, a 'building' registry
    row, or silence behind. Only the NEW gen is dropped — the serving one is
    untouched (the swap never happened)."""
    logger.error("Graph build failed — discarding partial generation", exc_info=exc)
    if new_graph is not None:
        try:
            new_graph.reset()
        except Exception:
            logger.warning("Failed to delete partial graph generation", exc_info=True)
        if hasattr(new_graph, "close"):
            try:
                new_graph.close()
            except Exception:
                logger.debug("non-fatal error swallowed", exc_info=True)
    if build_id:
        try:
            from app.rag.reinforcement import build_registry

            build_registry.fail_build(build_id, str(exc))
        except Exception:
            logger.warning("Failed to mark build %s failed", build_id, exc_info=True)
    try:
        from app.core.notifications import notify_build_failed

        notify_build_failed("graph+semantic", str(exc))
    except Exception:
        logger.warning("Failed to send build-failure notification", exc_info=True)


def _file_key_of(chunk) -> str:
    """File key matching _load_scip_refinement's covered set: the path, or
    "<repo>//<path>" with several repos (equal paths in two repos)."""
    from app.core.repos import chunk_repo, file_key, is_multi_repo

    if not is_multi_repo():
        return chunk.file_path
    return file_key(chunk_repo(chunk), chunk.file_path)


def _load_scip_refinement_multi(snapshot, languages: list[str]) -> tuple | None:
    """Multi-repo SCIP: each repo with a scip_dir is refined from
    <scip_dir>/index-<lang>.scip against its own chunks (local ids, as the
    index knows them); edges come back repo-prefixed, covered files as
    repo-qualified keys. Repos without scip_dir keep extractor edges."""
    from types import SimpleNamespace

    from app.core.repos import chunks_of, configured_repos, file_key, localize_chunk, qualify

    merged_edges: dict = {}
    merged_covered: set[str] = set()
    merged_stats: dict[str, int] = {}
    loaded = False
    for repo in configured_repos():
        if not repo.scip_dir:
            continue
        view = SimpleNamespace(chunks=[localize_chunk(c) for c in chunks_of(snapshot.chunks, repo.name)])
        for language in languages:
            result = _load_scip_refinement_for(view, language, index_dir=repo.scip_dir)
            if result is None:
                continue
            loaded = True
            edges, covered, stats = result
            for sid, targets in edges.items():
                merged_edges.setdefault(qualify(repo.name, sid), []).extend(
                    (qualify(repo.name, t), rel) for t, rel in targets
                )
            merged_covered |= {file_key(repo.name, f) for f in covered}
            for key, value in stats.items():
                if isinstance(value, int):
                    merged_stats[key] = merged_stats.get(key, 0) + value
    if not loaded:
        return None
    return merged_edges, merged_covered, merged_stats


def _load_scip_refinement(snapshot) -> tuple | None:
    """(scip_edges, covered_files, stats) merged over every language in
    CODEGRAPH_SCIP_LANGUAGES (default: rust iff SCIP_REFINE_ENABLED) — or
    None when unavailable/disabled. Multi-repo: per repo, from its scip_dir."""
    try:
        from app.rag.languages import scip_languages

        languages = scip_languages()
    except Exception:
        logger.warning("SCIP refinement: bad CODEGRAPH_SCIP_LANGUAGES — skipping", exc_info=True)
        return None
    from app.core.repos import is_multi_repo

    if is_multi_repo():
        return _load_scip_refinement_multi(snapshot, languages)
    merged_edges: dict = {}
    merged_covered: set[str] = set()
    merged_stats: dict[str, int] = {}
    loaded = False
    for language in languages:
        result = _load_scip_refinement_for(snapshot, language)
        if result is None:
            continue
        loaded = True
        edges, covered, stats = result
        for sid, targets in edges.items():
            merged_edges.setdefault(sid, []).extend(targets)
        merged_covered |= covered
        for key, value in stats.items():
            if isinstance(value, int):
                merged_stats[key] = merged_stats.get(key, 0) + value
    if not loaded:
        return None
    return merged_edges, merged_covered, merged_stats


def _load_scip_refinement_for(snapshot, language: str, index_dir: str | None = None) -> tuple | None:
    from app.rag.languages import get_adapter, scip_index_path_for

    path = scip_index_path_for(language, index_dir) if index_dir else scip_index_path_for(language)
    if not path:
        return None
    import os

    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        logger.warning("SCIP refinement enabled but index missing/empty at %s", path)
        return None
    try:
        from app.rag.ingestion.scip_ingestor import build_scip_edges, parse_index

        index = parse_index(path)
        if language == "rust":
            covered = {
                d.relative_path for d in index.documents if d.relative_path.endswith(".rs")
            }
            # stale index (older than the indexed commit) still refines better
            # than regex — but log the mismatch for observability. Reuse the
            # parsed index: the file is large and was read twice.
            edges, stats = build_scip_edges(path, snapshot.chunks, index=index)
            return edges, covered, stats
        suffixes = get_adapter(language).scip_suffixes
        covered = {d.relative_path for d in index.documents if d.relative_path.endswith(suffixes)}
        lang_chunks = [c for c in snapshot.chunks if c.language == language]
        edges, stats = build_scip_edges(path, lang_chunks, index=index, language=language)
        return edges, covered, stats
    except Exception:
        logger.warning("SCIP refinement failed for %s — falling back to extractor edges", language, exc_info=True)
        return None



def _wait_for_weaviate_ready() -> None:
    import httpx
    for wait in range(30):
        try:
            resp = httpx.get(f"{settings.weaviate_url}/v1/.well-known/ready", timeout=5)
            if resp.status_code == 200:
                logger.info("Weaviate is ready")
                return
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)
        logger.info("Waiting for weaviate to be ready (attempt %d/30)", wait + 1)
        time.sleep(10)
    logger.warning("Weaviate did not become ready after 5 minutes, proceeding anyway")


def _rebuild_semantic_index(snapshot: IndexSnapshot, *, force: bool = False,
                            recorder: "_BuildCollectionRecorder | None" = None) -> None:
    global _semantic_rebuild_in_progress
    import time as _time
    _start = _time.time()
    try:
        from app.core.prom_metrics import INDEX_REBUILD_IN_PROGRESS
        INDEX_REBUILD_IN_PROGRESS.set(1)
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)
    try:
        _wait_for_weaviate_ready()
        if not force:
            existing_stats = semantic_index.get_stats()
            existing_docs = existing_stats.get("semantic_documents", 0)
            if existing_docs > 0:
                logger.info("Weaviate already has %d docs and snapshot exists — skipping rebuild", existing_docs)
                return
        logger.info("Rebuilding semantic index from snapshot (%d chunks, force=%s)", len(snapshot.chunks), force)

        if hasattr(semantic_index, 'begin_rebuild'):
            semantic_index.begin_rebuild()
            logger.info("Shadow collection created — old data still serving queries")
            if recorder is not None and hasattr(semantic_index, "get_shadow_collection_name"):
                recorder.set_collection(semantic_index.get_shadow_collection_name())
            try:
                semantic_index.upsert_chunks(snapshot.chunks)
                semantic_index.commit_rebuild()
            except BaseException:
                # A dangling shadow swallows every later incremental
                # upsert/delete (writes target the shadow, reads the active).
                if hasattr(semantic_index, 'abort_rebuild'):
                    semantic_index.abort_rebuild()
                if recorder is not None and hasattr(semantic_index, "get_active_collection_name"):
                    # the candidate is gone — the row names what still serves
                    recorder.set_collection(semantic_index.get_active_collection_name())
                raise
            logger.info("Semantic rebuild committed — new collection is now active")
            from app.indexer.pointer import publish_active_pointer

            publish_active_pointer()
        else:
            if force:
                semantic_index.reset_documents()
            semantic_index.upsert_chunks(snapshot.chunks)

        from app.core.notifications import notify_build_completed
        notify_build_completed(
            "semantic",
            graph_nodes=graph_index.get_stats()["graph_nodes"],
            graph_edges=graph_index.get_stats()["graph_edges"],
            semantic_documents=len(snapshot.chunks),
            duration_sec=_time.time() - _start,
            trigger="semantic_rebuild",
        )
    except Exception as exc:
        from app.core.notifications import notify_build_failed
        notify_build_failed("semantic", str(exc), trigger="semantic_rebuild")
        logger.exception("Semantic index rebuild failed")
    finally:
        with _semantic_rebuild_lock:
            _semantic_rebuild_in_progress = False
            logger.info("Semantic rebuild complete")
        try:
            from app.core.prom_metrics import INDEX_REBUILD_IN_PROGRESS
            INDEX_REBUILD_IN_PROGRESS.set(0)
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)


def _start_semantic_rebuild_background(snapshot: IndexSnapshot, *, force: bool = False,
                                       recorder: _BuildCollectionRecorder | None = None) -> bool:
    """Start a background semantic rebuild. Returns False (and starts
    nothing) when one is already running — callers must not report this
    snapshot's documents as embedded."""
    global _semantic_rebuild_in_progress
    with _semantic_rebuild_lock:
        if _semantic_rebuild_in_progress:
            logger.warning(
                "Semantic rebuild already in progress — NOT starting another; this snapshot's "
                "%d chunks will not be re-embedded by this request", len(snapshot.chunks),
            )
            return False
        _semantic_rebuild_in_progress = True
    logger.info("Starting semantic rebuild in background (%d chunks, force=%s)", len(snapshot.chunks), force)
    kwargs: dict = {"force": force}
    if recorder is not None:
        kwargs["recorder"] = recorder
    thread = threading.Thread(target=_rebuild_semantic_index, args=(snapshot,), kwargs=kwargs, daemon=True)
    thread.start()
    return True


class _DeferredSemanticBuild:
    """Shadow semantic rebuild whose COMMIT waits for a decision (the
    eval gate). Thread: begin_rebuild -> embed -> ready -> wait for
    decide("commit"|"abort") -> commit/abort. The in-progress flag stays set
    until the shadow is committed or discarded, so nothing else can begin a
    rebuild into (i.e. wipe) the collection under evaluation."""

    def __init__(self, snapshot: IndexSnapshot, *, force: bool) -> None:
        self._snapshot = snapshot
        self._force = force
        self._ready = threading.Event()
        self._decided = threading.Event()
        self._done = threading.Event()
        self._decision: str | None = None
        self.outcome: str | None = None  # ready|skipped|failed|committed|aborted
        self.shadow_collection: str | None = None
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, daemon=True, name="semantic-rebuild-deferred")

    def start(self) -> None:
        self._thread.start()

    def wait_ready(self) -> str | None:
        self._ready.wait()
        return self.outcome

    def decide(self, decision: str) -> None:
        self._decision = decision
        self._decided.set()

    def finish(self, decision: str, timeout: float | None = 600) -> str | None:
        self.decide(decision)
        self._done.wait(timeout)
        return self.outcome

    def _run(self) -> None:
        global _semantic_rebuild_in_progress
        started = time.time()
        began = False
        try:
            try:
                from app.core.prom_metrics import INDEX_REBUILD_IN_PROGRESS
                INDEX_REBUILD_IN_PROGRESS.set(1)
            except Exception:
                logger.debug("non-fatal error swallowed", exc_info=True)
            _wait_for_weaviate_ready()
            if not self._force and semantic_index.get_stats().get("semantic_documents", 0) > 0:
                logger.info("Weaviate already has documents and snapshot exists — skipping semantic rebuild")
                self.outcome = "skipped"
                return
            logger.info("Rebuilding semantic index into a shadow (%d chunks) — commit waits for the eval gate",
                        len(self._snapshot.chunks))
            semantic_index.begin_rebuild()
            began = True
            self.shadow_collection = semantic_index.get_shadow_collection_name()
            semantic_index.upsert_chunks(self._snapshot.chunks)
            self.outcome = "ready"
            self._ready.set()
            self._decided.wait()
            if self._decision == "commit":
                semantic_index.commit_rebuild()
                began = False
                self.outcome = "committed"
                logger.info("Semantic rebuild committed after eval gate — new collection is now active")
                from app.core.notifications import notify_build_completed
                notify_build_completed(
                    "semantic",
                    graph_nodes=graph_index.get_stats()["graph_nodes"],
                    graph_edges=graph_index.get_stats()["graph_edges"],
                    semantic_documents=len(self._snapshot.chunks),
                    duration_sec=time.time() - started,
                    trigger="semantic_rebuild",
                )
            else:
                semantic_index.abort_rebuild()
                began = False
                self.outcome = "aborted"
        except BaseException as exc:
            self.error = exc
            self.outcome = "failed"
            if began and hasattr(semantic_index, "abort_rebuild"):
                try:
                    semantic_index.abort_rebuild()
                except Exception:
                    logger.warning("Failed to abort semantic shadow", exc_info=True)
            logger.exception("Semantic index rebuild failed")
            try:
                from app.core.notifications import notify_build_failed
                notify_build_failed("semantic", str(exc), trigger="semantic_rebuild")
            except Exception:
                logger.warning("Failed to send build-failure notification", exc_info=True)
        finally:
            with _semantic_rebuild_lock:
                _semantic_rebuild_in_progress = False
            try:
                from app.core.prom_metrics import INDEX_REBUILD_IN_PROGRESS
                INDEX_REBUILD_IN_PROGRESS.set(0)
            except Exception:
                logger.debug("non-fatal error swallowed", exc_info=True)
            self._ready.set()
            self._done.set()


def _start_deferred_semantic_rebuild(snapshot: IndexSnapshot, *, force: bool = False) -> _DeferredSemanticBuild | None:
    global _semantic_rebuild_in_progress
    with _semantic_rebuild_lock:
        if _semantic_rebuild_in_progress:
            logger.warning(
                "Semantic rebuild already in progress — NOT starting another; this snapshot's "
                "%d chunks will not be re-embedded by this request", len(snapshot.chunks),
            )
            return None
        _semantic_rebuild_in_progress = True
    build = _DeferredSemanticBuild(snapshot, force=force)
    build.start()
    return build


def _semantic_result_fields(started: bool, chunk_count: int) -> dict[str, object]:
    if started:
        return {"semantic_documents": chunk_count, "semantic_status": "rebuild_started"}
    return {"semantic_documents": 0, "semantic_status": "skipped_rebuild_in_progress"}


def semantic_rebuild_is_in_progress() -> bool:
    with _semantic_rebuild_lock:
        return _semantic_rebuild_in_progress


_REBUILD_MUTEX = threading.Lock()


class RebuildInProgressError(RuntimeError):
    """Raised when a graph rebuild is requested while one is already running.

    Concurrent rebuilds corrupt each other: build A's post-swap generation
    cleanup deletes build B's in-flight nodes (observed live on 2026-10-06 —
    three overlapping /api/index/repository calls left a half-built graph
    serving). The API layer maps this to HTTP 409."""


class IndexWriteDelegatedError(RuntimeError):
    """INDEXER_MODE=external and this is not the indexer process: index
    writes must go through the job queue. Swapping gens in a side process
    behind the live server emptied every query on 2026-10-19 — the API
    process must never mutate indexes it does not own."""


def _assert_index_writer(action: str) -> None:
    from app.indexer.role import is_index_writer

    if not is_index_writer():
        raise IndexWriteDelegatedError(
            f"{action} refused in this process: INDEXER_MODE=external — index writes run in the "
            "indexer process (POST the /api/index/* endpoint to enqueue a job)"
        )


def index_rust_repository(repository_path: str | None = None) -> IndexingResult:
    _assert_index_writer("full rebuild")
    if not _REBUILD_MUTEX.acquire(blocking=False):
        raise RebuildInProgressError("a graph rebuild is already in progress")
    try:
        return _index_rust_repository_locked(repository_path)
    finally:
        _REBUILD_MUTEX.release()


def _extract_repository(target_path: Path, adapters: list, http_scanner, *, link_http: bool = True
                        ) -> tuple[list[CodeChunk], list[GraphEdge], int]:
    """Extract one repository: (chunks, edges, files indexed), ids LOCAL to
    the repo (no repo prefix). link_http=False leaves the HTTP link pass to
    the caller (multi-repo links clients against every repo's handlers)."""
    rust_files = _discover_source_files(target_path, adapters)
    sql_files = _discover_sql_files(target_path)

    all_chunks: list[CodeChunk] = []
    sql_edges: list[GraphEdge] = []
    name_index: dict[str, list[str]] = {}
    import_maps: dict[str, dict[str, str]] = {}
    # tree-sitter-language files: their edges come from resolved refs, not
    # the Rust regex builder below
    lang_extractions: dict = {}
    from app.rag.languages import http_links

    for file_path in rust_files + sql_files:
        relative_path = file_path.relative_to(target_path).as_posix()
        # rust/sql keep strict decoding (historical behavior); generated or
        # legacy-encoded JS/Python files must not abort the whole index
        if relative_path.endswith((".rs", ".sql")):
            source = file_path.read_text(encoding="utf-8")
        else:
            source = file_path.read_text(encoding="utf-8", errors="replace")
        extraction = _extract_file(relative_path, source, adapters)
        chunks, extractor_edges = extraction.chunks, extraction.edges
        all_chunks.extend(chunks)
        if http_scanner is not None:
            http_scanner.add_file(relative_path, source, extraction)
        sql_edges.extend(extractor_edges)
        if extraction.refs is not None:
            lang_extractions[relative_path] = extraction
            continue
        import_maps[relative_path] = _build_import_map(_extract_use_statements(source))

    legacy_chunks = [c for c in all_chunks if c.file_path not in lang_extractions] if lang_extractions else all_chunks
    name_index = _build_name_index(legacy_chunks)
    path_index = _build_path_index(legacy_chunks)

    graph_edges: list[GraphEdge] = []
    for chunk in legacy_chunks:
        if _should_skip_edge_extraction(chunk):
            continue
        calls = _extract_call_targets(chunk, name_index, path_index, import_maps.get(chunk.file_path, {}))
        graph_edges.extend(
            GraphEdge(source_symbol_id=chunk.symbol_id, target_symbol_id=target_symbol_id, relation="calls")
            for target_symbol_id in calls
        )
        uses_with_modes = _extract_type_references_with_modes(chunk, name_index, import_maps.get(chunk.file_path, {}))
        graph_edges.extend(
            GraphEdge(source_symbol_id=chunk.symbol_id, target_symbol_id=sid, relation="uses", usage_modes=modes)
            for sid, modes in uses_with_modes
        )
    graph_edges.extend(_language_edges(lang_extractions, all_chunks))
    # cross-language client -> route-handler CALLS (usage mode http_route)
    if link_http:
        graph_edges.extend(http_links.safe_link(http_scanner, all_chunks))

    # SQL structure: migration touches table, column belongs to table, and
    # sea-orm entity fields map to same-named columns. Edges targeting nothing
    # that exists are dropped — a phantom target becomes a bare graph node.
    try:
        from app.rag.ingestion.sql_schema import link_sql_to_entities

        sql_edges = list(sql_edges) + link_sql_to_entities(all_chunks)
    except Exception:
        logger.warning("SQL entity linking failed", exc_info=True)
    known_ids = {c.symbol_id for c in all_chunks}
    graph_edges.extend(e for e in sql_edges if e.target_symbol_id in known_ids)
    return all_chunks, graph_edges, len(rust_files) + len(sql_files)


def _resolve_repo_paths() -> list[tuple[object, Path]]:
    """[(RepoConfig, resolved path)] — every configured repo must lie within
    INDEXING_ALLOWED_ROOTS and exist."""
    from app.core.repos import configured_repos

    out = []
    for repo in configured_repos():
        path = resolve_repository_path(repo.path)
        if not path.is_dir():
            raise FileNotFoundError(f"repository {repo.name!r} path {repo.path} does not exist")
        out.append((repo, path))
    return out


def _check_multi_repo_target(repository_path: str | None) -> None:
    """Multi-repo full builds index every configured repo into one gen. An
    explicit repository_path must be one of them (or a parent-less alias of
    one) — anything else is refused rather than silently ignored."""
    repo_paths = _resolve_repo_paths()  # every repo: allowed root + exists
    if not repository_path:
        return
    target = resolve_repository_path(repository_path)
    for _repo, path in repo_paths:
        if path == target:
            return
    raise IndexingSecurityError(
        "repository_path is not one of the configured CODEGRAPH_REPOS — a multi-repo build always "
        "indexes every configured repository; omit repository_path"
    )


def _build_multi_repo_snapshot(repository_path: str | None = None) -> tuple[IndexSnapshot, list[tuple[object, Path]]]:
    """Extract every configured repo (local ids), prefix ids with the repo,
    then link HTTP clients against route handlers of ALL repos (the only
    edges that cross repos)."""
    from app.core.repos import qualify_chunk, qualify_edge
    from app.rag.languages import enabled_adapters, http_links

    _check_multi_repo_target(repository_path)
    repo_paths = _resolve_repo_paths()
    all_chunks: list[CodeChunk] = []
    graph_edges: list[GraphEdge] = []
    files_indexed = 0
    commits: dict[str, str] = {}
    link_parts: list[tuple[str, object, list[CodeChunk]]] = []
    for repo, path in repo_paths:
        adapters = enabled_adapters(path, repo.languages)
        scanner = http_links.make_scanner(adapters)
        chunks, edges, n_files = _extract_repository(path, adapters, scanner, link_http=False)
        link_parts.append((repo.name, scanner, chunks))
        all_chunks.extend(qualify_chunk(c, repo.name) for c in chunks)
        graph_edges.extend(qualify_edge(e, repo.name) for e in edges)
        files_indexed += n_files
        commits[repo.name] = _git_head_commit(path)
        logger.info("Repo %s: %d files, %d symbols, %d edges", repo.name, n_files, len(chunks), len(edges))
    graph_edges.extend(http_links.safe_link_across(link_parts))
    first = repo_paths[0][0].name
    snapshot = IndexSnapshot(
        repository_path=";".join(str(p) for _r, p in repo_paths),
        files_indexed=files_indexed,
        chunks=all_chunks,
        graph_edges=graph_edges,
        last_indexed_commit=commits.get(first, ""),
        repo_commits=commits,
        symbol_set_hash=compute_symbol_set_hash(all_chunks),
    )
    return snapshot, repo_paths


def _sync_observations_all(snapshot: IndexSnapshot, repo_paths) -> None:
    """Metal-detector pass for every repo (single repo: the historical call)."""
    from app.core.repos import chunks_of, file_key
    from app.rag.ingestion import observation_store

    if len(repo_paths) == 1:
        observation_store.sync_observations(repo_paths[0][1], snapshot.chunks)
        return
    for repo, path in repo_paths:
        observation_store.sync_observations(
            path, chunks_of(snapshot.chunks, repo.name), key_prefix=file_key(repo.name, ""),
        )


def _index_rust_repository_locked(repository_path: str | None = None) -> IndexingResult:
    from app.core.repos import is_multi_repo

    if is_multi_repo():
        snapshot, repo_paths = _build_multi_repo_snapshot(repository_path)
    else:
        target_path = resolve_repository_path(repository_path)
        from app.rag.languages import enabled_adapters, http_links

        adapters = enabled_adapters(target_path)
        http_scanner = http_links.make_scanner(adapters)  # None when CODEGRAPH_HTTP_LINKS=false
        all_chunks, graph_edges, files_indexed = _extract_repository(target_path, adapters, http_scanner)

        head_commit = _git_head_commit(target_path)

        snapshot = IndexSnapshot(
            repository_path=str(target_path),
            files_indexed=files_indexed,
            chunks=all_chunks,
            graph_edges=graph_edges,
            last_indexed_commit=head_commit,
            symbol_set_hash=compute_symbol_set_hash(all_chunks),
        )
        repo_paths = [(None, target_path)]
    # A CANDIDATE: replay and every reader keep using the active snapshot
    # (the tree the serving build came from) until this build is promoted —
    # the promotion transaction activates it; any failure discards it.
    candidate_id = index_metadata_store.stage_snapshot(snapshot)
    try:
        # Metal-detector pass: TODOs, swallowed errors, stubs, commented-out code.
        try:
            _sync_observations_all(snapshot, repo_paths)
        except Exception:
            logger.warning("Observation sync failed (full index)", exc_info=True)

        graph_stats = _rebuild_graph_and_semantic_parallel(
            snapshot, force=True, snapshot_id=candidate_id, snapshot_staged=True,
        )
    except BaseException:
        _discard_candidate_snapshot(candidate_id)
        raise

    return IndexingResult(
        symbols_indexed=len(snapshot.chunks),
        **_semantic_result_fields(bool(graph_stats.get("semantic_rebuild_started", 1)), len(snapshot.chunks)),
        graph_nodes=graph_stats["graph_nodes"],
        graph_edges=graph_stats["graph_edges"],
        files_indexed=snapshot.files_indexed,
        repository_path=snapshot.repository_path,
    )


def _discard_candidate_snapshot(snapshot_id: str | None) -> None:
    if not snapshot_id:
        return
    try:
        index_metadata_store.discard_snapshot(snapshot_id)
        logger.warning("Discarded candidate snapshot %s (build not promoted)", snapshot_id)
    except Exception:
        logger.error("Failed to discard candidate snapshot %s", snapshot_id, exc_info=True)


def _pointer_snapshot_id() -> str | None:
    from app.indexer.pointer import read_pointer_safe

    pointer = read_pointer_safe()
    return pointer.snapshot_id if pointer is not None else None


def replay_indexes_from_storage() -> IndexingResult | None:
    _assert_index_writer("replay")
    if not _REBUILD_MUTEX.acquire(blocking=False):
        raise RebuildInProgressError("a graph rebuild is already in progress")
    try:
        return _replay_indexes_from_storage_locked()
    finally:
        _REBUILD_MUTEX.release()


def _replay_indexes_from_storage_locked() -> IndexingResult | None:
    # the snapshot the active-build pointer names (what the serving build was
    # made from); load_snapshot falls back to the active / latest promoted
    # one and never returns an unpromoted candidate
    pointer_snapshot_id = _pointer_snapshot_id()
    snapshot = index_metadata_store.load_snapshot(pointer_snapshot_id)
    if snapshot is None:
        semantic_index.reset_documents()
        graph_index.reset()
        from app.indexer.pointer import publish_active_pointer

        publish_active_pointer()  # reset_documents swapped to a fresh collection
        return None
    _warn_if_legacy_edge_snapshot(snapshot)
    # promote exactly the snapshot that was replayed: the pointer's when it
    # resolved, else whatever load_snapshot fell back to (already active)
    try:
        replay_snapshot_id = pointer_snapshot_id if (
            pointer_snapshot_id and index_metadata_store.has_snapshot(pointer_snapshot_id)
        ) else None
    except Exception:
        replay_snapshot_id = None
    graph_stats = _rebuild_graph_and_semantic_parallel(snapshot, snapshot_id=replay_snapshot_id)
    return IndexingResult(
        symbols_indexed=len(snapshot.chunks),
        **_semantic_result_fields(bool(graph_stats.get("semantic_rebuild_started", 1)), len(snapshot.chunks)),
        graph_nodes=graph_stats["graph_nodes"],
        graph_edges=graph_stats["graph_edges"],
        files_indexed=snapshot.files_indexed,
        repository_path=snapshot.repository_path,
    )


def _warn_if_legacy_edge_snapshot(snapshot: IndexSnapshot) -> None:
    """Snapshots stored before index_graph_edges had a relation column load
    every edge as 'calls' (USES edges and usage modes lost) — replaying one
    turns all type references into phantom CALLS. Any real Rust tree has USES
    edges, so all-calls means legacy: shout, a full re-index fixes it. Tiny
    trees (< 100 edges) can legitimately lack USES — not flagged."""
    edges = snapshot.graph_edges
    if len(edges) >= 100 and all(e.relation == "calls" for e in edges):
        logger.error(
            "LEGACY SNAPSHOT: all %d stored edges are 'calls' and none are 'uses' — this snapshot "
            "predates edge-relation persistence. The replayed graph will misclassify type references "
            "as calls. Run a FULL re-index (POST /api/index/repository) to repair.",
            len(edges),
        )


def reindex_semantic_only() -> IndexingResult | None:
    _assert_index_writer("semantic rebuild")
    snapshot = index_metadata_store.load_snapshot()
    if snapshot is None:
        return None
    recorder = _BuildCollectionRecorder()
    started = _start_semantic_rebuild_background(snapshot, force=True, recorder=recorder)
    graph_stats = graph_index.get_stats()
    if not started:
        return IndexingResult(
            symbols_indexed=len(snapshot.chunks),
            **_semantic_result_fields(False, len(snapshot.chunks)),
            graph_nodes=graph_stats["graph_nodes"],
            graph_edges=graph_stats["graph_edges"],
            files_indexed=snapshot.files_indexed,
            repository_path=snapshot.repository_path,
        )

    # Register semantic rebuilds (autobuild path) in build history too.
    try:
        from app.rag.reinforcement import build_registry
        parent = build_registry.get_active_build()
        build_id = build_registry.register_build(
            build_type="semantic",
            parent_build_id=parent["build_id"] if parent else None,
            weaviate_collection=getattr(semantic_index, "get_active_collection_name", lambda: None)(),
            neo4j_gen=None,
        )
        recorder.set_build_id(build_id)  # candidate (shadow) collection once known
        if build_id:
            build_registry.complete_build(
                build_id,
                chunk_count=len(snapshot.chunks),
                graph_nodes=graph_stats["graph_nodes"],
                graph_edges=graph_stats["graph_edges"],
            )
    except Exception:
        logger.warning("Failed to register semantic build", exc_info=True)

    return IndexingResult(
        symbols_indexed=len(snapshot.chunks),
        **_semantic_result_fields(True, len(snapshot.chunks)),
        graph_nodes=graph_stats["graph_nodes"],
        graph_edges=graph_stats["graph_edges"],
        files_indexed=snapshot.files_indexed,
        repository_path=snapshot.repository_path,
    )


def rollback_last_build(reason: str = "quality regression detected") -> dict[str, object]:
    """Rollback to the previous build — restores old Weaviate collection and Neo4j gen.

    This is the idempotency mechanism: if a new build produces worse results
    (based on feedback quality scores), we revert to the previous build's
    data without re-indexing. Refuses (before touching the registry) when the
    previous graph gen has already been cleaned up — "rolling back" to it
    used to bind an empty gen through a closed driver.
    """
    from app.indexer.role import is_index_writer

    if not is_index_writer():
        # external mode, API process: the indexer performs the swap and
        # moves the pointer; this process follows it
        from app.indexer.jobs import enqueue_index_job

        return {"queued": True, **enqueue_index_job("rollback", {"reason": reason}, requested_by="rollback_last_build")}
    if not _REBUILD_MUTEX.acquire(blocking=False):
        return {"error": "A rebuild is in progress — retry the rollback after it completes"}
    try:
        return _rollback_last_build_locked(reason)
    finally:
        _REBUILD_MUTEX.release()


def _graph_rollback_plan(active: dict) -> tuple[str, int | None] | None:
    """How to restore the previous graph gen, or None when it is gone.

    ("history", gen) — the replaced backend is still in the proxy history.
    ("gen", gen)     — no history (process restarted), but the parent build's
                       gen is retained in Neo4j (retention keeps N-1)."""
    parent_gen = None
    parent_id = active.get("parent_build_id")
    if parent_id:
        try:
            from app.rag.reinforcement import build_registry

            parent = build_registry.get_build(parent_id)
            parent_gen = parent.get("neo4j_gen") if parent else None
        except Exception:
            logger.warning("Could not read parent build %s", parent_id, exc_info=True)
    if graph_index.can_rollback():
        return ("history", parent_gen)
    if parent_gen is None or parent_gen == graph_index.serving_gen():
        return None
    try:
        live_gens = graph_index._active().list_gens()
    except Exception:
        logger.warning("Could not list graph generations", exc_info=True)
        return None
    return ("gen", parent_gen) if parent_gen in live_gens else None


def _rollback_last_build_locked(reason: str) -> dict[str, object]:
    from app.rag.reinforcement import build_registry

    active = build_registry.get_active_build()
    if not active:
        return {"error": "No active build to rollback from"}

    # Incremental builds swap nothing; semantic-only builds swap no graph.
    build_type = active.get("build_type")
    rollback_graph = active.get("neo4j_gen") is not None and build_type != "incremental"
    rollback_semantic = build_type in ("both", "semantic")
    if rollback_semantic and semantic_rebuild_is_in_progress():
        # the next rebuild's begin wipes the previous collection to reuse it
        # as its shadow — there is nothing safe to roll back to right now
        return {"error": "A semantic rebuild is in progress — retry the rollback after it completes"}
    graph_plan = _graph_rollback_plan(active) if rollback_graph else None
    if rollback_graph and graph_plan is None:
        return {
            "error": "Previous graph generation no longer exists (cleaned up after the swap) — "
                     "rollback would serve an empty graph. Re-index the parent commit instead.",
        }

    build_id = active["build_id"]
    parent = build_registry.rollback_build(build_id, reason)
    if not parent:
        return {"error": "No parent build available for rollback"}

    restored_col = None
    if rollback_semantic and hasattr(semantic_index, 'rollback_collection'):
        restored_col = semantic_index.rollback_collection()

    if graph_plan is not None:
        if graph_plan[0] == "history":
            result = graph_index.rollback()
        else:
            # in-process history is gone (restart) but the retained N-1 gen
            # still exists in Neo4j — bind a fresh backend to it
            from app.rag.retrieval.graph import _build_graph_index

            restored = _build_graph_index(gen=graph_plan[1])
            result = (restored, graph_index.restore(restored))
        try:
            from app.core.query_cache import invalidate_tags

            invalidate_tags("graph")
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)
        if result:
            restored_backend, current_backend = result
            if hasattr(restored_backend, "set_active_gen"):
                try:
                    restored_backend.set_active_gen()
                except Exception:
                    logger.warning("Failed to persist rolled-back graph gen", exc_info=True)
            if hasattr(current_backend, 'close'):
                current_backend.close()

    # the snapshot the parent build was made from (retained as 'previous'),
    # so replay / tools / the pointer agree with the restored graph
    restored_snapshot = _restore_parent_snapshot(active, parent) if build_type == "both" else None

    # the pointer follows the restored build (followers rebind to it)
    from app.indexer.pointer import publish_active_pointer

    publish_active_pointer(parent.get("build_id"))

    logger.warning(
        "Rollback complete: build %s -> parent %s (weaviate=%s)",
        build_id, parent.get("build_id"), restored_col,
    )
    return {
        "rolled_back_build": build_id,
        "restored_build": parent.get("build_id"),
        "restored_weaviate_collection": restored_col,
        "restored_snapshot_id": restored_snapshot,
        "reason": reason,
    }


def _build_meta(build: dict | None) -> dict:
    meta = (build or {}).get("metadata") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            meta = {}
    return meta if isinstance(meta, dict) else {}


def _restore_parent_snapshot(active: dict, parent: dict) -> str | None:
    """Re-activate the parent build's snapshot. The parent's recorded
    snapshot_id wins; a parent predating snapshot recording falls back to
    the retained 'previous' snapshot — but only when the rolled-back build
    staged a new one (a replay reused the same snapshot: nothing to undo)."""
    target = _build_meta(parent).get("snapshot_id")
    if not target and not _build_meta(active).get("snapshot_staged"):
        return None
    try:
        restored = index_metadata_store.restore_previous_snapshot(target)
    except Exception:
        logger.error("Rollback: failed to restore the previous snapshot", exc_info=True)
        return None
    if restored:
        logger.warning("Rollback: snapshot %s re-activated", restored)
    elif target is None:
        logger.warning("Rollback: no previous snapshot retained — the active snapshot is unchanged")
    return restored


def incremental_update_symbols(
    modified_files: list[str],
    repository_path: str | None = None,
    repo: str | None = None,
) -> IndexingResult:
    """Update only the symbols in modified files without full reindex.
    Multi-repo: `repo` names the repository the (repo-relative) paths belong
    to; required with several repos unless repository_path identifies it."""
    _assert_index_writer("incremental update")
    if not _REBUILD_MUTEX.acquire(blocking=False):
        raise RebuildInProgressError("a graph rebuild is already in progress — retry the incremental sync after it completes")
    try:
        return _incremental_update_symbols_locked(modified_files, repository_path, repo)
    finally:
        _REBUILD_MUTEX.release()


class _IncrementalDelta:
    """What one repo's incremental pass changes, in that repo's LOCAL id
    space (single-repo mode: the only id space)."""

    def __init__(self) -> None:
        self.new_chunks: list[CodeChunk] = []
        self.removed_symbols: set[tuple[str, str]] = set()
        self.removed_files: list[str] = []
        self.modified_symbol_ids: set[str] = set()
        self.new_edges: list[GraphEdge] = []
        self.existing_chunks: list[CodeChunk] = []
        self.all_chunks: list[CodeChunk] = []

    @property
    def removed_ids(self) -> set[str]:
        return {sid for sid, _ in self.removed_symbols}

    @property
    def gone_sources(self) -> set[str]:
        return self.modified_symbol_ids | self.removed_ids


def _compute_incremental(target_path: Path, existing_chunks: list[CodeChunk], modified_files: list[str],
                         adapters: list, http_edges) -> _IncrementalDelta:
    """Re-extract `modified_files` of one repo against its existing chunks.
    http_edges(all_chunks, modified_symbol_ids) -> HTTP CALLS edges out of
    the modified symbols (appended in their own id space)."""
    delta = _IncrementalDelta()
    existing_chunks = list(existing_chunks)
    incremental_sql_edges: list[GraphEdge] = []
    import_maps: dict[str, dict[str, str]] = {}
    incremental_lang_extractions: dict = {}

    for file_path_str in modified_files:
        absolute_path = target_path / file_path_str
        old_ids = {c.symbol_id for c in existing_chunks if c.file_path == file_path_str}
        if not absolute_path.exists():
            # File deleted from source — everything it owned goes with it.
            delta.removed_symbols |= {(sid, file_path_str) for sid in old_ids}
            delta.removed_files.append(file_path_str)
            existing_chunks = [chunk for chunk in existing_chunks if chunk.file_path != file_path_str]
            continue

        source = absolute_path.read_text(encoding="utf-8")
        extraction = _extract_file(file_path_str, source, adapters)
        file_chunks, extractor_edges = extraction.chunks, extraction.edges
        if extraction.refs is not None:
            incremental_lang_extractions[file_path_str] = extraction
        else:
            import_maps[file_path_str] = _build_import_map(_extract_use_statements(source))
        new_ids = {c.symbol_id for c in file_chunks}
        # Symbols that lived in this file but no longer exist (renamed or
        # deleted) — the source of the stale-symbol bug this replaces.
        delta.removed_symbols |= {(sid, file_path_str) for sid in old_ids - new_ids}
        for chunk in file_chunks:
            delta.modified_symbol_ids.add(chunk.symbol_id)
            delta.new_chunks.append(chunk)
        incremental_sql_edges.extend(extractor_edges)

        existing_chunks = [chunk for chunk in existing_chunks if chunk.file_path != file_path_str]

    all_chunks = existing_chunks + delta.new_chunks
    # Rust/SQL regex resolution sees only non-adapter-language symbols (the
    # whole universe for rust-only repos — unchanged behavior)
    _lang_files = {c.file_path for c in all_chunks if c.language not in ("rust", "sql")}
    legacy_all = [c for c in all_chunks if c.file_path not in _lang_files] if _lang_files else all_chunks
    name_index = _build_name_index(legacy_all)
    path_index = _build_path_index(legacy_all)

    new_edges: list[GraphEdge] = []
    for chunk in delta.new_chunks:
        if _should_skip_edge_extraction(chunk):
            continue
        if chunk.file_path in incremental_lang_extractions:
            continue
        calls = _extract_call_targets(chunk, name_index, path_index, import_maps.get(chunk.file_path, {}))
        new_edges.extend(
            GraphEdge(source_symbol_id=chunk.symbol_id, target_symbol_id=target_id, relation="calls")
            for target_id in calls
        )
        uses_with_modes = _extract_type_references_with_modes(chunk, name_index, import_maps.get(chunk.file_path, {}))
        new_edges.extend(
            GraphEdge(source_symbol_id=chunk.symbol_id, target_symbol_id=sid, relation="uses", usage_modes=modes)
            for sid, modes in uses_with_modes
        )
    new_edges.extend(_language_edges(incremental_lang_extractions, all_chunks))
    # Phantom-target guard for SQL extractor edges only — an edge to a
    # non-existent sql::column::t::c would become a bare graph node. Rust
    # call edges to unresolved callees are legitimate scaffolding and keep
    # their bare targets.
    http = list(http_edges(all_chunks, delta.modified_symbol_ids))
    all_known_ids = {c.symbol_id for c in all_chunks}
    sql_edges = [e for e in incremental_sql_edges if e.target_symbol_id in all_known_ids]
    delta.new_edges = new_edges + http + sql_edges
    delta.existing_chunks = existing_chunks
    delta.all_chunks = all_chunks
    return delta


def _resolve_incremental_repo(repository_path: str | None, repo: str | None):
    """(RepoConfig, path) the multi-repo incremental pass applies to."""
    from app.core.repos import get_repo

    if repo:
        cfg = get_repo(repo)
        return cfg, resolve_repository_path(cfg.path)
    if repository_path:
        target = resolve_repository_path(repository_path)
        for cfg, path in _resolve_repo_paths():
            if path == target:
                return cfg, path
        raise IndexingSecurityError("repository_path is not one of the configured CODEGRAPH_REPOS")
    raise ValueError("multi-repo incremental update needs `repo` (which repository the paths belong to)")


def _incremental_update_symbols_locked(
    modified_files: list[str],
    repository_path: str | None = None,
    repo: str | None = None,
) -> IndexingResult:
    from app.core.repos import is_multi_repo

    if is_multi_repo():
        return _incremental_update_multi_locked(modified_files, repository_path, repo)
    target_path = resolve_repository_path(repository_path)
    snapshot = index_metadata_store.load_snapshot()
    if snapshot is None:
        # The caller holds _REBUILD_MUTEX — index_rust_repository would try to
        # re-acquire the same non-reentrant lock and raise a bogus
        # RebuildInProgressError, so the nightly never re-indexed a fresh store.
        return _index_rust_repository_locked(repository_path)

    from app.rag.languages import enabled_adapters, http_links

    incremental_adapters = enabled_adapters(target_path)
    delta = _compute_incremental(
        target_path, snapshot.chunks, modified_files, incremental_adapters,
        lambda all_chunks, sources: http_links.incremental_edges(target_path, all_chunks, sources, incremental_adapters),
    )
    new_chunks = delta.new_chunks
    new_edges = delta.new_edges
    removed_symbols = delta.removed_symbols
    removed_files = delta.removed_files
    modified_symbol_ids = delta.modified_symbol_ids
    existing_chunks = delta.existing_chunks
    all_chunks = delta.all_chunks
    removed_ids = delta.removed_ids
    gone_sources = delta.gone_sources

    removed_edge_keys = [
        (e.source_symbol_id, e.target_symbol_id)
        for e in snapshot.graph_edges
        if e.source_symbol_id in gone_sources or e.target_symbol_id in removed_ids
    ]

    head_commit = _git_head_commit(target_path)

    def _sync_obs() -> None:
        from app.rag.ingestion import observation_store
        observation_store.sync_observations(
            # all_chunks, not snapshot.chunks — the snapshot predates this
            # sync, so changed files were scanned against stale line ranges.
            target_path, all_chunks, files=[str(p) for p in modified_files]
        )

    return _apply_incremental(
        new_chunks=new_chunks,
        new_edges=new_edges,
        removed_symbols=removed_symbols,
        removed_edge_keys=removed_edge_keys,
        removed_ids=removed_ids,
        removed_observation_files=removed_files,
        sync_observations=_sync_obs,
        commit_kwargs={"last_indexed_commit": head_commit},
        all_chunks=all_chunks,
        existing_chunks=existing_chunks,
        modified_symbol_ids=modified_symbol_ids,
        modified_files_count=len(modified_files),
        files_indexed=len({c.file_path for c in all_chunks}),
        repository_path=str(target_path),
    )


def _apply_incremental(
    *,
    new_chunks: list[CodeChunk],
    new_edges: list[GraphEdge],
    removed_symbols: set[tuple[str, str]],
    removed_edge_keys: list[tuple[str, str]],
    removed_ids: set[str],
    removed_observation_files: list[str],
    sync_observations,
    commit_kwargs: dict,
    all_chunks: list[CodeChunk],
    existing_chunks: list[CodeChunk],
    modified_symbol_ids: set[str],
    modified_files_count: int,
    files_indexed: int,
    repository_path: str,
) -> IndexingResult:
    """Persist an incremental delta (stored ids) to snapshot, graph, Weaviate,
    observations and the build registry."""
    index_metadata_store.update_incremental(
        modified_chunks=new_chunks,
        removed_symbols=sorted(removed_symbols),
        modified_edges=new_edges,
        removed_edge_keys=removed_edge_keys,
        symbol_set_hash=compute_symbol_set_hash(all_chunks),
        **commit_kwargs,
    )

    # Delete symbols that vanished from source — upsert-only updates left
    # lookup_txn_for_advice-style ghosts in the graph and Weaviate forever.
    if removed_ids:
        graph_index.remove_symbols(sorted(removed_ids))
        semantic_index.delete_chunks(sorted(removed_ids))
    for gone_file in removed_observation_files:
        try:
            from app.rag.ingestion import observation_store as _obs
            _obs.replace_file_observations(gone_file, [])
        except Exception:
            logger.warning("Observation cleanup failed for %s", gone_file, exc_info=True)

    # Metal-detector pass for the changed files only.
    try:
        sync_observations()
    except Exception:
        logger.warning("Observation sync failed (incremental)", exc_info=True)

    for i in range(0, len(new_chunks), 64):
        semantic_index.upsert_chunks(new_chunks[i:i + 64])

    calls_by_source: dict[str, list[str]] = {}
    uses_with_modes_by_source: dict[str, list[tuple[str, list[str]]]] = {}
    for edge in new_edges:
        if edge.relation == "uses":
            uses_with_modes_by_source.setdefault(edge.source_symbol_id, []).append(
                (edge.target_symbol_id, edge.usage_modes or ["reference"])
            )
        else:
            calls_by_source.setdefault(edge.source_symbol_id, []).append(edge.target_symbol_id)

    call_modes_by_source = _call_modes_by_source(new_edges)
    for chunk in new_chunks:
        if _should_skip_for_graph(chunk):
            continue
        graph_index.upsert_symbol(
            chunk.symbol_id,
            calls=calls_by_source.get(chunk.symbol_id, []),
            uses_with_modes=uses_with_modes_by_source.get(chunk.symbol_id, []),
            metadata=_chunk_graph_metadata(chunk),
            call_modes=call_modes_by_source.get(chunk.symbol_id),
        )

    graph_stats = graph_index.get_stats()

    # Register the incremental refresh so build history reflects reality —
    # previously only full rebuilds created registry rows, leaving the
    # dashboard's active build stale after nightly syncs.
    try:
        from app.rag.reinforcement import build_registry
        parent = build_registry.get_active_build()
        metadata = {"modified_files": modified_files_count, "symbols_updated": len(new_chunks)}
        if "repo_commits" in commit_kwargs:
            metadata["repos"] = sorted(commit_kwargs["repo_commits"])
        build_id = build_registry.register_build(
            build_type="incremental",
            parent_build_id=parent["build_id"] if parent else None,
            weaviate_collection=getattr(semantic_index, "get_active_collection_name", lambda: None)(),
            neo4j_gen=None,
            metadata=metadata,
        )
    except Exception:
        logger.warning("Failed to register incremental build", exc_info=True)
        build_id = None
    # same gen/collection, new build + version: followers drop cached graph
    # answers computed before this sync
    from app.indexer.pointer import complete_build_and_publish

    replaced = sum(1 for c in existing_chunks if c.symbol_id in modified_symbol_ids)
    complete_build_and_publish(
        build_id,
        chunk_count=len(existing_chunks) - replaced + len(new_chunks),
        graph_nodes=graph_stats["graph_nodes"],
        graph_edges=graph_stats["graph_edges"],
    )

    return IndexingResult(
        symbols_indexed=len(all_chunks),
        semantic_documents=len(all_chunks),
        semantic_status="incremental",
        graph_nodes=graph_stats["graph_nodes"],
        graph_edges=graph_stats["graph_edges"],
        files_indexed=files_indexed,
        repository_path=repository_path,
    )


def _incremental_update_multi_locked(
    modified_files: list[str],
    repository_path: str | None,
    repo: str | None,
) -> IndexingResult:
    """One repo's incremental pass with several repos configured: the repo's
    chunks are re-extracted in its LOCAL id space (exactly the single-repo
    algorithm), the delta is repo-prefixed, HTTP links are re-linked across
    every repo, and only that repo's commit pointer moves."""
    from app.core.repos import (
        chunk_repo,
        configured_repos,
        file_key,
        localize_chunk,
        qualify,
        qualify_chunk,
        qualify_edge,
    )
    from app.rag.languages import enabled_adapters, http_links

    cfg, target_path = _resolve_incremental_repo(repository_path, repo)
    snapshot = index_metadata_store.load_snapshot()
    if snapshot is None:
        return _index_rust_repository_locked(None)
    name = cfg.name
    repo_local = [localize_chunk(c) for c in snapshot.chunks if chunk_repo(c) == name]
    others = [c for c in snapshot.chunks if chunk_repo(c) != name]
    adapters = enabled_adapters(target_path, cfg.languages)

    def _http_edges(all_local: list[CodeChunk], modified_local: set[str]) -> list[GraphEdge]:
        parts = []
        for other in configured_repos():
            if other.name == name:
                parts.append((name, target_path, all_local, adapters))
                continue
            try:
                other_path = resolve_repository_path(other.path)
            except IndexingSecurityError:
                continue
            other_local = [localize_chunk(c) for c in others if chunk_repo(c) == other.name]
            parts.append((other.name, other_path, other_local, enabled_adapters(other_path, other.languages)))
        return http_links.incremental_edges_across(parts, {qualify(name, s) for s in modified_local})

    delta = _compute_incremental(target_path, repo_local, modified_files, adapters, _http_edges)
    http_edges = [e for e in delta.new_edges if "//" in e.source_symbol_id]
    local_edges = [e for e in delta.new_edges if "//" not in e.source_symbol_id]

    new_chunks = [qualify_chunk(c, name) for c in delta.new_chunks]
    new_edges = [qualify_edge(e, name) for e in local_edges] + http_edges
    removed_symbols = {(qualify(name, sid), fp) for sid, fp in delta.removed_symbols}
    removed_ids = {sid for sid, _ in removed_symbols}
    gone_sources = {qualify(name, sid) for sid in delta.gone_sources}
    removed_edge_keys = [
        (e.source_symbol_id, e.target_symbol_id)
        for e in snapshot.graph_edges
        if e.source_symbol_id in gone_sources or e.target_symbol_id in removed_ids
    ]
    all_chunks = others + [qualify_chunk(c, name) for c in delta.all_chunks]
    existing_chunks = others + [qualify_chunk(c, name) for c in delta.existing_chunks]
    head_commit = _git_head_commit(target_path)
    commit_kwargs: dict = {"repo_commits": {name: head_commit}}
    if name == configured_repos()[0].name:
        commit_kwargs["last_indexed_commit"] = head_commit  # legacy mirror of the first repo

    def _sync_obs() -> None:
        from app.rag.ingestion import observation_store
        observation_store.sync_observations(
            target_path, [qualify_chunk(c, name) for c in delta.all_chunks],
            files=[str(p) for p in modified_files], key_prefix=file_key(name, ""),
        )

    return _apply_incremental(
        new_chunks=new_chunks,
        new_edges=new_edges,
        removed_symbols=removed_symbols,
        removed_edge_keys=removed_edge_keys,
        removed_ids=removed_ids,
        removed_observation_files=[file_key(name, f) for f in delta.removed_files],
        sync_observations=_sync_obs,
        commit_kwargs=commit_kwargs,
        all_chunks=all_chunks,
        existing_chunks=existing_chunks,
        modified_symbol_ids={qualify(name, s) for s in delta.modified_symbol_ids},
        modified_files_count=len(modified_files),
        files_indexed=len({(chunk_repo(c), c.file_path) for c in all_chunks}),
        repository_path=str(target_path),
    )