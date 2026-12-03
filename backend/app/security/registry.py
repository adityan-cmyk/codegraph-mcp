"""Single registry of every encrypted column and blind index.

The stores encrypt/decrypt with context ``"<table>.<column>"`` taken from
here, and rotation (``python -m app.security.rotate``) plus its ``--report``
cover exactly what is listed — a new sensitive column must be added here.

Deliberately NOT encrypted (used in WHERE / ORDER BY / GROUP BY / JOIN, or
not sensitive): ids, symbol ids, file paths, timestamps, statuses, kinds,
scores, ratings, gens, build ids, expansion terms (symbol short names),
caller identity labels (per-user key id / client IP), admin_settings
(numbers), index_jobs, build_registry, client_tokens.scopes/expires_at,
audit_log actor/action/target (identity labels, action names, ids — the
hash chain covers them; details is encrypted). Weaviate
text and Neo4j symbols live outside Postgres and need disk encryption
(docs/encryption.md).
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass(frozen=True)
class EncryptedColumn:
    table: str
    column: str
    pk: str
    kind: Literal["text", "json", "bytes"]
    # Blind index derived from this column's plaintext (exact-match lookups).
    blind_index_column: str | None = None

    @property
    def context(self) -> str:
        return f"{self.table}.{self.column}"


@dataclass(frozen=True)
class BlindIndex:
    table: str
    column: str
    pk: str
    context: str
    # Columns to read (decrypted when registered as encrypted) and the
    # function deriving the plaintext to index from that row.
    source_columns: tuple[str, ...] = field(default_factory=tuple)
    source: Callable[[dict[str, Any]], str | None] = lambda row: None


ENCRYPTED_COLUMNS: tuple[EncryptedColumn, ...] = (
    # source code at rest (Postgres snapshot = the source of truth)
    EncryptedColumn("index_code_chunks", "content", "chunk_id", "text"),
    EncryptedColumn("code_observations", "detail", "id", "text"),
    # embedding vectors (BYTEA; app/rag/embedding_cache.py — encrypt_bytes)
    EncryptedColumn("embedding_cache", "vector", "key", "bytes"),
    # search feedback: query text + free-text reason
    EncryptedColumn("search_feedback", "query_text", "id", "text", blind_index_column="query_bidx"),
    EncryptedColumn("search_feedback", "reason", "id", "text"),
    EncryptedColumn("query_expansion", "query_text", "id", "text", blind_index_column="query_bidx"),
    EncryptedColumn("query_patterns", "query_text", "id", "text", blind_index_column="query_bidx"),
    # AI feedback free text
    EncryptedColumn("ai_feedback", "pr_context", "id", "text"),
    EncryptedColumn("ai_feedback", "results_expected", "id", "text"),
    EncryptedColumn("ai_feedback", "improvement_suggestions", "id", "text"),
    EncryptedColumn("ai_feedback", "tools_called", "id", "json"),
    EncryptedColumn("ai_feedback", "results_used", "id", "json"),
    EncryptedColumn("ai_feedback", "tool_wins", "id", "json"),
    EncryptedColumn("feedback_issues", "summary", "id", "text"),
    # outbound mail audit log
    EncryptedColumn("email_log", "recipient", "id", "text"),
    EncryptedColumn("email_log", "subject", "id", "text"),
    EncryptedColumn("email_log", "metadata", "id", "json"),
    # per-user keys: attribution
    EncryptedColumn("client_tokens", "user_name", "id", "text"),
    EncryptedColumn("client_tokens", "user_email", "id", "text", blind_index_column="user_email_bidx"),
    # tamper-evident audit log (app/core/audit.py): the hash chain is over the
    # PLAINTEXT details, so rotation re-encrypting this column keeps it intact
    EncryptedColumn("audit_log", "details", "id", "json"),
)

# One context for every query blind index: the same normalized query maps
# to the same token in search_feedback, query_expansion and query_patterns.
QUERY_BIDX_CONTEXT = "reinforcement.query"
USER_EMAIL_BIDX_CONTEXT = "client_tokens.user_email"


def normalize_query(query_text: str | None) -> str:
    """Lowercased, whitespace-collapsed, length-capped (200) query text —
    the blind-indexed form (same as feedback_store.normalize_query)."""
    return " ".join((query_text or "").lower().split())[:200]


def normalize_email(email: str | None) -> str:
    return (email or "").strip().lower()


def _query_source(row: dict[str, Any]) -> str | None:
    value = row.get("query_text")
    return normalize_query(value) if isinstance(value, str) else None


BLIND_INDEXES: tuple[BlindIndex, ...] = (
    BlindIndex("search_feedback", "query_bidx", "id", QUERY_BIDX_CONTEXT, ("query_text",), _query_source),
    BlindIndex("query_expansion", "query_bidx", "id", QUERY_BIDX_CONTEXT, ("query_text",), _query_source),
    BlindIndex("query_patterns", "query_bidx", "id", QUERY_BIDX_CONTEXT, ("query_text",), _query_source),
    BlindIndex(
        "client_tokens",
        "user_email_bidx",
        "id",
        USER_EMAIL_BIDX_CONTEXT,
        ("user_email",),
        lambda row: normalize_email(row.get("user_email")) if isinstance(row.get("user_email"), str) else None,
    ),
)


def encrypted_column(table: str, column: str) -> EncryptedColumn | None:
    for spec in ENCRYPTED_COLUMNS:
        if spec.table == table and spec.column == column:
            return spec
    return None


def encrypted_columns(table: str) -> tuple[EncryptedColumn, ...]:
    return tuple(spec for spec in ENCRYPTED_COLUMNS if spec.table == table)


def encrypt_value(table: str, column: str, value: Any) -> Any:
    """Encrypt one registered column value for a write (text: str, json:
    JSON text for a ``%s`` JSONB parameter)."""
    import json

    from app.security.crypto import encrypt, encrypt_bytes, encrypt_json

    spec = encrypted_column(table, column)
    if spec is None:
        raise KeyError(f"{table}.{column} is not in the encrypted-column registry")
    if spec.kind == "bytes":
        return encrypt_bytes(value, spec.context)
    if spec.kind == "json":
        return json.dumps(encrypt_json(value, spec.context), default=str)
    return encrypt(value, spec.context)


def decrypt_row(table: str, row: dict[str, Any] | None) -> dict[str, Any] | None:
    """Decrypt every registered column of ``table`` present in ``row``
    (plaintext values pass through). Returns a new dict."""
    if row is None:
        return None
    from app.security.crypto import decrypt_value

    out = dict(row)
    for spec in encrypted_columns(table):
        if spec.column in out:
            out[spec.column] = decrypt_value(spec.kind, out[spec.column], spec.context)
    return out


def decrypt_rows(table: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [decrypt_row(table, row) for row in rows]
