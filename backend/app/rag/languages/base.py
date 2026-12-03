"""LanguageAdapter — the per-language contract the indexer and MCP tools use.

Symbol id scheme (all languages): ``<module>::<Name>[::<member>...]``.
The ``::`` separator is shared with Rust on purpose: every graph tool derives
a symbol's short name with ``symbol_id.split("::")[-1]`` and its owner with
the second-to-last segment, so keeping the separator keeps those tools
language-agnostic. Only the MODULE part uses the language's own notation:

  rust        crates::billing::settle::process_payment      (unchanged)
  python      app.rag.indexing_service::index_repository     (dotted module, src/ stripped)
              app.models::User::save                         (method)
  java        com.acme.billing::Invoice::total               (package from the `package` decl)
  typescript  src/components/Button::Button                  (path without extension)
              src/hooks/useAuth::useAuth

The module part never contains ``::``, so ``symbol_id.split("::", 1)[0]``
is always the module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.rag.ingestion.observations import Observation
    from app.schemas.codebase import CodeChunk, GraphEdge

# Never descended into, whatever the language — VCS, caches, dependency trees.
COMMON_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__"})
# Generated/minified sources above this size are not worth a parse.
MAX_SOURCE_BYTES = 1_000_000


@dataclass
class Ref:
    """An unresolved reference from inside a symbol's body.

    kind: "call" (function/method call), "hook" (React hook call — CALLS),
    "new" (constructor call — USES/construction), "type" (annotation —
    USES/type_reference), "extends"/"implements" (USES/inheritance),
    "jsx" (<Component/> render — USES/jsx_render), "decorator" (CALLS).
    qualifier: receiver or module qualifier ("self", "this", "utils", "Foo").
    """

    name: str
    kind: str
    qualifier: str = ""


@dataclass
class FileExtraction:
    chunks: list["CodeChunk"]
    edges: list["GraphEdge"] = field(default_factory=list)
    # symbol_id -> references inside that symbol's own body. None for
    # adapters (Rust) whose edges come from the legacy regex builder.
    refs: dict[str, list[Ref]] | None = None
    # local name -> "module::Name" (or "module" for module imports)
    imports: dict[str, str] = field(default_factory=dict)
    # local names bound to whole modules (python `import x as y`, ts `* as y`)
    module_imports: dict[str, str] = field(default_factory=dict)
    # local names imported from outside the repo (react, java.util, os)
    external_names: set[str] = field(default_factory=set)
    module: str = ""
    default_export: str | None = None


@dataclass
class StackFrame:
    file_path: str
    line: int
    function: str = ""
    # dotted/qualified symbol hint (java: com.x.Foo.bar)
    qualified: str = ""


class LanguageAdapter:
    """Base adapter. Subclasses set the class attributes and implement
    ``extract``; everything else has a reasonable default."""

    name: str = ""
    extensions: tuple[str, ...] = ()
    skip_dirs: frozenset[str] = COMMON_SKIP_DIRS
    # chunk kinds that may be CALL targets / USES targets
    callable_kinds: frozenset[str] = frozenset({"fn", "method"})
    type_kinds: frozenset[str] = frozenset({"class", "interface", "enum", "type", "struct", "trait"})
    # kinds that own a body (stacktrace / observation attachment)
    body_kinds: frozenset[str] = frozenset({"fn", "method"})
    # names never resolved as targets (builtins, stdlib noise)
    builtin_names: frozenset[str] = frozenset()
    # diff_parser: regexes whose group(1) is a declared symbol name
    diff_decl_patterns: tuple[re.Pattern, ...] = ()
    # diff_parser: regex over the @@ hunk-header context, group(1) = enclosing fn
    hunk_context_pattern: re.Pattern | None = None
    # resolve_stacktrace: regexes yielding frames (see parse_stack_frames)
    supports_stacktrace: bool = True
    supports_manifests: bool = True
    supports_scip: bool = True
    # file suffixes a SCIP index of this language covers
    scip_suffixes: tuple[str, ...] = ()

    # --- discovery ---------------------------------------------------------

    def handles(self, rel_path: str) -> bool:
        return rel_path.endswith(self.extensions) and not self.is_excluded_file(rel_path)

    def is_excluded_file(self, rel_path: str) -> bool:
        return False

    def discover(self, repository_path: Path) -> list[Path]:
        out: list[Path] = []
        for path in repository_path.rglob("*"):
            if path.suffix not in self.extensions or not path.is_file():
                continue
            rel_parts = path.relative_to(repository_path).parts
            if any(part in self.skip_dirs for part in rel_parts):
                continue
            rel = "/".join(rel_parts)
            if self.is_excluded_file(rel):
                continue
            try:
                if path.stat().st_size > MAX_SOURCE_BYTES:
                    continue
            except OSError:
                continue
            out.append(path)
        return sorted(out)

    # --- extraction --------------------------------------------------------

    def extract(self, rel_path: str, source: str) -> FileExtraction:
        raise NotImplementedError

    def extract_chunks(self, rel_path: str, source: str) -> tuple[list["CodeChunk"], list["GraphEdge"]]:
        result = self.extract(rel_path, source)
        return result.chunks, result.edges

    def module_path_for(self, rel_path: str) -> str:
        raise NotImplementedError

    def symbol_id(self, module: str, name: str) -> str:
        return f"{module}::{name}"

    def is_test_path(self, rel_path: str) -> bool:
        return False

    def is_test_symbol(self, chunk: "CodeChunk") -> bool:
        return bool(chunk.is_test)

    # --- tool support ------------------------------------------------------

    def extract_observations(self, source: str, rel_path: str, chunks: list["CodeChunk"]) -> list["Observation"]:
        return []

    def parse_stack_frames(self, text: str) -> list[StackFrame]:
        return []

    def load_manifest_graph(self, repository_path: Path) -> dict[str, dict]:
        """{module_name: {"path", "manifest", "dependencies", "dependents"}}"""
        return {}
