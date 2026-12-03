"""Cross-language HTTP route tools: which clients call a route / handler.

Read-only: reads the index snapshot's http_route CALLS edges (written by
app/rag/languages/http_links.py at index time); no write or mutation.
"""

import logging

from app.mcp.tools._common import _stale_index_warning

logger = logging.getLogger(__name__)


def _parse_route_query(route: str, method: str) -> tuple[str | None, str | None]:
    from app.rag.languages.http_links import HTTP_METHODS, normalize_path

    text = (route or "").strip()
    m = (method or "").strip().upper() or None
    head, _, rest = text.partition(" ")
    if head.upper() in HTTP_METHODS and rest.strip():
        m = m or head.upper()
        text = rest.strip()
    if not text:
        return m, None
    if not text.startswith(("/", "http", "$", "{")):
        text = "/" + text
    return m, normalize_path(text)


def find_route_consumers(route: str = "", symbol_id: str = "", method: str = "", limit: int = 50) -> dict[str, object]:
    """Cross the frontend/backend (and service-to-service) boundary: HTTP clients linked to server route handlers. Give route (e.g. 'GET /api/users/{id}', '/api/users/42' — concrete segments match path params; method optional) to list the handlers serving it and every client calling it; or give symbol_id of a handler (FastAPI/Flask/Spring/JAX-RS/Express/Next.js/axum/actix) to list its clients, or of a client symbol (fetch/axios/requests/httpx/WebClient/RestTemplate/Feign/reqwest call site) to list the handlers it reaches. Links are CALLS edges with usage mode 'http_route', so get_blast_radius and traverse_graph already include them; this tool adds the matched route and method per link. Paths are normalized (host, query and trailing slash stripped, params collapsed to {}). Read-only, safe to call anytime."""
    from app.core.index_store import index_metadata_store
    from app.rag.languages.http_links import (
        USAGE_MODE,
        parse_base_prefixes,
        parse_route_label,
        path_matches,
        path_variants,
    )

    symbol_id = (symbol_id or "").strip()
    q_method, q_path = _parse_route_query(route, method)
    if not symbol_id and not q_path:
        return {"error": "route or symbol_id is required",
                "hint": "e.g. route='GET /api/users/{id}' or symbol_id of a route handler / HTTP client"}
    try:
        limit = max(1, min(int(limit or 50), 200))
    except (TypeError, ValueError):
        limit = 50

    snapshot = index_metadata_store.load_snapshot()
    if snapshot is None:
        return {"error": "index not built yet", "hint": "run an index first"}
    chunks = {c.symbol_id: c for c in snapshot.chunks}
    try:
        from app.core.config import settings

        base_prefixes = parse_base_prefixes(getattr(settings, "codegraph_http_base_prefixes", "") or "")
    except Exception:
        base_prefixes = []

    def route_hit(path: str) -> bool:
        if q_path is None:
            return True
        cands = {q_path, *path_variants(q_path, base_prefixes)}
        targets = {path, *path_variants(path, base_prefixes)}
        return any(path_matches(t, c) for t in targets for c in cands)

    links: list[dict[str, object]] = []
    total_http_edges = 0
    for edge in snapshot.graph_edges:
        if USAGE_MODE not in (edge.usage_modes or []):
            continue
        total_http_edges += 1
        if symbol_id and symbol_id not in (edge.source_symbol_id, edge.target_symbol_id):
            continue
        for mode in edge.usage_modes:
            parsed = parse_route_label(mode)
            if parsed is None:
                continue
            m, path = parsed
            if q_method and m and m != q_method:
                continue
            if not route_hit(path):
                continue
            client = chunks.get(edge.source_symbol_id)
            handler = chunks.get(edge.target_symbol_id)
            links.append({
                "client_symbol_id": edge.source_symbol_id,
                "handler_symbol_id": edge.target_symbol_id,
                "method": m or "*",
                "route": path,
                "client_file_path": client.file_path if client else "",
                "client_language": client.language if client else "",
                "handler_file_path": handler.file_path if handler else "",
                "handler_line": handler.start_line if handler else 0,
                "handler_language": handler.language if handler else "",
            })

    links.sort(key=lambda r: (r["route"], r["method"], r["handler_symbol_id"], r["client_symbol_id"]))
    truncated = len(links) > limit
    links = links[:limit]
    role = "route"
    if symbol_id:
        as_handler = any(r["handler_symbol_id"] == symbol_id for r in links)
        as_client = any(r["client_symbol_id"] == symbol_id for r in links)
        role = "both" if as_handler and as_client else "handler" if as_handler else "client" if as_client else "none"
    out: dict[str, object] = {
        "query": {"route": route or "", "method": q_method or "", "normalized_path": q_path or "", "symbol_id": symbol_id},
        "role": role,
        "matches": len(links),
        "truncated": truncated,
        "clients": sorted({r["client_symbol_id"] for r in links}),
        "handlers": sorted({r["handler_symbol_id"] for r in links}),
        "routes": sorted({f"{r['method']} {r['route']}" for r in links}),
        "links": links,
    }
    if not links:
        out["note"] = (
            "no http_route edges in the index — enable CODEGRAPH_HTTP_LINKS and re-index"
            if total_http_edges == 0
            else "no client/handler link matched; check the path (params as {id} or concrete values) and "
                 "CODEGRAPH_HTTP_BASE_PREFIXES for proxy-stripped prefixes"
        )
    warning = _stale_index_warning()
    if warning:
        out["index_warning"] = warning
    return out
