"""Per-user access keys — one credential per person instead of one shared bearer.

The shared MCP/API token treats 15 people as one identity: no per-user rate
limits, no attribution in feedback or usage data, and no revocation without
rotating everyone at once. Per-user keys fix all three. The shared token keeps
working (agents, scripts); these keys layer on top.

Storage: only the SHA-256 hash of the key is persisted. The plaintext key is
returned exactly once, at creation. user_name and user_email are stored as
attribution (who to ping, who to revoke) — encrypted at rest in Postgres,
with user_email_bidx (blind index of the lowercased email) for lookups
(docs/encryption.md).

Scopes + expiry: each key carries scopes (app/core/scopes.py: read,
feedback, index; default read+feedback) and an optional expires_at (default
KEY_DEFAULT_TTL_DAYS=90 from creation, 0 = never). Expired keys resolve to
None. rotate() swaps the hash in place — the old secret stops at once.

Backends mirror the rest of the store family: in-memory for tests/local,
Postgres for real deploys (CLIENT_TOKENS_BACKEND).
"""

import hashlib
import hmac
import logging
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

_KEY_PREFIX = "cgu_"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def user_email_bidx(user_email: str) -> str | None:
    """Blind-index token for exact email lookups (lowercased, stripped)."""
    from app.security.crypto import blind_index
    from app.security.registry import USER_EMAIL_BIDX_CONTEXT, normalize_email

    return blind_index(normalize_email(user_email), USER_EMAIL_BIDX_CONTEXT)


def encrypt_value(table: str, column: str, value):
    from app.security.registry import encrypt_value as _encrypt_value

    return _encrypt_value(table, column, value)


def decrypt_row(table: str, row) -> dict:
    from app.security.registry import decrypt_row as _decrypt_row

    return _decrypt_row(table, row)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _new_token() -> str:
    return _KEY_PREFIX + secrets.token_urlsafe(32)


def expiry_from_days(ttl_days: int | None) -> datetime | None:
    """ttl_days -> absolute expiry. None -> KEY_DEFAULT_TTL_DAYS; 0 (or a
    negative default) -> never expires."""
    if ttl_days is None:
        from app.core.config import settings

        ttl_days = int(getattr(settings, "key_default_ttl_days", 90) or 0)
    if ttl_days <= 0:
        return None
    return _now() + timedelta(days=int(ttl_days))


def _as_dt(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(value))


def _iso(value) -> str | None:
    dt = _as_dt(value)
    return dt.isoformat() if dt else None


def is_expired(expires_at, now: datetime | None = None) -> bool:
    dt = _as_dt(expires_at)
    return dt is not None and dt <= (now or _now())


def _scopes_list(value) -> list[str]:
    from app.core.scopes import DEFAULT_SCOPES

    if value is None:
        return list(DEFAULT_SCOPES)
    if isinstance(value, str):
        import json

        try:
            value = json.loads(value)
        except ValueError:
            value = value.split(",")
    return [str(v) for v in value]


def _identity(row: dict) -> dict:
    return {
        "id": row["id"],
        "user_name": row["user_name"],
        "user_email": row["user_email"],
        "scopes": _scopes_list(row.get("scopes")),
        "expires_at": _iso(row.get("expires_at")),
    }


def _public(row: dict) -> dict:
    out = {k: v for k, v in row.items() if k != "token_hash"}
    out["scopes"] = _scopes_list(out.get("scopes"))
    for field in ("created_at", "last_used_at", "expires_at", "rotated_at"):
        if field in out:
            out[field] = _iso(out[field])
    out["expired"] = is_expired(out.get("expires_at"))
    return out


class InMemoryClientTokenRepository:
    """Process-local store for tests and local dev — resets on restart."""

    def __init__(self) -> None:
        self._rows: dict[int, dict] = {}
        self._by_hash: dict[str, int] = {}
        self._next_id = 1
        self._lock = threading.Lock()

    def create(self, user_name: str, user_email: str, scopes: list[str] | None = None,
               expires_at: datetime | None = None) -> dict:
        token = _new_token()
        with self._lock:
            key_id = self._next_id
            self._next_id += 1
            row = {
                "id": key_id,
                "user_name": user_name,
                "user_email": user_email,
                "token_hash": _digest(token),
                "token_prefix": token[:12],
                "active": True,
                "scopes": _scopes_list(scopes),
                "expires_at": _iso(expires_at),
                "created_at": _now_iso(),
                "last_used_at": None,
                "rotated_at": None,
            }
            self._rows[key_id] = row
            self._by_hash[row["token_hash"]] = key_id
        return {**_public(row), "token": token}

    def list(self) -> list[dict]:
        with self._lock:
            return [_public(row) for row in sorted(self._rows.values(), key=lambda r: r["id"])]

    def get(self, key_id: int) -> dict | None:
        with self._lock:
            row = self._rows.get(key_id)
            return _public(row) if row else None

    def set_expiry(self, key_id: int, expires_at: datetime | None) -> dict | None:
        with self._lock:
            row = self._rows.get(key_id)
            if not row:
                return None
            row["expires_at"] = _iso(expires_at)
            return _public(row)

    def rotate(self, key_id: int, expires_at: datetime | None = None, keep_expiry: bool = True) -> dict | None:
        token = _new_token()
        with self._lock:
            row = self._rows.get(key_id)
            if not row or not row["active"]:
                return None
            self._by_hash.pop(row["token_hash"], None)
            row["token_hash"] = _digest(token)
            row["token_prefix"] = token[:12]
            row["rotated_at"] = _now_iso()
            if not keep_expiry:
                row["expires_at"] = _iso(expires_at)
            self._by_hash[row["token_hash"]] = key_id
            return {**_public(row), "token": token}

    def expiring_within(self, days: int) -> list[dict]:
        now = _now()
        horizon = now + timedelta(days=days)
        with self._lock:
            return [
                _public(row) for row in sorted(self._rows.values(), key=lambda r: r["id"])
                if row["active"] and row.get("expires_at")
                and now < _as_dt(row["expires_at"]) <= horizon
            ]

    def revoke(self, key_id: int) -> bool:
        with self._lock:
            row = self._rows.get(key_id)
            if not row:
                return False
            row["active"] = False
            return True

    def resolve(self, token: str) -> dict | None:
        if not token:
            return None
        digest = _digest(token)
        with self._lock:
            key_id = self._by_hash.get(digest)
            row = self._rows.get(key_id) if key_id else None
            if not row or not row["active"] or is_expired(row.get("expires_at")):
                return None
            if not hmac.compare_digest(row["token_hash"], digest):
                return None
            row["last_used_at"] = _now_iso()
            return _identity(row)


class PostgresClientTokenRepository:
    """Persistent store — same shape as the in-memory one."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._schema_ready = False

    def _connect(self):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(self._dsn, row_factory=dict_row, connect_timeout=3)

    def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS client_tokens (
                        id          SERIAL PRIMARY KEY,
                        user_name   TEXT NOT NULL,
                        user_email  TEXT NOT NULL,
                        token_hash  TEXT NOT NULL UNIQUE,
                        token_prefix TEXT NOT NULL,
                        active      BOOLEAN NOT NULL DEFAULT TRUE,
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        last_used_at TIMESTAMPTZ
                    )
                    """
                )
                # user_email is encrypted; the lookup index is its blind index
                cur.execute("ALTER TABLE client_tokens ADD COLUMN IF NOT EXISTS user_email_bidx TEXT")
                cur.execute("DROP INDEX IF EXISTS client_tokens_email_idx")
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS client_tokens_email_bidx_idx ON client_tokens (user_email_bidx)"
                )
                # scopes + expiry (existing keys: read+feedback, never expire)
                cur.execute(
                    "ALTER TABLE client_tokens ADD COLUMN IF NOT EXISTS scopes JSONB NOT NULL "
                    "DEFAULT '[\"read\", \"feedback\"]'::jsonb"
                )
                cur.execute("ALTER TABLE client_tokens ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ")
                cur.execute("ALTER TABLE client_tokens ADD COLUMN IF NOT EXISTS rotated_at TIMESTAMPTZ")
        self._schema_ready = True

    _LIST_COLUMNS = ("id, user_name, user_email, token_prefix, active, scopes, expires_at, "
                     "created_at, last_used_at, rotated_at")

    def _rows_out(self, rows) -> list[dict]:
        return [_public(decrypt_row("client_tokens", row)) for row in rows]

    def create(self, user_name: str, user_email: str, scopes: list[str] | None = None,
               expires_at: datetime | None = None) -> dict:
        import json

        self._ensure_schema()
        token = _new_token()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    INSERT INTO client_tokens (user_name, user_email, user_email_bidx, token_hash, token_prefix,
                                               scopes, expires_at)
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)
                    RETURNING {self._LIST_COLUMNS}
                    """,  # noqa: S608 — _LIST_COLUMNS is a constant
                    (
                        encrypt_value("client_tokens", "user_name", user_name),
                        encrypt_value("client_tokens", "user_email", user_email),
                        user_email_bidx(user_email),
                        _digest(token),
                        token[:12],
                        json.dumps(_scopes_list(scopes)),
                        expires_at,
                    ),
                )
                row = cur.fetchone()
        return {**self._rows_out([row])[0], "token": token}

    def list(self) -> list[dict]:
        self._ensure_schema()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT {self._LIST_COLUMNS} FROM client_tokens ORDER BY id")  # noqa: S608
                rows = cur.fetchall()
        return self._rows_out(rows)

    def get(self, key_id: int) -> dict | None:
        self._ensure_schema()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT {self._LIST_COLUMNS} FROM client_tokens WHERE id = %s", (key_id,))  # noqa: S608
                row = cur.fetchone()
        return self._rows_out([row])[0] if row else None

    def set_expiry(self, key_id: int, expires_at: datetime | None) -> dict | None:
        self._ensure_schema()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"UPDATE client_tokens SET expires_at = %s WHERE id = %s RETURNING {self._LIST_COLUMNS}",  # noqa: S608
                    (expires_at, key_id),
                )
                row = cur.fetchone()
        return self._rows_out([row])[0] if row else None

    def rotate(self, key_id: int, expires_at: datetime | None = None, keep_expiry: bool = True) -> dict | None:
        self._ensure_schema()
        token = _new_token()
        expiry_sql = "" if keep_expiry else ", expires_at = %s"
        params: tuple = (_digest(token), token[:12]) + (() if keep_expiry else (expires_at,)) + (key_id,)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE client_tokens SET token_hash = %s, token_prefix = %s, rotated_at = NOW(){expiry_sql}
                    WHERE id = %s AND active
                    RETURNING {self._LIST_COLUMNS}
                    """,  # noqa: S608 — constant column list / fixed clause
                    params,
                )
                row = cur.fetchone()
        return {**self._rows_out([row])[0], "token": token} if row else None

    def expiring_within(self, days: int) -> list[dict]:
        self._ensure_schema()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT {self._LIST_COLUMNS} FROM client_tokens
                    WHERE active AND expires_at > NOW() AND expires_at <= NOW() + make_interval(days => %s)
                    ORDER BY expires_at
                    """,  # noqa: S608
                    (int(days),),
                )
                rows = cur.fetchall()
        return self._rows_out(rows)

    def revoke(self, key_id: int) -> bool:
        self._ensure_schema()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE client_tokens SET active = FALSE WHERE id = %s", (key_id,))
                return cur.rowcount > 0

    def resolve(self, token: str) -> dict | None:
        if not token:
            return None
        digest = _digest(token)
        try:
            self._ensure_schema()
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id, user_name, user_email, token_hash, active, scopes, expires_at
                        FROM client_tokens WHERE token_hash = %s
                        """,
                        (digest,),
                    )
                    row = cur.fetchone()
                    if not row or not row["active"] or not hmac.compare_digest(row["token_hash"], digest):
                        return None
                    if is_expired(row.get("expires_at")):
                        return None
                    cur.execute("UPDATE client_tokens SET last_used_at = NOW() WHERE id = %s", (row["id"],))
                return _identity(decrypt_row("client_tokens", row))
        except Exception:
            # Fail closed: a token store outage must not authenticate anyone.
            logger.warning("client token lookup failed — rejecting token", exc_info=True)
            return None


_memory_repo: InMemoryClientTokenRepository | None = None
# One Postgres repo per DSN: its _schema_ready flag must outlive the call,
# otherwise CREATE TABLE IF NOT EXISTS runs on every authenticated request.
_pg_repos: dict[str, PostgresClientTokenRepository] = {}
_pg_repos_lock = threading.Lock()


def get_client_token_repository():
    global _memory_repo
    from app.core.config import settings

    if settings.client_tokens_backend == "postgres":
        dsn = settings.postgres_dsn
        with _pg_repos_lock:
            repo = _pg_repos.get(dsn)
            if repo is None:
                repo = _pg_repos[dsn] = PostgresClientTokenRepository(dsn)
        return repo
    if _memory_repo is None:
        _memory_repo = InMemoryClientTokenRepository()
    return _memory_repo


def create_user_key(user_name: str, user_email: str, scopes=None, ttl_days: int | None = None) -> dict:
    """scopes: None -> read+feedback (validated by app.core.scopes);
    ttl_days: None -> KEY_DEFAULT_TTL_DAYS, 0 -> never expires."""
    from app.core.scopes import normalize_scopes

    return get_client_token_repository().create(
        user_name.strip(), user_email.strip(), normalize_scopes(scopes), expiry_from_days(ttl_days)
    )


def get_user_key(key_id: int) -> dict | None:
    return get_client_token_repository().get(key_id)


def set_user_key_expiry(key_id: int, ttl_days: int) -> dict | None:
    """Expire ttl_days from now (0 = never)."""
    return get_client_token_repository().set_expiry(key_id, expiry_from_days(int(ttl_days)))


def rotate_user_key(key_id: int, ttl_days: int | None = None) -> dict | None:
    """New secret for an active key; the old one stops immediately. Keeps
    the current expiry unless ttl_days is given. Returns the plaintext once."""
    repo = get_client_token_repository()
    if ttl_days is None:
        return repo.rotate(key_id)
    return repo.rotate(key_id, expiry_from_days(int(ttl_days)), keep_expiry=False)


def keys_expiring_within(days: int = 7) -> list[dict]:
    return get_client_token_repository().expiring_within(days)


def list_user_keys() -> list[dict]:
    return get_client_token_repository().list()


def revoke_user_key(key_id: int) -> bool:
    return get_client_token_repository().revoke(key_id)


def resolve_user_token(token: str) -> dict | None:
    """Authenticate a per-user key. Returns {id, user_name, user_email,
    scopes, expires_at} or None.

    Unknown, revoked, expired, or malformed keys resolve to None — fail closed. A tiny
    negative cache absorbs brute-force probes against the hash lookup without
    hammering Postgres.
    """
    if not token or len(token) < 8 or len(token) > 256:
        return None
    probe = _digest(token)
    now = time.monotonic()
    with _neg_cache_lock:
        expiry = _neg_cache.get(probe)
        if expiry and now < expiry:
            return None
    user = get_client_token_repository().resolve(token)
    if user is None:
        with _neg_cache_lock:
            _neg_cache[probe] = now + 60.0
            if len(_neg_cache) > 4096:
                stale = [k for k, exp in _neg_cache.items() if exp <= now]
                for k in stale:
                    _neg_cache.pop(k, None)
    return user


_neg_cache: dict[str, float] = {}
_neg_cache_lock = threading.Lock()
