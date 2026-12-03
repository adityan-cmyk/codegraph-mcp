"""Simple bearer token auth middleware for API routes.

Accepted credentials: API_AUTH_TOKEN / API_AUTH_TOKENS (shared, full access;
the comma list allows zero-downtime rotation) or a per-user key, which is
additionally checked against the route's scope (app/core/scopes.py).
"""

import asyncio
import logging

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.core.audit import audit_actor
from app.core.config import settings

logger = logging.getLogger(__name__)

_PUBLIC_PATHS = {"/health", "/", "/docs", "/openapi.json", "/redoc"}
_PUBLIC_PREFIXES = ("/assets/",)
# the admin router enforces its own scoped ADMIN_PANEL_TOKEN (with a
# brute-force bucket) — the outer API_AUTH_TOKEN gate must not shadow it
_SELF_AUTHED_PREFIXES = ("/api/admin/",)


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        from app.core.scopes import api_shared_tokens, has_scope, match_shared, rest_scope

        tokens = api_shared_tokens()
        if not tokens:
            # Fail closed outside local: a misconfigured .env must not silently
            # expose the whole API surface.
            if settings.environment == "local":
                return await call_next(request)
            logger.error("API_AUTH_TOKEN unset in environment=%s — refusing (fail-closed)", settings.environment)
            return JSONResponse(status_code=503, content={"detail": "API auth not configured"})

        path = request.url.path

        if path in _PUBLIC_PATHS:
            return await call_next(request)

        for prefix in _PUBLIC_PREFIXES:
            if path.startswith(prefix):
                return await call_next(request)

        if path.startswith(_SELF_AUTHED_PREFIXES):
            return await call_next(request)

        if path.startswith("/api/"):
            auth_header = request.headers.get("Authorization", "")
            provided = auth_header[7:] if auth_header.startswith("Bearer ") else ""
            ok = False
            if match_shared(provided, tokens):
                ok = True
                audit_actor.set("shared-token")
            elif provided:
                # Per-user keys are accepted on the REST surface too — one
                # credential per person, revocable without rotating everyone.
                # Off the event loop: the Postgres lookup blocks.
                from app.core.client_tokens import resolve_user_token

                user = await asyncio.to_thread(resolve_user_token, provided)
                if user is not None:
                    needed = rest_scope(request.method, path)
                    if not has_scope(user, needed):
                        logger.warning("Per-user key %s lacks scope %r for %s %s",
                                       user["id"], needed, request.method, path)
                        return JSONResponse(
                            status_code=403,
                            content={"detail": f"key lacks the '{needed}' scope required for {request.method} {path}"},
                        )
                    # attribution for feedback votes (dedupe / daily caps)
                    request.state.user = user
                    audit_actor.set(f"user_key:{user['id']}")
                    ok = True
            if ok:
                return await call_next(request)
            logger.warning("Unauthorized API access attempt: %s %s", request.method, path)
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

        return await call_next(request)
