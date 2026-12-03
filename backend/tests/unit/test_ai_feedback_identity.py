"""submit_ai_feedback attribution + per-identity daily cap, and the
feedback-rejection counters behind the Grafana panels.

The stored identity is server-derived (MCP: request_context identity; REST:
per-user key id or client IP). client_id is a free-text label only. All DB
access goes through an in-process fake — nothing touches Postgres.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch


class _FakeCursor:
    def __init__(self, state):
        self._state = state
        self._last = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._last = " ".join(sql.split())
        self._state["log"].append((self._last, params))

    def fetchone(self):
        if "COUNT(*)" in self._last:
            return {"n": self._state["count"]}
        if self._last.startswith("INSERT INTO ai_feedback"):
            return {"id": 1}
        return None


class _FakeConn:
    def __init__(self, state):
        self._state = state

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor(self._state)

    def commit(self):
        pass


def _rejections(kind, reason):
    from app.core.prom_metrics import FEEDBACK_REJECTED

    return FEEDBACK_REJECTED.labels(kind=kind, reason=reason)._value.get()


class AIFeedbackIdentityTestCase(unittest.TestCase):
    def setUp(self):
        from app.rag.reinforcement import ai_feedback_store

        self.store = ai_feedback_store
        self.state = {"log": [], "count": 0}
        self._patches = [
            patch.object(ai_feedback_store, "_connect", lambda: _FakeConn(self.state)),
            patch.object(ai_feedback_store, "_ensure_schema"),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def _insert(self):
        rows = [(sql, params) for sql, params in self.state["log"] if sql.startswith("INSERT INTO ai_feedback")]
        self.assertEqual(len(rows), 1)
        sql, params = rows[0]
        cols = sql.split("(", 1)[1].split(")", 1)[0]
        # status is a SQL literal ('pending'), not a bound parameter
        names = [c.strip() for c in cols.split(",") if c.strip() != "status"]
        return dict(zip(names, params, strict=True))

    def test_mcp_handler_stores_server_identity_not_client_id(self):
        from app.core.request_context import request_identity
        from app.mcp.tools import graph_read_tools as grt

        token = request_identity.set("mcp-user-7")
        try:
            out = grt.submit_ai_feedback(client_id="someone-else", quality_rating=4)
        finally:
            request_identity.reset(token)
        self.assertEqual(out["status"], "pending")
        row = self._insert()
        self.assertEqual(row["identity"], "mcp-user-7")
        self.assertEqual(row["client_id"], "someone-else", "client_id kept as a label")

    def test_mcp_handler_without_identity_uses_anonymous_bucket(self):
        from app.mcp.tools import graph_read_tools as grt

        grt.submit_ai_feedback(client_id="spoofed-admin")
        self.assertEqual(self._insert()["identity"], "anonymous")

    def test_rest_endpoint_uses_key_id_identity(self):
        from app.api.routers import feedback as fb_router

        req = fb_router.AIFeedbackRequest(client_id="label", quality_rating=3)
        request = SimpleNamespace(state=SimpleNamespace(user={"id": 3}))
        out = fb_router.submit_ai_feedback(req, request)
        self.assertEqual(out["status"], "pending")
        self.assertEqual(self._insert()["identity"], "rest-user-3")

    def test_daily_cap_rejects_without_insert(self):
        self.state["count"] = self.store.AI_FEEDBACK_DAILY_CAP
        before = _rejections("ai_feedback", "rate_limited")
        out = self.store.submit_feedback(
            client_id="x", pr_context=None, tools_called=[], results_used=[],
            results_expected=None, quality_rating=3, improvement_suggestions=None,
            identity="rest-ip-10.0.0.1",
        )
        self.assertEqual(out["status"], "rejected")
        self.assertIn("daily limit", out["reason"])
        self.assertFalse(any(sql.startswith("INSERT") for sql, _ in self.state["log"]))
        self.assertEqual(_rejections("ai_feedback", "rate_limited"), before + 1)
        count_sql = [p for s, p in self.state["log"] if "COUNT(*)" in s]
        self.assertEqual(count_sql, [("rest-ip-10.0.0.1",)], "cap is keyed on identity, not client_id")

    def test_under_cap_is_accepted(self):
        self.state["count"] = self.store.AI_FEEDBACK_DAILY_CAP - 1
        out = self.store.submit_feedback(
            client_id=None, pr_context=None, tools_called=[], results_used=[],
            results_expected=None, quality_rating=None, improvement_suggestions=None,
            identity="mcp-user-1",
        )
        self.assertEqual(out["status"], "pending")


class VoteRejectionMetricTestCase(unittest.TestCase):
    def test_unknown_symbol_vote_is_counted(self):
        from app.rag.reinforcement import feedback_store

        before = _rejections("vote", "unknown_symbol")
        with patch("app.rag.retrieval.graph.graph_index.has_symbol", return_value=False):
            self.assertFalse(feedback_store.is_known_symbol("no::such::sym"))
        self.assertEqual(_rejections("vote", "unknown_symbol"), before + 1)

    def test_pseudo_symbol_vote_is_counted(self):
        from app.rag.reinforcement import feedback_store

        pseudo = "crates::x::" + next(iter(feedback_store.PSEUDO_SYMBOL_NAMES))
        before = _rejections("vote", "pseudo_symbol")
        self.assertEqual(feedback_store.record_feedback("q", pseudo, 0.5, 1, identity="u"), "rejected")
        self.assertEqual(_rejections("vote", "pseudo_symbol"), before + 1)


if __name__ == "__main__":
    unittest.main()
