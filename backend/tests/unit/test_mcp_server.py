"""Read-only MCP server (port 8002): hardening, JSON-RPC shape, rate limiting.

Split from the former test_rag_and_mcp.py — TestCase classes moved wholesale."""

import json
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient


class TokenBucketTestCase(unittest.TestCase):
    def test_no_boundary_burst(self):
        """The fixed-window exploit: 60 calls at second 59 + 59 more at
        second 61 must NOT all pass — the bucket refills continuously."""
        from app.core.token_bucket import TokenBucket
        b = TokenBucket(capacity=60, refill_per_sec=1.0)
        # first burst of 60 drains the bucket
        allowed_first = [b.take()[0] for _ in range(60)]
        self.assertTrue(all(allowed_first))
        # 2 seconds later only ~2 tokens have refilled
        b.updated -= 2.0  # simulate elapsed time
        allowed, retry = b.take()
        self.assertTrue(allowed)          # 1st refilled token
        allowed, retry = b.take()
        self.assertTrue(allowed)          # 2nd refilled token
        denied, retry = b.take()
        self.assertFalse(denied)          # 3rd within ~2s -> denied
        self.assertGreaterEqual(retry, 1.0)

    def test_sustained_rate(self):
        from app.core.token_bucket import TokenBucket
        b = TokenBucket(capacity=5, refill_per_sec=10.0)
        # instant burst = capacity only
        results = [b.take()[0] for _ in range(10)]
        self.assertEqual(sum(results), 5)
        # consuming slower than refill always passes: 10 calls, 0.5s apart
        passed = 0
        for _ in range(10):
            b.updated -= 0.5  # 5 tokens refill between calls
            passed += b.take()[0]
        self.assertEqual(passed, 10)

    def test_registry_creates_and_reuses(self):
        from app.core import token_bucket as tb
        ok1, _ = tb.take_tokens("k", 10, 1.0, n=10)
        ok2, _ = tb.take_tokens("k", 10, 1.0, n=1)
        self.assertTrue(ok1)
        self.assertFalse(ok2, "bucket must persist across take_tokens calls")


class ReviewFixesTestCase_2(unittest.TestCase):
    """Regression pins for the static-review findings: XFF trust, JSON-RPC
    shape errors, notification handling, Cypher depth, path containment."""

    def test_xff_spoof_ignored_from_untrusted_peer(self):
        from app.mcp.readonly_server import _client_key
        from starlette.requests import Request

        def make(xff: str | None, peer: str) -> Request:
            scope = {
                "type": "http", "method": "GET", "path": "/mcp",
                "headers": [],
                "client": (peer, 12345),
            }
            if xff is not None:
                scope["headers"] = [(b"x-forwarded-for", xff.encode())]
            return Request(scope)

        # LAN peer (10.x) sending a spoofed XFF must NOT become the key —
        # that was the brute-force lockout bypass.
        self.assertEqual(_client_key(make("1.2.3.4", "198.51.100.9")), "198.51.100.9")
        # Funnel/docker-gateway peer (default bridge gateway) is a trusted proxy — XFF honored.
        self.assertEqual(_client_key(make("1.2.3.4", "172.17.0.1")), "1.2.3.4")
        # Any other docker-range peer is NOT trusted by default.
        self.assertEqual(_client_key(make("1.2.3.4", "172.18.0.5")), "172.18.0.5")
        # No XFF anywhere falls back to socket peer.
        self.assertEqual(_client_key(make(None, "198.51.100.9")), "198.51.100.9")

    def test_mcp_batch_and_scalar_bodies_are_invalid_request(self):
        from starlette.requests import Request

        from app.mcp.readonly_server import _handle_mcp

        async def run(body):
            async def receive():
                return {"type": "http.request", "body": body, "more_body": False}
            req = Request({"type": "http", "method": "POST", "path": "/mcp", "headers": []}, receive)
            return await _handle_mcp(req)

        import asyncio
        for raw in (b'[{"jsonrpc": "2.0", "method": "ping"}]', b'"just a string"', b'42'):
            resp = asyncio.run(run(raw))
            self.assertEqual(resp.status_code, 400, f"body {raw!r} must be -32600")
            self.assertEqual(json.loads(resp.body)["error"]["code"], -32600)

    def test_mcp_notification_gets_no_response(self):
        from starlette.requests import Request

        from app.mcp.readonly_server import _handle_mcp

        async def run(body):
            async def receive():
                return {"type": "http.request", "body": body, "more_body": False}
            req = Request({"type": "http", "method": "POST", "path": "/mcp", "headers": []}, receive)
            return await _handle_mcp(req)

        import asyncio
        resp = asyncio.run(run(b'{"jsonrpc": "2.0", "method": "notifications/initialized"}'))
        self.assertEqual(resp.status_code, 202, "notifications must get no JSON-RPC response")

    def test_get_neighbors_clamps_depth(self):
        from app.rag.retrieval.graph import GraphIndexProxy

        class Recorder:
            def __init__(self):
                self.seen = []
            def get_neighbors(self, symbol_id, depth=1):
                self.seen.append(depth)
                return type("N", (), {"upstream": [], "downstream": [], "uses": [], "used_by": []})()
            def get_blast_radius(self, symbol_id):
                return self.get_neighbors(symbol_id)

        gi = GraphIndexProxy.__new__(GraphIndexProxy)
        rec = Recorder()
        gi._active = lambda: rec
        gi.get_neighbors("x", depth="5; MATCH (n) DETACH DELETE n")
        self.assertEqual(rec.seen[-1], 1, "hostile depth must fail safe to 1, never reach Cypher")
        gi.get_neighbors("x", depth="3")
        self.assertEqual(rec.seen[-1], 3, "numeric strings must still work")
        gi.get_neighbors("x", depth=99)
        self.assertEqual(rec.seen[-1], 5, "depth > 5 must clamp to 5")
        gi.get_neighbors("x", depth=0)
        self.assertEqual(rec.seen[-1], 1, "depth < 1 must clamp to 1")

    def test_assertion_read_rejects_root_escape(self):
        import tempfile
        from pathlib import Path

        from app.mcp.tools.graph_read_tools import _extract_assertions

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            outside = root.parent / "outside_secret.rs"
            outside.write_text("assert!(false);\n")
            try:
                with patch("app.core.config.settings.codebase_root_path", temp_dir):
                    out = _extract_assertions({
                        "symbol_id": "x::f",
                        "file_path": f"../{outside.name}",
                        "start_line": 1,
                        "end_line": 1,
                    })
                self.assertEqual(out, [], "root-escaping path must read nothing")
            finally:
                outside.unlink(missing_ok=True)

    def test_body_size_limit_covers_chunked(self):
        import asyncio

        from app.core.rate_limit import BodySizeLimitMiddleware, _MAX_BODY_BYTES


        async def inner(scope, receive, send):
            body = b""
            while True:
                msg = await receive()
                body += msg.get("body", b"")
                if not msg.get("more_body"):
                    break
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": str(len(body)).encode()})

        async def run(chunks):
            out = []

            async def send(message):
                out.append(message)

            async def receive():
                if chunks:
                    body, more = chunks.pop(0)
                    return {"type": "http.request", "body": body, "more_body": more}
                return {"type": "http.request", "body": b"", "more_body": False}

            mw = BodySizeLimitMiddleware(inner)
            await mw({"type": "http", "method": "POST", "path": "/api/x"}, receive, send)
            return out

        # chunked stream crossing the cap -> 413 even without Content-Length
        big = b"x" * (_MAX_BODY_BYTES + 1)
        out = asyncio.run(run([(big[: _MAX_BODY_BYTES // 2], True), (big[_MAX_BODY_BYTES // 2 :], True)]))
        start = next(m for m in out if m["type"] == "http.response.start")
        self.assertEqual(start["status"], 413, "chunked bodies must hit the 10MB cap")

        # small body passes through untouched
        out = asyncio.run(run([(b"ok", True)]))
        start = next(m for m in out if m["type"] == "http.response.start")
        self.assertEqual(start["status"], 200)


class McpServerHardeningTestCase(unittest.TestCase):
    """Port-8002 hardening: shared trusted-proxy identity, GET /mcp 405,
    body-size cap, runtime rate-limit message, directory/registry parity."""

    def _mcp_client(self):
        from app.mcp.readonly_server import readonly_mcp_server

        return TestClient(readonly_mcp_server)

    def test_trusted_proxy_helper(self):
        from starlette.requests import Request

        from app.core import client_ip as cip
        from app.core.config import Settings

        def make(xff, peer):
            headers = [(b"x-forwarded-for", xff.encode())] if xff is not None else []
            return Request({"type": "http", "method": "GET", "path": "/", "headers": headers,
                            "client": (peer, 1)})

        # default trusts loopback + docker0 gateway only — not all of 172.16/12
        default = Settings.model_fields["trusted_proxy_cidrs"].default_factory()
        with patch("app.core.config.settings.trusted_proxy_cidrs", default):
            self.assertTrue(cip.is_trusted_proxy("127.0.0.1"))
            self.assertTrue(cip.is_trusted_proxy("172.17.0.1"))
            self.assertFalse(cip.is_trusted_proxy("172.18.0.5"), "other bridge containers must not be trusted")
            self.assertFalse(cip.is_trusted_proxy("testclient"), "non-IP peers are never trusted")
            self.assertEqual(cip.client_ip(make("203.0.113.7, 10.0.0.1", "172.17.0.1")), "203.0.113.7")
            self.assertEqual(cip.client_ip(make("203.0.113.7", "172.18.0.5")), "172.18.0.5")
            self.assertEqual(cip.client_ip(make(None, "172.17.0.1")), "172.17.0.1")
        with patch("app.core.config.settings.trusted_proxy_cidrs", ["10.0.0.0/8", "not-a-cidr"]):
            self.assertTrue(cip.is_trusted_proxy("10.1.2.3"), "bad CIDR entries are skipped, not fatal")
            self.assertFalse(cip.is_trusted_proxy("127.0.0.1"))

    def test_get_mcp_is_405(self):
        with patch("app.core.config.settings.mcp_auth_token", None), \
             patch("app.core.config.settings.environment", "local"):
            r = self._mcp_client().get("/mcp")
        self.assertEqual(r.status_code, 405)
        self.assertIn("POST", r.headers.get("allow", ""))

    def test_mcp_body_size_limit(self):
        with patch("app.core.config.settings.mcp_auth_token", None), \
             patch("app.core.config.settings.environment", "local"), \
             patch("app.core.rate_limit._MAX_BODY_BYTES", 1024):
            client = self._mcp_client()
            big = client.post("/mcp", content=b"x" * 4096, headers={"content-type": "application/json"})
            self.assertEqual(big.status_code, 413)
            ok = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            self.assertEqual(ok.status_code, 200)

    def test_rate_limit_message_reports_runtime_shape(self):
        from app.core import token_bucket
        from app.mcp.readonly_server import BearerTokenAuthMiddleware

        token_bucket._REGISTRY.pop("mcp:mcp-ip-testclient", None)
        try:
            with patch("app.core.config.settings.mcp_auth_token", "tok"), \
                 patch.object(BearerTokenAuthMiddleware, "_current_bucket_shape", lambda self: (1, 0.5)), \
                 patch.object(BearerTokenAuthMiddleware, "_notify_new_client_if_needed", lambda *a: None):
                client = self._mcp_client()
                hdrs = {"authorization": "Bearer tok"}
                body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
                self.assertEqual(client.post("/mcp", json=body, headers=hdrs).status_code, 200)
                r = client.post("/mcp", json=body, headers=hdrs)
            self.assertEqual(r.status_code, 429)
            msg = r.json()["error"]["message"]
            self.assertIn("burst capacity 1 calls", msg)
            self.assertIn("sustained 30/min", msg)
        finally:
            token_bucket._REGISTRY.pop("mcp:mcp-ip-testclient", None)

    def test_directory_lists_every_registered_tool(self):
        from app.mcp.readonly_server import _TOOLS

        with patch("app.core.config.settings.mcp_auth_token", None), \
             patch("app.core.config.settings.environment", "local"):
            r = self._mcp_client().get("/")
        self.assertEqual(r.status_code, 200)
        tools = {t["name"]: t for t in r.json()["tools"]}
        self.assertEqual(set(tools), set(_TOOLS))
        self.assertEqual(len(tools), 31)
        for name, spec in _TOOLS.items():
            self.assertEqual(set(tools[name]["arguments"]), set(spec["schema"].get("properties", {})),
                             f"{name}: directory arguments drifted from the schema")
            self.assertTrue(tools[name]["description"], f"{name}: empty description")
        # the drift that motivated this: these are optional in the schema
        self.assertIn("optional", tools["submit_search_feedback"]["arguments"]["symbol_id"])
        self.assertIn("required", tools["submit_search_feedback"]["arguments"]["query_text"])

    def test_usage_tracking_reads_diff_text_and_skips_non_str(self):
        from app.mcp import readonly_server as rs

        class FakeRedis:
            def __init__(self):
                self.hashes = {}

            def incr(self, *a):
                pass

            def expire(self, *a):
                pass

            def hincrby(self, key, field, n):
                self.hashes.setdefault(key, {})[field] = n

        fake = FakeRedis()
        with patch.object(rs, "_redis", lambda: fake):
            rs._track_tool_usage("analyze_pr_diff", {"diff_text": "diff --git a/x b/x"})
            rs._track_tool_usage("search_symbols", {"query": ["not", "a", "str"]})
        fields = [f for h in fake.hashes.values() for f in h]
        self.assertIn("analyze_pr_diff: diff --git a/x b/x", fields)
        self.assertFalse(any(f.startswith("search_symbols") for f in fields))


class McpToolSurfaceTestCase(unittest.TestCase):
    """Schema 1.4.0 surface: tools/list title/annotations/outputSchema,
    structuredContent, -32602 argument validation, protocol negotiation, and
    the consolidated `search` / `blast_radius` tools dispatching to the
    per-mode tools that stay registered as aliases."""

    def setUp(self) -> None:
        from app.rag.retrieval.graph import graph_index

        graph_index.reset()
        graph_index.upsert_symbol("crates::x::pay", calls=["crates::x::charge"],
                                  metadata={"kind": "fn", "file_path": "crates/x.rs"})
        graph_index.upsert_symbol("crates::x::charge", metadata={"kind": "fn", "file_path": "crates/x.rs"})
        graph_index.upsert_symbol("crates::y::checkout", calls=["crates::x::pay"],
                                  metadata={"kind": "fn", "file_path": "crates/y.rs"})
        self._patches = [
            patch("app.core.config.settings.mcp_auth_token", None),
            patch("app.core.config.settings.environment", "local"),
            patch("app.mcp.readonly_server._track_tool_usage", lambda *a, **k: None),
        ]
        for p in self._patches:
            p.start()
        from app.mcp.readonly_server import readonly_mcp_server

        self.client = TestClient(readonly_mcp_server)

    def tearDown(self) -> None:
        for p in self._patches:
            p.stop()

    def _rpc(self, method, params=None):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        r = self.client.post("/mcp", json=body)
        self.assertEqual(r.status_code, 200)
        return r.json()

    def test_tools_list_titles_annotations_output_schemas(self):
        from app.mcp.readonly_server import TOOL_SCHEMA_VERSION, _TOOLS
        from app.mcp.tools_doc import MUTATING_TOOLS

        out = self._rpc("tools/list")["result"]
        self.assertEqual(out["schemaVersion"], TOOL_SCHEMA_VERSION)
        self.assertEqual(TOOL_SCHEMA_VERSION, "1.5.0")
        tools = {t["name"]: t for t in out["tools"]}
        self.assertEqual(set(tools), set(_TOOLS))
        for name, tool in tools.items():
            self.assertTrue(tool["title"], f"{name}: missing title")
            self.assertIs(tool["inputSchema"]["additionalProperties"], False)
            ann = tool["annotations"]
            self.assertIs(ann["openWorldHint"], False)
            if name in MUTATING_TOOLS:
                self.assertIs(ann["readOnlyHint"], False, name)
                self.assertIs(ann["destructiveHint"], False, name)
            else:
                self.assertIs(ann["readOnlyHint"], True, name)
                self.assertIs(ann["idempotentHint"], True, name)
        for name in ("get_blast_radius", "search_symbols", "semantic_search", "get_index_meta"):
            self.assertEqual(tools[name]["outputSchema"]["type"], "object", name)
        self.assertNotIn("outputSchema", tools["get_graph_stats"])
        # the registry's own schema is not mutated by the advertised copy
        self.assertNotIn("additionalProperties", _TOOLS["get_blast_radius"]["schema"])

    def test_structured_content_mirrors_text(self):
        res = self._rpc("tools/call", {"name": "get_blast_radius",
                                       "arguments": {"symbol_id": "crates::x::pay"}})["result"]
        self.assertFalse(res["isError"])
        text = json.loads(res["content"][0]["text"])
        self.assertEqual(res["structuredContent"], text)
        self.assertEqual(text["upstream"], ["crates::y::checkout"])
        search = self._rpc("tools/call", {"name": "search_symbols", "arguments": {"query": "pay"}})["result"]
        self.assertEqual(search["structuredContent"], json.loads(search["content"][0]["text"]))
        stats = self._rpc("tools/call", {"name": "get_graph_stats", "arguments": {}})["result"]
        self.assertNotIn("structuredContent", stats, "no outputSchema → text content only")

    def test_invalid_arguments_are_32602(self):
        unknown = self._rpc("tools/call", {"name": "get_blast_radius",
                                           "arguments": {"symbol_id": "crates::x::pay", "bogus": 1}})
        self.assertEqual(unknown["error"]["code"], -32602)
        self.assertIn("bogus", unknown["error"]["message"])
        missing = self._rpc("tools/call", {"name": "get_blast_radius", "arguments": {}})
        self.assertEqual(missing["error"]["code"], -32602)
        self.assertIn("symbol_id", missing["error"]["message"])
        # schema-optional arg the handler has no default for is filled from the schema default
        ok = self._rpc("tools/call", {"name": "find_field_access", "arguments": {"field": "amount"}})
        self.assertFalse(ok["result"]["isError"])

    def test_protocol_negotiation(self):
        pv = self._rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]["protocolVersion"]
        self.assertEqual(pv, "2025-06-18")
        old = self._rpc("initialize", {"protocolVersion": "2024-11-05"})["result"]["protocolVersion"]
        self.assertEqual(old, "2024-11-05")
        unknown = self._rpc("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"]
        self.assertEqual(unknown, "2025-06-18", "unsupported client version → our latest")

    def test_consolidated_search_matches_aliases(self):
        from app.mcp.tools import search as search_mod

        self.assertEqual(search_mod.search(query="pay"), search_mod.search_symbols("pay"))
        self.assertEqual(search_mod.search(query="pay", mode="fuzzy"), search_mod.search_symbols_enhanced("pay"))
        self.assertEqual(search_mod.search(mode="batch", queries=["pay", "charge"]),
                         search_mod.search_symbols_batch(["pay", "charge"]))
        self.assertEqual(search_mod.search(query="pay", mode="batch"), search_mod.search_symbols_batch(["pay"]))
        # patch in the DEFINING module — a patch on the graph_read_tools shim would not reach the dispatcher
        with patch("app.mcp.tools.search.semantic_search", lambda q, limit=10: {"q": q, "limit": limit}):
            self.assertEqual(search_mod.search(query="payment flow", mode="semantic", limit=3),
                             {"q": "payment flow", "limit": 3})
        self.assertIn("error", search_mod.search(query="pay", mode="nope"))
        self.assertIn("error", search_mod.search(query="pay", queries=["x"]))

    def test_consolidated_blast_radius_matches_aliases(self):
        from app.mcp.tools import blast_radius as br

        self.assertEqual(br.blast_radius(symbol_id="crates::x::pay"), br.get_blast_radius("crates::x::pay"))
        self.assertEqual(br.blast_radius(symbol_id="crates::x::pay", summary_only=True),
                         br.get_blast_radius("crates::x::pay", summary_only=True))
        self.assertEqual(br.blast_radius(symbol_id="crates::x::pay", detailed=True),
                         br.get_blast_radius_detailed("crates::x::pay"))
        ids = ["crates::x::pay", "crates::y::checkout"]
        self.assertEqual(br.blast_radius(symbol_ids=ids), br.batch_blast_radius(ids))
        self.assertIn("error", br.blast_radius())
        self.assertIn("error", br.blast_radius(symbol_id="crates::x::pay", symbol_ids=ids))
        self.assertIn("error", br.blast_radius(symbol_ids=ids, detailed=True))
        self.assertIn("error", br.blast_radius(symbol_id="crates::x::pay", detailed=True, summary_only=True))

    def test_consolidated_tools_over_jsonrpc(self):
        res = self._rpc("tools/call", {"name": "search", "arguments": {"query": "pay", "mode": "name"}})["result"]
        self.assertFalse(res["isError"])
        self.assertGreaterEqual(json.loads(res["content"][0]["text"])["matches"], 1)
        res = self._rpc("tools/call", {"name": "blast_radius",
                                       "arguments": {"symbol_ids": ["crates::x::pay"]}})["result"]
        self.assertFalse(res["isError"])

    def test_shim_reexports_every_family_name(self):
        """graph_read_tools stays importable as the pre-split module."""
        import ast
        from pathlib import Path

        from app.mcp.tools import graph_read_tools as grt

        pkg = Path(grt.__file__).parent
        for mod in ("_common", "search", "content", "blast_radius", "quality", "pr", "meta", "feedback", "decision"):
            tree = ast.parse((pkg / f"{mod}.py").read_text())
            names = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
            for name in names:
                self.assertTrue(hasattr(grt, name), f"graph_read_tools lost {mod}.{name}")
