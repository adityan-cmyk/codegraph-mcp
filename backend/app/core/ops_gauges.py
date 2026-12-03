"""Scrape-time ops gauges for alerting (index freshness, builds, backups,
encryption key state, per-user key expiry).

``refresh()`` is called by GET /api/metrics before exposition, throttled to
once per ``_MIN_INTERVAL_S``. Every source is shared state — Postgres
(build_registry, index_snapshots), the ``/backups/status`` files written by
the host backup scripts (``./backups`` is mounted read-only into the API
container), and the keyring — so the values are right whichever process did
the work (API, external indexer, a cron script, the rotate CLI, an admin
changing a key's expiry). Each source
is independent and failures are swallowed: a scrape never fails because one
of them is unavailable; the gauge just keeps its last value.

Backup status file format (``<BACKUP_STATUS_DIR>/<kind>.status``, written by
``write_backup_status`` in scripts/common.sh)::

    last_attempt_ts=1764720000
    last_status=ok            # ok | failed
    last_success_ts=1764720000
    detail=free text
"""

import glob
import logging
import os
import re
import subprocess
import threading
import time
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

_MIN_INTERVAL_S = 30.0
_ENC_REPORT_INTERVAL_S = 6 * 3600.0
_lock = threading.Lock()
_last_refresh = 0.0
_last_enc_report = 0.0
_enc_report_running = threading.Event()

BACKUP_KINDS = ("local", "offsite")
_HEX_SHA = re.compile(r"[0-9a-f]{7,64}")


def _status_dir() -> str:
    return os.environ.get("BACKUP_STATUS_DIR", "/backups/status")


def _local_dump_glob() -> str:
    return os.environ.get("BACKUP_LOCAL_GLOB", "/backups/postgres/oncall-*.sql.gz*")


def parse_status_file(text: str) -> dict[str, str]:
    """key=value lines -> dict (comments, blanks and junk lines ignored)."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip()
    return out


def read_backup_status(kind: str, status_dir: str | None = None) -> dict[str, float | bool | None]:
    """{'last_success_ts': float|None, 'last_ok': bool|None} for one kind.

    kind=local falls back to the newest dump's mtime when no status file
    exists yet (scripts predating the status file)."""
    path = os.path.join(status_dir or _status_dir(), f"{kind}.status")
    success: float | None = None
    ok: bool | None = None
    try:
        with open(path, encoding="utf-8") as fh:
            fields = parse_status_file(fh.read())
        raw = fields.get("last_success_ts", "")
        if raw.isdigit():
            success = float(raw)
        if fields.get("last_status") in ("ok", "failed"):
            ok = fields["last_status"] == "ok"
    except FileNotFoundError:
        if kind == "local":
            dumps = glob.glob(_local_dump_glob())
            if dumps:
                success = max(os.path.getmtime(p) for p in dumps)
    return {"last_success_ts": success, "last_ok": ok}


def _refresh_backups() -> None:
    from app.core.prom_metrics import BACKUP_LAST_ATTEMPT_OK, BACKUP_LAST_SUCCESS_TS

    for kind in BACKUP_KINDS:
        status = read_backup_status(kind)
        if status["last_success_ts"] is not None:
            BACKUP_LAST_SUCCESS_TS.labels(kind=kind).set(status["last_success_ts"])
        if status["last_ok"] is not None:
            BACKUP_LAST_ATTEMPT_OK.labels(kind=kind).set(1 if status["last_ok"] else 0)


def _refresh_index() -> None:
    import psycopg
    from psycopg.rows import dict_row

    from app.core.config import settings
    from app.core.prom_metrics import (
        INDEX_BUILD_FAILURES_1H,
        INDEX_COMMITS_BEHIND,
        INDEX_EVAL_GATE_REFUSALS_24H,
        INDEX_LAST_BUILD_SUCCESS_TS,
    )

    with psycopg.connect(settings.postgres_dsn, row_factory=dict_row, connect_timeout=3) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                  (SELECT MAX(completed_at) FROM build_registry
                     WHERE status IN ('active', 'superseded', 'rolled_back')) AS last_ok,
                  (SELECT COUNT(*) FROM build_registry
                     WHERE status = 'failed' AND completed_at > NOW() - INTERVAL '1 hour') AS failed_1h,
                  (SELECT COUNT(*) FROM build_registry
                     WHERE metadata->'eval_gate'->>'verdict' = 'refuse'
                       AND COALESCE(completed_at, created_at) > NOW() - INTERVAL '24 hours') AS refused_24h
                """
            )
            row = cur.fetchone() or {}
            last_ok = row.get("last_ok")
            if isinstance(last_ok, datetime):
                INDEX_LAST_BUILD_SUCCESS_TS.set(last_ok.replace(tzinfo=last_ok.tzinfo or UTC).timestamp())
            INDEX_BUILD_FAILURES_1H.set(row.get("failed_1h") or 0)
            INDEX_EVAL_GATE_REFUSALS_24H.set(row.get("refused_24h") or 0)

            cur.execute(
                "SELECT repository_path, last_indexed_commit, repo_commits FROM index_snapshots "
                "WHERE is_active = TRUE ORDER BY created_at DESC LIMIT 1"
            )
            snap = cur.fetchone()
    from app.core.repos import configured_repos, is_multi_repo

    if is_multi_repo():
        # several repos (CODEGRAPH_REPOS): sum of each repo's drift against
        # its own last indexed commit (snapshot repo_commits)
        import json

        try:
            commits = json.loads((snap or {}).get("repo_commits") or "{}")
        except (TypeError, ValueError):
            commits = {}
        behind = [_commits_behind(cfg.path, str(commits.get(cfg.name) or "")) for cfg in configured_repos()]
        known = [n for n in behind if n is not None]
        if known:
            INDEX_COMMITS_BEHIND.set(sum(known))
        return
    commit = (snap or {}).get("last_indexed_commit") or ""
    if not snap or not snap.get("repository_path"):
        return
    n = _commits_behind(snap["repository_path"], commit)
    if n is not None:
        INDEX_COMMITS_BEHIND.set(n)


def _commits_behind(repo_path: str, commit: str) -> int | None:
    if not repo_path or not _HEX_SHA.fullmatch(commit or ""):
        return None
    out = subprocess.run(  # noqa: S603 — shell=False, commit validated as a hex sha
        ["git", "-C", repo_path, "rev-list", "--count", f"{commit}..HEAD"],  # noqa: S607
        capture_output=True, text=True, timeout=10, check=False,
    )
    if out.returncode == 0 and out.stdout.strip().isdigit():
        return int(out.stdout.strip())
    return None


def _run_encryption_report() -> None:
    try:
        from app.core.config import settings
        from app.security.rotate import PostgresRowStore, publish_report_metrics, report

        store = PostgresRowStore(settings.postgres_dsn)
        try:
            publish_report_metrics(report(store))
        finally:
            store.close()
    except Exception:
        logger.warning("encrypted_values_by_key report failed (non-fatal)", exc_info=True)
    finally:
        _enc_report_running.clear()


def _refresh_encryption(now: float) -> None:
    global _last_enc_report
    from app.core.config import settings
    from app.core.prom_metrics import (
        ENCRYPTION_ACTIVE_KEY_CREATED_TS,
        ENCRYPTION_ACTIVE_KEY_INFO,
        ENCRYPTION_KEY_MAX_AGE_DAYS,
    )
    from app.security.crypto import get_keyring

    ENCRYPTION_KEY_MAX_AGE_DAYS.set(settings.encryption_key_max_age_days or 0)
    keyring = get_keyring()
    ENCRYPTION_ACTIVE_KEY_INFO.clear()
    if keyring.passthrough:
        return
    if keyring.active_key_id:
        ENCRYPTION_ACTIVE_KEY_INFO.labels(kind="data", key_id=keyring.active_key_id).set(1)
    if keyring.active_blind_key_id:
        ENCRYPTION_ACTIVE_KEY_INFO.labels(kind="blind", key_id=keyring.active_blind_key_id).set(1)
    created = keyring.created.get(keyring.active_key_id or "")
    if created is not None:
        ENCRYPTION_ACTIVE_KEY_CREATED_TS.set(datetime(created.year, created.month, created.day, tzinfo=UTC).timestamp())
    # encrypted_values_by_key is otherwise only set in the process that ran a
    # rotation (indexer / CLI) — refresh it here in the background (key-id
    # prefix scan, no decryption) so the scraped API process exports it.
    if now - _last_enc_report >= _ENC_REPORT_INTERVAL_S and not _enc_report_running.is_set():
        _last_enc_report = now
        _enc_report_running.set()
        threading.Thread(target=_run_encryption_report, name="enc-report-gauge", daemon=True).start()


def _refresh_client_keys() -> None:
    """client_keys_expiring_7d: active per-user keys expiring within 7 days
    (the same set the daily expiry mail lists), read from client_tokens."""
    from app.core.client_tokens import keys_expiring_within
    from app.core.prom_metrics import CLIENT_KEYS_EXPIRING_7D

    CLIENT_KEYS_EXPIRING_7D.set(len(keys_expiring_within(7)))


def refresh(now: float | None = None) -> None:
    """Refresh every ops gauge (throttled; never raises)."""
    global _last_refresh
    now = time.time() if now is None else now
    if not _lock.acquire(blocking=False):
        return  # a concurrent scrape is already refreshing
    try:
        if now - _last_refresh < _MIN_INTERVAL_S:
            return
        _last_refresh = now
        for name, fn in (
            ("backups", _refresh_backups),
            ("index", _refresh_index),
            ("encryption", lambda: _refresh_encryption(now)),
            ("client_keys", _refresh_client_keys),
        ):
            try:
                fn()
            except Exception:
                logger.debug("ops gauge refresh (%s) failed", name, exc_info=True)
    finally:
        _lock.release()
