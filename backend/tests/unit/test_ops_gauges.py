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


if __name__ == "__main__":
    unittest.main()
