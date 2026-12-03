"""Encrypted Redis hash counters (MCP usage: query text, user names).

The usage counters key hash FIELDS by sensitive text ("<tool>: <query>",
"<user>: <tool>") and HINCRBY them. A random-DEK ciphertext would make every
call a new field, so the field is the deterministic blind-index token of the
label (counting still works) and the label itself is stored encrypted in a
side hash ``<key>:labels`` {token: enc:v1:...}. Readers call read_counts().

Passthrough keyring (ENVIRONMENT=local, no keys): fields are the raw labels
and no side hash is written — identical to the historical layout, so
read_counts() also reads keys written before encryption was enabled.
"""

import logging
from typing import Any

from app.security.crypto import BLIND_V1, blind_index, decrypt, encrypt, get_keyring

logger = logging.getLogger(__name__)

USAGE_LABEL_CONTEXT = "redis.usage_label"
_LABELS_SUFFIX = ":labels"


def field_token(label: str) -> str:
    """Hash field for a label: blind token (or the raw label in passthrough)."""
    return blind_index(label, USAGE_LABEL_CONTEXT) or label


def hincr_label(r: Any, key: str, label: str, amount: int = 1, ttl: int | None = 7 * 86400) -> None:
    """HINCRBY key <token(label)> amount, remembering the encrypted label."""
    token = field_token(label)
    r.hincrby(key, token, amount)
    if token != label:
        r.hset(key + _LABELS_SUFFIX, token, encrypt(label, USAGE_LABEL_CONTEXT))
    if ttl:
        r.expire(key, ttl)
        if token != label:
            r.expire(key + _LABELS_SUFFIX, ttl)


def read_counts(r: Any, key: str) -> dict[str, int]:
    """{plaintext label: count} for a counter hash written by hincr_label
    (or by the historical plaintext-field writer). Tokens whose label is
    missing or undecryptable are reported as "(encrypted)"; counts under the
    same label (e.g. old and new blind key) are summed."""
    counts = r.hgetall(key) or {}
    labels: dict = {}
    if any(_text(f).startswith(BLIND_V1) for f in counts):
        labels = r.hgetall(key + _LABELS_SUFFIX) or {}
    keyring = get_keyring()
    out: dict[str, int] = {}
    for raw_field, raw_count in counts.items():
        field = _text(raw_field)
        label = field
        if field.startswith(BLIND_V1):
            enc = labels.get(raw_field, labels.get(field))
            try:
                label = keyring.decrypt(_text(enc), USAGE_LABEL_CONTEXT) if enc is not None else "(encrypted)"
            except Exception:
                logger.debug("usage label failed to decrypt", exc_info=True)
                label = "(encrypted)"
        try:
            out[label] = out.get(label, 0) + int(raw_count)
        except (TypeError, ValueError):
            continue
    return out


def encrypt_field_value(value: str, context: str = USAGE_LABEL_CONTEXT) -> str | None:
    return encrypt(value, context)


def decrypt_field_value(value: Any, context: str = USAGE_LABEL_CONTEXT) -> Any:
    return decrypt(_text(value), context)


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return "" if value is None else str(value)
