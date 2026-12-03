"""Per-user key scopes and shared-token lists.

Scopes (docs/operations.md "Per-user keys"):

    read      every read-only MCP tool (readOnlyHint) + GET/HEAD REST, plus
              POST read endpoints that take a body (POST /api/index/query)
    feedback  submit_* MCP tools (non-read-only) + POST /api/feedback/*
    index     POST /api/index/* mutations (rebuild, replay, ingest, eval,
              digest/notify hooks) and POST /api/feedback/build/rollback

There is deliberately no admin scope: /api/admin/* only ever accepts
ADMIN_PANEL_TOKEN. The shared tokens (MCP_AUTH_TOKEN[S] / API_AUTH_TOKEN[S])
keep full access — scopes only narrow per-user keys.
"""

import hmac
from collections.abc import Iterable

SCOPE_READ = "read"
SCOPE_FEEDBACK = "feedback"
SCOPE_INDEX = "index"
ALL_SCOPES: tuple[str, ...] = (SCOPE_READ, SCOPE_FEEDBACK, SCOPE_INDEX)
DEFAULT_SCOPES: tuple[str, ...] = (SCOPE_READ, SCOPE_FEEDBACK)

# POST endpoints that only read (a body carries the query)
_READ_POSTS = frozenset({"/api/index/query"})
# POST endpoints under /api/feedback/ that mutate the index, not feedback
_INDEX_POSTS = frozenset({"/api/feedback/build/rollback"})


def normalize_scopes(scopes: Iterable[str] | str | None) -> list[str]:
    """Validated, de-duplicated, canonical-order scope list. ``None`` -> the
    default set; a comma string is accepted (query params). Raises
    ValueError on an unknown scope or an empty result."""
    if scopes is None:
        return list(DEFAULT_SCOPES)
    if isinstance(scopes, str):
        scopes = [s for s in scopes.split(",")]
    wanted = {str(s).strip().lower() for s in scopes if str(s).strip()}
    unknown = sorted(wanted - set(ALL_SCOPES))
    if unknown:
        raise ValueError(f"unknown scope(s): {', '.join(unknown)} (allowed: {', '.join(ALL_SCOPES)})")
    if not wanted:
        raise ValueError("at least one scope is required")
    return [s for s in ALL_SCOPES if s in wanted]


def tool_scope(tool_name: str) -> str:
    """Scope an MCP tool needs: readOnlyHint -> read, otherwise feedback."""
    from app.mcp.tool_contract import tool_annotations

    return SCOPE_READ if tool_annotations(tool_name).get("readOnlyHint") else SCOPE_FEEDBACK


def rest_scope(method: str, path: str) -> str:
    """Scope a REST call needs. Unknown non-GET routes need ``index`` (the
    widest non-admin scope) — fail closed for new mutation endpoints."""
    method = method.upper()
    path = path.rstrip("/") or "/"
    if method in ("GET", "HEAD", "OPTIONS"):
        return SCOPE_READ
    if path in _READ_POSTS:
        return SCOPE_READ
    if path in _INDEX_POSTS:
        return SCOPE_INDEX
    if path.startswith("/api/feedback/") or path == "/api/feedback":
        return SCOPE_FEEDBACK
    return SCOPE_INDEX


def has_scope(user: dict | None, scope: str) -> bool:
    """Shared-token callers (user None) have every scope."""
    if user is None:
        return True
    scopes = user.get("scopes")
    if scopes is None:
        scopes = DEFAULT_SCOPES
    return scope in scopes


# --- shared tokens (zero-downtime rotation) -----------------------------------


def shared_tokens(single: str | None, many: str | None) -> list[str]:
    """MCP_AUTH_TOKEN + MCP_AUTH_TOKENS (comma list) -> accepted tokens.
    Rotation: add the new token to *_TOKENS, move clients, drop the old one."""
    out: list[str] = []
    for tok in [single or "", *(many or "").split(",")]:
        tok = tok.strip()
        if tok and tok not in out:
            out.append(tok)
    return out


def match_shared(provided: str, tokens: list[str]) -> bool:
    """Constant-time match against every accepted token (no early exit, so
    timing does not reveal which slot matched)."""
    if not provided:
        return False
    ok = False
    for tok in tokens:
        ok |= hmac.compare_digest(provided.encode("utf-8"), tok.encode("utf-8"))
    return ok


def mcp_shared_tokens() -> list[str]:
    from app.core.config import settings

    return shared_tokens(settings.mcp_auth_token, getattr(settings, "mcp_auth_tokens", None))


def api_shared_tokens() -> list[str]:
    from app.core.config import settings

    return shared_tokens(settings.api_auth_token, getattr(settings, "api_auth_tokens", None))
