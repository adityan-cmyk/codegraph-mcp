"""Shared tree-sitter plumbing for the Python/Java/TypeScript adapters.

tree-sitter-language-pack is imported lazily so a Rust-only deployment never
needs it. Parsers are cached per thread (tree_sitter.Parser is not
thread-safe; observation sync and indexing may run on worker threads).
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field

from app.rag.ingestion.chunking import build_code_chunk
from app.schemas.codebase import CodeChunk


class LanguageDependencyError(RuntimeError):
    pass


_local = threading.local()


def get_parser(grammar: str, language: str):
    """tree_sitter.Parser for `grammar` ('python', 'java', 'typescript', 'tsx',
    'javascript'). `language` is the CODEGRAPH_LANGUAGES entry, for the error."""
    cache = getattr(_local, "parsers", None)
    if cache is None:
        cache = _local.parsers = {}
    parser = cache.get(grammar)
    if parser is not None:
        return parser
    try:
        import tree_sitter_language_pack as tslp
    except ImportError as exc:
        raise LanguageDependencyError(
            f"CODEGRAPH_LANGUAGES includes {language} but tree-sitter-language-pack is not installed — "
            "regenerate requirements.txt (scripts/lock-requirements.sh)"
        ) from exc
    parser = tslp.get_parser(grammar)
    cache[grammar] = parser
    return parser


def ensure_available(language: str) -> None:
    try:
        import tree_sitter_language_pack  # noqa: F401
    except ImportError as exc:
        raise LanguageDependencyError(
            f"CODEGRAPH_LANGUAGES includes {language} but tree-sitter-language-pack is not installed — "
            "regenerate requirements.txt (scripts/lock-requirements.sh)"
        ) from exc


def text(node, src: bytes) -> str:
    if node is None:
        return ""
    return src[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def start_line(node) -> int:
    return node.start_point[0] + 1


def end_line(node) -> int:
    return node.end_point[0] + 1


def span_key(node) -> tuple[int, int]:
    """Identity for a node — py-tree-sitter hands out a fresh wrapper object
    per access, so id(node) is useless for set membership."""
    return (node.start_byte, node.end_byte)


def walk(node, stop=None):
    """Pre-order walk; `stop(node)` True prunes that node's subtree (the
    node itself is not yielded)."""
    stack = [node]
    while stack:
        n = stack.pop()
        if stop is not None and n is not node and stop(n):
            continue
        yield n
        stack.extend(reversed(n.children))


@dataclass
class SymbolDef:
    """One extracted symbol before it becomes a CodeChunk."""

    path: list[str]                 # name path inside the module: ["Class", "method"]
    kind: str
    node: object                    # span node (incl. decorators / export wrapper)
    ref_root: object                # subtree mined for references
    is_test: bool = False
    visibility: str = "private"
    doc: str = ""
    refs: list = field(default_factory=list)


def build_chunks(
    *,
    language: str,
    rel_path: str,
    module: str,
    source: str,
    src: bytes,
    defs: list[SymbolDef],
    file_is_test: bool,
) -> list[CodeChunk]:
    chunks: list[CodeChunk] = []
    for d in defs:
        content = text(d.node, src)
        if d.doc and d.doc not in content:
            content = f"// {d.doc}\n{content}"
        chunk = build_code_chunk(
            symbol_id=f"{module}::{'::'.join(d.path)}",
            file_path=rel_path,
            kind=d.kind,
            content=content,
            start_line=start_line(d.node),
            end_line=max(end_line(d.node), start_line(d.node)),
            is_test=d.is_test or file_is_test,
            visibility=d.visibility,
        )
        chunk.language = language
        chunks.append(chunk)
    return chunks


def module_chunk(*, language: str, rel_path: str, module: str, source: str, is_test: bool) -> CodeChunk | None:
    """Fallback for files with no definitions (scripts, entry points) —
    mirrors Rust's '<module>::module' fallback."""
    meaningful = [ln for ln in source.splitlines() if ln.strip()]
    if len(meaningful) < 2:
        return None
    chunk = build_code_chunk(
        symbol_id=f"{module}::module",
        file_path=rel_path,
        kind="module",
        content=source,
        start_line=1,
        end_line=max(source.count("\n") + 1, 1),
        is_test=is_test,
    )
    chunk.language = language
    return chunk


def file_summary_chunk(*, language: str, rel_path: str, module: str, source: str,
                       chunks: list[CodeChunk], imports: list[str], symbol_id: str | None = None) -> CodeChunk | None:
    """Semantic-search-only overview (kind file_summary is never a graph node)."""
    if not chunks:
        return None
    lines = [
        f"// File: {rel_path}",
        f"// Module: {module}",
        f"// Language: {language}",
        f"// Symbols defined: {len(chunks)}",
    ]
    if imports:
        lines.append(f"// Imports: {', '.join(imports[:30])}")
    lines.append("")
    for c in chunks:
        first = c.content.split("\n", 1)[0].strip()
        if len(first) > 150:
            first = first[:147] + "..."
        lines.append(f"  {c.kind} {c.symbol_id.split('::', 1)[-1]}  // line {c.start_line}")
        if first:
            lines.append(f"  // {first}")
    chunk = build_code_chunk(
        symbol_id=symbol_id or f"{module}::file_summary",
        file_path=rel_path,
        kind="file_summary",
        content="\n".join(lines),
        start_line=1,
        end_line=max(source.count("\n") + 1, 1),
    )
    chunk.language = language
    return chunk


_SLUG = re.compile(r"[^A-Za-z0-9_]+")


def slug(value: str, limit: int = 60) -> str:
    s = _SLUG.sub("_", value).strip("_")
    return s[:limit] or "anonymous"
