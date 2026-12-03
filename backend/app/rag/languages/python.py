"""PythonAdapter — tree-sitter based extraction for .py files.

Symbols: classes (kind "class"), module-level functions ("fn"), methods
("method", incl. nested classes' methods). Nested functions stay inside their
enclosing function's chunk. Decorators are part of the symbol's span.

Symbol ids: ``<dotted.module>::<Class>::<method>`` — module from the file path
with a leading ``src/`` stripped and ``__init__`` dropped
(``src/acme/billing/__init__.py`` -> ``acme.billing``).

Tests: files test_*.py / *_test.py / conftest.py / anything under tests/ or
test/; unittest.TestCase subclasses (and their methods) anywhere.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.rag.languages import _treesitter as ts
from app.rag.languages.base import FileExtraction, LanguageAdapter, Ref, StackFrame
from app.rag.languages.manifests import load_python_manifests
from app.rag.languages.warnings import python_observations

_PY_BUILTINS = frozenset({
    "print", "len", "range", "str", "int", "float", "bool", "list", "dict", "set", "tuple",
    "isinstance", "issubclass", "getattr", "setattr", "hasattr", "super", "type", "object",
    "enumerate", "zip", "map", "filter", "sorted", "reversed", "min", "max", "sum", "any", "all",
    "open", "repr", "hash", "id", "iter", "next", "abs", "round", "format", "vars", "dir",
    "Exception", "ValueError", "TypeError", "KeyError", "RuntimeError", "NotImplementedError",
    "Optional", "Union", "Any", "List", "Dict", "Set", "Tuple", "Callable", "Iterable", "Iterator",
    "None", "True", "False", "self", "cls", "property", "staticmethod", "classmethod",
    "get", "items", "keys", "values", "append", "extend", "update", "pop", "join", "split",
    "strip", "encode", "decode", "lower", "upper", "replace", "startswith", "endswith",
})

_TESTCASE_BASES = frozenset({"TestCase", "IsolatedAsyncioTestCase", "AsyncTestCase", "TransactionTestCase", "SimpleTestCase"})

_PY_FRAME = re.compile(r'File "([^"]+\.py)", line (\d+)(?:, in ([\w<>.]+))?')


class PythonAdapter(LanguageAdapter):
    name = "python"
    extensions = (".py",)
    skip_dirs = frozenset({
        ".git", "node_modules", "__pycache__", ".venv", "venv", ".tox", ".nox", ".mypy_cache",
        ".pytest_cache", ".ruff_cache", "site-packages", ".eggs", "build", "dist",
    })
    callable_kinds = frozenset({"fn", "method"})
    type_kinds = frozenset({"class"})
    body_kinds = frozenset({"fn", "method", "class", "module"})
    builtin_names = _PY_BUILTINS
    diff_decl_patterns = (
        re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)"),
        re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)"),
    )
    hunk_context_pattern = re.compile(r"\b(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")
    scip_suffixes = (".py",)

    def module_path_for(self, rel_path: str) -> str:
        parts = rel_path.removesuffix(".py").split("/")
        if parts and parts[0] == "src" and len(parts) > 1:
            parts = parts[1:]
        if parts and parts[-1] == "__init__" and len(parts) > 1:
            parts = parts[:-1]
        return ".".join(p for p in parts if p) or "__init__"

    def is_test_path(self, rel_path: str) -> bool:
        parts = rel_path.split("/")
        name = parts[-1]
        return (
            name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"
            or "tests" in parts[:-1] or "test" in parts[:-1]
        )

    # --- extraction --------------------------------------------------------

    def extract(self, rel_path: str, source: str) -> FileExtraction:
        src = source.encode("utf-8")
        tree = ts.get_parser("python", self.name).parse(src)
        root = tree.root_node
        module = self.module_path_for(rel_path)
        is_init = rel_path.endswith("__init__.py")
        file_is_test = self.is_test_path(rel_path)

        imports: dict[str, str] = {}
        module_imports: dict[str, str] = {}
        import_texts: list[str] = []
        for node in root.children:
            if node.type in ("import_statement", "import_from_statement"):
                import_texts.append(ts.text(node, src).strip())
                self._collect_import(node, src, module, is_init, imports, module_imports)

        defs: list[ts.SymbolDef] = []
        self._collect_defs(root, src, [], defs, in_function=False, in_test_class=False)

        def_nodes = {ts.span_key(d.ref_root) for d in defs}
        for d in defs:
            d.refs = self._collect_refs(d.ref_root, src, def_nodes)

        chunks = ts.build_chunks(language=self.name, rel_path=rel_path, module=module, source=source,
                                 src=src, defs=defs, file_is_test=file_is_test)
        refs = {c.symbol_id: d.refs for c, d in zip(chunks, defs, strict=True)}
        if not chunks:
            mc = ts.module_chunk(language=self.name, rel_path=rel_path, module=module, source=source,
                                 is_test=file_is_test)
            if mc is not None:
                chunks.append(mc)
                refs[mc.symbol_id] = self._collect_refs(root, src, set())
        summary = ts.file_summary_chunk(language=self.name, rel_path=rel_path, module=module, source=source,
                                        chunks=chunks, imports=import_texts)
        if summary is not None:
            chunks.append(summary)
        return FileExtraction(chunks=chunks, refs=refs, imports=imports, module_imports=module_imports,
                              module=module)

    def _collect_import(self, node, src, module, is_init, imports, module_imports) -> None:
        if node.type == "import_statement":
            for child in node.named_children:
                if child.type == "aliased_import":
                    dotted = ts.text(child.child_by_field_name("name"), src)
                    alias = ts.text(child.child_by_field_name("alias"), src)
                    module_imports[alias] = dotted
                elif child.type == "dotted_name":
                    dotted = ts.text(child, src)
                    module_imports[dotted] = dotted
                    module_imports.setdefault(dotted.split(".")[0], dotted.split(".")[0])
            return
        mod_node = node.child_by_field_name("module_name")
        base = self._resolve_from_module(mod_node, src, module, is_init)
        for child in node.children_by_field_name("name"):
            if child.type == "aliased_import":
                name = ts.text(child.child_by_field_name("name"), src)
                local = ts.text(child.child_by_field_name("alias"), src)
            else:
                name = ts.text(child, src)
                local = name.split(".")[-1]
            if not base:
                continue
            imports[local] = f"{base}::{name}"
            # `from pkg import submodule` binds a module, not a symbol
            module_imports.setdefault(local, f"{base}.{name}")

    @staticmethod
    def _resolve_from_module(mod_node, src, module, is_init) -> str:
        if mod_node is None:
            return ""
        raw = ts.text(mod_node, src)
        if mod_node.type != "relative_import":
            return raw
        level = len(raw) - len(raw.lstrip("."))
        rest = raw.lstrip(".")
        pkg_parts = module.split(".") if is_init else module.split(".")[:-1]
        if level > 1:
            pkg_parts = pkg_parts[: max(0, len(pkg_parts) - (level - 1))]
        parts = pkg_parts + ([rest] if rest else [])
        return ".".join(p for p in parts if p)

    def _collect_defs(self, node, src, path, defs, *, in_function: bool, in_test_class: bool) -> None:
        for child in node.children:
            target = child
            span = child
            if child.type == "decorated_definition":
                target = child.child_by_field_name("definition")
                if target is None:
                    continue
            if target.type == "function_definition":
                if in_function:
                    continue  # nested fn: stays inside the enclosing chunk
                name = ts.text(target.child_by_field_name("name"), src)
                kind = "method" if path else "fn"
                # test_ fns count only inside test files (pytest's own rule,
                # applied via file_is_test) or unittest classes
                defs.append(ts.SymbolDef(
                    path=path + [name], kind=kind, node=span, ref_root=span,
                    is_test=in_test_class, visibility=_visibility(name),
                ))
            elif target.type == "class_definition":
                if in_function:
                    continue
                name = ts.text(target.child_by_field_name("name"), src)
                bases = self._base_names(target, src)
                is_test_class = in_test_class or bool(bases & _TESTCASE_BASES)
                defs.append(ts.SymbolDef(
                    path=path + [name], kind="class", node=span, ref_root=span,
                    is_test=is_test_class, visibility=_visibility(name),
                ))
                body = target.child_by_field_name("body")
                if body is not None:
                    self._collect_defs(body, src, path + [name], defs, in_function=False,
                                       in_test_class=is_test_class)

    @staticmethod
    def _base_names(class_node, src) -> set[str]:
        out: set[str] = set()
        sup = class_node.child_by_field_name("superclasses")
        if sup is None:
            return out
        for arg in sup.named_children:
            if arg.type == "identifier":
                out.add(ts.text(arg, src))
            elif arg.type == "attribute":
                out.add(ts.text(arg.child_by_field_name("attribute"), src))
        return out

    def _collect_refs(self, root, src, def_nodes: set[tuple[int, int]]) -> list[Ref]:
        refs: list[Ref] = []
        seen: set[tuple[str, str, str]] = set()

        def add(name: str, kind: str, qualifier: str = "") -> None:
            if not name:
                return
            key = (name, kind, qualifier)
            if key not in seen:
                seen.add(key)
                refs.append(Ref(name=name, kind=kind, qualifier=qualifier))

        # nested defs that are their own chunks (methods inside a class)
        def stop(n):
            return ts.span_key(n) in def_nodes

        for n in ts.walk(root, stop=stop):
            t = n.type
            if t == "call":
                fn = n.child_by_field_name("function")
                if fn is None:
                    continue
                if fn.type == "identifier":
                    add(ts.text(fn, src), "call")
                elif fn.type == "attribute":
                    obj = fn.child_by_field_name("object")
                    add(ts.text(fn.child_by_field_name("attribute"), src), "call",
                        ts.text(obj, src) if obj is not None else "")
            elif t == "decorator":
                expr = n.named_children[0] if n.named_children else None
                if expr is not None and expr.type == "call":
                    expr = expr.child_by_field_name("function")
                if expr is None:
                    continue
                if expr.type == "identifier":
                    add(ts.text(expr, src), "decorator")
                elif expr.type == "attribute":
                    obj = expr.child_by_field_name("object")
                    add(ts.text(expr.child_by_field_name("attribute"), src), "decorator",
                        ts.text(obj, src) if obj is not None else "")
            elif t == "type":
                for sub in ts.walk(n):
                    if sub.type == "identifier":
                        add(ts.text(sub, src), "type")
            elif t == "class_definition":
                sup = n.child_by_field_name("superclasses")
                if sup is not None:
                    for arg in sup.named_children:
                        if arg.type == "identifier":
                            add(ts.text(arg, src), "extends")
                        elif arg.type == "attribute":
                            obj = arg.child_by_field_name("object")
                            add(ts.text(arg.child_by_field_name("attribute"), src), "extends",
                                ts.text(obj, src) if obj is not None else "")
        return refs

    # --- tool support ------------------------------------------------------

    def extract_observations(self, source, rel_path, chunks):
        return python_observations(source, rel_path, chunks, self.body_kinds)

    def parse_stack_frames(self, text: str) -> list[StackFrame]:
        return [
            StackFrame(file_path=f.replace("\\", "/"), line=int(ln), function=fn or "")
            for f, ln, fn in _PY_FRAME.findall(text)
        ]

    def load_manifest_graph(self, repository_path: Path) -> dict[str, dict]:
        return load_python_manifests(repository_path)


def _visibility(name: str) -> str:
    if name.startswith("__") and name.endswith("__"):
        return "pub"
    return "private" if name.startswith("_") else "pub"

