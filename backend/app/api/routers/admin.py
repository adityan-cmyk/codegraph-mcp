"""Admin control plane — the mutation surface behind the Grafana panel.

Everything visual lives in Grafana (Prometheus/Loki/Postgres datasources);
these endpoints are the small mutation set the panel's control card calls:
runtime rate-limit tuning, cache inspection/flush, per-user keys (scopes,
expiry, rotation) and the tamper-evident audit log (app/core/audit.py).

Auth: the ADMIN_PANEL_TOKEN bearer (constant-time compare). This token is
SEPARATE from the MCP token, the REST API token, and Grafana's own admin
password — one leaked credential must never unlock the other surfaces.
Login brute-force is bucket-limited per IP.
"""

import hmac
import json
import logging
import threading

from fastapi import APIRouter, HTTPException, Request

from app.core import audit
from app.core.client_ip import client_ip
from app.core.config import settings
from app.core.token_bucket import peek_tokens, take_tokens

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin", tags=["admin"])

_SETTING_BUCKETS = ["mcp_capacity", "mcp_refill"]  # known tunables
_ADMIN_LOGIN_CAPACITY = 10
_ADMIN_LOGIN_REFILL_PER_SEC = 10 / 600


def _require_admin_token(request: Request) -> None:
    token = getattr(settings, "admin_panel_token", "") or ""
    if not token:
        raise HTTPException(status_code=503, detail="admin panel token not configured")
    # brute-force bucket: 10 FAILED attempts per 10 minutes per IP. Checked
    # first (a locked-out IP is refused even with the right token), but only
    # spent on failure — legit panel polling must never lock its own admin out.
    bucket_key = f"admin-login:{client_ip(request)}"
    allowed, retry = peek_tokens(bucket_key)
    if not allowed:
        raise HTTPException(status_code=429, detail="too many admin auth attempts",
                            headers={"Retry-After": str(int(retry))})
    provided = request.headers.get("authorization", "")
    key = request.headers.get("x-admin-key", "")
    ok = False
    if provided.startswith("Bearer "):
        ok = hmac.compare_digest(provided[7:], token)
    elif key:
        ok = hmac.compare_digest(key, token)
    if not ok:
        take_tokens(bucket_key, _ADMIN_LOGIN_CAPACITY, _ADMIN_LOGIN_REFILL_PER_SEC)
        audit.record_admin_auth_failure(client_ip(request), str(request.url.path))
        raise HTTPException(status_code=401, detail="admin token required")


def _actor(request: Request) -> str:
    return f"admin@{client_ip(request)}"


def _connect():
    """Postgres connection for the runtime-settings store."""
    import psycopg
    from psycopg.rows import dict_row

    from app.core.config import settings

    return psycopg.connect(settings.postgres_dsn, row_factory=dict_row, connect_timeout=3)


_schema_ready = False
_schema_lock = threading.Lock()


def _settings_store():
    """Tiny key/value store in Postgres for runtime-tunable settings.

    Schema DDL runs once per process (not on every read — get_setting sits
    on the MCP rate-limit path); one connection per call."""
    global _schema_ready
    conn = _connect()
    if not _schema_ready:
        with _schema_lock:
            if not _schema_ready:
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            CREATE TABLE IF NOT EXISTS admin_settings (
                                key TEXT PRIMARY KEY,
                                value JSONB NOT NULL,
                                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                            )
                            """
                        )
                    conn.commit()
                except Exception:
                    conn.close()
                    raise
                _schema_ready = True
    return conn


def get_setting(key: str, default):
    try:
        with _settings_store() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM admin_settings WHERE key = %s", (key,))
                row = cur.fetchone()
        return row["value"] if row else default
    except Exception:
        logger.debug("admin setting %s unreadable — using default", key, exc_info=True)
        return default


def set_setting(key: str, value) -> None:
    with _settings_store() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO admin_settings (key, value) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
                """,
                (key, json.dumps(value)),
            )


@router.get("/rate-limit")
def get_rate_limit(request: Request):
    _require_admin_token(request)
    from app.mcp.readonly_server import BearerTokenAuthMiddleware as _m

    return {
        "mcp_capacity": get_setting("mcp_capacity", _m._TOOL_CAPACITY),
        "mcp_refill_per_sec": get_setting("mcp_refill", _m._TOOL_REFILL_PER_SEC),
        "note": "applies to new token buckets; existing buckets keep their shape until swept (10 min idle)",
    }


@router.put("/rate-limit")
def set_rate_limit(request: Request, capacity: int = 60, refill_per_sec: float = 1.0):
    _require_admin_token(request)
    capacity = max(1, min(int(capacity), 1000))
    refill = max(0.1, min(float(refill_per_sec), 50.0))
    set_setting("mcp_capacity", capacity)
    set_setting("mcp_refill", refill)
    audit.record("admin.rate_limit.set", "mcp", {"mcp_capacity": capacity, "mcp_refill_per_sec": refill},
                 actor=_actor(request))
    return {"updated": True, "mcp_capacity": capacity, "mcp_refill_per_sec": refill}


@router.get("/cache")
def cache_stats(request: Request):
    _require_admin_token(request)
    from app.core.query_cache import stats

    return stats()


@router.post("/cache/flush")
def cache_flush(request: Request, tag: str = ""):
    _require_admin_token(request)
    from app.core.query_cache import flush_all, invalidate_tags

    if tag:
        removed = invalidate_tags(tag)
    else:
        removed = flush_all()
    audit.record("admin.cache.flush", tag or "*", {"removed": removed}, actor=_actor(request))
    return {"removed": removed, "tag": tag or None}


# --- Per-user keys -----------------------------------------------------------
# One credential per person (user_name + user_email attribution) instead of
# the shared bearer: per-user rate limits, feedback attribution, revocation
# without rotating everyone. The plaintext key is returned ONCE at creation.


_MAX_TTL_DAYS = 3650


def _ttl(ttl_days: int | None) -> int | None:
    if ttl_days is None:
        return None
    if ttl_days < 0 or ttl_days > _MAX_TTL_DAYS:
        raise HTTPException(status_code=422, detail=f"ttl_days must be 0 (never) .. {_MAX_TTL_DAYS}")
    return int(ttl_days)


@router.post("/users")
def create_user_key(request: Request, user_name: str = "", user_email: str = "",
                    scopes: str = "", ttl_days: int | None = None):
    """scopes: comma list of read,feedback,index (default read,feedback);
    ttl_days: lifetime (default KEY_DEFAULT_TTL_DAYS, 0 = never expires)."""
    _require_admin_token(request)
    from app.core.client_tokens import create_user_key as _create
    from app.core.scopes import normalize_scopes

    user_name = user_name.strip()
    user_email = user_email.strip()
    if not user_name or len(user_name) > 120:
        raise HTTPException(status_code=422, detail="user_name required (max 120 chars)")
    if "@" not in user_email or len(user_email) > 254:
        raise HTTPException(status_code=422, detail="user_email required (valid address)")
    try:
        wanted = normalize_scopes(scopes) if scopes.strip() else None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    row = _create(user_name, user_email, wanted, _ttl(ttl_days))
    audit.record("user_key.create", f"user_key:{row['id']}",
                 {"token_prefix": row["token_prefix"], "user_email": row["user_email"],
                  "scopes": row["scopes"], "expires_at": row["expires_at"]}, actor=_actor(request))
    # row["token"] is the only time the plaintext exists outside the client.
    return {
        "created": True,
        "id": row["id"],
        "user_name": row["user_name"],
        "user_email": row["user_email"],
        "token_prefix": row["token_prefix"],
        "scopes": row["scopes"],
        "expires_at": row["expires_at"],
        "token": row["token"],
        "note": "store this key now — it is not retrievable later",
    }


@router.get("/users")
def list_user_keys(request: Request):
    _require_admin_token(request)
    from app.core.client_tokens import list_user_keys as _list

    return {"users": _list()}


@router.post("/users/{key_id}/revoke")
def revoke_user_key(request: Request, key_id: int):
    _require_admin_token(request)
    from app.core.client_tokens import revoke_user_key as _revoke

    if not _revoke(key_id):
        raise HTTPException(status_code=404, detail="no such key id")
    audit.record("user_key.revoke", f"user_key:{key_id}", {}, actor=_actor(request))
    return {"revoked": True, "id": key_id}


@router.put("/users/{key_id}/expiry")
def set_user_key_expiry(request: Request, key_id: int, days: int = 90):
    """Expire the key `days` from now (0 = never). Extends or shortens."""
    _require_admin_token(request)
    from app.core.client_tokens import get_user_key, set_user_key_expiry as _set

    days = _ttl(days)
    before = get_user_key(key_id)
    row = _set(key_id, days)
    if row is None:
        raise HTTPException(status_code=404, detail="no such key id")
    audit.record("user_key.expiry", f"user_key:{key_id}",
                 {"from": before.get("expires_at") if before else None, "to": row["expires_at"], "days": days},
                 actor=_actor(request))
    return {"updated": True, "id": key_id, "expires_at": row["expires_at"], "expired": row["expired"]}


@router.post("/users/{key_id}/rotate")
def rotate_user_key(request: Request, key_id: int, ttl_days: int | None = None):
    """Issue a new secret for an active key; the old secret stops working
    immediately. Scopes and (unless ttl_days is given) expiry are kept.
    The new plaintext key is returned ONCE."""
    _require_admin_token(request)
    from app.core.client_tokens import rotate_user_key as _rotate

    row = _rotate(key_id, _ttl(ttl_days))
    if row is None:
        raise HTTPException(status_code=404, detail="no such active key id")
    audit.record("user_key.rotate", f"user_key:{key_id}",
                 {"token_prefix": row["token_prefix"], "expires_at": row["expires_at"]}, actor=_actor(request))
    return {
        "rotated": True,
        "id": key_id,
        "user_name": row["user_name"],
        "user_email": row["user_email"],
        "token_prefix": row["token_prefix"],
        "scopes": row["scopes"],
        "expires_at": row["expires_at"],
        "token": row["token"],
        "note": "store this key now — it is not retrievable later; the previous key no longer works",
    }


# --- Audit log -----------------------------------------------------------------


@router.get("/audit")
def list_audit_events(request: Request, limit: int = 100, before: int | None = None):
    """Newest first, details decrypted. Page with before=<smallest id seen>."""
    _require_admin_token(request)
    events = audit.list_events(limit=limit, before=before)
    return {"events": events, "next_before": events[-1]["id"] if events else None}


@router.get("/audit/verify")
def verify_audit_chain(request: Request):
    """Walk the hash chain from genesis; report the first broken link."""
    _require_admin_token(request)
    return audit.verify_chain()
