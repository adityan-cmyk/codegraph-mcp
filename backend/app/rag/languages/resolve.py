"""Reference -> edge resolution for tree-sitter languages.

Adapters record unresolved references per symbol (name + kind + qualifier);
this pass turns them into CALLS / USES edges once the full symbol universe is
known. Resolution order, most precise first:

  1. self/cls/this/super qualifier -> member of the enclosing class
  2. module-alias qualifier (`utils.foo()`, `import * as u`) -> that module
  3. class qualifier (`Foo.bar()`, Java statics) -> `...::Foo::bar`
  4. same file
  5. explicit import (`from x import foo`, `import { Foo } from './x'`,
     `import com.x.Foo`) — an import from OUTSIDE the repo stops resolution
     (no guessing a same-named local symbol for `react`'s useState)
  6. same module (Java same package; wildcard imports)
  7. globally unique name (exactly one candidate of an allowed kind)

Ambiguity is dropped, never guessed — the phantom-edge rule the Rust
resolver follows. Only symbols of the SAME language are candidates.

Edge mapping: call/hook/decorator to a callable -> CALLS; call/new to a type
-> USES ["construction"]; jsx -> USES ["jsx_render"]; type -> USES
["type_reference"]; extends/implements -> USES ["inheritance"].
"""

from __future__ import annotations

from collections import defaultdict

from app.rag.languages.base import FileExtraction, LanguageAdapter, Ref
from app.schemas.codebase import GRAPH_SKIP_KINDS, CodeChunk, GraphEdge

_SELF = frozenset({"self", "cls", "this", "super"})


class _Universe:
    def __init__(self, adapter: LanguageAdapter, chunks: list[CodeChunk]):
        self.adapter = adapter
        self.by_name: dict[str, list[CodeChunk]] = defaultdict(list)
        self.by_id: dict[str, CodeChunk] = {}
        self.modules: set[str] = set()
        self.module_files: dict[str, set[str]] = defaultdict(set)
        self.default_exports: dict[str, str] = {}
        for c in chunks:
            if c.language != adapter.name or c.kind in GRAPH_SKIP_KINDS:
                continue
            module = c.symbol_id.split("::", 1)[0]
            self.modules.add(module)
            self.module_files[module].add(c.file_path)
            self.by_name[c.symbol_id.rsplit("::", 1)[-1]].append(c)
            self.by_id.setdefault(c.symbol_id, c)
            if c.content.lstrip().startswith("export default"):
                self.default_exports.setdefault(module, c.symbol_id)

    def module_known(self, module: str) -> bool:
        return module in self.modules or f"{module}/index" in self.modules or any(
            m.startswith(module + ".") for m in self.modules
        )


def _allowed_kinds(adapter: LanguageAdapter, ref_kind: str) -> frozenset[str]:
    if ref_kind in ("call", "hook", "decorator"):
        return adapter.callable_kinds | adapter.type_kinds
    if ref_kind == "new":
        return adapter.type_kinds
    if ref_kind == "jsx":
        return frozenset({"component", "fn", "class"})
    return adapter.type_kinds


def _edge_for(adapter: LanguageAdapter, ref: Ref, target: CodeChunk) -> tuple[str, list[str]]:
    if ref.kind == "jsx":
        return "uses", ["jsx_render"]
    if ref.kind in ("extends", "implements"):
        return "uses", ["inheritance"]
    if ref.kind == "type":
        return "uses", ["type_reference"]
    if ref.kind == "new":
        return "uses", ["construction"]
    # call / hook / decorator
    if target.kind in adapter.callable_kinds:
        return "calls", []
    return "uses", ["construction"]


def _owner_prefix(chunk: CodeChunk) -> str:
    """'mod::Class' for a method 'mod::Class::m'; the class itself for a class."""
    parts = chunk.symbol_id.split("::")
    if chunk.kind in ("class", "interface", "enum", "record", "component") and len(parts) >= 2:
        return chunk.symbol_id
    return "::".join(parts[:-1]) if len(parts) > 2 else ""


def _resolve(ref: Ref, chunk: CodeChunk, fx: FileExtraction, uni: _Universe) -> list[CodeChunk]:
    adapter = uni.adapter
    kinds = _allowed_kinds(adapter, ref.kind)
    # aliased import (`from x import total as tot`): candidates by the real name
    local = ref.name
    imported_target = fx.imports.get(local, "") if not ref.qualifier else ""
    if imported_target:
        real = imported_target.rpartition("::")[2]
        if real and real != "default" and real != local:
            ref = Ref(name=real, kind=ref.kind, qualifier="")
    cands = [c for c in uni.by_name.get(ref.name, []) if c.kind in kinds]
    if not cands and not imported_target.endswith("::default"):
        return []
    module = fx.module or chunk.symbol_id.split("::", 1)[0]
    q = ref.qualifier

    # 1. self / this
    if q in _SELF:
        owner = _owner_prefix(chunk)
        hit = [c for c in cands if owner and c.symbol_id == f"{owner}::{ref.name}"]
        if hit:
            return hit
        same_file = [c for c in cands if c.file_path == chunk.file_path]
        return same_file[:1] if len(same_file) == 1 else []

    if q:
        # 2. module alias
        mod = fx.module_imports.get(q)
        if mod is not None:
            hit = [c for c in cands if c.symbol_id.split("::", 1)[0] in (mod, f"{mod}/index", f"{mod}.__init__")]
            if hit:
                return hit[:1]
            if not uni.module_known(mod):
                return []  # external module (os.path.join, lodash.get)
        if q in fx.external_names:
            return []
        # 3. class / object qualifier (Foo.bar(), Foo::bar)
        q_last = q.split(".")[-1]
        hit = [c for c in cands if c.symbol_id.endswith(f"::{q_last}::{ref.name}")]
        if hit:
            if len(hit) == 1:
                return hit
            imported = fx.imports.get(q_last)
            if imported:
                exact = [c for c in hit if c.symbol_id.startswith(imported)]
                if len(exact) == 1:
                    return exact
            same = [c for c in hit if c.file_path == chunk.file_path or c.symbol_id.split("::", 1)[0] == module]
            return same[:1] if len(same) == 1 else []

    # 4. same file (unqualified only — `obj.save()` must not bind to a
    #    same-file `save` of an unrelated class)
    if not q:
        same_file = [c for c in cands if c.file_path == chunk.file_path]
        top_level = [c for c in same_file if c.symbol_id.count("::") == 1]
        if top_level:
            return top_level[:1] if len(top_level) == 1 else []
        owner = _owner_prefix(chunk)
        if owner:
            member = [c for c in same_file if c.symbol_id == f"{owner}::{ref.name}"]
            # Java/TS: unqualified call to a sibling method (implicit this)
            if member and adapter.name in ("java", "typescript"):
                return member

    # 5. explicit import
    if imported_target:
        target = imported_target
        tmod, _, tname = target.rpartition("::")
        if tname == "default":
            default_id = uni.default_exports.get(tmod) or uni.default_exports.get(f"{tmod}/index")
            if default_id and default_id in uni.by_id and uni.by_id[default_id].kind in kinds:
                return [uni.by_id[default_id]]
            tname = ref.name
        exact = [c for c in uni.by_name.get(tname, []) if c.kind in kinds and (
            c.symbol_id == f"{tmod}::{tname}" or c.symbol_id == f"{tmod}/index::{tname}"
            or c.symbol_id == f"{tmod}.__init__::{tname}"
            # nested types: com.x.Outer::Inner vs id com.x::Outer::Inner
            or c.symbol_id.replace("::", ".") == f"{tmod}.{tname}"
        )]
        if exact:
            return exact[:1]
        if not uni.module_known(tmod) and not uni.module_known(tmod.rpartition(".")[0]):
            return []  # imported from outside the repo
        # re-export through a package/index module: fall through to global
    if not q and ref.name in fx.external_names:
        return []
    if not q and ref.name in adapter.builtin_names:
        return []

    # 6. same module (Java same package) + wildcard packages
    if not q:
        same_mod = [c for c in cands if c.symbol_id.split("::", 1)[0] == module and c.symbol_id.count("::") == 1]
        if len(same_mod) == 1:
            return same_mod
        wildcard = {v for k, v in fx.module_imports.items() if k.startswith("*")}
        if wildcard:
            hit = [c for c in cands if c.symbol_id.split("::", 1)[0] in wildcard and c.symbol_id.count("::") == 1]
            if len(hit) == 1:
                return hit

    # 7. globally unique
    if ref.name in adapter.builtin_names:
        return []
    return cands if len(cands) == 1 else []


def resolve_edges(
    extractions: dict[str, FileExtraction],
    all_chunks: list[CodeChunk],
    adapters: dict[str, LanguageAdapter],
) -> list[GraphEdge]:
    """Edges for every symbol in `extractions` (rel_path -> FileExtraction of a
    refs-bearing adapter), resolved against `all_chunks`."""
    universes: dict[str, _Universe] = {}
    edges: list[GraphEdge] = []
    chunk_by_file_id: dict[tuple[str, str], CodeChunk] = {}
    for fx in extractions.values():
        for c in fx.chunks:
            chunk_by_file_id[(c.file_path, c.symbol_id)] = c

    for rel_path, fx in extractions.items():
        if not fx.refs:
            continue
        for sid, refs in fx.refs.items():
            chunk = chunk_by_file_id.get((rel_path, sid))
            if chunk is None or chunk.kind in GRAPH_SKIP_KINDS:
                continue
            adapter = adapters.get(chunk.language)
            if adapter is None:
                continue
            uni = universes.get(adapter.name)
            if uni is None:
                uni = universes[adapter.name] = _Universe(adapter, all_chunks)
            calls: list[str] = []
            uses: dict[str, list[str]] = {}
            for ref in refs:
                for target in _resolve(ref, chunk, fx, uni):
                    if target.symbol_id == sid:
                        continue
                    relation, modes = _edge_for(adapter, ref, target)
                    if relation == "calls":
                        if target.symbol_id not in calls:
                            calls.append(target.symbol_id)
                    else:
                        have = uses.setdefault(target.symbol_id, [])
                        for m in modes:
                            if m not in have:
                                have.append(m)
            # a symbol both called and type-referenced keeps both edges
            edges.extend(GraphEdge(source_symbol_id=sid, target_symbol_id=t, relation="calls") for t in calls)
            edges.extend(
                GraphEdge(source_symbol_id=sid, target_symbol_id=t, relation="uses", usage_modes=m)
                for t, m in uses.items()
            )
    return edges
