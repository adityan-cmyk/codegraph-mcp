"""Tamper-evident audit log (docs/operations.md "Audit log").

One append-only table, hash-chained:

    audit_log(id bigserial, at timestamptz, actor text, action text,
              target text, details jsonb, prev_hash text, hash text)

    hash = sha256(prev_hash || canonical(id, at, actor, action, target, details))

``canonical`` is sorted-key compact JSON over the PLAINTEXT details, so
re-encrypting details during key rotation (details is a registered
encrypted column, AAD ``audit_log.details``) never breaks the chain, while
editing any field, deleting or reordering a row does — GET
/api/admin/audit/verify walks the chain and reports the first broken link.

Appends are serialized with pg_advisory_xact_lock so the chain stays
linear across processes (API + indexer). The application has no UPDATE or
DELETE path on this table; the operator may additionally REVOKE them at the
DB level (docs/operations.md).

record() never raises: auditing must not take down the action it records.
A failed write is logged and counted (audit_write_failures_total).
"""

import hashlib
import json
import logging
import threading
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

from prometheus_client import Counter

logger = logging.getLogger(__name__)

AUDIT_EVENTS = Counter("audit_events_total", "Audit log entries appended", ["action"])
AUDIT_WRITE_FAILURES = Counter("audit_write_failures_total", "Audit log appends that failed (event lost)")

GENESIS_HASH = "0" * 64
# pg_advisory_xact_lock key: "audit" in ASCII — one global chain lock
_LOCK_KEY = 0x6175646974

# Who is acting, for code that never sees the request (REST middleware sets
# it; admin endpoints pass actor= explicitly; the indexer passes its worker).
audit_actor: ContextVar[str] = ContextVar("audit_actor", default="system")


def _utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(value)).astimezone(timezone.utc)


def canonical(row: dict[str, Any]) -> str:
    """Deterministic serialization of the hashed fields."""
    return json.dumps(
        {
            "id": int(row["id"]),
            "at": _utc(row["at"]).isoformat(),
            "actor": row.get("actor") or "",
            "action": row.get("action") or "",
            "target": row.get("target") or "",
            "details": row.get("details") or {},
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def chain_hash(prev_hash: str, row: dict[str, Any]) -> str:
    return hashlib.sha256((prev_hash + canonical(row)).encode("utf-8")).hexdigest()


def _normalize_details(details: dict | None) -> dict:
    # round-trip through JSON so the hashed form equals what reads return
    return json.loads(json.dumps(details or {}, default=str))


def _out(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item["at"] = _utc(item["at"]).isoformat()
    return item


def _verify_rows(rows, prev_hash: str, checked: int) -> tuple[str, int, dict | None]:
    for row in rows:
        checked += 1
        if row.get("_decrypt_error"):
            return prev_hash, checked, {"id": row["id"], "reason": f"details undecryptable: {row['_decrypt_error']}"}
        if row.get("prev_hash") != prev_hash:
            return prev_hash, checked, {
                "id": row["id"], "reason": "prev_hash does not match the previous row's hash "
                "(a row was deleted, inserted or reordered)",
            }
        expected = chain_hash(prev_hash, row)
        if row.get("hash") != expected:
            return prev_hash, checked, {"id": row["id"], "reason": "hash mismatch (row contents were modified)"}
        prev_hash = row["hash"]
    return prev_hash, checked, None


class InMemoryAuditLog:
    """Process-local chain for tests/local dev."""

    def __init__(self) -> None:
        self._rows: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def append(self, actor: str, action: str, target: str, details: dict) -> dict:
        with self._lock:
            prev = self._rows[-1]["hash"] if self._rows else GENESIS_HASH
            row = {
                "id": len(self._rows) + 1,
                "at": datetime.now(timezone.utc),
                "actor": actor,
                "action": action,
                "target": target,
                "details": _normalize_details(details),
                "prev_hash": prev,
            }
            row["hash"] = chain_hash(prev, row)
            self._rows.append(row)
            return _out(row)

    def list(self, limit: int, before: int | None) -> list[dict]:
        with self._lock:
            rows = [r for r in self._rows if before is None or r["id"] < before]
        return [_out(r) for r in reversed(rows[-limit:])] if limit > 0 else []

    def verify(self) -> dict:
        with self._lock:
            rows = [dict(r) for r in self._rows]
        head, checked, broken = _verify_rows(rows, GENESIS_HASH, 0)
        return {"ok": broken is None, "checked": checked, "first_broken": broken,
                "head_hash": head if broken is None else None}


class PostgresAuditLog:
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
                    CREATE TABLE IF NOT EXISTS audit_log (
                        id        BIGSERIAL PRIMARY KEY,
                        at        TIMESTAMPTZ NOT NULL,
                        actor     TEXT NOT NULL,
                        action    TEXT NOT NULL,
                        target    TEXT NOT NULL DEFAULT '',
                        details   JSONB NOT NULL DEFAULT '{}',
                        prev_hash TEXT NOT NULL,
                        hash      TEXT NOT NULL UNIQUE
                    )
                    """
                )
                cur.execute("CREATE INDEX IF NOT EXISTS audit_log_action_idx ON audit_log (action, id)")
        self._schema_ready = True

    def append(self, actor: str, action: str, target: str, details: dict) -> dict:
        from app.security.registry import encrypt_value

        self._ensure_schema()
        details = _normalize_details(details)
        with self._connect() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    # serialize appends cluster-wide: read head + insert under one lock
                    cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
                    cur.execute("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1")
                    head = cur.fetchone()
                    prev = head["hash"] if head else GENESIS_HASH
                    cur.execute("SELECT nextval(pg_get_serial_sequence('audit_log', 'id')) AS id")
                    row = {
                        "id": cur.fetchone()["id"],
                        "at": datetime.now(timezone.utc),
                        "actor": actor,
                        "action": action,
                        "target": target,
                        "details": details,
                        "prev_hash": prev,
                    }
                    row["hash"] = chain_hash(prev, row)
                    cur.execute(
                        """
                        INSERT INTO audit_log (id, at, actor, action, target, details, prev_hash, hash)
                        VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                        """,
                        (row["id"], row["at"], actor, action, target,
                         encrypt_value("audit_log", "details", details), prev, row["hash"]),
                    )
        return _out(row)

    def _decrypt(self, rows) -> list[dict]:
        from app.security.registry import decrypt_row

        out = []
        for row in rows:
            try:
                out.append(decrypt_row("audit_log", row))
            except Exception as exc:  # tampered ciphertext / missing key
                out.append({**row, "details": None, "_decrypt_error": type(exc).__name__})
        return out

    def list(self, limit: int, before: int | None) -> list[dict]:
        self._ensure_schema()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, at, actor, action, target, details, prev_hash, hash FROM audit_log
                    WHERE (%s::bigint IS NULL OR id < %s::bigint) ORDER BY id DESC LIMIT %s
                    """,
                    (before, before, limit),
                )
                rows = cur.fetchall()
        return [_out(r) for r in self._decrypt(rows)]

    def verify(self, batch: int = 1000) -> dict:
        self._ensure_schema()
        prev, checked, after = GENESIS_HASH, 0, 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                while True:
                    cur.execute(
                        """
                        SELECT id, at, actor, action, target, details, prev_hash, hash FROM audit_log
                        WHERE id > %s ORDER BY id LIMIT %s
                        """,
                        (after, batch),
                    )
                    rows = cur.fetchall()
                    if not rows:
                        break
                    prev, checked, broken = _verify_rows(self._decrypt(rows), prev, checked)
                    if broken is not None:
                        return {"ok": False, "checked": checked, "first_broken": broken, "head_hash": None}
                    after = rows[-1]["id"]
        return {"ok": True, "checked": checked, "first_broken": None, "head_hash": prev}


_memory_log: InMemoryAuditLog | None = None
_pg_logs: dict[str, PostgresAuditLog] = {}
_logs_lock = threading.Lock()


def _backend() -> str:
    from app.core.config import settings

    explicit = (getattr(settings, "audit_log_backend", "") or "").strip().lower()
    if explicit:
        return explicit
    return "postgres" if settings.index_metadata_backend == "postgres" else "memory"


def get_audit_log():
    global _memory_log
    from app.core.config import settings

    with _logs_lock:
        if _backend() == "postgres":
            log = _pg_logs.get(settings.postgres_dsn)
            if log is None:
                log = _pg_logs[settings.postgres_dsn] = PostgresAuditLog(settings.postgres_dsn)
            return log
        if _memory_log is None:
            _memory_log = InMemoryAuditLog()
        return _memory_log


def reset_memory_log() -> None:
    """Tests only — the Postgres log has no reset (append-only)."""
    global _memory_log
    with _logs_lock:
        _memory_log = None


def record(action: str, target: str = "", details: dict | None = None, *, actor: str | None = None) -> dict | None:
    """Append one audit event. Never raises; returns the stored row or None."""
    actor = actor or audit_actor.get()
    try:
        row = get_audit_log().append(actor, action, str(target or ""), details or {})
    except Exception:
        AUDIT_WRITE_FAILURES.inc()
        logger.error("audit log append failed (action=%s target=%s actor=%s)", action, target, actor, exc_info=True)
        return None
    AUDIT_EVENTS.labels(action=action).inc()
    return row


def list_events(limit: int = 100, before: int | None = None) -> list[dict]:
    return get_audit_log().list(max(1, min(int(limit), 1000)), before)


def verify_chain() -> dict:
    return get_audit_log().verify()


# --- admin auth failures: rate-limited summary --------------------------------
# A brute-force run must not flood the chain: at most one entry per IP per
# window, carrying how many failures were folded into it.

_AUTH_FAIL_WINDOW_SEC = 300.0
_auth_fail_state: dict[str, tuple[float, int]] = {}
_auth_fail_lock = threading.Lock()


def record_admin_auth_failure(ip: str, path: str = "") -> dict | None:
    now = time.monotonic()
    with _auth_fail_lock:
        last, suppressed = _auth_fail_state.get(ip, (0.0, 0))
        if last and now - last < _AUTH_FAIL_WINDOW_SEC:
            _auth_fail_state[ip] = (last, suppressed + 1)
            return None
        _auth_fail_state[ip] = (now, 0)
        if len(_auth_fail_state) > 4096:
            for key in [k for k, (t, _) in _auth_fail_state.items() if now - t >= _AUTH_FAIL_WINDOW_SEC]:
                _auth_fail_state.pop(key, None)
    return record(
        "admin.auth_failure",
        target=path,
        details={"ip": ip, "suppressed_since_last_entry": suppressed, "window_sec": int(_AUTH_FAIL_WINDOW_SEC)},
        actor=f"ip:{ip}",
    )
