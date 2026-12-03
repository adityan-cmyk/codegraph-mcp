from datetime import UTC, datetime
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
    )


def _edge_params(snapshot_id: str, edge: GraphEdge) -> tuple:
    return (
        snapshot_id,
        edge.source_symbol_id,
        edge.target_symbol_id,
        edge.relation,
        list(edge.usage_modes),
    )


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
                cursor.execute("ALTER TABLE index_code_chunks ADD COLUMN IF NOT EXISTS is_test BOOLEAN NOT NULL DEFAULT FALSE")
                cursor.execute("ALTER TABLE index_code_chunks ADD COLUMN IF NOT EXISTS visibility TEXT NOT NULL DEFAULT 'private'")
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
                cursor.execute("UPDATE index_snapshots SET is_active = FALSE WHERE is_active = TRUE")
                cursor.execute(
                    """
                    INSERT INTO index_snapshots (snapshot_id, repository_path, files_indexed, created_at, is_active, last_indexed_commit, symbol_set_hash)
                    VALUES (%s, %s, %s, %s, TRUE, %s, %s)
                    """,
                    (
                        snapshot_id,
                        snapshot.repository_path,
                        snapshot.files_indexed,
                        created_at,
                        snapshot.last_indexed_commit,
                        snapshot.symbol_set_hash or compute_symbol_set_hash(snapshot.chunks),
                    ),
                )
                cursor.executemany(
                    """
                    INSERT INTO index_code_chunks (
                        snapshot_id, symbol_id, file_path, language, kind, content, start_line, end_line,
                        is_test, visibility
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    [_chunk_params(snapshot_id, chunk) for chunk in unique_chunks],
                )
                cursor.executemany(
                    """
                    INSERT INTO index_graph_edges (snapshot_id, source_symbol_id, target_symbol_id, relation, usage_modes)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    [_edge_params(snapshot_id, edge) for edge in unique_edges],
                )
            connection.commit()

    def load_snapshot(self) -> IndexSnapshot | None:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT snapshot_id, repository_path, files_indexed, created_at, last_indexed_commit, symbol_set_hash
                    FROM index_snapshots
                    WHERE is_active = TRUE
                    ORDER BY created_at DESC
                    LIMIT 1
                    """
                )
                snapshot_row = cursor.fetchone()
                if snapshot_row is None:
                    return None

                cursor.execute(
                    """
                    SELECT symbol_id, file_path, language, kind, content, start_line, end_line,
                           is_test, visibility
                    FROM index_code_chunks
                    WHERE snapshot_id = %s
                    ORDER BY file_path, start_line, symbol_id
                    """,
                    (snapshot_row["snapshot_id"],),
                )
                chunk_rows = cursor.fetchall()
                cursor.execute(
                    """
                    SELECT source_symbol_id, target_symbol_id, relation, usage_modes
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
                            is_test, visibility
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
                        INSERT INTO index_graph_edges (snapshot_id, source_symbol_id, target_symbol_id, relation, usage_modes)
                        VALUES (%s, %s, %s, %s, %s)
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
