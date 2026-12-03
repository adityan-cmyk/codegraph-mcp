"""Re-encrypt / re-index everything in the encrypted-column registry.

    python -m app.security.rotate [--dry-run] [--batch 500]
    python -m app.security.rotate --report
    python -m app.security.rotate --enqueue      (INDEXER_MODE=external:
                                                  queue a rotate_keys job)

- Every registered column whose value is plaintext or under a key id other
  than ENCRYPTION_ACTIVE_KEY is re-encrypted with the active key.
- Every blind index whose token is missing or under a key id other than
  BLIND_INDEX_ACTIVE_KEY is recomputed from the (decrypted) source column.

Rows are walked in primary-key order in batches, each batch committed in its
own short transaction; rows already under the active key are skipped, so the
command is idempotent and can be interrupted and re-run (resumable). It
doubles as the plaintext -> encrypted migration. Old keys must stay in the
keyring until ``--report`` shows no rows under them.

``--report`` (and every rotation) sets the Prometheus gauge
encrypted_values_by_key{table_column, key_id} and, when
ENCRYPTION_KEY_MAX_AGE_DAYS is set, warns (log + email) if the active key's
"created" date is older than that.
"""

import argparse
import logging
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.security.crypto import (
    DecryptionError,
    Keyring,
    blind_key_id,
    ciphertext_key_id,
    get_keyring,
)
from app.security.registry import (
    BLIND_INDEXES,
    ENCRYPTED_COLUMNS,
    BlindIndex,
    EncryptedColumn,
    encrypted_column,
)

logger = logging.getLogger(__name__)


class RowStore(Protocol):
    def has_columns(self, table: str, columns: list[str]) -> bool: ...

    def fetch(self, table: str, pk: str, columns: list[str], after: Any, limit: int) -> list[dict[str, Any]]: ...

    def update(self, table: str, pk: str, column: str, kind: str, updates: list[tuple[Any, Any]]) -> None: ...


@dataclass
class RotationStats:
    scanned: int = 0
    rewritten: int = 0
    failed: int = 0
    by_key: Counter = field(default_factory=Counter)

    def as_dict(self) -> dict[str, int]:
        return {"scanned": self.scanned, "rewritten": self.rewritten, "failed": self.failed}


def _key_label(value: Any) -> str:
    if value is None:
        return "<null>"
    return ciphertext_key_id(value) or "<plaintext>"


def _walk(store: RowStore, table: str, pk: str, columns: list[str], batch: int):
    after = None
    while True:
        rows = store.fetch(table, pk, columns, after, batch)
        if not rows:
            return
        yield rows
        after = rows[-1][pk]


def rotate_column(store: RowStore, keyring: Keyring, spec: EncryptedColumn, *, batch: int = 500, dry_run: bool = False) -> RotationStats:
    stats = RotationStats()
    if not store.has_columns(spec.table, [spec.pk, spec.column]):
        return stats
    for rows in _walk(store, spec.table, spec.pk, [spec.column], batch):
        updates: list[tuple[Any, Any]] = []
        for row in rows:
            stats.scanned += 1
            value = row[spec.column]
            if value is None or ciphertext_key_id(value) == keyring.active_key_id:
                continue
            try:
                plaintext = _decrypt(keyring, spec.kind, value, spec.context)
            except DecryptionError:
                stats.failed += 1
                logger.error("%s: row %r cannot be decrypted with the current keyring — skipped", spec.context, row[spec.pk])
                continue
            updates.append((row[spec.pk], _encrypt(keyring, spec.kind, plaintext, spec.context)))
        stats.rewritten += len(updates)
        if updates and not dry_run:
            store.update(spec.table, spec.pk, spec.column, spec.kind, updates)
    return stats


def _decrypt(keyring: Keyring, kind: str, value: Any, context: str) -> Any:
    if kind == "json":
        return keyring.decrypt_json(value, context)
    if kind == "bytes":
        raw = bytes(value)
        if not raw.startswith(b"enc:"):
            return raw
        return keyring.decrypt_bytes(raw.decode("ascii", errors="replace"), context)
    return keyring.decrypt(value, context)


def _encrypt(keyring: Keyring, kind: str, value: Any, context: str) -> Any:
    if kind == "json":
        return keyring.encrypt_json(value, context)
    if kind == "bytes":
        return keyring.encrypt_bytes(bytes(value), context).encode("ascii")
    return keyring.encrypt(value, context)


def reindex_blind(store: RowStore, keyring: Keyring, index: BlindIndex, *, batch: int = 500, dry_run: bool = False) -> RotationStats:
    stats = RotationStats()
    columns = list(dict.fromkeys([index.column, *index.source_columns]))
    if not store.has_columns(index.table, [index.pk, *columns]):
        return stats
    for rows in _walk(store, index.table, index.pk, columns, batch):
        updates: list[tuple[Any, Any]] = []
        for row in rows:
            stats.scanned += 1
            current = row.get(index.column)
            if blind_key_id(current) == keyring.active_blind_key_id:
                continue
            decrypted = dict(row)
            try:
                for name in index.source_columns:
                    spec = encrypted_column(index.table, name)
                    if spec is not None:
                        decrypted[name] = _decrypt(keyring, spec.kind, row.get(name), spec.context)
            except DecryptionError:
                stats.failed += 1
                continue
            source = index.source(decrypted)
            if source is None:
                continue
            token = keyring.blind_index(source, index.context)
            if token != current:
                updates.append((row[index.pk], token))
        stats.rewritten += len(updates)
        if updates and not dry_run:
            store.update(index.table, index.pk, index.column, "text", updates)
    return stats


def rotate_all(store: RowStore, keyring: Keyring, *, batch: int = 500, dry_run: bool = False) -> dict[str, RotationStats]:
    if keyring.passthrough:
        raise SystemExit("Refusing to rotate: ENCRYPTION_KEYS is not configured.")
    results: dict[str, RotationStats] = {}
    for spec in ENCRYPTED_COLUMNS:
        results[spec.context] = rotate_column(store, keyring, spec, batch=batch, dry_run=dry_run)
    if keyring.blind_keys:
        for index in BLIND_INDEXES:
            results[f"{index.table}.{index.column} (blind)"] = reindex_blind(store, keyring, index, batch=batch, dry_run=dry_run)
    return results


def report(store: RowStore, *, batch: int = 1000) -> dict[str, Counter]:
    counts: dict[str, Counter] = {}
    for spec in ENCRYPTED_COLUMNS:
        counter: Counter = Counter()
        if store.has_columns(spec.table, [spec.pk, spec.column]):
            for rows in _walk(store, spec.table, spec.pk, [spec.column], batch):
                counter.update(_key_label(row[spec.column]) for row in rows)
        counts[spec.context] = counter
    for index in BLIND_INDEXES:
        counter = Counter()
        if store.has_columns(index.table, [index.pk, index.column]):
            for rows in _walk(store, index.table, index.pk, [index.column], batch):
                counter.update(
                    "<null>" if row[index.column] is None else (blind_key_id(row[index.column]) or "<plaintext>")
                    for row in rows
                )
        counts[f"{index.table}.{index.column} (blind)"] = counter
    return counts


def publish_report_metrics(counts: dict[str, Counter]) -> None:
    """Set encrypted_values_by_key{table_column, key_id} from a report."""
    try:
        from app.security.metrics import ENCRYPTED_VALUES_BY_KEY

        ENCRYPTED_VALUES_BY_KEY.clear()
        for name, counter in counts.items():
            for key_id, n in counter.items():
                ENCRYPTED_VALUES_BY_KEY.labels(table_column=name, key_id=key_id).set(n)
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)


def check_key_age(keyring: Keyring, *, notify: bool = True) -> int | None:
    """Warn (log + email) when the active key is older than
    ENCRYPTION_KEY_MAX_AGE_DAYS. Returns the age in days (None = unknown)."""
    from app.core.config import settings

    age = keyring.active_key_age_days()
    limit = settings.encryption_key_max_age_days
    if age is None or not limit or age <= limit:
        return age
    message = (
        f"Active encryption key {keyring.active_key_id!r} is {age} days old "
        f"(ENCRYPTION_KEY_MAX_AGE_DAYS={limit}). Rotate it: docs/encryption.md#rotation-runbook"
    )
    logger.warning(message)
    if notify:
        try:
            from app.core.notifications import send_email

            send_email(
                subject=f"[codegraph] Encryption key {keyring.active_key_id} due for rotation ({age}d old)",
                body_html=f"<p>{message}</p>",
            )
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)
    return age


class PostgresRowStore:
    def __init__(self, dsn: str) -> None:
        import psycopg
        from psycopg.rows import dict_row

        self._conn = psycopg.connect(dsn, row_factory=dict_row)

    def close(self) -> None:
        self._conn.close()

    def has_columns(self, table: str, columns: list[str]) -> bool:
        with self._conn.cursor() as cur:
            cur.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = %s",
                (table,),
            )
            existing = {row["column_name"] for row in cur.fetchall()}
        self._conn.commit()
        return bool(existing) and all(column in existing for column in columns)

    def fetch(self, table: str, pk: str, columns: list[str], after: Any, limit: int) -> list[dict[str, Any]]:
        from psycopg import sql

        selected = sql.SQL(", ").join(sql.Identifier(c) for c in dict.fromkeys([pk, *columns]))
        if after is None:
            query = sql.SQL("SELECT {cols} FROM {t} ORDER BY {pk} LIMIT %s").format(
                cols=selected, t=sql.Identifier(table), pk=sql.Identifier(pk)
            )
            params: tuple = (limit,)
        else:
            query = sql.SQL("SELECT {cols} FROM {t} WHERE {pk} > %s ORDER BY {pk} LIMIT %s").format(
                cols=selected, t=sql.Identifier(table), pk=sql.Identifier(pk)
            )
            params = (after, limit)
        with self._conn.cursor() as cur:
            cur.execute(query, params)
            rows = cur.fetchall()
        self._conn.commit()
        return rows

    def update(self, table: str, pk: str, column: str, kind: str, updates: list[tuple[Any, Any]]) -> None:
        import json

        from psycopg import errors, sql

        cast = sql.SQL("::jsonb") if kind == "json" else sql.SQL("")
        query = sql.SQL("UPDATE {t} SET {c} = %s{cast} WHERE {pk} = %s").format(
            t=sql.Identifier(table), c=sql.Identifier(column), cast=cast, pk=sql.Identifier(pk)
        )
        delete = sql.SQL("DELETE FROM {t} WHERE {pk} = %s").format(t=sql.Identifier(table), pk=sql.Identifier(pk))
        with self._conn.transaction(), self._conn.cursor() as cur:
            for key, value in updates:
                param = json.dumps(value) if kind == "json" else value
                try:
                    with self._conn.transaction():  # savepoint
                        cur.execute(query, (param, key))
                except errors.UniqueViolation:
                    # Re-keying a unique blind index collided with a row the
                    # app already wrote under the active key: that row is
                    # newer — drop the stale one.
                    cur.execute(delete, (key,))


def run_rotation(*, batch: int = 500, dry_run: bool = False, report_only: bool = False, store: RowStore | None = None) -> dict:
    """Entry point shared by the CLI and the ``rotate_keys`` index job."""
    from app.core.config import settings

    keyring = get_keyring()
    owned = store is None
    store = store or PostgresRowStore(settings.postgres_dsn)
    try:
        out: dict[str, Any] = {
            "active_key": keyring.active_key_id,
            "active_blind_key": keyring.active_blind_key_id,
            "active_key_age_days": check_key_age(keyring),
        }
        if not report_only:
            results = rotate_all(store, keyring, batch=max(1, batch), dry_run=dry_run)
            out["dry_run"] = dry_run
            out["columns"] = {name: stats.as_dict() for name, stats in results.items()}
            out["failed"] = sum(stats.failed for stats in results.values())
        counts = report(store)
        publish_report_metrics(counts)
        out["report"] = {name: dict(counter) for name, counter in counts.items()}
        return out
    finally:
        if owned:
            store.close()  # type: ignore[union-attr]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.security.rotate", description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="count rows that would change; write nothing")
    parser.add_argument("--batch", type=int, default=500, help="rows per batch/transaction (default 500)")
    parser.add_argument("--report", action="store_true", help="print row counts per key id per table.column")
    parser.add_argument("--enqueue", action="store_true", help="queue a rotate_keys job for the external indexer")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if args.enqueue:
        from app.indexer.jobs import enqueue_index_job

        print(enqueue_index_job("rotate_keys", {"batch": args.batch, "dry_run": args.dry_run}, requested_by="cli"))
        return 0

    out = run_rotation(batch=args.batch, dry_run=args.dry_run, report_only=args.report)
    if not args.report and not args.dry_run:
        from app.core import audit
        audit.record("encryption.rotate_keys", "", {"failed": out.get("failed", 0)}, actor="cli")
    print(f"active encryption key: {out['active_key']}  active blind key: {out['active_blind_key']}  "
          f"active key age: {out['active_key_age_days']}d")
    if not args.report:
        verb = "would rewrite" if args.dry_run else "rewrote"
        for name, stats in out["columns"].items():
            print(f"{name:55s} scanned={stats['scanned']:7d} {verb}={stats['rewritten']:7d} failed={stats['failed']}")
    else:
        for name, counter in out["report"].items():
            summary = ", ".join(f"{key}={count}" for key, count in sorted(counter.items())) or "(no rows / table missing)"
            print(f"{name:55s} {summary}")
    return 1 if out.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
