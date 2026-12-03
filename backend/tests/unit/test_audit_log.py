"""Tamper-evident audit log: hash chain, verification, encryption of
details, admin endpoints, and the record() hooks."""

import json
import unittest
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import patch


def _fresh():
    from app.core import audit

    audit.reset_memory_log()
    audit._auth_fail_state.clear()
    return audit


def _count(action: str) -> float:
    from app.core.audit import AUDIT_EVENTS

    return AUDIT_EVENTS.labels(action=action)._value.get()


class ChainTestCase(unittest.TestCase):
    def setUp(self):
        self.audit = _fresh()

    def test_chain_links_and_verifies(self):
        a = self.audit.record("t.one", "x", {"n": 1}, actor="tester")
        b = self.audit.record("t.two", "y", {"n": 2})
        self.assertEqual(a["prev_hash"], self.audit.GENESIS_HASH)
        self.assertEqual(b["prev_hash"], a["hash"])
        self.assertEqual(b["actor"], "system")
        self.assertEqual(a["hash"], self.audit.chain_hash(a["prev_hash"], a))
        out = self.audit.verify_chain()
        self.assertEqual(out, {"ok": True, "checked": 2, "first_broken": None, "head_hash": b["hash"]})

    def test_modified_row_detected(self):
        for i in range(3):
            self.audit.record("t.x", str(i), {"i": i})
        rows = self.audit.get_audit_log()._rows
        rows[1]["details"] = {"i": 999}
        out = self.audit.verify_chain()
        self.assertFalse(out["ok"])
        self.assertEqual(out["first_broken"]["id"], 2)
        self.assertIn("modified", out["first_broken"]["reason"])

    def test_deleted_row_detected(self):
        for i in range(3):
            self.audit.record("t.x", str(i), {})
        del self.audit.get_audit_log()._rows[1]
        out = self.audit.verify_chain()
        self.assertFalse(out["ok"])
        self.assertEqual(out["first_broken"]["id"], 3)
        self.assertIn("prev_hash", out["first_broken"]["reason"])

    def test_list_paging(self):
        for i in range(5):
            self.audit.record("t.page", str(i), {})
        page = self.audit.list_events(limit=2)
        self.assertEqual([e["id"] for e in page], [5, 4])
        self.assertEqual([e["id"] for e in self.audit.list_events(limit=2, before=4)], [3, 2])

    def test_record_never_raises_and_counts(self):
        before = _count("t.metric")
        self.audit.record("t.metric")
        self.assertEqual(_count("t.metric"), before + 1)
        from app.core.audit import AUDIT_WRITE_FAILURES

        fails = AUDIT_WRITE_FAILURES._value.get()
        with patch.object(self.audit, "get_audit_log", side_effect=RuntimeError("db down")):
            self.assertIsNone(self.audit.record("t.metric"))
        self.assertEqual(AUDIT_WRITE_FAILURES._value.get(), fails + 1)

    def test_admin_auth_failures_are_summarized(self):
        self.audit.record_admin_auth_failure("10.1.1.1", "/api/admin/users")
        for _ in range(5):
            self.assertIsNone(self.audit.record_admin_auth_failure("10.1.1.1"))
        self.audit.record_admin_auth_failure("10.1.1.2")
        events = [e for e in self.audit.list_events() if e["action"] == "admin.auth_failure"]
        self.assertEqual(len(events), 2, "one entry per IP per window")
        # after the window the next entry carries the folded count
        ip_state = self.audit._auth_fail_state["10.1.1.1"]
        self.audit._auth_fail_state["10.1.1.1"] = (ip_state[0] - 10_000, ip_state[1])
        row = self.audit.record_admin_auth_failure("10.1.1.1")
        self.assertEqual(row["details"]["suppressed_since_last_entry"], 5)


class _FakePg:
    """Just enough of psycopg for PostgresAuditLog's SQL."""

    def __init__(self):
        self.rows: list[dict] = []
        self.seq = 0
        self.locks = 0

    @contextmanager
    def transaction(self):
        yield

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor(self)


class _FakeCursor:
    def __init__(self, db):
        self.db = db
        self._result = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        db = self.db
        if "pg_advisory_xact_lock" in sql:
            db.locks += 1
            self._result = [{}]
        elif "SELECT hash FROM audit_log" in sql:
            self._result = [{"hash": db.rows[-1]["hash"]}] if db.rows else []
        elif "nextval" in sql:
            db.seq += 1
            self._result = [{"id": db.seq}]
        elif sql.strip().startswith("INSERT INTO audit_log"):
            id_, at, actor, action, target, details, prev, hsh = params
            db.rows.append({"id": id_, "at": at, "actor": actor, "action": action, "target": target,
                            "details": json.loads(details), "prev_hash": prev, "hash": hsh})
        elif "id < %s" in sql:
            before, _, limit = params
            rows = [dict(r) for r in reversed(db.rows) if before is None or r["id"] < before]
            self._result = rows[:limit]
        elif "id > %s" in sql:
            after, limit = params
            self._result = [dict(r) for r in db.rows if r["id"] > after][:limit]
        else:
            self._result = []

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return list(self._result)


class PostgresAuditLogTestCase(unittest.TestCase):
    def setUp(self):
        from app.core.audit import PostgresAuditLog
        from app.security import crypto
        from tests.unit.test_crypto_core import make_keyring

        self.make_keyring = make_keyring
        self.crypto = crypto
        crypto.set_keyring(make_keyring(active="k1"))
        self.db = _FakePg()
        self.log = PostgresAuditLog("postgresql://invalid.invalid/none")
        self.log._schema_ready = True
        self.log._connect = lambda: self.db

    def tearDown(self):
        self.crypto.set_keyring(None)

    def test_details_encrypted_and_chain_survives_rotation(self):
        self.log.append("admin@1.2.3.4", "user_key.create", "user_key:1", {"user_email": "a@b.co"})
        self.log.append("system", "index_job.enqueue", "job:1", {"kind": "replay"})
        self.assertEqual(self.db.locks, 2, "every append takes the advisory lock")
        stored = self.db.rows[0]["details"]
        self.assertIn("enc", stored)
        self.assertNotIn("a@b.co", json.dumps(stored))
        self.assertTrue(self.log.verify()["ok"])
        listed = self.log.list(10, None)
        self.assertEqual(listed[1]["details"], {"user_email": "a@b.co"})
        # rotation re-encrypts details under k2 — hash is over plaintext, chain intact
        self.crypto.set_keyring(self.make_keyring(active="k2"))
        for row in self.db.rows:
            plain = self.crypto.decrypt_json(row["details"], "audit_log.details")
            row["details"] = self.crypto.encrypt_json(plain, "audit_log.details")
        self.assertTrue(self.db.rows[0]["details"]["enc"].startswith("enc:v1:k2:"))
        self.assertTrue(self.log.verify()["ok"])

    def test_tampered_ciphertext_or_field_detected(self):
        self.log.append("a", "x.one", "", {"v": 1})
        self.log.append("a", "x.two", "", {"v": 2})
        self.db.rows[1]["action"] = "x.edited"
        out = self.log.verify()
        self.assertFalse(out["ok"])
        self.assertEqual(out["first_broken"]["id"], 2)
        self.db.rows[1]["action"] = "x.two"
        moved = self.db.rows[1]["details"]
        self.db.rows[0]["details"] = moved  # swap a ciphertext between rows
        out = self.log.verify()
        self.assertFalse(out["ok"])
        self.assertEqual(out["first_broken"]["id"], 1)

    def test_timestamp_roundtrip_is_canonical(self):
        row = self.log.append("a", "x", "", {})
        self.assertIsInstance(self.db.rows[0]["at"], datetime)
        self.assertEqual(row["at"], self.db.rows[0]["at"].isoformat())


class AuditHooksTestCase(unittest.TestCase):
    def setUp(self):
        import app.core.client_tokens as ct

        self.audit = _fresh()
        ct._memory_repo = None
        ct._neg_cache.clear()

    def _req(self, token="sekret", ip="10.8.0.1"):  # noqa: S107
        from starlette.requests import Request

        return Request({"type": "http", "method": "POST", "path": "/api/admin/users",
                        "headers": [(b"authorization", f"Bearer {token}".encode())], "client": (ip, 5555)})

    def _actions(self):
        return [e["action"] for e in reversed(self.audit.list_events(limit=1000))]

    def test_admin_actions_are_audited(self):
        from app.api.routers import admin

        with patch("app.core.config.settings.admin_panel_token", "sekret"), \
             patch.object(admin, "set_setting", lambda *a: None), \
             patch("app.core.query_cache.flush_all", lambda: 3):
            created = admin.create_user_key(self._req(), user_name="A", user_email="a@b.co")
            admin.set_user_key_expiry(self._req(), created["id"], days=30)
            rotated = admin.rotate_user_key(self._req(), created["id"])
            admin.revoke_user_key(self._req(), created["id"])
            admin.set_rate_limit(self._req(), capacity=10, refill_per_sec=2.0)
            admin.cache_flush(self._req())
            from fastapi import HTTPException

            with self.assertRaises(HTTPException):
                admin.list_user_keys(self._req(token="wrong", ip="10.8.0.99"))  # noqa: S106
            events = admin.list_audit_events(self._req(), limit=50)["events"]
            verify = admin.verify_audit_chain(self._req())
        self.assertEqual(self._actions(), [
            "user_key.create", "user_key.expiry", "user_key.rotate", "user_key.revoke",
            "admin.rate_limit.set", "admin.cache.flush", "admin.auth_failure",
        ])
        self.assertTrue(verify["ok"])
        self.assertEqual(verify["checked"], 7)
        create = next(e for e in events if e["action"] == "user_key.create")
        self.assertEqual(create["actor"], "admin@10.8.0.1")
        self.assertEqual(create["target"], f"user_key:{created['id']}")
        blob = json.dumps(events)
        self.assertNotIn(created["token"], blob, "plaintext secrets never reach the audit log")
        self.assertNotIn(rotated["token"], blob)

    def test_external_rollback_audited_once(self):
        """INDEXER_MODE=external: the router delegates (enqueue) — one event,
        index_job.enqueue with the rollback kind + reason, not two."""
        from app.api.routers import feedback

        with patch("app.core.config.settings.indexer_mode", "external"):
            out = feedback.rollback_build(reason="bad build")
        self.assertTrue(out["queued"])
        self.assertEqual(self._actions(), ["index_job.enqueue"])
        ev = self.audit.list_events()[0]
        self.assertEqual(ev["details"]["kind"], "rollback")
        self.assertEqual(ev["details"]["args"], {"reason": "bad build"})

    def test_embedded_rollback_audited_once(self):
        from app.api.routers import feedback

        with patch("app.core.config.settings.indexer_mode", "embedded"), \
             patch("app.rag.indexing_service.rollback_last_build", lambda reason: {"rolled_back": True}):
            feedback.rollback_build(reason="manual")
        self.assertEqual(self._actions(), ["index.rollback"])

    def test_index_job_enqueue_and_outcome_audited(self):
        from app.core.repositories.index_control_repository import IndexJob
        from app.indexer import jobs

        class Store:
            def enqueue_job(self, kind, args, requested_by=None):
                return IndexJob(id=11, kind=kind, args=args, requested_by=requested_by)

            def live_reports(self, ttl):
                return []

            def claim_job(self, worker):
                return IndexJob(id=11, kind="rotate_keys")

            def complete_job(self, job_id, result):
                pass

            def fail_job(self, job_id, error):
                pass

        jobs.enqueue_index_job("rotate_keys", {"batch": 5}, requested_by="cli", store=Store())
        jobs.process_one("w1", store=Store(), runner=lambda job: {"ok": True})

        def boom(job):
            raise RuntimeError("nope")
        jobs.process_one("w1", store=Store(), runner=boom)
        events = list(reversed(self.audit.list_events()))
        self.assertEqual([e["action"] for e in events],
                         ["index_job.enqueue", "index_job.rotate_keys", "index_job.rotate_keys"])
        self.assertEqual(events[0]["details"]["kind"], "rotate_keys")
        self.assertEqual(events[1]["actor"], "indexer:w1")
        self.assertEqual(events[1]["details"]["status"], "done")
        self.assertEqual(events[2]["details"]["status"], "failed")

    def test_rest_actor_from_middleware(self):
        from fastapi.testclient import TestClient

        from app.main import app

        with patch("app.core.config.settings.api_auth_token", "api-tok"), \
             patch("app.core.config.settings.indexer_mode", "embedded"), \
             patch("app.api.routers.indexing.replay_indexes_from_storage", lambda: None):
            r = TestClient(app).post("/api/index/replay", headers={"Authorization": "Bearer api-tok"})
        self.assertEqual(r.status_code, 404)  # no snapshot — but the request was audited
        ev = self.audit.list_events()[0]
        self.assertEqual((ev["action"], ev["actor"]), ("index.replay", "shared-token"))


if __name__ == "__main__":
    unittest.main()
