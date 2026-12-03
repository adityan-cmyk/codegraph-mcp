"""RustAdapter — wraps the existing regex extractor in
app/rag/ingestion/tree_sitter.py unchanged. Its edges keep coming from the
legacy regex builder in indexing_service (refs=None), so default Rust output
is byte-for-byte what it was before the adapter layer existed."""

from __future__ import annotations

import re
from pathlib import Path

from app.rag.languages.base import FileExtraction, LanguageAdapter, StackFrame

_RUST_FRAME = re.compile(r"([A-Za-z0-9_./-]+\.rs):(\d+)")


class RustAdapter(LanguageAdapter):
    name = "rust"
    extensions = (".rs",)
    skip_dirs = frozenset({".git", "target", "node_modules", "__pycache__"})
    callable_kinds = frozenset({"fn", "method", "impl"})
    type_kinds = frozenset({"struct", "enum", "trait", "type", "impl", "fn", "method", "const", "static"})
    body_kinds = frozenset({"fn", "method", "impl"})
    scip_suffixes = (".rs",)

    def discover(self, repository_path: Path) -> list[Path]:
        # identical to the historical _discover_rust_files (no size cap)
        return sorted(
            path for path in repository_path.rglob("*")
            if path.suffix in self.extensions
            and path.is_file()
            and not any(part in self.skip_dirs for part in path.relative_to(repository_path).parts)
        )

    def extract(self, rel_path: str, source: str) -> FileExtraction:
        from app.rag.ingestion.tree_sitter import (
            extract_rust_chunks,
            generate_file_summary_chunk,
            generate_module_exports_chunk,
        )

        chunks = extract_rust_chunks(rel_path, source)
        file_summary = generate_file_summary_chunk(rel_path, source, chunks)
        if file_summary:
            chunks.append(file_summary)
        module_exports = generate_module_exports_chunk(rel_path, source)
        if module_exports:
            chunks.append(module_exports)
        return FileExtraction(chunks=chunks, refs=None, module=self.module_path_for(rel_path))

    def module_path_for(self, rel_path: str) -> str:
        parts = [p for p in rel_path.removesuffix(".rs").split("/") if p != "src"]
        return "::".join(parts)

    def symbol_id(self, module: str, name: str) -> str:
        from app.rag.ingestion.tree_sitter import generate_symbol_id

        return generate_symbol_id(module.replace("::", "/"), name)

    def is_test_path(self, rel_path: str) -> bool:
        from app.rag.ingestion.tree_sitter import is_test_file_path

        return is_test_file_path(rel_path)

    def extract_observations(self, source, rel_path, chunks):
        from app.rag.ingestion.observations import extract_observations

        return extract_observations(source, rel_path, chunks)

    def parse_stack_frames(self, text: str) -> list[StackFrame]:
        return [
            StackFrame(file_path=f.removeprefix("./").removeprefix("/"), line=int(ln))
            for f, ln in _RUST_FRAME.findall(text)
        ]

    def load_manifest_graph(self, repository_path: Path) -> dict[str, dict]:
        from app.rag.ingestion.crate_graph import load_crate_graph

        return load_crate_graph(str(repository_path))
