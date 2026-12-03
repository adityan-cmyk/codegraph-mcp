"""Cross-language HTTP links: client call sites -> server route handlers.

Blast radius normally stops at the process boundary: a React component that
``fetch``es ``/api/users/${id}`` has no graph edge to the FastAPI handler that
serves it. This pass extracts route PRODUCERS (handlers + their full,
prefix-composed path) and route CONSUMERS (HTTP client calls with a literal or
template URL), normalizes both paths, and links them with

    client_symbol -[CALLS, usage_modes ["http_route", "route:<METHOD> <path>"]]-> handler_symbol

The edges are ordinary CALLS, so get_blast_radius / traverse_graph /
find_dependency_path cross the boundary with no further plumbing. The graph
writers store CALLS without usage modes; the modes (and so the route label)
live on the snapshot edge, which is what ``find_route_consumers`` reads.

Producers
  python      FastAPI/Starlette/Flask decorators ``@x.get("/p")``,
              ``@x.route("/p", methods=[..])``, ``@x.api_route``; APIRouter(prefix=)
              and Blueprint(url_prefix=) own prefixes; ``include_router(r, prefix=)``
              / ``register_blueprint(bp, url_prefix=)`` composition across files
              (resolved through the file's imports); Starlette ``Route("/p", fn)``.
  java        Spring ``@GetMapping``/``@PostMapping``/.../``@RequestMapping(method=)``
              under a class-level ``@RequestMapping``; JAX-RS ``@Path`` + ``@GET``...
  typescript  Express-style ``app.get("/p", handler)`` / ``router.post(..)`` on
              ``express()``/``Router()`` vars, ``app.use("/prefix", router)``;
              Next.js ``app/**/route.ts`` exported GET/POST/..., ``pages/api/**``.
  rust        actix ``#[get("/p")]`` / ``#[route("/p", method="GET")]``; axum
              ``.route("/p", get(h).post(h2))`` with ``.nest("/prefix", f())``.

Consumers
  typescript  ``fetch``/``$fetch``/``ofetch``/``useSWR``, ``axios.get/post/..``
              and axios-like instances (``api.get``, ``this.http.get``).
  python      requests / httpx / sessions / clients ``.get(..)``, ``.request("GET", ..)``.
  java        WebClient ``.get().uri("/p")``, RestTemplate ``getForObject`` & co.,
              ``@FeignClient`` interface mappings.
  rust        reqwest ``client.get(format!(..))``, ``reqwest::get(..)``.

Matching is on (METHOD, normalized path); an unknown method on either side
matches any. A client resolving to more than ``MAX_HANDLERS`` distinct
handlers is ambiguous and dropped (phantom-edge rule).
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from app.schemas.codebase import GRAPH_SKIP_KINDS, CodeChunk, GraphEdge

logger = logging.getLogger(__name__)

USAGE_MODE = "http_route"
ROUTE_MODE_PREFIX = "route:"
MAX_HANDLERS = 3
PLACEHOLDER = "{}"
HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
_METHOD_WORDS = frozenset(m.lower() for m in HTTP_METHODS)

# cheap per-file gate: files without any of these never reach the parsers
_MARKERS = re.compile(
    r"fetch\(|useSWR|axios|requests\.|httpx|aiohttp|TestClient|Session\(|\.(?:get|post|put|patch|delete)\(|"
    r"Mapping|@Path|@GET|@POST|FeignClient|RestTemplate|WebClient|\.uri\(|"
    r"include_router|register_blueprint|APIRouter|Blueprint|Route\(|\.route\(|\.api_route\(|"
    r"\.use\(|#\[(?:get|post|put|patch|delete|head|route)\(|\.nest\(|reqwest"
)
_NEXT_APP_ROUTE = re.compile(r"(?:^|/)app/(?P<path>(?:.*/)?)route\.(?:ts|tsx|js|jsx|mjs|cjs)$")
_NEXT_PAGES_API = re.compile(r"(?:^|/)pages/(?P<path>api(?:/.*?)?)\.(?:ts|tsx|js|jsx|mjs|cjs)$")


# --- path normalization -------------------------------------------------------


def _replace_balanced(text: str, opener: str, close: str = "}") -> str:
    """Replace every ``opener ... close`` span (nesting-aware) with {}."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text.startswith(opener, i):
            depth = 1
            j = i + len(opener)
            while j < n and depth:
                if text[j] == "{":
                    depth += 1
                elif text[j] == close:
                    depth -= 1
                j += 1
            out.append(PLACEHOLDER)
            i = j
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


_SCHEME_HOST = re.compile(r"^[a-zA-Z][\w+.-]*://[^/?#]*")
_SEG_PARAM = re.compile(r"^(?::\w+\??|\*\w*|\[\[?(?:\.\.\.)?[^\]]*\]\]?|<[^>]*>|%[sdif]|\{\})$")


def normalize_path(raw: str | None) -> str | None:
    """Collapse a route/URL to its comparable form: host, query and trailing
    slash stripped, every path parameter (``{id}``, ``:id``, ``<int:id>``,
    ``${id}``, f-string ``{id}``, ``[id]``, ``%s``) -> ``{}``. A leading
    placeholder (a base-URL variable: ``${API}/x``, f"{BASE}/x") is dropped.
    Returns None when nothing path-like remains (``fetch(url)``)."""
    if raw is None:
        return None
    p = raw.strip()
    if not p:
        return "/"
    p = _replace_balanced(p, "${")
    p = _replace_balanced(p, "{")
    p = re.sub(r"%[sdif]", PLACEHOLDER, p)
    p = _SCHEME_HOST.sub("", p)
    p = re.split(r"[?#]", p, maxsplit=1)[0]
    while p.startswith(PLACEHOLDER) and (len(p) == 2 or p[2] == "/"):
        p = p[2:]  # base-URL variable
        if not p:
            return None
    if not p.startswith("/"):
        return None
    segs: list[str] = []
    for seg in p.split("/"):
        if not seg or seg == ".":
            continue
        if PLACEHOLDER in seg or _SEG_PARAM.match(seg) or "*" in seg:
            segs.append(PLACEHOLDER)
        else:
            segs.append(seg)
    return "/" + "/".join(segs)


def normalize_route_path(raw: str) -> str:
    """Producer-side normalization: a composed route path always exists (an
    empty decorator path under a prefix is the prefix itself)."""
    raw = raw or "/"
    if not raw.startswith("/"):
        raw = "/" + raw
    return normalize_path(raw) or "/"


def join_paths(*parts: str) -> str:
    out = ""
    for part in parts:
        if not part:
            continue
        if not out:
            out = part
        else:
            out = out.rstrip("/") + "/" + part.lstrip("/")
    return out


def parse_base_prefixes(raw: str | list[str] | None) -> list[str]:
    items = raw if isinstance(raw, list) else str(raw or "").split(",")
    out: list[str] = []
    for item in items:
        p = normalize_path(str(item).strip()) if str(item).strip() else None
        if p and p != "/" and p not in out:
            out.append(p)
    return sorted(out, key=len, reverse=True)


def path_variants(path: str, base_prefixes: Iterable[str]) -> set[str]:
    """``path`` with each configured base prefix stripped (a frontend calling
    /api/x through a proxy that strips /api before the backend's /x)."""
    out = set()
    for bp in base_prefixes:
        if path == bp:
            out.add("/")
        elif path.startswith(bp + "/"):
            out.add(path[len(bp):])
    return out


def path_matches(pattern: str, concrete: str) -> bool:
    """Segment-wise: ``{}`` in either side matches any one segment."""
    a = pattern.strip("/").split("/") if pattern != "/" else []
    b = concrete.strip("/").split("/") if concrete != "/" else []
    if len(a) != len(b):
        return False
    return all(x == y or x == PLACEHOLDER or y == PLACEHOLDER for x, y in zip(a, b, strict=True))


# --- small lexing helpers --------------------------------------------------------

_LIT = re.compile(
    r"(?P<pfx>\b[fFrRbBuU]{1,2})?(?P<q>\"|'|`)(?P<body>(?:\\.|(?!(?P=q)).)*?)(?P=q)", re.S
)


def _match_close(text: str, open_idx: int) -> int:
    """Index of the bracket closing text[open_idx] (string-aware); len(text) if unbalanced."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = [pairs.get(text[open_idx], ")")]
    i = open_idx + 1
    n = len(text)
    while i < n and stack:
        ch = text[i]
        if ch in "\"'`":
            j = i + 1
            while j < n and text[j] != ch:
                if text[j] == "\\":
                    j += 1
                elif ch != "`" and text[j] == "\n":
                    break  # rust lifetime / char: not a string
                j += 1
            if j < n and text[j] == ch:
                i = j + 1
                continue
            i += 1
            continue
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch == stack[-1]:
            stack.pop()
            if not stack:
                return i
        i += 1
    return n


def _call_args(text: str, open_idx: int) -> str:
    return text[open_idx + 1:_match_close(text, open_idx)]


def _split_top(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    depth = 0
    cur: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in "\"'`":
            j = i + 1
            while j < n and text[j] != ch:
                if text[j] == "\\":
                    j += 1
                j += 1
            cur.append(text[i:j + 1])
            i = j + 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    if "".join(cur).strip():
        parts.append("".join(cur))
    return [p.strip() for p in parts]


def _literal_value(expr: str) -> str | None:
    """A URL-ish expression -> string with dynamic parts as ``{}``:
    "/a", f"/a/{x}", `/a/${x}`, base + "/a/" + id, "/a/%s" % x,
    "/a/{}".format(x), format!("{}/a/{}", base, id). None without a literal."""
    expr = expr.strip()
    m = re.match(r"&?\s*format!\s*\(", expr)
    if m:
        inner = _split_top(_call_args(expr, m.end() - 1))
        return _literal_value(inner[0]) if inner else None
    operands = _split_top(expr, "+")
    if len(operands) == 1 and not _LIT.match(operands[0]):
        return None
    out: list[str] = []
    seen_literal = False
    for op in operands:
        lm = _LIT.match(op)
        if lm:
            seen_literal = True
            out.append(lm.group("body"))
        else:
            out.append(PLACEHOLDER)
    return "".join(out) if seen_literal else None


def _string_literals(text: str) -> list[str]:
    return [m.group("body") for m in _LIT.finditer(text)]


def _kwarg(args: list[str], *names: str) -> str | None:
    for a in args:
        m = re.match(r"(\w+)\s*[=:]\s*(.*)$", a, re.S)
        if m and m.group(1) in names:
            return m.group(2).strip()
    return None


def _positional(args: list[str]) -> list[str]:
    return [a for a in args if not re.match(r"\w+\s*=(?!=)", a)]


def _line_of(text: str, idx: int, start_line: int = 1) -> int:
    return start_line + text.count("\n", 0, idx)


def _leading_annotations(content: str) -> list[tuple[str, str]]:
    """``@name(args)`` decorators/annotations at the top of a chunk."""
    out: list[tuple[str, str]] = []
    i = 0
    n = len(content)
    while True:
        m = re.compile(r"\s*(?://[^\n]*\n\s*|#[^\[\n][^\n]*\n\s*)*@([\w.]+)").match(content, i)
        if not m:
            return out
        name = m.group(1)
        i = m.end()
        args = ""
        k = i
        while k < n and content[k] in " \t":
            k += 1
        if k < n and content[k] == "(":
            close = _match_close(content, k)
            args = content[k + 1:close]
            i = close + 1
        out.append((name, args))


def _rust_attributes(content: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for m in re.finditer(r"#\[\s*(?:actix_web::)?(\w+)\s*\(", content):
        if re.search(r"\b(?:fn|struct|impl|enum)\b", content[:m.start()]):
            break
        out.append((m.group(1), _call_args(content, m.end() - 1)))
    return out


# --- extracted facts ------------------------------------------------------------


@dataclass
class RouteDef:
    method: str | None
    path: str                       # path relative to its router (pre-composition)
    file_path: str
    line: int
    handler_id: str = ""            # resolved now (decorator/annotation on the chunk)
    handler_name: str = ""          # resolved at link time (express/axum/starlette)
    handler_qualifier: str = ""
    router: tuple[str, str] | None = None
    language: str = ""


@dataclass
class ClientCall:
    method: str | None
    url: str
    source_id: str
    file_path: str
    line: int


@dataclass
class _Mount:
    child: tuple[str, str]
    parent: tuple[str, str]
    prefix: str
    override: bool = False


@dataclass
class _FileCtx:
    rel_path: str
    language: str
    module: str
    imports: dict[str, str]
    module_imports: dict[str, str]
    chunks: list[CodeChunk]
    default_export: str | None = None


@dataclass
class HttpLink:
    client_id: str
    handler_id: str
    method: str | None
    route: str
    client_file: str = ""
    client_line: int = 0
    handler_file: str = ""
    handler_line: int = 0


@dataclass
class _Facts:
    routes: list[RouteDef] = field(default_factory=list)
    clients: list[ClientCall] = field(default_factory=list)
    mounts: list[_Mount] = field(default_factory=list)
    own_prefix: dict[tuple[str, str], str] = field(default_factory=dict)
    ctx: dict[str, _FileCtx] = field(default_factory=dict)
    defaults: dict[str, str] = field(default_factory=dict)


def _body_chunks(chunks: list[CodeChunk]) -> list[CodeChunk]:
    return [c for c in chunks if c.kind not in GRAPH_SKIP_KINDS and c.kind not in ("module",)]


def _enclosing(chunks: list[CodeChunk], line: int) -> CodeChunk | None:
    best: CodeChunk | None = None
    for c in chunks:
        if c.start_line <= line <= c.end_line and (best is None or c.end_line - c.start_line < best.end_line - best.start_line):
            best = c
    return best


# --- python ---------------------------------------------------------------------

_PY_ROUTE_DECOS = {"get", "post", "put", "patch", "delete", "head", "options", "route", "api_route", "websocket"}
_PY_CLIENT_CTORS = re.compile(
    r"\b(\w+)\s*(?::[^=\n]*)?=\s*(?:await\s+)?(?:[\w.]*\.)?(?:Client|AsyncClient|Session|ClientSession|TestClient)\s*\("
)
_PY_CLIENT_NAME = re.compile(r"(?i)(?:^|_)(?:requests|httpx|session|client|http|api)$")
_PY_CLIENT_CALL = re.compile(r"(?<![@\w.])((?:\w+\.)*\w+)\.(get|post|put|patch|delete|head|options|request)\s*\(")


def _py_router_key(ctx: _FileCtx, expr: str) -> tuple[str, str] | None:
    expr = expr.strip()
    if not re.fullmatch(r"[\w.]+", expr):
        return None
    if "." not in expr:
        target = ctx.imports.get(expr)
        if target and "::" in target:
            mod, _, name = target.rpartition("::")
            return (mod, name)
        return (ctx.module, expr)
    head, _, last = expr.rpartition(".")
    first = head.split(".")[0]
    mod = ctx.module_imports.get(first)
    if mod is not None:
        rest = head.split(".")[1:]
        return (".".join([mod, *rest]), last)
    return (".".join([ctx.module, head]), last)


def _py_methods(args: list[str], deco: str) -> list[str | None]:
    if deco in _METHOD_WORDS:
        return [deco.upper()]
    if deco == "websocket":
        return ["GET"]
    raw = _kwarg(args, "methods")
    if raw:
        lits = [s.upper() for s in _string_literals(raw)]
        return lits or [None]
    return ["GET"] if deco == "route" else [None]


def _extract_python(ctx: _FileCtx, source: str | None, facts: _Facts) -> None:
    text = source or ""
    # router own prefixes: r = APIRouter(prefix="/x") / bp = Blueprint(..., url_prefix="/x")
    for m in re.finditer(r"^\s*(\w+)\s*(?::[^=\n]*)?=\s*(?:[\w.]*\.)?(APIRouter|Blueprint|FastAPI|Flask|Starlette)\s*\(", text, re.M):
        args = _split_top(_call_args(text, m.end() - 1))
        pre = _kwarg(args, "prefix", "url_prefix", "root_path" if m.group(2) == "FastAPI" else "_")
        val = _literal_value(pre) if pre else None
        facts.own_prefix[(ctx.module, m.group(1))] = val or ""
    for m in re.finditer(r"\b([\w.]+)\.(include_router|register_blueprint)\s*\(", text):
        args = _split_top(_call_args(text, m.end() - 1))
        pos = _positional(args)
        if not pos:
            continue
        child = _py_router_key(ctx, pos[0])
        parent = _py_router_key(ctx, m.group(1))
        if child is None or parent is None:
            continue
        pre = _kwarg(args, "prefix", "url_prefix")
        prefix = (_literal_value(pre) if pre else None) or ""
        facts.mounts.append(_Mount(child, parent, prefix, override=m.group(2) == "register_blueprint" and bool(pre)))
    # Starlette Route("/p", endpoint, methods=[...])
    for m in re.finditer(r"(?<![\w.])Route\s*\(", text):
        args = _split_top(_call_args(text, m.end() - 1))
        pos = _positional(args)
        path = _literal_value(pos[0]) if pos else None
        endpoint = _kwarg(args, "endpoint") or (pos[1] if len(pos) > 1 else "")
        if path is None or not re.fullmatch(r"[\w.]+", endpoint or ""):
            continue
        qual, _, name = endpoint.rpartition(".")
        for method in _py_methods(args, "route"):
            facts.routes.append(RouteDef(method, path, ctx.rel_path, _line_of(text, m.start()),
                                         handler_name=name, handler_qualifier=qual, language="python"))
    # decorated handlers
    for c in _body_chunks(ctx.chunks):
        if c.kind not in ("fn", "method"):
            continue
        for name, raw_args in _leading_annotations(c.content):
            qual, _, deco = name.rpartition(".")
            if not qual or deco not in _PY_ROUTE_DECOS:
                continue
            args = _split_top(raw_args)
            pos = _positional(args)
            path_expr = pos[0] if pos else _kwarg(args, "path", "rule")
            path = _literal_value(path_expr) if path_expr is not None else None
            if path is None:
                continue
            for method in _py_methods(args, deco):
                facts.routes.append(RouteDef(method, path, ctx.rel_path, c.start_line, handler_id=c.symbol_id,
                                             router=_py_router_key(ctx, qual), language="python"))
    # clients
    client_vars = {m.group(1) for m in _PY_CLIENT_CTORS.finditer(text)}
    for c in _body_chunks(ctx.chunks):
        if c.kind not in ("fn", "method", "test"):
            continue
        for m in _PY_CLIENT_CALL.finditer(c.content):
            qual, verb = m.group(1), m.group(2)
            last = qual.split(".")[-1].lstrip("_")
            if not (_PY_CLIENT_NAME.search(last) or last in client_vars or qual in client_vars):
                continue
            args = _split_top(_call_args(c.content, m.end() - 1))
            pos = _positional(args)
            if verb == "request":
                if len(pos) < 2:
                    continue
                lits = _string_literals(pos[0])
                method = lits[0].upper() if lits and lits[0].upper() in HTTP_METHODS else None
                url_expr = pos[1]
            else:
                method = verb.upper()
                url_expr = pos[0] if pos else (_kwarg(args, "url") or "")
            url = _literal_value(url_expr)
            if url is None:
                continue
            facts.clients.append(ClientCall(method, url, c.symbol_id, c.file_path, _line_of(c.content, m.start(), c.start_line)))


# --- java -----------------------------------------------------------------------

_SPRING_MAPPINGS = {
    "GetMapping": "GET", "PostMapping": "POST", "PutMapping": "PUT", "PatchMapping": "PATCH",
    "DeleteMapping": "DELETE", "RequestMapping": None,
}
_JAXRS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


def _java_mapping(annotations: list[tuple[str, str]]) -> tuple[list[str], list[str | None]] | None:
    """(paths, methods) from Spring mapping / JAX-RS annotations, None if none."""
    paths: list[str] | None = None
    methods: list[str | None] = []
    found = False
    for name, raw in annotations:
        short = name.split(".")[-1]
        if short in _SPRING_MAPPINGS:
            found = True
            args = _split_top(raw)
            pos = _positional(args)
            src = pos[0] if pos else (_kwarg(args, "value", "path") or "")
            lits = _string_literals(src)
            paths = lits or [""]
            if _SPRING_MAPPINGS[short]:
                methods.append(_SPRING_MAPPINGS[short])
            else:
                mm = _kwarg(args, "method")
                methods.extend(re.findall(r"RequestMethod\.(\w+)", mm or "") or [None])
        elif short == "Path":
            found = True
            lits = _string_literals(raw)
            paths = lits or [""]
        elif short in _JAXRS and not raw:
            found = True
            methods.append(short)
    if not found:
        return None
    return paths or [""], methods or [None]


def _extract_java(ctx: _FileCtx, facts: _Facts) -> None:
    by_id = {c.symbol_id: c for c in ctx.chunks}
    for c in _body_chunks(ctx.chunks):
        if c.kind != "method":
            continue
        own = _java_mapping(_leading_annotations(c.content))
        if own is None:
            continue
        owner = by_id.get(c.symbol_id.rsplit("::", 1)[0])
        owner_ann = _leading_annotations(owner.content) if owner is not None else []
        is_feign = any(n.split(".")[-1] == "FeignClient" for n, _ in owner_ann)
        cls = _java_mapping([a for a in owner_ann if a[0].split(".")[-1] in ("RequestMapping", "Path")])
        prefixes = cls[0] if cls else [""]
        paths, methods = own
        for pre in prefixes:
            for p in paths:
                full = join_paths(pre, p)
                for method in methods:
                    if is_feign:
                        facts.clients.append(ClientCall(method, full if full.startswith("/") else "/" + full,
                                                        c.symbol_id, c.file_path, c.start_line))
                    else:
                        facts.routes.append(RouteDef(method, full, ctx.rel_path, c.start_line,
                                                     handler_id=c.symbol_id, language="java"))
        # (a Feign method has no body to scan for client calls)
    rest_methods = {
        "getForObject": "GET", "getForEntity": "GET", "postForObject": "POST", "postForEntity": "POST",
        "postForLocation": "POST", "put": "PUT", "delete": "DELETE", "patchForObject": "PATCH", "exchange": None,
    }
    for c in _body_chunks(ctx.chunks):
        if c.kind not in ("method", "constructor"):
            continue
        text = c.content
        for m in re.finditer(r"\.uri\s*\(", text):
            args = _split_top(_call_args(text, m.end() - 1))
            url = _literal_value(args[0]) if args else None
            if url is None:
                continue
            before = text[max(0, m.start() - 160):m.start()]
            verb = re.search(r"\.(get|post|put|patch|delete|head|options)\s*\(\s*\)\s*$", before)
            hm = re.search(r"\.method\s*\(\s*HttpMethod\.(\w+)\s*\)\s*$", before)
            method = verb.group(1).upper() if verb else (hm.group(1).upper() if hm else None)
            facts.clients.append(ClientCall(method, url, c.symbol_id, c.file_path, _line_of(text, m.start(), c.start_line)))
        for m in re.finditer(r"\.(" + "|".join(rest_methods) + r")\s*\(", text):
            args = _split_top(_call_args(text, m.end() - 1))
            url = _literal_value(args[0]) if args else None
            if url is None or not re.match(r"(?:\{\})?(?:/|https?://)", url):
                continue
            method = rest_methods[m.group(1)]
            if method is None and len(args) > 1:
                hm = re.search(r"HttpMethod\.(\w+)", args[1])
                method = hm.group(1).upper() if hm else None
            facts.clients.append(ClientCall(method, url, c.symbol_id, c.file_path, _line_of(text, m.start(), c.start_line)))


# --- typescript -----------------------------------------------------------------

_TS_SERVER_CTORS = re.compile(
    r"\b(?:const|let|var)\s+(\w+)\s*(?::[^=]*)?=\s*(?:new\s+)?(?:express\s*\(\s*\)|(?:express\.)?Router\s*\(|"
    r"[Ff]astify\s*\(|Hono\s*\(|Elysia\s*\(|Koa\s*\()"
)
_TS_AXIOS_CTORS = re.compile(r"\b(?:const|let|var)\s+(\w+)\s*(?::[^=]*)?=\s*(?:axios|ky|ofetch)\.create\s*\(")
_TS_SERVER_NAMES = re.compile(r"^(?:app|router|server|\w+Router|\w+App)$")
_TS_CLIENT_NAMES = re.compile(r"(?i)(?:axios|api|http|client|request|instance|ky)$")
_TS_VERBS = r"get|post|put|patch|delete|head|options|all"


def _ts_fetch_method(args: list[str]) -> str | None:
    if len(args) < 2:
        return "GET"
    opts = args[1]
    m = re.search(r"\bmethod\s*:\s*(['\"`])(\w+)\1", opts)
    if m:
        return m.group(2).upper()
    if re.search(r"\bmethod\b", opts) or opts.startswith("..."):
        return None
    if re.fullmatch(r"\w+", opts):
        return None  # options object built elsewhere
    return "GET"


def _extract_typescript(ctx: _FileCtx, source: str | None, facts: _Facts) -> None:
    text = source or ""
    if ctx.default_export:
        facts.defaults[ctx.module] = ctx.default_export
    body = _body_chunks(ctx.chunks)
    # Next.js
    nm = _NEXT_APP_ROUTE.search(ctx.rel_path)
    if nm:
        route = "/" + "/".join(s for s in nm.group("path").split("/") if s and not s.startswith(("(", "@")))
        for c in body:
            short = c.symbol_id.rsplit("::", 1)[-1]
            if short in HTTP_METHODS and c.symbol_id.count("::") == 1:
                facts.routes.append(RouteDef(short, route, ctx.rel_path, c.start_line, handler_id=c.symbol_id, language="typescript"))
    pm = _NEXT_PAGES_API.search(ctx.rel_path)
    if pm and not nm:
        route = "/" + re.sub(r"/index$", "", pm.group("path"))
        default = [c for c in body if c.content.lstrip().startswith("export default") or c.symbol_id.endswith("::default")]
        if ctx.default_export:
            default += [c for c in body if c.symbol_id == f"{ctx.module}::{ctx.default_export}"]
        if default:
            facts.routes.append(RouteDef(None, route, ctx.rel_path, default[0].start_line, handler_id=default[0].symbol_id, language="typescript"))

    server_vars = {m.group(1) for m in _TS_SERVER_CTORS.finditer(text)}
    axios_vars = {m.group(1) for m in _TS_AXIOS_CTORS.finditer(text)}
    for c in body:
        server_vars |= {m.group(1) for m in _TS_SERVER_CTORS.finditer(c.content)}
        axios_vars |= {m.group(1) for m in _TS_AXIOS_CTORS.finditer(c.content)}

    def is_server(q: str) -> bool:
        last = q.split(".")[-1]
        return last in server_vars or (last not in axios_vars and bool(_TS_SERVER_NAMES.match(last)))

    def router_key(q: str) -> tuple[str, str]:
        target = ctx.imports.get(q)
        if target and "::" in target:
            mod, _, name = target.rpartition("::")
            return (mod, name)
        return (ctx.module, q)

    sites = [(text, 1)] if source is not None else [(c.content, c.start_line) for c in body]
    for site, start in sites:
        for m in re.finditer(r"(?<![\w$])([\w$]+(?:\.[\w$]+)*)\.(" + _TS_VERBS + r"|use)\s*\(", site):
            qual, verb = m.group(1), m.group(2)
            args = _split_top(_call_args(site, m.end() - 1))
            if not args:
                continue
            line = _line_of(site, m.start(), start)
            path = _literal_value(args[0])
            if is_server(qual):
                if verb == "use":
                    if path is not None and len(args) >= 2 and re.fullmatch(r"[\w$]+", args[-1]):
                        facts.mounts.append(_Mount(router_key(args[-1]), router_key(qual), path))
                    continue
                if path is None or len(args) < 2:
                    continue
                handler = args[-1]
                method = None if verb == "all" else verb.upper()
                rd = RouteDef(method, path, ctx.rel_path, line, router=router_key(qual), language="typescript")
                hm = re.fullmatch(r"(?:([\w$.]+)\.)?([\w$]+)", handler)
                if hm:
                    rd.handler_name, rd.handler_qualifier = hm.group(2), hm.group(1) or ""
                else:
                    enc = _enclosing(body, line)
                    if enc is None:
                        continue  # inline handler at module level: no symbol to link
                    rd.handler_id = enc.symbol_id
                facts.routes.append(rd)
                continue
            if verb in ("use", "all"):
                continue
            last = qual.split(".")[-1]
            if not (last in axios_vars or _TS_CLIENT_NAMES.search(last)):
                continue
            if path is None:
                continue
            enc = _enclosing(body, line)
            if enc is not None:
                facts.clients.append(ClientCall(verb.upper(), path, enc.symbol_id, enc.file_path, line))
        for m in re.finditer(r"(?<![\w$.])(fetch|\$fetch|ofetch|useSWR|useFetch|axios)\s*\(", site):
            args = _split_top(_call_args(site, m.end() - 1))
            if not args:
                continue
            path = _literal_value(args[0])
            if path is None:
                continue
            line = _line_of(site, m.start(), start)
            enc = _enclosing(body, line)
            if enc is None:
                continue
            method = "GET" if m.group(1) in ("useSWR",) else _ts_fetch_method(args)
            facts.clients.append(ClientCall(method, path, enc.symbol_id, enc.file_path, line))


# --- rust -----------------------------------------------------------------------

_AXUM_VERB = re.compile(r"(?:\b[\w:]*::)?\b(get|post|put|patch|delete|head|options|any)\s*\(\s*((?:[\w]+::)*)(\w+)\s*\)")


def _extract_rust(ctx: _FileCtx, facts: _Facts) -> None:
    for c in _body_chunks(ctx.chunks):
        if c.kind not in ("fn", "method"):
            continue
        # actix attribute macros
        for name, raw in _rust_attributes(c.content):
            args = _split_top(raw)
            if name in _METHOD_WORDS and args:
                path = _literal_value(args[0])
                if path is not None:
                    facts.routes.append(RouteDef(name.upper(), path, ctx.rel_path, c.start_line, handler_id=c.symbol_id, language="rust"))
            elif name == "route" and args:
                path = _literal_value(args[0])
                methods = re.findall(r"method\s*=\s*\"(\w+)\"", raw) or [None]
                if path is not None:
                    for meth in methods:
                        facts.routes.append(RouteDef(meth.upper() if meth else None, path, ctx.rel_path, c.start_line,
                                                     handler_id=c.symbol_id, language="rust"))
        text = c.content
        key = ("rs", c.symbol_id)
        # axum .route("/p", get(h).post(h2))
        for m in re.finditer(r"\.route\s*\(", text):
            args = _split_top(_call_args(text, m.end() - 1))
            if len(args) < 2:
                continue
            path = _literal_value(args[0])
            if path is None:
                continue
            for vm in _AXUM_VERB.finditer(args[1]):
                verb, qual, name = vm.group(1), vm.group(2).rstrip(":"), vm.group(3)
                facts.routes.append(RouteDef(None if verb == "any" else verb.upper(), path, ctx.rel_path,
                                             _line_of(text, m.start(), c.start_line), handler_name=name,
                                             handler_qualifier=qual.split("::")[-1] if qual else "", router=key, language="rust"))
        for m in re.finditer(r"\.(nest|merge)\s*\(", text):
            args = _split_top(_call_args(text, m.end() - 1))
            if m.group(1) == "nest":
                if len(args) < 2:
                    continue
                prefix, child_expr = _literal_value(args[0]), args[1]
            else:
                prefix, child_expr = "", args[0] if args else ""
            cm = re.match(r"((?:\w+::)*)(\w+)\s*\(", child_expr)
            if prefix is None or not cm:
                continue
            facts.mounts.append(_Mount(("rs?", f"{cm.group(1).rstrip(':').split('::')[-1]}::{cm.group(2)}"), key, prefix))
        # reqwest clients
        if "reqwest" in text or re.search(r"(?i)client|http", text):
            for m in re.finditer(r"(?:\b(\w+)\.|reqwest::)(get|post|put|patch|delete|head)\s*\(", text):
                qual = m.group(1) or "reqwest"
                if not re.search(r"(?i)(client|http|reqwest)$", qual):
                    continue
                args = _split_top(_call_args(text, m.end() - 1))
                url = _literal_value(args[0]) if args else None
                if url is None:
                    continue
                facts.clients.append(ClientCall(m.group(2).upper(), url, c.symbol_id, c.file_path, _line_of(text, m.start(), c.start_line)))


# --- scanner + linker -----------------------------------------------------------


class HttpLinkScanner:
    """Collect per-file route/client facts during indexing, then link once
    the whole symbol universe is known."""

    def __init__(self, base_prefixes: list[str] | None = None) -> None:
        self.base_prefixes = parse_base_prefixes(base_prefixes or [])
        self.facts = _Facts()

    def add_file(self, rel_path: str, source: str | None, extraction) -> None:
        chunks = list(getattr(extraction, "chunks", None) or [])
        if not chunks:
            return
        language = chunks[0].language
        if language not in ("python", "java", "typescript", "rust"):
            return
        is_next = language == "typescript" and (_NEXT_APP_ROUTE.search(rel_path) or _NEXT_PAGES_API.search(rel_path))
        probe = source if source is not None else "\n".join(c.content for c in chunks)
        if not is_next and not _MARKERS.search(probe):
            return
        ctx = _FileCtx(
            rel_path=rel_path, language=language,
            module=getattr(extraction, "module", "") or chunks[0].symbol_id.split("::", 1)[0],
            imports=dict(getattr(extraction, "imports", {}) or {}),
            module_imports=dict(getattr(extraction, "module_imports", {}) or {}),
            chunks=chunks, default_export=getattr(extraction, "default_export", None),
        )
        if language == "rust":
            ctx.module = chunks[0].symbol_id.rsplit("::", 1)[0]
        self.facts.ctx[rel_path] = ctx
        try:
            if language == "python":
                _extract_python(ctx, source, self.facts)
            elif language == "java":
                _extract_java(ctx, self.facts)
            elif language == "typescript":
                _extract_typescript(ctx, source, self.facts)
            else:
                _extract_rust(ctx, self.facts)
        except Exception:  # a scanner bug must never fail indexing
            logger.warning("http link extraction failed for %s", rel_path, exc_info=True)

    # -- composition --

    def _prefixes(self, key: tuple[str, str] | None, mounts: dict, seen: frozenset = frozenset()) -> set[str]:
        if key is None:
            return {""}
        own = self.facts.own_prefix.get(key, "")
        parents = mounts.get(key, [])
        if not parents or key in seen or len(seen) > 8:
            return {own}
        out: set[str] = set()
        for mount in parents:
            for pp in self._prefixes(mount.parent, mounts, seen | {key}):
                out.add(join_paths(pp, mount.prefix, "" if mount.override else own))
        return out or {own}

    def _resolve_name(self, name: str, qualifier: str, ctx: _FileCtx | None, language: str,
                      by_name: dict[str, list[CodeChunk]]) -> str | None:
        cands = [c for c in by_name.get(name, []) if c.language == language and c.kind in ("fn", "method", "component", "hook")]
        if not cands:
            return None
        if ctx is not None:
            if not qualifier:
                same = [c for c in cands if c.file_path == ctx.rel_path]
                if len(same) == 1:
                    return same[0].symbol_id
                target = ctx.imports.get(name)
                if target:
                    mod = target.rpartition("::")[0]
                    hit = [c for c in cands if c.symbol_id.split("::", 1)[0] in (mod, f"{mod}/index", f"{mod}.__init__")]
                    if len(hit) == 1:
                        return hit[0].symbol_id
            else:
                mod = ctx.module_imports.get(qualifier.split(".")[0]) or ctx.module_imports.get(qualifier)
                if mod:
                    hit = [c for c in cands if c.symbol_id.split("::", 1)[0] in (mod, f"{mod}/index")]
                    if len(hit) == 1:
                        return hit[0].symbol_id
                q_last = qualifier.split(".")[-1].split("::")[-1]
                hit = [c for c in cands if f"::{q_last}::{name}" in c.symbol_id or c.symbol_id.startswith(f"{q_last}::")
                       or f"/{q_last}::{name}" in c.symbol_id or f".{q_last}::{name}" in c.symbol_id]
                if len(hit) == 1:
                    return hit[0].symbol_id
        return cands[0].symbol_id if len(cands) == 1 else None

    def _rust_router_key(self, ref: str, by_name: dict[str, list[CodeChunk]]) -> tuple[str, str] | None:
        qual, _, name = ref.partition("::")
        sid = self._resolve_name(name, qual, None, "rust", by_name)
        if sid is None and qual:
            hits = [c for c in by_name.get(name, []) if c.language == "rust" and f"::{qual}::{name}" in c.symbol_id]
            sid = hits[0].symbol_id if len(hits) == 1 else None
        return ("rs", sid) if sid else None

    def handlers(self, all_chunks: list[CodeChunk]) -> list[tuple[str | None, str, str, str]]:
        """[(method, normalized full path, handler_id, raw full path)]."""
        by_name: dict[str, list[CodeChunk]] = defaultdict(list)
        for c in all_chunks:
            if c.kind not in GRAPH_SKIP_KINDS:
                by_name[c.symbol_id.rsplit("::", 1)[-1]].append(c)
        defaults = self.facts.defaults
        known_modules = {c.symbol_id.split("::", 1)[0] for c in all_chunks}
        suffix_cache: dict[str, str] = {}

        def canon(key: tuple[str, str] | None) -> tuple[str, str] | None:
            if key is None:
                return None
            mod, var = key
            if mod not in known_modules and mod != "rs":
                # python import roots differ from the repo layout
                # (`from app.api import users` vs module backend.app.api.users)
                if mod not in suffix_cache:
                    hits = [m for m in known_modules if m.endswith("." + mod)]
                    suffix_cache[mod] = hits[0] if len(hits) == 1 else mod
                mod = suffix_cache[mod]
            if var == "default" and mod in defaults:
                return (mod, defaults[mod])
            if var == "default" and f"{mod}/index" in defaults:
                return (f"{mod}/index", defaults[f"{mod}/index"])
            return (mod, var)

        mounts: dict[tuple[str, str], list[_Mount]] = defaultdict(list)
        for mt in self.facts.mounts:
            child = mt.child
            if child[0] == "rs?":
                child = self._rust_router_key(child[1], by_name)
                if child is None:
                    continue
            child = canon(child)
            mounts[child].append(_Mount(child, canon(mt.parent), mt.prefix, mt.override))
        own = {canon(k): v for k, v in self.facts.own_prefix.items()}
        self.facts.own_prefix.update(own)

        out: list[tuple[str | None, str, str, str]] = []
        seen: set[tuple] = set()
        for rd in self.facts.routes:
            hid = rd.handler_id
            if not hid and rd.handler_name:
                hid = self._resolve_name(rd.handler_name, rd.handler_qualifier, self.facts.ctx.get(rd.file_path),
                                         rd.language, by_name) or ""
            if not hid:
                continue
            for pre in self._prefixes(canon(rd.router), mounts):
                raw = join_paths(pre, rd.path) or "/"
                key = (rd.method, normalize_route_path(raw), hid)
                if key in seen:
                    continue
                seen.add(key)
                out.append((rd.method, key[1], hid, raw))
        return out

    def link(self, all_chunks: list[CodeChunk]) -> list[GraphEdge]:
        return links_to_edges(self.links(all_chunks))

    def links(self, all_chunks: list[CodeChunk]) -> list[HttpLink]:
        return match_clients(
            self.handlers(all_chunks), self.facts.clients,
            {c.symbol_id: (c.file_path, c.start_line) for c in all_chunks}, self.base_prefixes,
        )


def match_clients(handlers: list[tuple[str | None, str, str, str]], clients: list[ClientCall],
                  chunk_lines: dict[str, tuple[str, int]], base_prefixes: list[str]) -> list[HttpLink]:
    """Link client calls to handlers [(method, normalized path, handler_id,
    raw path)] — one scanner's own (single repo) or every repo's (multi-repo,
    ids repo-prefixed)."""
    if not handlers or not clients:
        return []
    by_path: dict[str, list[tuple[str | None, str, str]]] = defaultdict(list)
    by_variant: dict[str, list[tuple[str | None, str, str]]] = defaultdict(list)
    by_depth: dict[int, list[tuple[str | None, str, str]]] = defaultdict(list)
    for method, path, hid, _raw in handlers:
        by_path[path].append((method, hid, path))
        if PLACEHOLDER in path:
            by_depth[path.count("/")].append((method, hid, path))
        for v in path_variants(path, base_prefixes):
            by_variant[v].append((method, hid, path))
    links: list[HttpLink] = []
    dropped = 0
    for call in clients:
        path = normalize_path(call.url)
        if path is None:
            continue

        def pick(entries, want=call.method):
            return [(m, h, p) for m, h, p in entries if want is None or m is None or m == want]

        hits = pick(by_path.get(path, []))
        if not hits:
            for v in path_variants(path, base_prefixes):
                hits = pick(by_path.get(v, []))
                if hits:
                    break
        if not hits:
            hits = pick(by_variant.get(path, []))
        if not hits:
            # concrete client path vs parameterized route: /users/7 ~ /users/{}
            for cand in [path, *path_variants(path, base_prefixes)]:
                nseg = cand.count("/")
                hits = pick([e for e in by_depth.get(nseg, []) if path_matches(e[2], cand)])
                if hits:
                    break
        handler_ids = {h for _, h, _ in hits if h != call.source_id}
        if not handler_ids:
            continue
        if len(handler_ids) > MAX_HANDLERS:
            dropped += 1
            continue
        for m, h, p in hits:
            if h == call.source_id:
                continue
            hf, hl = chunk_lines.get(h, ("", 0))
            links.append(HttpLink(call.source_id, h, call.method or m, p, call.file_path, call.line, hf, hl))
    if dropped:
        logger.info("http links: dropped %d ambiguous client calls (>%d handlers)", dropped, MAX_HANDLERS)
    return links


def route_label(method: str | None, path: str) -> str:
    return f"{ROUTE_MODE_PREFIX}{method or '*'} {path}"


def parse_route_label(mode: str) -> tuple[str | None, str] | None:
    if not mode.startswith(ROUTE_MODE_PREFIX):
        return None
    method, _, path = mode[len(ROUTE_MODE_PREFIX):].partition(" ")
    return (None if method == "*" else method), path


def links_to_edges(links: list[HttpLink]) -> list[GraphEdge]:
    """One CALLS edge per (client, handler); every route that joins them is a
    ``route:`` usage mode next to ``http_route``."""
    merged: dict[tuple[str, str], list[str]] = {}
    for link in links:
        modes = merged.setdefault((link.client_id, link.handler_id), [USAGE_MODE])
        label = route_label(link.method, link.route)
        if label not in modes:
            modes.append(label)
    return [
        GraphEdge(source_symbol_id=s, target_symbol_id=t, relation="calls", usage_modes=modes)
        for (s, t), modes in merged.items()
    ]


# --- settings / indexing entry points ------------------------------------------------


def _settings():
    from app.core.config import settings

    return settings


def http_links_enabled(languages: list[str] | None = None) -> bool:
    """CODEGRAPH_HTTP_LINKS: true/false, or auto (default) — on whenever an
    enabled language has route extraction (all four do; the pass then costs a
    substring gate per file and emits nothing without both sides)."""
    raw = str(getattr(_settings(), "codegraph_http_links", "auto") or "auto").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off", "none"):
        return False
    langs = set(languages or [])
    return len(langs) >= 2 or bool(langs & {"python", "java", "typescript", "rust"})


def make_scanner(adapters: list | None = None) -> HttpLinkScanner | None:
    """Scanner for a full index, or None when CODEGRAPH_HTTP_LINKS disables it."""
    try:
        langs = [a.name for a in adapters or []]
        if not http_links_enabled(langs):
            return None
        return HttpLinkScanner(parse_base_prefixes(getattr(_settings(), "codegraph_http_base_prefixes", "") or ""))
    except Exception:
        logger.warning("http links disabled: scanner setup failed", exc_info=True)
        return None


def safe_link(scanner: HttpLinkScanner | None, all_chunks: list[CodeChunk]) -> list[GraphEdge]:
    if scanner is None:
        return []
    try:
        edges = scanner.link(all_chunks)
        if edges:
            logger.info("http links: %d client->handler CALLS edges", len(edges))
        return edges
    except Exception:
        logger.warning("http link pass failed — index continues without cross-language edges", exc_info=True)
        return []


def _qualified(repo: str, sid: str) -> str:
    from app.core.repos import qualify

    return qualify(repo, sid)


def link_across(parts: list[tuple[str, HttpLinkScanner | None, list[CodeChunk]]]) -> list[GraphEdge]:
    """Multi-repo linking: every repo's clients against every repo's route
    handlers (a frontend repo's fetch -> a backend repo's FastAPI route).
    parts = [(repo name, that repo's scanner, its chunks with LOCAL ids)];
    each scanner resolves its own handlers/clients in its repo's id space,
    ids are then repo-prefixed, so equal paths/names in two repos never
    collide. Same-repo links come out exactly as a per-repo pass would."""
    handlers: list[tuple[str | None, str, str, str]] = []
    clients: list[ClientCall] = []
    chunk_lines: dict[str, tuple[str, int]] = {}
    base_prefixes: list[str] = []
    for repo, scanner, chunks in parts:
        if scanner is None:
            continue
        base_prefixes = base_prefixes or list(scanner.base_prefixes)
        for method, path, hid, raw in scanner.handlers(chunks):
            handlers.append((method, path, _qualified(repo, hid), raw))
        for call in scanner.facts.clients:
            clients.append(ClientCall(call.method, call.url, _qualified(repo, call.source_id),
                                      call.file_path, call.line))
        for c in chunks:
            chunk_lines[_qualified(repo, c.symbol_id)] = (c.file_path, c.start_line)
    edges = links_to_edges(match_clients(handlers, clients, chunk_lines, base_prefixes))
    from app.core.repos import repo_of

    return [e.model_copy(update={"repo": repo_of(e.source_symbol_id)}) for e in edges]


def safe_link_across(parts: list[tuple[str, HttpLinkScanner | None, list[CodeChunk]]]) -> list[GraphEdge]:
    if not any(scanner is not None for _r, scanner, _c in parts):
        return []
    try:
        edges = link_across(parts)
        if edges:
            cross = sum(1 for e in edges if e.source_symbol_id.split("//", 1)[0] != e.target_symbol_id.split("//", 1)[0])
            logger.info("http links: %d client->handler CALLS edges (%d cross-repo)", len(edges), cross)
        return edges
    except Exception:
        logger.warning("http link pass failed — index continues without cross-language edges", exc_info=True)
        return []


def _scan_tree(scanner: HttpLinkScanner, repository_path: Path, all_chunks: list[CodeChunk],
               adapters: list | None) -> None:
    """Feed a repo's files (re-read from disk behind the marker gate) to scanner."""
    from app.rag.languages import adapter_for_path

    by_file: dict[str, list[CodeChunk]] = defaultdict(list)
    for c in all_chunks:
        by_file[c.file_path].append(c)
    for rel, chunks in by_file.items():
        adapter = adapter_for_path(rel, adapters) if adapters else None
        if adapter is None or not chunks or chunks[0].language == "sql":
            continue
        try:
            path = Path(repository_path) / rel
            if path.stat().st_size > 1_000_000:
                continue
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        is_next = _NEXT_APP_ROUTE.search(rel) or _NEXT_PAGES_API.search(rel)
        if not is_next and not _MARKERS.search(source):
            continue
        if chunks[0].language == "rust":
            from app.rag.languages.base import FileExtraction

            scanner.add_file(rel, source, FileExtraction(chunks=chunks))
        else:
            scanner.add_file(rel, source, adapter.extract(rel, source))


def incremental_edges(
    repository_path: Path,
    all_chunks: list[CodeChunk],
    source_ids: set[str],
    adapters: list | None = None,
) -> list[GraphEdge]:
    """HTTP edges OUT of the modified symbols, linked against routes from the
    whole tree (re-scanned from disk behind the cheap marker gate). A route
    added in this sync picks up unmodified clients at the next full index."""
    scanner = make_scanner(adapters)
    if scanner is None or not source_ids:
        return []
    try:
        _scan_tree(scanner, repository_path, all_chunks, adapters)
        return [e for e in scanner.link(all_chunks) if e.source_symbol_id in source_ids]
    except Exception:
        logger.warning("incremental http link pass failed", exc_info=True)
        return []


def incremental_edges_across(
    parts: list[tuple[str, Path, list[CodeChunk], list | None]],
    source_ids: set[str],
) -> list[GraphEdge]:
    """Multi-repo incremental_edges: parts = [(repo, path, LOCAL chunks,
    adapters)] for every repo; returns edges (repo-prefixed ids) out of the
    modified symbols (`source_ids`, prefixed) into handlers of any repo."""
    if not source_ids:
        return []
    try:
        link_parts: list[tuple[str, HttpLinkScanner | None, list[CodeChunk]]] = []
        for repo, path, chunks, adapters in parts:
            scanner = make_scanner(adapters)
            if scanner is not None:
                _scan_tree(scanner, path, chunks, adapters)
            link_parts.append((repo, scanner, chunks))
        return [e for e in link_across(link_parts) if e.source_symbol_id in source_ids]
    except Exception:
        logger.warning("incremental http link pass failed", exc_info=True)
        return []


def edges_from_sources(files: dict[str, str], languages: list[str] | None = None,
                       base_prefixes: str | list[str] = "") -> tuple[list[CodeChunk], list[GraphEdge]]:
    """Test/debug helper: extract + link an in-memory {rel_path: source} tree."""
    from app.rag.languages import adapter_for_path, get_adapter

    adapters = [get_adapter(lang) for lang in (languages or ["python", "java", "typescript", "rust"])]
    scanner = HttpLinkScanner(parse_base_prefixes(base_prefixes))
    all_chunks: list[CodeChunk] = []
    for rel, src in files.items():
        adapter = adapter_for_path(rel, adapters)
        if adapter is None:
            continue
        fx = adapter.extract(rel, src)
        all_chunks.extend(fx.chunks)
        scanner.add_file(rel, src, fx)
    return all_chunks, scanner.link(all_chunks)


__all__ = [
    "HttpLinkScanner", "HttpLink", "normalize_path", "normalize_route_path", "path_matches", "path_variants",
    "parse_base_prefixes", "route_label", "parse_route_label", "links_to_edges", "http_links_enabled",
    "make_scanner", "safe_link", "incremental_edges", "edges_from_sources", "USAGE_MODE", "MAX_HANDLERS",
    "match_clients", "link_across", "safe_link_across", "incremental_edges_across",
]
