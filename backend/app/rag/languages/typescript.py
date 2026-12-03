"""TypeScriptAdapter — .ts/.tsx/.js/.jsx/.mjs/.cjs incl. React.

Symbols: function declarations and arrow/function-expression consts ("fn"),
React components ("component": PascalCase function/const that returns JSX, is
typed React.FC/FC/FunctionComponent, or is wrapped in memo/forwardRef; class
components extending (React.)Component/PureComponent), hooks ("hook":
use[A-Z0-9]* functions), classes ("class"), methods incl. arrow-function
class fields ("method"), interfaces ("interface"), type aliases ("type"),
enums ("enum"). In test files, each top-level describe/it/test call becomes a
"test" chunk so get_tests_for_symbol sees what the suite exercises.

Symbol ids: ``<path/without/extension>::<Name>[::<member>]``
(``src/components/Button.tsx`` -> ``src/components/Button::Button``).
``export default function () {}`` is named ``default``.

Edges: calls -> CALLS; hook calls -> CALLS; ``<Component/>`` -> USES with
usage mode ``jsx_render``; ``new X()`` -> USES/construction; type annotations
-> USES/type_reference; extends/implements -> USES/inheritance.

Tests: *.test.* / *.spec.* files and anything under __tests__/.
"""

from __future__ import annotations

import posixpath
import re
from pathlib import Path

from app.rag.languages import _treesitter as ts
from app.rag.languages.base import FileExtraction, LanguageAdapter, Ref, StackFrame
from app.rag.languages.manifests import load_js_workspaces
from app.rag.languages.warnings import ts_observations

_GRAMMAR = {".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "tsx",
            ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript"}
_FN_VALUES = frozenset({"arrow_function", "function_expression", "function", "generator_function"})
_COMPONENT_WRAPPERS = frozenset({"memo", "forwardRef", "observer", "styled", "React.memo", "React.forwardRef"})
_FC_TYPES = frozenset({"FC", "FunctionComponent", "VFC", "React.FC", "React.FunctionComponent", "React.VFC",
                       "ComponentType", "React.ComponentType"})
_CLASS_COMPONENT_BASES = frozenset({"Component", "PureComponent"})
_HOOK = re.compile(r"^use[A-Z0-9]")
_PASCAL = re.compile(r"^[A-Z][A-Za-z0-9]*$")
_TEST_CALLS = frozenset({"describe", "it", "test", "suite", "context"})
_TS_BUILTINS = frozenset({
    "console", "log", "error", "warn", "require", "setTimeout", "setInterval", "clearTimeout",
    "Promise", "Array", "Object", "String", "Number", "Boolean", "Date", "Error", "JSON", "Math",
    "Map", "Set", "Record", "Partial", "Pick", "Omit", "Readonly", "ReturnType", "Exclude",
    "parseInt", "parseFloat", "fetch", "then", "catch", "finally", "map", "filter", "reduce",
    "forEach", "push", "find", "includes", "keys", "values", "entries", "assign", "stringify", "parse",
    "expect", "describe", "it", "test", "beforeEach", "afterEach", "beforeAll", "afterAll", "jest", "vi",
    "string", "number", "boolean", "any", "unknown", "void", "never", "undefined", "null",
    "useState", "useEffect", "useMemo", "useCallback", "useRef", "useContext", "useReducer",
    "useLayoutEffect", "useId", "useTransition", "useDeferredValue",
})
_ALIAS_PREFIXES = (("@/", "src/"), ("~/", "src/"))
# at fn (src/x.ts:10:5) | at src/x.ts:10:5 | webpack:///./src/x.tsx:10:5
_TS_FRAME = re.compile(
    r"(?:at\s+(?:async\s+)?([\w$.<>\[\] ]+?)\s+\()?"
    r"(?:file://|webpack-internal:///|webpack://[^/\s]*/|webpack:///)?"
    r"([\w@~.$/\\-]+\.(?:tsx?|jsx?|mjs|cjs|mts|cts)):(\d+)(?::\d+)?"
)


class TypeScriptAdapter(LanguageAdapter):
    name = "typescript"
    extensions = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
    skip_dirs = frozenset({
        ".git", "node_modules", "__pycache__", "dist", "build", "out", ".next", ".nuxt", "coverage",
        ".turbo", ".cache", "storybook-static", "vendor",
    })
    callable_kinds = frozenset({"fn", "method", "hook", "component"})
    type_kinds = frozenset({"class", "interface", "type", "enum", "component"})
    body_kinds = frozenset({"fn", "method", "hook", "component", "class", "test", "module"})
    builtin_names = _TS_BUILTINS
    diff_decl_patterns = (
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"),
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:class|interface|enum|type)\s+([A-Za-z_$][\w$]*)"),
        re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?"
                   r"(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=>"),
        re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:React\.)?(?:memo|forwardRef)\s*\("),
    )
    hunk_context_pattern = re.compile(
        r"(?:function\s*\*?\s*([A-Za-z_$][\w$]*)|(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=)"
    )
    scip_suffixes = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")

    def is_excluded_file(self, rel_path: str) -> bool:
        name = rel_path.rsplit("/", 1)[-1]
        return name.endswith((".d.ts", ".d.mts", ".d.cts", ".min.js", ".bundle.js"))

    def module_path_for(self, rel_path: str) -> str:
        for ext in sorted(self.extensions, key=len, reverse=True):
            if rel_path.endswith(ext):
                return rel_path[: -len(ext)]
        return rel_path

    def is_test_path(self, rel_path: str) -> bool:
        parts = rel_path.split("/")
        name = parts[-1]
        return "__tests__" in parts[:-1] or bool(re.search(r"\.(test|spec)\.[cm]?[jt]sx?$", name))

    # --- extraction --------------------------------------------------------

    def extract(self, rel_path: str, source: str) -> FileExtraction:
        ext = "." + rel_path.rsplit(".", 1)[-1]
        grammar = _GRAMMAR.get(ext, "typescript")
        src = source.encode("utf-8")
        root = ts.get_parser(grammar, self.name).parse(src).root_node
        module = self.module_path_for(rel_path)
        file_is_test = self.is_test_path(rel_path)

        result = FileExtraction(chunks=[], refs={}, module=module)
        import_texts: list[str] = []
        defs: list[ts.SymbolDef] = []
        test_index = 0
        for node in root.children:
            if node.type == "import_statement":
                import_texts.append(ts.text(node, src).strip())
                self._collect_import(node, src, rel_path, result)
                continue
            exported = node.type == "export_statement"
            is_default = exported and any(c.type == "default" for c in node.children)
            decl = node
            if exported:
                decl = node.child_by_field_name("declaration")
                if decl is None:
                    value = node.child_by_field_name("value")
                    if is_default and value is not None:
                        if value.type == "identifier":
                            result.default_export = ts.text(value, src)
                            continue
                        decl = value
                    else:
                        continue
            self._collect_decl(decl, node, src, [], defs, exported=exported, is_default=is_default,
                               result=result)
            if file_is_test and node.type == "expression_statement":
                test_def = self._test_block(node, src, test_index)
                if test_def is not None:
                    test_index += 1
                    defs.append(test_def)

        def_spans = {ts.span_key(d.ref_root) for d in defs}
        for d in defs:
            d.refs = self._collect_refs(d.ref_root, src, def_spans)
        _dedupe_paths(defs)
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
        result.chunks = chunks
        result.refs = refs
        return result

    def _collect_import(self, node, src, rel_path, result: FileExtraction) -> None:
        source_node = node.child_by_field_name("source")
        spec = ts.text(source_node, src).strip("'\"`") if source_node is not None else ""
        target_module = self.resolve_import_path(spec, rel_path)
        clause = next((c for c in node.named_children if c.type == "import_clause"), None)
        if clause is None:
            return
        for c in clause.named_children:
            if c.type == "identifier":  # default import
                local = ts.text(c, src)
                if target_module is None:
                    result.external_names.add(local)
                else:
                    result.imports[local] = f"{target_module}::default"
            elif c.type == "namespace_import":
                ident = next((x for x in c.named_children if x.type == "identifier"), None)
                if ident is None:
                    continue
                local = ts.text(ident, src)
                if target_module is None:
                    result.external_names.add(local)
                else:
                    result.module_imports[local] = target_module
            elif c.type == "named_imports":
                for s in c.named_children:
                    if s.type != "import_specifier":
                        continue
                    name = ts.text(s.child_by_field_name("name"), src)
                    alias_node = s.child_by_field_name("alias")
                    local = ts.text(alias_node, src) if alias_node is not None else name
                    if target_module is None:
                        result.external_names.add(local)
                    else:
                        result.imports[local] = f"{target_module}::{name}"

    def resolve_import_path(self, spec: str, rel_path: str) -> str | None:
        """Module path ('src/components/Button') for a relative / aliased
        import, None for packages (react, lodash, @scope/pkg)."""
        if not spec:
            return None
        if spec.startswith("."):
            base = posixpath.dirname(rel_path)
            joined = posixpath.normpath(posixpath.join(base, spec))
            return self.module_path_for(joined) if "." in joined.rsplit("/", 1)[-1] else joined
        for prefix, repl in _ALIAS_PREFIXES:
            if spec.startswith(prefix):
                return repl + spec[len(prefix):]
        return None

    def _collect_decl(self, decl, span, src, path, defs, *, exported, is_default, result) -> None:
        t = decl.type
        vis = "pub" if exported else "private"
        if t in ("function_declaration", "generator_function_declaration", "function_expression", "function",
                 "arrow_function"):
            name_node = decl.child_by_field_name("name")
            name = ts.text(name_node, src) if name_node is not None else ("default" if is_default else "")
            if not name:
                return
            kind = self._fn_kind(name, decl, src)
            defs.append(ts.SymbolDef(path=path + [name], kind=kind, node=span, ref_root=span, visibility=vis,
                                     doc=_leading_doc(span, src)))
            if is_default:
                result.default_export = name
        elif t in ("class_declaration", "abstract_class_declaration", "class"):
            name_node = decl.child_by_field_name("name")
            name = ts.text(name_node, src) if name_node is not None else ("default" if is_default else "")
            if not name:
                return
            kind = "component" if self._is_class_component(decl, src) else "class"
            defs.append(ts.SymbolDef(path=path + [name], kind=kind, node=span, ref_root=span, visibility=vis,
                                     doc=_leading_doc(span, src)))
            if is_default:
                result.default_export = name
            body = decl.child_by_field_name("body")
            if body is not None:
                for member in body.named_children:
                    self._collect_member(member, src, path + [name], defs)
        elif t in ("interface_declaration", "type_alias_declaration", "enum_declaration"):
            name = ts.text(decl.child_by_field_name("name"), src)
            kind = {"interface_declaration": "interface", "type_alias_declaration": "type",
                    "enum_declaration": "enum"}[t]
            if name:
                defs.append(ts.SymbolDef(path=path + [name], kind=kind, node=span, ref_root=span, visibility=vis,
                                         doc=_leading_doc(span, src)))
        elif t in ("lexical_declaration", "variable_declaration"):
            declarators = [c for c in decl.named_children if c.type == "variable_declarator"]
            for d in declarators:
                name_node = d.child_by_field_name("name")
                value = d.child_by_field_name("value")
                if name_node is None or name_node.type != "identifier" or value is None:
                    continue
                name = ts.text(name_node, src)
                fn_value, wrapper = _unwrap_function_value(value, src)
                type_text = ts.text(d.child_by_field_name("type"), src).lstrip(":").strip()
                is_fc = type_text.split("<")[0].strip() in _FC_TYPES
                if fn_value is None and not is_fc and value.type != "class":
                    continue
                if value.type == "class":
                    kind = "component" if self._is_class_component(value, src) else "class"
                elif _HOOK.match(name):
                    kind = "hook"
                elif _PASCAL.match(name) and (is_fc or wrapper in _COMPONENT_WRAPPERS
                                              or (fn_value is not None and _contains_jsx(fn_value))):
                    kind = "component"
                else:
                    kind = "fn"
                node_span = span if len(declarators) == 1 else d
                defs.append(ts.SymbolDef(path=path + [name], kind=kind, node=node_span, ref_root=node_span,
                                         visibility=vis, doc=_leading_doc(span, src)))

    def _collect_member(self, member, src, path, defs) -> None:
        if member.type in ("method_definition", "abstract_method_signature", "method_signature"):
            name = ts.text(member.child_by_field_name("name"), src)
            if name and member.type == "method_definition":
                defs.append(ts.SymbolDef(path=path + [name], kind="method", node=member, ref_root=member,
                                         visibility=_member_visibility(member, src)))
        elif member.type in ("public_field_definition", "field_definition"):
            value = member.child_by_field_name("value")
            name_node = member.child_by_field_name("name") or member.child_by_field_name("property")
            if value is not None and value.type in _FN_VALUES and name_node is not None:
                defs.append(ts.SymbolDef(path=path + [ts.text(name_node, src)], kind="method", node=member,
                                         ref_root=member, visibility=_member_visibility(member, src)))

    def _fn_kind(self, name: str, fn_node, src) -> str:
        if _HOOK.match(name):
            return "hook"
        if _PASCAL.match(name) and _contains_jsx(fn_node):
            return "component"
        return "fn"

    def _is_class_component(self, class_node, src) -> bool:
        for c in ts.walk(class_node):
            if c.type == "class_heritage" or c.type == "extends_clause":
                heritage = ts.text(c, src)
                m = re.search(r"extends\s+([\w.]+)", heritage)
                if m and m.group(1).split(".")[-1] in _CLASS_COMPONENT_BASES:
                    return True
                return False
            if c.type == "class_body":
                return False
        return False

    def _test_block(self, stmt, src, index: int) -> ts.SymbolDef | None:
        expr = stmt.named_children[0] if stmt.named_children else None
        if expr is None or expr.type != "call_expression":
            return None
        fn = expr.child_by_field_name("function")
        fn_name = ts.text(fn, src).split(".")[0] if fn is not None else ""
        if fn_name not in _TEST_CALLS:
            return None
        args = expr.child_by_field_name("arguments")
        title = ""
        if args is not None and args.named_children:
            first = args.named_children[0]
            if first.type in ("string", "template_string"):
                title = ts.text(first, src).strip("'\"`")
        name = f"{fn_name}_{ts.slug(title) if title else index}"
        return ts.SymbolDef(path=[name], kind="test", node=stmt, ref_root=stmt, is_test=True)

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
            if t == "call_expression":
                fn = n.child_by_field_name("function")
                if fn is None:
                    continue
                if fn.type == "identifier":
                    name = ts.text(fn, src)
                    add(name, "hook" if _HOOK.match(name) else "call")
                elif fn.type == "member_expression":
                    obj = fn.child_by_field_name("object")
                    name = ts.text(fn.child_by_field_name("property"), src)
                    add(name, "hook" if _HOOK.match(name) else "call", ts.text(obj, src) if obj is not None else "")
            elif t == "new_expression":
                ctor = n.child_by_field_name("constructor")
                if ctor is not None:
                    if ctor.type == "member_expression":
                        add(ts.text(ctor.child_by_field_name("property"), src), "new",
                            ts.text(ctor.child_by_field_name("object"), src))
                    else:
                        add(ts.text(ctor, src), "new")
            elif t in ("jsx_opening_element", "jsx_self_closing_element"):
                name_node = n.child_by_field_name("name")
                if name_node is None:
                    continue
                if name_node.type == "identifier":
                    name = ts.text(name_node, src)
                    if name[:1].isupper():
                        add(name, "jsx")
                elif name_node.type in ("member_expression", "nested_identifier"):
                    parts = ts.text(name_node, src).split(".")
                    add(parts[-1], "jsx", ".".join(parts[:-1]))
            elif t == "extends_clause":
                value = n.child_by_field_name("value")
                if value is not None:
                    if value.type == "member_expression":
                        add(ts.text(value.child_by_field_name("property"), src), "extends",
                            ts.text(value.child_by_field_name("object"), src))
                    else:
                        add(ts.text(value, src), "extends")
            elif t == "implements_clause" or t == "extends_type_clause":
                for c in ts.walk(n):
                    if c.type == "type_identifier":
                        add(ts.text(c, src), "implements")
            elif t == "type_identifier":
                add(ts.text(n, src), "type")
        return refs

    # --- tool support ------------------------------------------------------

    def extract_observations(self, source, rel_path, chunks):
        return ts_observations(source, rel_path, chunks, self.body_kinds)

    def parse_stack_frames(self, text: str) -> list[StackFrame]:
        out: list[StackFrame] = []
        for fn, path, line in _TS_FRAME.findall(text):
            p = path.replace("\\", "/")
            while p.startswith(("./", "/")):
                p = p[2:] if p.startswith("./") else p[1:]
            out.append(StackFrame(file_path=p, line=int(line), function=(fn or "").strip()))
        return out

    def load_manifest_graph(self, repository_path: Path) -> dict[str, dict]:
        return load_js_workspaces(repository_path)


def _unwrap_function_value(value, src):
    """(function node, wrapper name) — `memo(() => ...)`, `forwardRef(function X() {})`."""
    if value.type in _FN_VALUES:
        return value, ""
    if value.type == "call_expression":
        fn = value.child_by_field_name("function")
        wrapper = ts.text(fn, src) if fn is not None else ""
        args = value.child_by_field_name("arguments")
        if args is not None:
            for a in args.named_children:
                if a.type in _FN_VALUES:
                    return a, wrapper
                if a.type == "call_expression":  # memo(forwardRef(() => ...))
                    inner, _ = _unwrap_function_value(a, src)
                    if inner is not None:
                        return inner, wrapper
    return None, ""


def _contains_jsx(node) -> bool:
    for n in ts.walk(node):
        if n.type in ("jsx_element", "jsx_self_closing_element", "jsx_fragment"):
            return True
    return False


def _member_visibility(member, src) -> str:
    head = ts.text(member, src).split("(", 1)[0]
    if re.search(r"\b(private|protected)\b", head) or head.lstrip().startswith("#"):
        return "private"
    return "pub"


def _leading_doc(node, src) -> str:
    prev = node.prev_sibling
    if prev is not None and prev.type == "comment":
        raw = ts.text(prev, src)
        if raw.startswith("/**"):
            body = " ".join(ln.strip().lstrip("*").strip() for ln in raw[3:-2].splitlines())
            return " ".join(body.split())[:300]
    return ""


def _dedupe_paths(defs: list[ts.SymbolDef]) -> None:
    """Same-named test blocks (two describe('render')) get _2, _3 suffixes."""
    counts: dict[tuple[str, ...], int] = {}
    for d in defs:
        key = tuple(d.path)
        n = counts.get(key, 0) + 1
        counts[key] = n
        if n > 1 and d.kind == "test":
            d.path = d.path[:-1] + [f"{d.path[-1]}_{n}"]
