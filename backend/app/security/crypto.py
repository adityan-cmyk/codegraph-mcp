"""Application-level encryption at rest with rotating keys (docs/encryption.md).

Keyring
    ENCRYPTION_KEYS       JSON object {key_id: base64 32-byte key}, or
                          {key_id: {"key": base64, "created": "YYYY-MM-DD"}}
    ENCRYPTION_KEYS_FILE  path to a file holding the same JSON (docker secret)
    ENCRYPTION_ACTIVE_KEY key id used for new writes (optional when there is
                          exactly one key)
    BLIND_INDEX_KEYS / BLIND_INDEX_KEYS_FILE / BLIND_INDEX_ACTIVE_KEY
                          same, for deterministic HMAC-SHA256 lookup tokens

Envelope (per value)
    A random 256-bit data key (DEK) encrypts the plaintext with AES-256-GCM,
    associated data = "<table>.<column>" (a ciphertext cannot be moved to
    another column). The DEK is wrapped with the master key using AES key
    wrap (RFC 3394) — byte-compatible with the oncall-assistant branch.
    Serialized as

        enc:v1:<key_id>:<b64 wrapped_dek>:<b64 nonce>:<b64 ciphertext>

    Values that do not start with "enc:" are returned
    unchanged (plaintext passthrough on read). JSON(B) columns store
    {"enc": "<envelope>"}.

Blind index
    bi:v1:<key_id>:<b64 HMAC-SHA256(key, context || 0x00 || value)>

Without ENCRYPTION_KEYS: ENVIRONMENT=local runs in passthrough (one warning);
any other environment refuses to start (fail closed).
"""

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.keywrap import InvalidUnwrap, aes_key_unwrap, aes_key_wrap

from app.core.config import settings

logger = logging.getLogger(__name__)

ENC_PREFIX = "enc:"
ENC_V1 = "enc:v1:"
BLIND_V1 = "bi:v1:"
JSON_ENC_FIELD = "enc"
_KEY_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_NONCE_BYTES = 12


class EncryptionConfigError(RuntimeError):
    """Keyring missing or malformed."""


class DecryptionError(ValueError):
    """Ciphertext could not be decrypted (wrong key, wrong context, tampered)."""


class UnknownKeyError(DecryptionError):
    """The envelope names a key id that is not in the keyring."""


def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=True)


def _load_key_map(raw_json: str | None, file_path: str | None, label: str) -> tuple[dict[str, bytes], dict[str, date]]:
    """Parse {key_id: b64} or {key_id: {"key": b64, "created": "YYYY-MM-DD"}}."""
    if raw_json and file_path:
        raise EncryptionConfigError(f"Set only one of {label} and {label}_FILE")
    if file_path:
        try:
            raw_json = Path(file_path).read_text(encoding="utf-8")
        except OSError as exc:
            raise EncryptionConfigError(f"{label}_FILE unreadable: {exc}") from exc
    if not raw_json or not raw_json.strip():
        return {}, {}
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise EncryptionConfigError(f"{label} must be a JSON object {{key_id: base64 key}}") from exc
    if not isinstance(parsed, dict) or not parsed:
        raise EncryptionConfigError(f"{label} must be a non-empty JSON object")
    keys: dict[str, bytes] = {}
    created: dict[str, date] = {}
    for key_id, entry in parsed.items():
        if not isinstance(key_id, str) or not _KEY_ID_RE.match(key_id):
            raise EncryptionConfigError(f"{label}: invalid key id {key_id!r} (allowed: A-Z a-z 0-9 _ . -)")
        encoded = entry
        if isinstance(entry, dict):
            encoded = entry.get("key")
            if entry.get("created"):
                try:
                    created[key_id] = date.fromisoformat(str(entry["created"])[:10])
                except ValueError as exc:
                    raise EncryptionConfigError(f"{label}: key {key_id!r} has an invalid created date") from exc
        try:
            material = _b64d(str(encoded))
        except (binascii.Error, ValueError) as exc:
            raise EncryptionConfigError(f"{label}: key {key_id!r} is not valid base64") from exc
        if len(material) != 32:
            raise EncryptionConfigError(f"{label}: key {key_id!r} must decode to 32 bytes, got {len(material)}")
        keys[key_id] = material
    return keys, created


def _pick_active(keys: dict[str, bytes], active: str | None, label: str) -> str:
    if active:
        if active not in keys:
            raise EncryptionConfigError(f"{label}_ACTIVE_KEY={active!r} is not in {label}")
        return active
    if len(keys) == 1:
        return next(iter(keys))
    raise EncryptionConfigError(f"{label}_ACTIVE_KEY is required when {label} holds more than one key")


@dataclass
class Keyring:
    keys: dict[str, bytes] = field(default_factory=dict)
    active_key_id: str | None = None
    blind_keys: dict[str, bytes] = field(default_factory=dict)
    active_blind_key_id: str | None = None
    created: dict[str, date] = field(default_factory=dict)

    @property
    def passthrough(self) -> bool:
        return not self.keys

    # ---- envelope encryption ----

    def encrypt_bytes(self, data: bytes, context: str) -> str:
        if self.passthrough:
            raise EncryptionConfigError("encrypt_bytes needs ENCRYPTION_KEYS (passthrough keyring)")
        key_id = self.active_key_id
        if key_id is None:
            raise EncryptionConfigError("no active encryption key")
        dek = AESGCM.generate_key(bit_length=256)
        nonce = os.urandom(_NONCE_BYTES)
        ciphertext = AESGCM(dek).encrypt(nonce, data, context.encode("utf-8"))
        wrapped = aes_key_wrap(self.keys[key_id], dek)
        return f"{ENC_V1}{key_id}:{_b64e(wrapped)}:{_b64e(nonce)}:{_b64e(ciphertext)}"

    def decrypt_bytes(self, token: str, context: str) -> bytes:
        parts = token.split(":")
        if len(parts) != 6 or parts[0] != "enc" or parts[1] != "v1":
            raise DecryptionError(f"unsupported ciphertext format for {context}")
        key_id, wrapped_b64, nonce_b64, ct_b64 = parts[2:]
        master = self.keys.get(key_id)
        if master is None:
            raise UnknownKeyError(f"unknown encryption key id {key_id!r} for {context}")
        try:
            dek = aes_key_unwrap(master, _b64d(wrapped_b64))
            return AESGCM(dek).decrypt(_b64d(nonce_b64), _b64d(ct_b64), context.encode("utf-8"))
        except (InvalidUnwrap, InvalidTag, binascii.Error, ValueError) as exc:
            raise DecryptionError(f"cannot decrypt {context} with key {key_id!r}") from exc

    def encrypt(self, value: str | None, context: str) -> str | None:
        if value is None or self.passthrough:
            return value
        return self.encrypt_bytes(str(value).encode("utf-8"), context)

    def decrypt(self, value: Any, context: str) -> Any:
        if not isinstance(value, str) or not value.startswith(ENC_PREFIX):
            return value
        return self.decrypt_bytes(value, context).decode("utf-8")

    def encrypt_json(self, value: Any, context: str) -> Any:
        if value is None or self.passthrough:
            return value
        return {JSON_ENC_FIELD: self.encrypt(json.dumps(value, separators=(",", ":"), default=str), context)}

    def decrypt_json(self, value: Any, context: str) -> Any:
        if isinstance(value, str) and value.lstrip().startswith("{"):
            # psycopg returns JSONB as Python objects; tolerate raw JSON text.
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                return value
        if isinstance(value, dict) and set(value) == {JSON_ENC_FIELD} and isinstance(value[JSON_ENC_FIELD], str):
            envelope = value[JSON_ENC_FIELD]
            if envelope.startswith(ENC_PREFIX):
                return json.loads(self.decrypt(envelope, context))
        return value

    # ---- blind index ----

    def blind_index(self, value: str | None, context: str, *, key_id: str | None = None) -> str | None:
        if value is None:
            return None
        if not self.blind_keys:
            return value  # passthrough (local only): lookups still work on the raw value
        key_id = key_id or self.active_blind_key_id
        if key_id is None or key_id not in self.blind_keys:
            raise EncryptionConfigError(f"unknown blind-index key id {key_id!r}")
        digest = hmac.new(
            self.blind_keys[key_id], context.encode("utf-8") + b"\x00" + value.encode("utf-8"), hashlib.sha256
        ).digest()
        return f"{BLIND_V1}{key_id}:{_b64e(digest)}"

    def blind_index_candidates(self, value: str | None, context: str) -> list[str]:
        """Tokens under every configured blind key (active first) — lookups
        still match rows not yet re-indexed by rotation."""
        if value is None:
            return []
        if not self.blind_keys:
            return [value]
        ordered = [self.active_blind_key_id, *(k for k in self.blind_keys if k != self.active_blind_key_id)]
        return [token for k in ordered if (token := self.blind_index(value, context, key_id=k))]

    def active_key_age_days(self, today: date | None = None) -> int | None:
        """Age of the active encryption key from its "created" date (None if unknown)."""
        created = self.created.get(self.active_key_id or "")
        if created is None:
            return None
        return ((today or date.today()) - created).days


def ciphertext_key_id(value: Any) -> str | None:
    """Key id of an envelope (text or {"enc": ...}); None for plaintext."""
    if isinstance(value, dict) and set(value) == {JSON_ENC_FIELD}:
        value = value[JSON_ENC_FIELD]
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value)[:200].decode("ascii", errors="replace")
    if isinstance(value, str) and value.startswith(ENC_V1):
        return value.split(":")[2]
    return None


def blind_key_id(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith(BLIND_V1):
        return value.split(":")[2]
    return None


def build_keyring() -> Keyring:
    keys, created = _load_key_map(settings.encryption_keys, settings.encryption_keys_file, "ENCRYPTION_KEYS")
    blind, _ = _load_key_map(settings.blind_index_keys, settings.blind_index_keys_file, "BLIND_INDEX_KEYS")
    local = settings.environment == "local"
    if not keys:
        if not local:
            raise EncryptionConfigError(
                f"Refusing to start: ENCRYPTION_KEYS unset while ENVIRONMENT={settings.environment}. "
                "Set ENCRYPTION_KEYS (or ENCRYPTION_KEYS_FILE) or ENVIRONMENT=local. See docs/encryption.md."
            )
        logger.warning("ENCRYPTION_KEYS unset — sensitive columns are stored in PLAINTEXT (ENVIRONMENT=local only)")
        active_blind = _pick_active(blind, settings.blind_index_active_key, "BLIND_INDEX_KEYS") if blind else None
        return Keyring(blind_keys=blind, active_blind_key_id=active_blind)
    if not blind:
        if not local:
            raise EncryptionConfigError(
                f"Refusing to start: BLIND_INDEX_KEYS unset while ENVIRONMENT={settings.environment}. "
                "See docs/encryption.md."
            )
        logger.warning("BLIND_INDEX_KEYS unset — lookup columns hold raw values (ENVIRONMENT=local only)")
    return Keyring(
        keys=keys,
        active_key_id=_pick_active(keys, settings.encryption_active_key, "ENCRYPTION_KEYS"),
        blind_keys=blind,
        active_blind_key_id=_pick_active(blind, settings.blind_index_active_key, "BLIND_INDEX_KEYS") if blind else None,
        created=created,
    )


_keyring: Keyring | None = None
_keyring_lock = threading.Lock()


def get_keyring() -> Keyring:
    global _keyring
    if _keyring is None:
        with _keyring_lock:
            if _keyring is None:
                _keyring = build_keyring()
    return _keyring


def set_keyring(keyring: Keyring | None) -> None:
    """Install a keyring (tests) or, with None, force a reload from settings."""
    global _keyring
    with _keyring_lock:
        _keyring = keyring


def check_boot() -> Keyring:
    """Boot check (API lifespan, indexer entrypoint): raises
    EncryptionConfigError outside ENVIRONMENT=local when keys are unset or
    malformed; logs the active key ids (never key material)."""
    keyring = get_keyring()
    if not keyring.passthrough:
        logger.info(
            "Encryption at rest enabled: active key %s (%d keys), blind-index key %s (%d keys)",
            keyring.active_key_id, len(keyring.keys), keyring.active_blind_key_id, len(keyring.blind_keys),
        )
        age = keyring.active_key_age_days()
        limit = settings.encryption_key_max_age_days
        if age is not None and limit and age > limit:
            logger.warning(
                "Active encryption key %r is %d days old (ENCRYPTION_KEY_MAX_AGE_DAYS=%d) — rotate it "
                "(docs/encryption.md#rotation-runbook)", keyring.active_key_id, age, limit,
            )
    return keyring


# Module-level helpers used by the stores. ``context`` is "<table>.<column>".


def encrypt(value: str | None, context: str) -> str | None:
    return get_keyring().encrypt(value, context)


def decrypt(value: Any, context: str) -> Any:
    return get_keyring().decrypt(value, context)


def encrypt_json(value: Any, context: str) -> Any:
    return get_keyring().encrypt_json(value, context)


def decrypt_json(value: Any, context: str) -> Any:
    return get_keyring().decrypt_json(value, context)


def encrypt_json_dumps(value: Any, context: str) -> str:
    """json.dumps of the encrypted JSON value — for ``%s`` JSONB parameters."""
    return json.dumps(encrypt_json(value, context), default=str)


def blind_index(value: str | None, context: str) -> str | None:
    return get_keyring().blind_index(value, context)


def blind_index_candidates(value: str | None, context: str) -> list[str]:
    return get_keyring().blind_index_candidates(value, context)


def encrypt_bytes(blob: bytes, aad: bytes | str) -> bytes:
    """Bytes-in/bytes-out envelope for BYTEA columns and Redis payloads: the
    ASCII ``enc:v1:...`` token (same format/key ids as text columns, so
    rotation covers it). ``aad`` is the "<table>.<column>" context.
    Passthrough keyring (local, no keys) returns ``blob`` unchanged."""
    keyring = get_keyring()
    if keyring.passthrough:
        return bytes(blob)
    context = aad.decode("utf-8") if isinstance(aad, bytes) else aad
    return keyring.encrypt_bytes(bytes(blob), context).encode("ascii")


def decrypt_bytes(blob: bytes, aad: bytes | str) -> bytes:
    """Inverse of encrypt_bytes. Non-``enc:`` blobs pass through unchanged
    (plaintext written before encryption was enabled); raises
    DecryptionError on a wrong key / context / tampered token."""
    raw = bytes(blob)
    if not raw.startswith(ENC_PREFIX.encode("ascii")):
        return raw
    context = aad.decode("utf-8") if isinstance(aad, bytes) else aad
    try:
        token = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise DecryptionError(f"malformed ciphertext for {context}") from exc
    return get_keyring().decrypt_bytes(token, context)


def decrypt_value(kind: str, value: Any, context: str) -> Any:
    """Decrypt one stored value of a registry kind ("text" | "json" | "bytes")."""
    if value is None:
        return None
    if kind == "json":
        return decrypt_json(value, context)
    if kind == "bytes":
        return decrypt_bytes(value, context)
    return decrypt(value, context)


def encrypt_value(kind: str, value: Any, context: str) -> Any:
    """Encrypt one plaintext value of a registry kind (json returns the
    {"enc": ...} object, not JSON text)."""
    if value is None:
        return None
    if kind == "json":
        return encrypt_json(value, context)
    if kind == "bytes":
        return encrypt_bytes(value, context)
    return encrypt(value, context)
