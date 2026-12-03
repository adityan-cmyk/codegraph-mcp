import os
import tempfile
import unittest
from unittest import mock

from app.core import ops_gauges


class StatusFileTests(unittest.TestCase):
    def test_parse_ignores_comments_and_junk(self):
        fields = ops_gauges.parse_status_file(
            "# header\nlast_attempt_ts=10\nlast_status=ok  # trailing\njunk line\n\nlast_success_ts=9\n"
        )
        self.assertEqual(fields, {"last_attempt_ts": "10", "last_status": "ok", "last_success_ts": "9"})

    def test_failed_attempt_keeps_previous_success(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "offsite.status"), "w") as fh:
                fh.write("last_attempt_ts=200\nlast_status=failed\nlast_success_ts=100\n")
            self.assertEqual(
                ops_gauges.read_backup_status("offsite", d), {"last_success_ts": 100.0, "last_ok": False}
            )

    def test_missing_offsite_status_is_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(ops_gauges.read_backup_status("offsite", d), {"last_success_ts": None, "last_ok": None})

    def test_local_falls_back_to_newest_dump_mtime(self):
        with tempfile.TemporaryDirectory() as d:
            for name, mtime in (("oncall-a.sql.gz.age", 1000), ("oncall-b.sql.gz.age", 2000)):
                path = os.path.join(d, name)
                open(path, "w").close()
                os.utime(path, (mtime, mtime))
            with mock.patch.dict(os.environ, {"BACKUP_LOCAL_GLOB": os.path.join(d, "oncall-*.sql.gz*")}):
                status = ops_gauges.read_backup_status("local", os.path.join(d, "status"))
            self.assertEqual(status, {"last_success_ts": 2000.0, "last_ok": None})

    def test_refresh_never_raises_and_is_throttled(self):
        calls = []
        with mock.patch.object(ops_gauges, "_refresh_backups", lambda: calls.append(1)), \
             mock.patch.object(ops_gauges, "_refresh_index", mock.Mock(side_effect=RuntimeError("db down"))), \
             mock.patch.object(ops_gauges, "_refresh_encryption", lambda now: None), \
             mock.patch.object(ops_gauges, "_last_refresh", 0.0):
            ops_gauges.refresh(now=1000.0)
            ops_gauges.refresh(now=1001.0)  # inside the throttle window
            self.assertEqual(calls, [1])



class ClientKeyExpiryGaugeTests(unittest.TestCase):
    def setUp(self):
        import app.core.client_tokens as ct

        ct._memory_repo = None
        self.addCleanup(setattr, ct, "_memory_repo", None)

    def test_counts_active_keys_expiring_within_7_days(self):
        from app.core import client_tokens as ct
        from app.core.prom_metrics import CLIENT_KEYS_EXPIRING_7D

        soon = ct.create_user_key("a", "a@example.com", ttl_days=3)
        ct.create_user_key("b", "b@example.com", ttl_days=30)
        ct.create_user_key("c", "c@example.com", ttl_days=0)  # never expires
        revoked = ct.create_user_key("d", "d@example.com", ttl_days=2)
        ct.revoke_user_key(revoked["id"])
        ops_gauges._refresh_client_keys()
        self.assertEqual(CLIENT_KEYS_EXPIRING_7D._value.get(), 1)
        ct.set_user_key_expiry(soon["id"], 60)
        ops_gauges._refresh_client_keys()
        self.assertEqual(CLIENT_KEYS_EXPIRING_7D._value.get(), 0)

    def test_refresh_includes_client_keys_and_alert_rule_exists(self):
        calls = []
        with mock.patch.object(ops_gauges, "_refresh_backups", lambda: None), \
             mock.patch.object(ops_gauges, "_refresh_index", lambda: None), \
             mock.patch.object(ops_gauges, "_refresh_encryption", lambda now: None), \
             mock.patch.object(ops_gauges, "_refresh_client_keys", lambda: calls.append(1)), \
             mock.patch.object(ops_gauges, "_last_refresh", 0.0):
            ops_gauges.refresh(now=5000.0)
        self.assertEqual(calls, [1])
        from pathlib import Path

        candidates = [
            Path(__file__).resolve().parents[3] / "monitoring/grafana/provisioning/alerting/rules.yml",
            Path("/app/monitoring/grafana/provisioning/alerting/rules.yml"),
        ]
        rules = next((p for p in candidates if p.exists()), None)
        if rules is None:
            self.skipTest("monitoring/ not mounted")
        text = rules.read_text()
        self.assertIn("uid: client-keys-expiring", text)
        self.assertIn('expr: "max(client_keys_expiring_7d)"', text)


if __name__ == "__main__":
    unittest.main()
