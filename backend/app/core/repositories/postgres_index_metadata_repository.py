from datetime import UTC, datetime
import json
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from app.core.repositories.index_metadata_repository import IndexMetadataRepository
from app.security.crypto import decrypt, encrypt
from app.schemas.codebase import (
    CodeChunk,
    GraphEdge,
    IndexSnapshot,
    compute_symbol_set_hash,
)


def _dedupe_edges(edges: list[GraphEdge]) -> list[GraphEdge]:
    """First edge per (source, target, relation) — the table's PK. A CALLS and
    a USES edge between the same pair are distinct rows."""
    seen: set[tuple[str, str, str]] = set()
    unique: list[GraphEdge] = []
    for edge in edges:
        key = (edge.source_symbol_id, edge.target_symbol_id, edge.relation)
        if key not in seen:
            seen.add(key)
            unique.append(edge)
    return unique


# Source code at rest: chunk content is encrypted per value (AAD
# "index_code_chunks.content"); symbol ids / file paths / lines stay
# plaintext — they are the lookup and ordering keys. Plaintext rows written
# before encryption pass through on read (docs/encryption.md).
_CONTENT_CONTEXT = "index_code_chunks.content"


def _chunk_params(snapshot_id: str, chunk: CodeChunk) -> tuple:
    from app.core.repos import chunk_repo

    return (
        snapshot_id,
        chunk.symbol_id,
        chunk.file_path,
        chunk.language,
        chunk.kind,
        encrypt(chunk.content, _CONTENT_CONTEXT),
        chunk.start_line,
        chunk.end_line,
        chunk.is_test,
        chunk.visibility,
        chunk_repo(chunk),
    )


def _edge_params(snapshot_id: str, edge: GraphEdge) -> tuple:
    from app.core.repos import repo_of

    return (
        snapshot_id,
        edge.source_symbol_id,
        edge.target_symbol_id,
        edge.relation,
        list(edge.usage_modes),
        edge.repo or repo_of(edge.source_symbol_id),
    )


def _parse_repo_commits(raw) -> dict[str, str]:
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else {}


_SELECT_SNAPSHOT = (
    "SELECT snapshot_id, repository_path, files_indexed, created_at, last_indexed_commit, symbol_set_hash, "
    "repo_commits FROM index_snapshots "
)


def activate_snapshot_in(cursor, snapshot_id: str) -> bool:
    """Promote candidate `snapshot_id` with the CALLER's cursor — the build
    registry runs this in the same transaction as the active-build pointer
    write, so the served snapshot and the pointer can never disagree.

    The replaced snapshot is kept as 'previous' (rollback target); every
    other inactive snapshot (older ones, rolled-back ones, candidates left
    by crashed builds) is deleted. Idempotent: an already-active id is a
    no-op. Returns False (and changes nothing) when the id does not exist."""
    cursor.execute(
        "SELECT snapshot_id, is_active FROM index_snapshots WHERE snapshot_id = %s FOR UPDATE",
        (snapshot_id,),
    )
    row = cursor.fetchone()
    if row is None:
        return False
    if row["is_active"]:
        return True
    cursor.execute("SELECT snapshot_id FROM index_snapshots WHERE is_active = TRUE FOR UPDATE")
    previous = [r["snapshot_id"] for r in cursor.fetchall()]
    cursor.execute("UPDATE index_snapshots SET is_active = FALSE, state = 'previous' WHERE is_active = TRUE")
    cursor.execute(
        "UPDATE index_snapshots SET is_active = TRUE, state = 'active' WHERE snapshot_id = %s",
        (snapshot_id,),
    )
    cursor.execute(
        "DELETE FROM index_snapshots WHERE is_active = FALSE AND NOT (snapshot_id = ANY(%s))",
        (previous,),
    )
    return True


class PostgresIndexMetadataRepository(IndexMetadataRepository):
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._ensure_schema()

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self._dsn, row_factory=dict_row)

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                # Serialize concurrent schema migrations (backend + worker
                # booting together) — the PK swap below is not idempotent
                # under a race. Released at commit.
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext('index_metadata_schema'))")
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS index_snapshots (
                        snapshot_id TEXT PRIMARY KEY,
                        repository_path TEXT NOT NULL,
                        files_indexed INTEGER NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL,
                        is_active BOOLEAN NOT NULL DEFAULT TRUE
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS index_code_chunks (
                        snapshot_id TEXT NOT NULL REFERENCES index_snapshots(snapshot_id) ON DELETE CASCADE,
                        symbol_id TEXT NOT NULL,
                        file_path TEXT NOT NULL,
                        language TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        content TEXT NOT NULL,
                        start_line INTEGER NOT NULL,
                        end_line INTEGER NOT NULL,
                        PRIMARY KEY (snapshot_id, symbol_id, file_path, start_line)
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS index_graph_edges (
                        snapshot_id TEXT NOT NULL REFERENCES index_snapshots(snapshot_id) ON DELETE CASCADE,
                        source_symbol_id TEXT NOT NULL,
                        target_symbol_id TEXT NOT NULL,
                        relation TEXT NOT NULL DEFAULT 'calls',
                        usage_modes TEXT[] NOT NULL DEFAULT '{}',
                        PRIMARY KEY (snapshot_id, source_symbol_id, target_symbol_id, relation)
                    )
                    """
                )
                cursor.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS index_snapshots_active_idx ON index_snapshots(is_active) WHERE is_active = TRUE"
                )
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS index_code_chunks_snapshot_idx ON index_code_chunks(snapshot_id)"
                )
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS index_graph_edges_snapshot_idx ON index_graph_edges(snapshot_id)"
                )
                # Columns the INSERT/SELECT sites rely on. CREATE TABLE IF NOT
                # EXISTS never adds columns to an existing table, so a DB
                # created by an older schema silently missed these and every
                # INSERT failed on fresh deploys.
                cursor.execute("ALTER TABLE index_snapshots ADD COLUMN IF NOT EXISTS last_indexed_commit TEXT NOT NULL DEFAULT ''")
                cursor.execute("ALTER TABLE index_snapshots ADD COLUMN IF NOT EXISTS symbol_set_hash TEXT NOT NULL DEFAULT ''")
                # Snapshot lifecycle: candidate (staged by a full build, not
                # served/replayed) -> active -> previous (rollback target) |
                # rolled_back. Pre-existing rows: the active one becomes
                # 'active', inactive ones 'previous' (pruned on the next
                # promotion, which keeps only one previous).
                cursor.execute("ALTER TABLE index_snapshots ADD COLUMN IF NOT EXISTS state TEXT NOT NULL DEFAULT 'previous'")
                cursor.execute("UPDATE index_snapshots SET state = 'active' WHERE is_active = TRUE AND state <> 'active'")
                cursor.execute("ALTER TABLE index_code_chunks ADD COLUMN IF NOT EXISTS is_test BOOLEAN NOT NULL DEFAULT FALSE")
                cursor.execute("ALTER TABLE index_code_chunks ADD COLUMN IF NOT EXISTS visibility TEXT NOT NULL DEFAULT 'private'")
                # Multi-repo (app/core/repos.py): the repository a chunk/edge
                # belongs to and per-repo last indexed commits (JSON
                # {repo: sha}). Rows written before this column get ''
                # = the implicit single repo.
                cursor.execute("ALTER TABLE index_code_chunks ADD COLUMN IF NOT EXISTS repo TEXT NOT NULL DEFAULT ''")
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS index_code_chunks_repo_idx ON index_code_chunks(snapshot_id, repo)"
                )
                cursor.execute("ALTER TABLE index_snapshots ADD COLUMN IF NOT EXISTS repo_commits TEXT NOT NULL DEFAULT '{}'")
                # Single-column key for batched key rotation
                # (python -m app.security.rotate walks by chunk_id).
                cursor.execute("ALTER TABLE index_code_chunks ADD COLUMN IF NOT EXISTS chunk_id BIGSERIAL")
                cursor.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS index_code_chunks_chunk_id_idx ON index_code_chunks(chunk_id)"
                )
                # Edge relation + usage modes. Rows stored before this column
                # existed default to 'calls' — every USES edge in a legacy
                # snapshot replays as a CALLS edge until the next full index.
                cursor.execute("ALTER TABLE index_graph_edges ADD COLUMN IF NOT EXISTS relation TEXT NOT NULL DEFAULT 'calls'")
                cursor.execute("ALTER TABLE index_graph_edges ADD COLUMN IF NOT EXISTS usage_modes TEXT[] NOT NULL DEFAULT '{}'")
                cursor.execute("ALTER TABLE index_graph_edges ADD COLUMN IF NOT EXISTS repo TEXT NOT NULL DEFAULT ''")
                # The old PK (snapshot, source, target) merged a CALLS and a
                # USES edge between the same pair into one row. Swap it for a
                # relation-inclusive PK — guarded so it runs once.
                cursor.execute(
                    """
                    DO $$
                    DECLARE pk_name TEXT;
                    BEGIN
                        SELECT conname INTO pk_name FROM pg_constraint
                        WHERE conrelid = 'index_graph_edges'::regclass AND contype = 'p';
                        IF pk_name IS NOT NULL AND NOT EXISTS (
                            SELECT 1 FROM pg_constraint con
                            JOIN pg_attribute att
                              ON att.attrelid = con.conrelid AND att.attnum = ANY(con.conkey)
                            WHERE con.conrelid = 'index_graph_edges'::regclass
                              AND con.contype = 'p' AND att.attname = 'relation'
                        ) THEN
                            EXECUTE format('ALTER TABLE index_graph_edges DROP CONSTRAINT %I', pk_name);
                            pk_name := NULL;
                        END IF;
                        IF pk_name IS NULL THEN
                            ALTER TABLE index_graph_edges
                                ADD PRIMARY KEY (snapshot_id, source_symbol_id, target_symbol_id, relation);
                        END IF;
                    END $$;
                    """
                )
                # Small key/value table for serving pointers that must survive
                # restarts (e.g. the active Weaviate collection) — guessing
                # them from object counts picked a half-built shadow.
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS index_meta_kv (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
            connection.commit()

    def reset(self) -> None:
        from app.core.test_guard import refuse_reset_under_pytest
        refuse_reset_under_pytest("Postgres index metadata")
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("DELETE FROM index_graph_edges")
                cursor.execute("DELETE FROM index_code_chunks")
                cursor.execute("DELETE FROM index_snapshots")
            connection.commit()

    def replace_snapshot(self, snapshot: IndexSnapshot) -> None:
        snapshot_id = self.stage_snapshot(snapshot)
        self.activate_snapshot(snapshot_id)

    def stage_snapshot(self, snapshot: IndexSnapshot) -> str:
        """Insert `snapshot` as an inactive CANDIDATE. Nothing serves or
        replays it until activate_snapshot (normally inside the promotion
        transaction, see activate_snapshot_in)."""
        snapshot_id = uuid4().hex
        created_at = snapshot.created_at or datetime.now(UTC)

        seen_chunks: set[tuple[str, str, int]] = set()
        unique_chunks: list[CodeChunk] = []
        for chunk in snapshot.chunks:
            key = (chunk.symbol_id, chunk.file_path, chunk.start_line)
            if key not in seen_chunks:
                seen_chunks.add(key)
                unique_chunks.append(chunk)

        unique_edges = _dedupe_edges(snapshot.graph_edges)

        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO index_snapshots (snapshot_id, repository_path, files_indexed, created_at, is_active,
                                                 last_indexed_commit, symbol_set_hash, state, repo_commits)
                    VALUES (%s, %s, %s, %s, FALSE, %s, %s, 'candidate', %s)
                    """,
                    (
                        snapshot_id,
                        snapshot.repository_path,
                        snapshot.files_indexed,
                        created_at,
                        snapshot.last_indexed_commit,
                        snapshot.symbol_set_hash or compute_symbol_set_hash(snapshot.chunks),
                        json.dumps(snapshot.repo_commits or {}, sort_keys=True),
                    ),
                )
                cursor.executemany(
                    """
                    INSERT INTO index_code_chunks (
                        snapshot_id, symbol_id, file_path, language, kind, content, start_line, end_line,
                        is_test, visibility, repo
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    [_chunk_params(snapshot_id, chunk) for chunk in unique_chunks],
                )
                cursor.executemany(
                    """
                    INSERT INTO index_graph_edges (snapshot_id, source_symbol_id, target_symbol_id, relation, usage_modes, repo)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    [_edge_params(snapshot_id, edge) for edge in unique_edges],
                )
            connection.commit()
        return snapshot_id

    def activate_snapshot(self, snapshot_id: str) -> bool:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                ok = activate_snapshot_in(cursor, snapshot_id)
            connection.commit()
        return ok

    def discard_snapshot(self, snapshot_id: str) -> None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                # candidates only — never the active or the rollback target
                cursor.execute(
                    "DELETE FROM index_snapshots WHERE snapshot_id = %s AND is_active = FALSE AND state = 'candidate'",
                    (snapshot_id,),
                )
            connection.commit()

    def has_snapshot(self, snapshot_id: str) -> bool:
        if not snapshot_id:
            return False
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM index_snapshots WHERE snapshot_id = %s AND state <> 'candidate'",
                    (snapshot_id,),
                )
                return cursor.fetchone() is not None

    def restore_previous_snapshot(self, snapshot_id: str | None = None) -> str | None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                target = None
                if snapshot_id:
                    cursor.execute(
                        "SELECT snapshot_id FROM index_snapshots WHERE snapshot_id = %s AND state <> 'candidate'",
                        (snapshot_id,),
                    )
                    row = cursor.fetchone()
                    target = row["snapshot_id"] if row else None
                if target is None:
                    cursor.execute(
                        "SELECT snapshot_id FROM index_snapshots WHERE is_active = FALSE AND state = 'previous' "
                        "ORDER BY created_at DESC LIMIT 1"
                    )
                    row = cursor.fetchone()
                    target = row["snapshot_id"] if row else None
                cursor.execute("SELECT snapshot_id FROM index_snapshots WHERE is_active = TRUE FOR UPDATE")
                row = cursor.fetchone()
                active = row["snapshot_id"] if row else None
                if target is None or target == active:
                    return None
                cursor.execute("UPDATE index_snapshots SET is_active = FALSE, state = 'rolled_back' WHERE is_active = TRUE")
                cursor.execute(
                    "UPDATE index_snapshots SET is_active = TRUE, state = 'active' WHERE snapshot_id = %s",
                    (target,),
                )
            connection.commit()
        return target

    def load_snapshot(self, snapshot_id: str | None = None) -> IndexSnapshot | None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                snapshot_row = None
                if snapshot_id:
                    cursor.execute(
                        _SELECT_SNAPSHOT + "WHERE snapshot_id = %s AND state <> 'candidate'",
                        (snapshot_id,),
                    )
                    snapshot_row = cursor.fetchone()
                if snapshot_row is None:
                    cursor.execute(
                        _SELECT_SNAPSHOT + "WHERE is_active = TRUE ORDER BY created_at DESC LIMIT 1"
                    )
                    snapshot_row = cursor.fetchone()
                if snapshot_row is None:
                    # no active row: the latest promoted snapshot — never an
                    # unpromoted candidate (that is a failed build's tree)
                    cursor.execute(
                        _SELECT_SNAPSHOT + "WHERE state NOT IN ('candidate', 'rolled_back') ORDER BY created_at DESC LIMIT 1"
                    )
                    snapshot_row = cursor.fetchone()
                if snapshot_row is None:
                    return None

                cursor.execute(
                    """
                    SELECT symbol_id, file_path, language, kind, content, start_line, end_line,
                           is_test, visibility, repo
                    FROM index_code_chunks
                    WHERE snapshot_id = %s
                    ORDER BY file_path, start_line, symbol_id
                    """,
                    (snapshot_row["snapshot_id"],),
                )
                chunk_rows = cursor.fetchall()
                cursor.execute(
                    """
                    SELECT source_symbol_id, target_symbol_id, relation, usage_modes, repo
                    FROM index_graph_edges
                    WHERE snapshot_id = %s
                    ORDER BY source_symbol_id, target_symbol_id, relation
                    """,
                    (snapshot_row["snapshot_id"],),
                )
                edge_rows = cursor.fetchall()

            return IndexSnapshot(
                repository_path=snapshot_row["repository_path"],
                files_indexed=int(snapshot_row["files_indexed"]),
                created_at=snapshot_row["created_at"],
                last_indexed_commit=snapshot_row["last_indexed_commit"] or "",
                symbol_set_hash=snapshot_row.get("symbol_set_hash") or "",
                repo_commits=_parse_repo_commits(snapshot_row.get("repo_commits")),
                chunks=[
                    CodeChunk.model_validate({**row, "content": decrypt(row["content"], _CONTENT_CONTEXT)})
                    for row in chunk_rows
                ],
                graph_edges=[GraphEdge.model_validate(row) for row in edge_rows],
            )

    def update_incremental(
        self,
        modified_chunks: list[CodeChunk],
        removed_symbols: list[tuple[str, str]],
        modified_edges: list[GraphEdge],
        removed_edge_keys: list[tuple[str, str]],
        last_indexed_commit: str = "",
        symbol_set_hash: str = "",
        repo_commits: dict[str, str] | None = None,
    ) -> None:
        """Update the active snapshot in-place without full re-insert.

        removed_symbols are (symbol_id, file_path) pairs DELETED from source —
        scoped by file so a pathless id shared by two files loses only the row
        for the file it was removed from. Modified chunks replace themselves
        via the (symbol_id, file_path) delete before insert.
        """
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT snapshot_id FROM index_snapshots WHERE is_active = TRUE LIMIT 1"
                )
                row = cursor.fetchone()
                if row is None:
                    return
                snapshot_id = row["snapshot_id"]

                if removed_symbols:
                    cursor.executemany(
                        "DELETE FROM index_code_chunks WHERE snapshot_id = %s AND symbol_id = %s AND file_path = %s",
                        [(snapshot_id, sid, fp) for sid, fp in removed_symbols],
                    )

                if removed_edge_keys:
                    cursor.executemany(
                        "DELETE FROM index_graph_edges WHERE snapshot_id = %s AND source_symbol_id = %s AND target_symbol_id = %s",
                        [(snapshot_id, s, t) for s, t in removed_edge_keys],
                    )

                if modified_chunks:
                    seen: set[tuple[str, str, int]] = set()
                    unique: list[CodeChunk] = []
                    for chunk in modified_chunks:
                        key = (chunk.symbol_id, chunk.file_path, chunk.start_line)
                        if key not in seen:
                            seen.add(key)
                            unique.append(chunk)

                    cursor.executemany(
                        """
                        DELETE FROM index_code_chunks WHERE snapshot_id = %s AND symbol_id = %s AND file_path = %s
                        """,
                        [(snapshot_id, c.symbol_id, c.file_path) for c in unique],
                    )
                    cursor.executemany(
                        """
                        INSERT INTO index_code_chunks (
                            snapshot_id, symbol_id, file_path, language, kind, content, start_line, end_line,
                            is_test, visibility, repo
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        [_chunk_params(snapshot_id, chunk) for chunk in unique],
                    )

                if modified_edges:
                    unique_e = _dedupe_edges(modified_edges)
                    cursor.executemany(
                        """
                        DELETE FROM index_graph_edges
                        WHERE snapshot_id = %s AND source_symbol_id = %s AND target_symbol_id = %s AND relation = %s
                        """,
                        [(snapshot_id, e.source_symbol_id, e.target_symbol_id, e.relation) for e in unique_e],
                    )
                    cursor.executemany(
                        """
                        INSERT INTO index_graph_edges (snapshot_id, source_symbol_id, target_symbol_id, relation, usage_modes, repo)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        [_edge_params(snapshot_id, edge) for edge in unique_e],
                    )

                if last_indexed_commit or symbol_set_hash:
                    cursor.execute(
                        """
                        UPDATE index_snapshots
                        SET last_indexed_commit = COALESCE(NULLIF(%s, ''), last_indexed_commit),
                            symbol_set_hash = COALESCE(NULLIF(%s, ''), symbol_set_hash),
                            created_at = NOW()
                        WHERE snapshot_id = %s
                        """,
                        (last_indexed_commit, symbol_set_hash, snapshot_id),
                    )
                if repo_commits:
                    self._merge_repo_commits(cursor, snapshot_id, repo_commits)
            connection.commit()

    @staticmethod
    def _merge_repo_commits(cursor, snapshot_id: str, repo_commits: dict[str, str]) -> None:
        cursor.execute(
            "SELECT repo_commits FROM index_snapshots WHERE snapshot_id = %s FOR UPDATE", (snapshot_id,)
        )
        row = cursor.fetchone()
        merged = _parse_repo_commits(row["repo_commits"] if row else "{}")
        merged.update({k: v for k, v in repo_commits.items() if v})
        cursor.execute(
            "UPDATE index_snapshots SET repo_commits = %s WHERE snapshot_id = %s",
            (json.dumps(merged, sort_keys=True), snapshot_id),
        )

    def update_repo_commit(self, repo: str, commit: str, *, mirror_legacy: bool = False) -> None:
        """Move one repo's commit pointer (multi-repo incremental sync);
        mirror_legacy also moves last_indexed_commit (the first repo's)."""
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT snapshot_id FROM index_snapshots WHERE is_active = TRUE LIMIT 1")
                row = cursor.fetchone()
                if row is None:
                    return
                self._merge_repo_commits(cursor, row["snapshot_id"], {repo: commit})
                if mirror_legacy:
                    cursor.execute(
                        "UPDATE index_snapshots SET last_indexed_commit = %s WHERE snapshot_id = %s",
                        (commit, row["snapshot_id"]),
                    )
            connection.commit()

    def update_last_indexed_commit(self, commit: str) -> None:
        """Targeted pointer bump — rewriting the whole snapshot (tens of
        thousands of rows) just to move the commit was the old behavior."""
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE index_snapshots SET last_indexed_commit = %s WHERE is_active = TRUE",
                    (commit,),
                )
            connection.commit()

    def get_active_snapshot_id(self) -> str | None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT snapshot_id FROM index_snapshots WHERE is_active = TRUE LIMIT 1")
                row = cursor.fetchone()
        return row["snapshot_id"] if row else None

    def get_meta(self, key: str) -> str | None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT value FROM index_meta_kv WHERE key = %s", (key,))
                row = cursor.fetchone()
        return row["value"] if row else None

    def get_meta_entry(self, key: str) -> tuple[str, object] | None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT value, updated_at FROM index_meta_kv WHERE key = %s", (key,))
                row = cursor.fetchone()
        return (row["value"], row["updated_at"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO index_meta_kv (key, value, updated_at) VALUES (%s, %s, NOW())
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
                    """,
                    (key, value),
                )
            connection.commit()
