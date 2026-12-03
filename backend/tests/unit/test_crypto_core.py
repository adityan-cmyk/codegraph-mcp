"""Encryption at rest: envelope format, AAD binding, keyring loading,
blind indexes and the fail-closed boot check (app/security/crypto.py)."""

import base64
import json
import os
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.keywrap import aes_key_wrap

K1 = base64.b64encode(b"\x01" * 32).decode()
K2 = base64.b64encode(b"\x02" * 32).decode()
B1 = base64.b64encode(b"\x11" * 32).decode()
B2 = base64.b64encode(b"\x12" * 32).decode()


def make_keyring(active="k1", blind_active="b1"):
    from app.security.crypto import Keyring

    return Keyring(
        keys={"k1": b"\x01" * 32, "k2": b"\x02" * 32},
        active_key_id=active,
        blind_keys={"b1": b"\x11" * 32, "b2": b"\x12" * 32},
        active_blind_key_id=blind_active,
    )


class EnvelopeTestCase(unittest.TestCase):
    def test_roundtrip_and_format(self):
        kr = make_keyring()
        token = kr.encrypt("fn secret() {}", "index_code_chunks.content")
        parts = token.split(":")
        self.assertEqual(parts[:3], ["enc", "v1", "k1"])
        self.assertEqual(len(parts), 6)
        self.assertEqual(len(base64.b64decode(parts[3])), 40, "DEK wrapped with RFC 3394 AES key wrap")
        self.assertEqual(len(base64.b64decode(parts[4])), 12)
        self.assertEqual(kr.decrypt(token, "index_code_chunks.content"), "fn secret() {}")
        # random DEK + nonce per value
        self.assertNotEqual(token, kr.encrypt("fn secret() {}", "index_code_chunks.content"))

    def test_decrypts_token_built_by_the_spec_by_hand(self):
        """Byte-compatibility with the oncall-assistant branch: GCM(dek)
        over plaintext with AAD table.column, DEK wrapped by aes_key_wrap."""
        from app.security.crypto import Keyring

        dek, nonce = b"\x07" * 32, b"\x09" * 12
        ct = AESGCM(dek).encrypt(nonce, b"hello", b"t.c")
        wrapped = aes_key_wrap(b"\x01" * 32, dek)
        b = lambda raw: base64.b64encode(raw).decode()  # noqa: E731
        token = f"enc:v1:k1:{b(wrapped)}:{b(nonce)}:{b(ct)}"
        self.assertEqual(Keyring(keys={"k1": b"\x01" * 32}, active_key_id="k1").decrypt(token, "t.c"), "hello")

    def test_aad_mismatch_fails(self):
        from app.security.crypto import DecryptionError

        kr = make_keyring()
        token = kr.encrypt("x", "ai_feedback.pr_context")
        with self.assertRaises(DecryptionError):
            kr.decrypt(token, "ai_feedback.results_expected")

    def test_wrong_key_fails(self):
        from app.security.crypto import DecryptionError, Keyring

        token = make_keyring().encrypt("x", "t.c")
        wrong = Keyring(keys={"k1": b"\x09" * 32}, active_key_id="k1")
        with self.assertRaises(DecryptionError):
            wrong.decrypt(token, "t.c")

    def test_unknown_key_id(self):
        from app.security.crypto import Keyring, UnknownKeyError

        token = make_keyring(active="k2").encrypt("x", "t.c")
        only_k1 = Keyring(keys={"k1": b"\x01" * 32}, active_key_id="k1")
        with self.assertRaises(UnknownKeyError):
            only_k1.decrypt(token, "t.c")

    def test_tampered_ciphertext_fails(self):
        from app.security.crypto import DecryptionError

        kr = make_keyring()
        parts = kr.encrypt("payload", "t.c").split(":")
        ct = bytearray(base64.b64decode(parts[5]))
        ct[0] ^= 1
        parts[5] = base64.b64encode(bytes(ct)).decode()
        with self.assertRaises(DecryptionError):
            kr.decrypt(":".join(parts), "t.c")

    def test_plaintext_passes_through_on_read(self):
        kr = make_keyring()
        self.assertEqual(kr.decrypt("legacy plaintext", "t.c"), "legacy plaintext")
        self.assertIsNone(kr.decrypt(None, "t.c"))
        self.assertEqual(kr.decrypt_json([{"a": 1}], "t.c"), [{"a": 1}])

    def test_json_roundtrip(self):
        kr = make_keyring()
        value = [{"tool": "search_symbols", "args": {"query": "CatalogClient"}}]
        stored = kr.encrypt_json(value, "ai_feedback.tools_called")
        self.assertEqual(set(stored), {"enc"})
        self.assertNotIn("CatalogClient", json.dumps(stored))
        self.assertEqual(kr.decrypt_json(stored, "ai_feedback.tools_called"), value)
        # raw JSON text (e.g. a ::text cast) decrypts too
        self.assertEqual(kr.decrypt_json(json.dumps(stored), "ai_feedback.tools_called"), value)

    def test_bytes_api_roundtrip_and_passthrough(self):
        from app.security import crypto

        crypto.set_keyring(make_keyring())
        try:
            sealed = crypto.encrypt_bytes(b"\x00\x01vec", aad=b"embedding_cache.vector")
            self.assertTrue(sealed.startswith(b"enc:v1:k1:"))
            self.assertEqual(crypto.decrypt_bytes(sealed, aad=b"embedding_cache.vector"), b"\x00\x01vec")
            self.assertEqual(crypto.decrypt_bytes(b"raw-vector", aad=b"embedding_cache.vector"), b"raw-vector")
            with self.assertRaises(crypto.DecryptionError):
                crypto.decrypt_bytes(sealed, aad=b"other.column")
        finally:
            crypto.set_keyring(None)


class BlindIndexTestCase(unittest.TestCase):
    def test_stable_per_key_and_changes_on_rotation(self):
        kr = make_keyring()
        a = kr.blind_index("payment validation", "reinforcement.query")
        self.assertEqual(a, kr.blind_index("payment validation", "reinforcement.query"))
        self.assertTrue(a.startswith("bi:v1:b1:"))
        self.assertNotEqual(a, kr.blind_index("payment validation", "client_tokens.user_email"), "context-bound")
        rotated = make_keyring(blind_active="b2")
        b = rotated.blind_index("payment validation", "reinforcement.query")
        self.assertTrue(b.startswith("bi:v1:b2:"))
        self.assertNotEqual(a, b)
        # lookups during rotation match rows under either key
        self.assertEqual(rotated.blind_index_candidates("payment validation", "reinforcement.query"), [b, a])

    def test_passthrough_blind_index_is_raw_value(self):
        from app.security.crypto import Keyring

        self.assertEqual(Keyring().blind_index("q", "ctx"), "q")


class KeyringConfigTestCase(unittest.TestCase):
    def _build(self, **overrides):
        from app.core.config import settings
        from app.security.crypto import build_keyring

        values = {
            "environment": "production",
            "encryption_keys": None,
            "encryption_keys_file": None,
            "encryption_active_key": None,
            "blind_index_keys": None,
            "blind_index_keys_file": None,
            "blind_index_active_key": None,
        }
        values.update(overrides)
        with patch.multiple(settings, **values):
            return build_keyring()

    def test_fail_closed_outside_local(self):
        from app.security.crypto import EncryptionConfigError

        with self.assertRaises(EncryptionConfigError):
            self._build()
        with self.assertRaises(EncryptionConfigError):
            self._build(encryption_keys=json.dumps({"k1": K1}))  # blind keys missing

    def test_local_passthrough_warns_once(self):
        with self.assertLogs("app.security.crypto", level="WARNING") as logs:
            kr = self._build(environment="local")
        self.assertTrue(kr.passthrough)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(kr.encrypt("x", "t.c"), "x")

    def test_both_key_file_forms_and_active_selection(self):
        from app.security.crypto import EncryptionConfigError

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "keys.json")
            with open(path, "w") as fh:
                json.dump({"k1": K1, "k2": {"key": K2, "created": "2026-01-01"}}, fh)
            with self.assertRaises(EncryptionConfigError):
                self._build(encryption_keys_file=path, blind_index_keys=json.dumps({"b1": B1}))  # 2 keys, no active
            kr = self._build(
                encryption_keys_file=path, encryption_active_key="k2", blind_index_keys=json.dumps({"b1": B1, "b2": B2}),
                blind_index_active_key="b2",
            )
        self.assertEqual(kr.active_key_id, "k2")
        self.assertEqual(kr.active_blind_key_id, "b2")
        self.assertEqual(kr.active_key_age_days(today=date(2026, 12, 3)), 336)
        self.assertEqual(kr.decrypt(kr.encrypt("v", "t.c"), "t.c"), "v")

    def test_malformed_keys_rejected(self):
        from app.security.crypto import EncryptionConfigError

        for bad in ("not json", json.dumps({"k1": "c2hvcnQ="}), json.dumps({"bad id!": K1}), json.dumps({"k1": K1}) + "x"):
            with self.assertRaises(EncryptionConfigError):
                self._build(encryption_keys=bad, blind_index_keys=json.dumps({"b1": B1}))
        with self.assertRaises(EncryptionConfigError):
            self._build(encryption_keys=json.dumps({"k1": K1}), encryption_active_key="k9",
                        blind_index_keys=json.dumps({"b1": B1}))

    def test_indexer_preflight_refuses_without_keys(self):
        from app.core.config import settings
        from app.indexer import __main__ as indexer_main
        from app.security import crypto

        crypto.set_keyring(None)
        try:
            with patch.multiple(settings, environment="production", indexer_mode="external",
                                index_metadata_backend="postgres", api_auth_token="t",  # noqa: S106
                                encryption_keys=None, encryption_keys_file=None):
                self.assertEqual(indexer_main._preflight(), 2)
        finally:
            crypto.set_keyring(None)


if __name__ == "__main__":
    unittest.main()
