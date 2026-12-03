"""Per-user key scopes, expiry, rotation, shared-token lists, and the
expiring-soon notification."""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient


def _reset_keys():
    import app.core.client_tokens as ct
    from app.core import audit

    ct._memory_repo = None
    ct._neg_cache.clear()
    audit.reset_memory_log()
    return ct


class ScopeMappingTestCase(unittest.TestCase):
    def test_normalize_scopes(self):
        from app.core.scopes import normalize_scopes

        self.assertEqual(normalize_scopes(None), ["read", "feedback"])
        self.assertEqual(normalize_scopes("index, READ,read"), ["read", "index"])
        self.assertEqual(normalize_scopes(["feedback"]), ["feedback"])
        with self.assertRaises(ValueError):
            normalize_scopes("read,admin")
        with self.assertRaises(ValueError):
            normalize_scopes(" , ")

    def test_rest_scope(self):
        from app.core.scopes import rest_scope

        self.assertEqual(rest_scope("GET", "/api/index/stats"), "read")
        self.assertEqual(rest_scope("GET", "/api/feedback/build/stats"), "read")
        self.assertEqual(rest_scope("POST", "/api/index/query"), "read")
        self.assertEqual(rest_scope("POST", "/api/feedback/ai"), "feedback")
        self.assertEqual(rest_scope("POST", "/api/feedback/simple"), "feedback")
        self.assertEqual(rest_scope("POST", "/api/feedback/build/rollback"), "index")
        self.assertEqual(rest_scope("POST", "/api/index/repository"), "index")
        self.assertEqual(rest_scope("POST", "/api/index/replay"), "index")
        self.assertEqual(rest_scope("DELETE", "/api/graph/whatever"), "index", "unknown mutations fail closed")

    def test_tool_scope_from_annotations(self):
        from app.core.scopes import tool_scope

        self.assertEqual(tool_scope("search_symbols"), "read")
        self.assertEqual(tool_scope("get_blast_radius"), "read")
        self.assertEqual(tool_scope("submit_ai_feedback"), "feedback")
        self.assertEqual(tool_scope("submit_search_feedback"), "feedback")

    def test_has_scope_shared_token_is_full_access(self):
        from app.core.scopes import has_scope

        self.assertTrue(has_scope(None, "index"))
        self.assertFalse(has_scope({"scopes": ["read"]}, "feedback"))
        self.assertTrue(has_scope({"scopes": None}, "feedback"), "legacy rows default to read+feedback")

    def test_shared_token_lists(self):
        from app.core.scopes import match_shared, shared_tokens

        tokens = shared_tokens("old", " new , old,,")
        self.assertEqual(tokens, ["old", "new"])
        self.assertTrue(match_shared("new", tokens))
        self.assertTrue(match_shared("old", tokens))
        self.assertFalse(match_shared("nope", tokens))
        self.assertFalse(match_shared("", tokens))
        self.assertEqual(shared_tokens(None, None), [])


class KeyExpiryAndRotationTestCase(unittest.TestCase):
    def setUp(self):
        self.ct = _reset_keys()

    def test_default_scopes_and_ttl(self):
        with patch("app.core.config.settings.key_default_ttl_days", 90):
            row = self.ct.create_user_key("Ada", "ada@example.com")
        self.assertEqual(row["scopes"], ["read", "feedback"])
        exp = datetime.fromisoformat(row["expires_at"])
        self.assertAlmostEqual((exp - datetime.now(timezone.utc)).total_seconds(), 90 * 86400, delta=60)
        user = self.ct.resolve_user_token(row["token"])
        self.assertEqual(user["scopes"], ["read", "feedback"])
        self.assertEqual(user["expires_at"], row["expires_at"])

    def test_ttl_zero_never_expires(self):
        row = self.ct.create_user_key("Bo", "bo@example.com", scopes="read,index", ttl_days=0)
        self.assertIsNone(row["expires_at"])
        self.assertEqual(row["scopes"], ["read", "index"])
        self.assertFalse(self.ct.list_user_keys()[0]["expired"])

    def test_expired_key_is_rejected(self):
        row = self.ct.create_user_key("Cy", "cy@example.com", ttl_days=5)
        repo = self.ct.get_client_token_repository()
        repo._rows[row["id"]]["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.assertIsNone(self.ct.resolve_user_token(row["token"]))
        self.assertTrue(self.ct.list_user_keys()[0]["expired"])
        # extending brings it back (negative cache cleared as an admin would wait it out)
        self.ct._neg_cache.clear()
        updated = self.ct.set_user_key_expiry(row["id"], 30)
        self.assertFalse(updated["expired"])
        self.assertIsNotNone(self.ct.resolve_user_token(row["token"]))
        self.assertIsNone(self.ct.set_user_key_expiry(9999, 30))

    def test_rotate_invalidates_old_secret_immediately(self):
        row = self.ct.create_user_key("Di", "di@example.com", scopes=["read"], ttl_days=10)
        self.assertIsNotNone(self.ct.resolve_user_token(row["token"]))
        rotated = self.ct.rotate_user_key(row["id"])
        self.assertNotEqual(rotated["token"], row["token"])
        self.assertIsNone(self.ct.resolve_user_token(row["token"]), "old secret must stop at once")
        user = self.ct.resolve_user_token(rotated["token"])
        self.assertEqual(user["id"], row["id"])
        self.assertEqual(user["scopes"], ["read"], "scopes survive rotation")
        self.assertEqual(rotated["expires_at"], row["expires_at"], "expiry kept unless ttl_days is given")
        self.assertIsNotNone(self.ct.list_user_keys()[0]["rotated_at"])
        again = self.ct.rotate_user_key(row["id"], ttl_days=0)
        self.assertIsNone(again["expires_at"])
        # revoked keys cannot be rotated back to life
        self.ct.revoke_user_key(row["id"])
        self.assertIsNone(self.ct.rotate_user_key(row["id"]))

    def test_expiring_within(self):
        soon = self.ct.create_user_key("Ed", "ed@example.com", ttl_days=3)
        self.ct.create_user_key("Flo", "flo@example.com", ttl_days=30)
        self.ct.create_user_key("Gus", "gus@example.com", ttl_days=0)
        revoked = self.ct.create_user_key("Hal", "hal@example.com", ttl_days=2)
        self.ct.revoke_user_key(revoked["id"])
        ids = [k["id"] for k in self.ct.keys_expiring_within(7)]
        self.assertEqual(ids, [soon["id"]])

    def test_expiring_notification_lists_keys(self):
        from app.core import notifications

        self.ct.create_user_key("Ivy", "ivy@example.com", ttl_days=1)
        sent = []
        with patch.object(notifications, "send_email", lambda subject, body_html: sent.append((subject, body_html))):
            self.assertEqual(notifications.notify_expiring_keys(7), 1)
        self.assertIn("1 user key(s) expire within 7 days", sent[0][0])
        self.assertIn("ivy@example.com", sent[0][1])
        self.ct._memory_repo = None
        with patch.object(notifications, "send_email", lambda *a, **k: self.fail("no email when nothing expires")):
            self.assertEqual(notifications.notify_expiring_keys(7), 0)


class AdminKeyEndpointsTestCase(unittest.TestCase):
    def setUp(self):
        self.ct = _reset_keys()
        from app.api.routers import admin

        self.admin = admin

    def _req(self, token="sekret", ip="10.9.0.1"):  # noqa: S107
        from starlette.requests import Request

        return Request({"type": "http", "method": "POST", "path": "/api/admin/users",
                        "headers": [(b"authorization", f"Bearer {token}".encode())], "client": (ip, 5555)})

    def test_create_with_scopes_ttl_and_validation(self):
        with patch("app.core.config.settings.admin_panel_token", "sekret"):
            out = self.admin.create_user_key(self._req(), user_name="A", user_email="a@b.co",
                                             scopes="read,index", ttl_days=0)
            self.assertEqual(out["scopes"], ["read", "index"])
            self.assertIsNone(out["expires_at"])
            for bad in ({"scopes": "read,admin"}, {"ttl_days": -1}, {"ttl_days": 100000}):
                with self.assertRaises(Exception) as ctx:
                    self.admin.create_user_key(self._req(), user_name="A", user_email="a@b.co", **bad)
                self.assertEqual(getattr(ctx.exception, "status_code", None), 422, bad)
            listing = self.admin.list_user_keys(self._req())["users"][0]
            for field in ("scopes", "expires_at", "last_used_at", "expired"):
                self.assertIn(field, listing)

    def test_expiry_and_rotate_endpoints(self):
        with patch("app.core.config.settings.admin_panel_token", "sekret"):
            created = self.admin.create_user_key(self._req(), user_name="B", user_email="b@b.co", ttl_days=5)
            ext = self.admin.set_user_key_expiry(self._req(), created["id"], days=60)
            self.assertGreater(ext["expires_at"], created["expires_at"])
            never = self.admin.set_user_key_expiry(self._req(), created["id"], days=0)
            self.assertIsNone(never["expires_at"])
            rot = self.admin.rotate_user_key(self._req(), created["id"])
            self.assertTrue(rot["rotated"])
            self.assertIsNone(self.ct.resolve_user_token(created["token"]))
            self.assertIsNotNone(self.ct.resolve_user_token(rot["token"]))
            for call in (lambda: self.admin.set_user_key_expiry(self._req(), 999, days=5),
                         lambda: self.admin.rotate_user_key(self._req(), 999)):
                with self.assertRaises(Exception) as ctx:
                    call()
                self.assertEqual(getattr(ctx.exception, "status_code", None), 404)


class McpScopeEnforcementTestCase(unittest.TestCase):
    def setUp(self):
        self.ct = _reset_keys()

    def _client(self):
        from app.mcp.readonly_server import readonly_mcp_server

        return TestClient(readonly_mcp_server)

    def _call(self, client, token, tool, arguments):
        body = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        return client.post("/mcp", json=body, headers={"authorization": f"Bearer {token}"})

    def _patches(self, **settings):
        from app.mcp.readonly_server import BearerTokenAuthMiddleware

        values = {"mcp_auth_token": "tok", "mcp_auth_tokens": None, **settings}
        return [patch(f"app.core.config.settings.{k}", v) for k, v in values.items()] + [
            patch.object(BearerTokenAuthMiddleware, "_current_bucket_shape", lambda self: (1000, 100.0)),
            patch.object(BearerTokenAuthMiddleware, "_notify_new_client_if_needed", lambda *a: None),
            patch("app.mcp.readonly_server._track_tool_usage", lambda *a, **k: None),
        ]

    def _run(self, patches, fn):
        for p in patches:
            p.start()
        try:
            return fn()
        finally:
            for p in reversed(patches):
                p.stop()

    def test_read_only_key_cannot_submit_feedback(self):
        key = self.ct.create_user_key("R", "r@example.com", scopes="read")

        def go():
            client = self._client()
            denied = self._call(client, key["token"], "submit_search_feedback", {"query_text": "x", "feedback": 1})
            self.assertEqual(denied.status_code, 200)
            err = denied.json()["error"]
            self.assertEqual(err["code"], -32004)
            self.assertIn("feedback", err["message"])
            allowed = self._call(client, key["token"], "get_graph_stats", {})
            self.assertNotIn("error", allowed.json())
        self._run(self._patches(), go)

    def test_feedback_only_key_cannot_read(self):
        key = self.ct.create_user_key("F", "f@example.com", scopes="feedback")

        def go():
            err = self._call(self._client(), key["token"], "get_graph_stats", {}).json()["error"]
            self.assertEqual(err["code"], -32004)
            self.assertIn("'read'", err["message"])
        self._run(self._patches(), go)

    def test_shared_tokens_list_and_full_access(self):
        def go():
            client = self._client()
            for tok in ("tok", "next-tok"):
                r = self._call(client, tok, "get_graph_stats", {})
                self.assertEqual(r.status_code, 200, tok)
                self.assertNotIn("error", r.json())
            self.assertEqual(self._call(client, "wrong-token-123", "get_graph_stats", {}).status_code, 401)
        self._run(self._patches(mcp_auth_tokens="next-tok"), go)

    def test_expired_key_unauthorized(self):
        key = self.ct.create_user_key("X", "x@example.com", ttl_days=1)
        self.ct.get_client_token_repository()._rows[key["id"]]["expires_at"] = "2000-01-01T00:00:00+00:00"

        def go():
            self.assertEqual(self._call(self._client(), key["token"], "get_graph_stats", {}).status_code, 401)
        self._run(self._patches(), go)


class RestScopeEnforcementTestCase(unittest.TestCase):
    def setUp(self):
        self.ct = _reset_keys()

    def test_rest_scopes_and_token_list(self):
        from app.main import app

        client = TestClient(app)
        read_key = self.ct.create_user_key("R", "r@example.com", scopes="read")
        with patch("app.core.config.settings.api_auth_token", "api-old"), \
             patch("app.core.config.settings.api_auth_tokens", "api-new"):
            hdr = {"Authorization": f"Bearer {read_key['token']}"}
            self.assertEqual(client.post("/api/index/replay", headers=hdr).status_code, 403)
            self.assertEqual(client.post("/api/feedback/simple", json={}, headers=hdr).status_code, 403)
            self.assertNotIn(client.get("/api/index/stats", headers=hdr).status_code, (401, 403))
            for tok in ("api-old", "api-new"):
                r = client.get("/api/index/stats", headers={"Authorization": f"Bearer {tok}"})
                self.assertNotIn(r.status_code, (401, 403), tok)
            self.assertEqual(client.get("/api/index/stats", headers={"Authorization": "Bearer nope-nope"}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
