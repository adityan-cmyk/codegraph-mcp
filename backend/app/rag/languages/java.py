"""JavaAdapter — tree-sitter based extraction for .java files.

Symbols: classes ("class"), interfaces ("interface"), enums ("enum"),
records ("record"), annotation types ("interface"), methods ("method") and
constructors ("constructor"). Nested types nest in the id.

Symbol ids: ``<package>::<Type>[::<Nested>]::<member>`` — package from the
``package`` declaration (path-derived when absent, with src/main/java,
src/test/java stripped). Overloads share one id (Java has no overload-free
name); the graph merges them into one node.

Tests: files under src/test/, *Test.java / *Tests.java / *IT.java; methods
annotated @Test/@ParameterizedTest/@RepeatedTest/@TestFactory/@TestTemplate
(and their enclosing class).
"""

from __future__ import annotations

import re
from pathlib import Path

from app.rag.languages import _treesitter as ts
from app.rag.languages.base import FileExtraction, LanguageAdapter, Ref, StackFrame
from app.rag.languages.manifests import load_java_manifests
from app.rag.languages.warnings import java_observations

_TYPE_DECLS = {
    "class_declaration": "class",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
    "record_declaration": "record",
    "annotation_type_declaration": "interface",
}
_TEST_ANNOTATIONS = frozenset({"Test", "ParameterizedTest", "RepeatedTest", "TestFactory", "TestTemplate"})
_JAVA_BUILTINS = frozenset({
    "String", "Object", "Integer", "Long", "Double", "Float", "Boolean", "Character", "Byte", "Short",
    "List", "Map", "Set", "Optional", "Collection", "Iterable", "Stream", "Collectors", "Arrays",
    "Collections", "Exception", "RuntimeException", "Throwable", "Override", "Deprecated",
    "SuppressWarnings", "FunctionalInterface", "System", "Math", "StringBuilder", "Void",
    "get", "set", "put", "add", "remove", "contains", "size", "isEmpty", "equals", "hashCode",
    "toString", "of", "stream", "map", "filter", "collect", "forEach", "orElse", "orElseThrow",
    "println", "format", "valueOf", "append", "build", "builder",
})
# at com.x.Foo$Inner.bar(Foo.java:42)
_JAVA_FRAME = re.compile(r"at\s+([\w$.]+)\.([\w$<>]+)\(([\w$]+\.java):(\d+)\)")


class JavaAdapter(LanguageAdapter):
    name = "java"
    extensions = (".java",)
    skip_dirs = frozenset({".git", "node_modules", "__pycache__", "target", "build", ".gradle", "out", ".idea"})
    callable_kinds = frozenset({"method", "constructor"})
    type_kinds = frozenset({"class", "interface", "enum", "record"})
    body_kinds = frozenset({"method", "constructor", "class", "interface", "enum", "record"})
    builtin_names = _JAVA_BUILTINS
    diff_decl_patterns = (
        re.compile(r"^\s*(?:@\w+\s+)*(?:(?:public|protected|private|abstract|final|static|sealed|non-sealed|strictfp)\s+)*"
                   r"(?:class|interface|enum|record|@interface)\s+([A-Za-z_$][\w$]*)"),
        # method decl: a typed name followed by '(' on a line that is not a
        # statement (no trailing ';', no control-flow/return keyword)
        re.compile(r"^(?!\s*(?:return|new|else|throw|if|while|for|switch|catch|case|do|try|assert|yield)\b)"
                   r"(?![^\n]*;\s*$)"
                   r"\s*(?:@\w+(?:\([^)]*\))?\s+)*(?:(?:public|protected|private|abstract|final|static|synchronized|native|default)\s+)*"
                   r"(?:<[^>]+>\s+)?[\w$<>\[\],.?]+(?:\s*<[^>]*>)?\s+([a-z_$][\w$]*)\s*\("),
    )
    hunk_context_pattern = re.compile(r"\b([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*(?:throws [\w., ]+)?\s*\{?\s*$")
    scip_suffixes = (".java",)

    def module_path_for(self, rel_path: str) -> str:
        parts = rel_path.removesuffix(".java").split("/")[:-1]
        for marker in (["src", "main", "java"], ["src", "test", "java"]):
            for i in range(len(parts) - len(marker) + 1):
                if parts[i:i + len(marker)] == marker:
                    parts = parts[i + len(marker):]
                    break
        return ".".join(parts) or "default"

    def is_test_path(self, rel_path: str) -> bool:
        name = rel_path.rsplit("/", 1)[-1]
        return (
            "/src/test/" in f"/{rel_path}"
            or name.endswith(("Test.java", "Tests.java", "IT.java"))
        )

    def extract(self, rel_path: str, source: str) -> FileExtraction:
        src = source.encode("utf-8")
        root = ts.get_parser("java", self.name).parse(src).root_node
        package = ""
        imports: dict[str, str] = {}
        module_imports: dict[str, str] = {}
        import_texts: list[str] = []
        for node in root.children:
            if node.type == "package_declaration":
                for c in node.named_children:
                    if c.type in ("scoped_identifier", "identifier"):
                        package = ts.text(c, src)
            elif node.type == "import_declaration":
                raw = ts.text(node, src)
                import_texts.append(raw.strip())
                body = raw.removeprefix("import").strip().rstrip(";").strip()
                is_static = body.startswith("static ")
                body = body.removeprefix("static ").strip()
                if body.endswith(".*"):
                    pkg = body[:-2]
                    module_imports[f"*{pkg}"] = pkg
                    continue
                segs = body.split(".")
                if is_static and len(segs) >= 3:
                    # import static com.x.Util.helper -> com.x::Util::helper
                    imports[segs[-1]] = f"{'.'.join(segs[:-2])}::{segs[-2]}::{segs[-1]}"
                elif len(segs) >= 2:
                    imports[segs[-1]] = f"{'.'.join(segs[:-1])}::{segs[-1]}"
        module = package or self.module_path_for(rel_path)
        file_is_test = self.is_test_path(rel_path)

        defs: list[ts.SymbolDef] = []
        self._collect_defs(root, src, [], defs)
        def_spans = {ts.span_key(d.ref_root) for d in defs}
        for d in defs:
            d.refs = self._collect_refs(d.ref_root, src, def_spans)

        chunks = ts.build_chunks(language=self.name, rel_path=rel_path, module=module, source=source,
                                 src=src, defs=defs, file_is_test=file_is_test)
        refs = {c.symbol_id: d.refs for c, d in zip(chunks, defs, strict=True)}
        summary = ts.file_summary_chunk(language=self.name, rel_path=rel_path, module=module, source=source,
                                        chunks=chunks, imports=import_texts,
                                        # one package spans many files: key the summary by file
                                        symbol_id=f"{module}::{rel_path.rsplit('/', 1)[-1].removesuffix('.java')}::file_summary")
        if summary is not None:
            chunks.append(summary)
        return FileExtraction(chunks=chunks, refs=refs, imports=imports, module_imports=module_imports,
                              module=module)

    def _collect_defs(self, node, src, path: list[str], defs: list[ts.SymbolDef]) -> bool:
        """Returns True when any collected member is a test (marks the class)."""
        any_test = False
        for child in node.children:
            kind = _TYPE_DECLS.get(child.type)
            if kind is not None:
                name = ts.text(child.child_by_field_name("name"), src)
                entry = ts.SymbolDef(
                    path=path + [name], kind=kind, node=child, ref_root=child,
                    visibility=_visibility(child, src), doc=_leading_doc(child, src),
                )
                defs.append(entry)
                body = child.child_by_field_name("body")
                if body is not None:
                    # enum bodies keep members under enum_body_declarations
                    containers = [body] + [c for c in body.children if c.type == "enum_body_declarations"]
                    member_test = False
                    for container in containers:
                        member_test |= self._collect_defs(container, src, path + [name], defs)
                    entry.is_test = member_test
                    any_test |= member_test
            elif child.type in ("method_declaration", "constructor_declaration", "compact_constructor_declaration") and path:
                name = ts.text(child.child_by_field_name("name"), src) or path[-1]
                is_test = bool(_annotations(child, src) & _TEST_ANNOTATIONS)
                any_test |= is_test
                defs.append(ts.SymbolDef(
                    path=path + [name],
                    kind="method" if child.type == "method_declaration" else "constructor",
                    node=child, ref_root=child, is_test=is_test,
                    visibility=_visibility(child, src), doc=_leading_doc(child, src),
                ))
        return any_test

    def _collect_refs(self, root, src, def_spans) -> list[Ref]:
        refs: list[Ref] = []
        seen: set[tuple[str, str, str]] = set()

        def add(name: str, kind: str, qualifier: str = "") -> None:
            if name and (name, kind, qualifier) not in seen:
                seen.add((name, kind, qualifier))
                refs.append(Ref(name=name, kind=kind, qualifier=qualifier))

        def stop(n):
            return ts.span_key(n) in def_spans

        for n in ts.walk(root, stop=stop):
            t = n.type
            if t == "method_invocation":
                obj = n.child_by_field_name("object")
                add(ts.text(n.child_by_field_name("name"), src), "call",
                    ts.text(obj, src) if obj is not None else "")
            elif t == "object_creation_expression":
                typ = n.child_by_field_name("type")
                if typ is not None:
                    add(_type_name(typ, src), "new")
            elif t == "superclass":
                for c in n.named_children:
                    add(_type_name(c, src), "extends")
            elif t in ("super_interfaces", "extends_interfaces"):
                for c in ts.walk(n):
                    if c.type == "type_identifier":
                        add(ts.text(c, src), "implements")
            elif t == "type_identifier":
                add(ts.text(n, src), "type")
            elif t == "method_reference":
                # Foo::bar
                parts = [c for c in n.named_children]
                if len(parts) >= 2:
                    add(ts.text(parts[-1], src), "call", ts.text(parts[0], src))
        return refs

    def extract_observations(self, source, rel_path, chunks):
        return java_observations(source, rel_path, chunks, self.body_kinds)

    def parse_stack_frames(self, text: str) -> list[StackFrame]:
        out: list[StackFrame] = []
        for qual_class, method, file_name, line in _JAVA_FRAME.findall(text):
            outer = qual_class.split("$")[0]
            pkg = outer.rsplit(".", 1)[0] if "." in outer else ""
            path = (pkg.replace(".", "/") + "/" if pkg else "") + file_name
            out.append(StackFrame(file_path=path, line=int(line), function=method,
                                  qualified=f"{qual_class}.{method}"))
        return out

    def load_manifest_graph(self, repository_path: Path) -> dict[str, dict]:
        return load_java_manifests(repository_path)


def _type_name(node, src) -> str:
    """Base type name of a (possibly generic / scoped) type node."""
    if node.type == "generic_type":
        for c in node.named_children:
            if c.type in ("type_identifier", "scoped_type_identifier"):
                return _type_name(c, src)
    if node.type == "scoped_type_identifier":
        return ts.text(node, src).split(".")[-1]
    return ts.text(node, src).split("<")[0].split(".")[-1].strip()


def _modifiers(node):
    for c in node.children:
        if c.type == "modifiers":
            return c
    return None


def _annotations(node, src) -> set[str]:
    mods = _modifiers(node)
    out: set[str] = set()
    if mods is None:
        return out
    for c in mods.named_children:
        if c.type in ("marker_annotation", "annotation"):
            out.add(ts.text(c.child_by_field_name("name"), src).split(".")[-1])
    return out


def _visibility(node, src) -> str:
    mods = _modifiers(node)
    words = ts.text(mods, src).split() if mods is not None else []
    if "public" in words:
        return "pub"
    if "private" in words:
        return "private"
    return "pub_crate"  # protected / package-private: visible beyond the type


def _leading_doc(node, src) -> str:
    prev = node.prev_sibling
    if prev is not None and prev.type == "block_comment":
        raw = ts.text(prev, src)
        if raw.startswith("/**"):
            body = " ".join(ln.strip().lstrip("*").strip() for ln in raw[3:-2].splitlines())
            return " ".join(body.split())[:300]
    return ""
