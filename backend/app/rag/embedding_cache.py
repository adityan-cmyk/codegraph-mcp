"""Persistent embedding cache — a full semantic rebuild re-embeds every chunk
(~100 min on CPU) although almost all chunk texts are unchanged between builds.

Key = sha256(model + "@" + revision + "\\0" + text), where `text` is the EXACT
string fed to the model (after _enrich_text formatting). A model or revision
bump therefore produces new keys — old vectors are never served for a new
model; they age out via the TTL prune.

Backends: Postgres table `embedding_cache` when INDEX_METADATA_BACKEND=postgres,
else an in-process dict (lost on restart; still dedupes within a process).
Entries whose stored dims / byte length don't match the expected dimensions
are ignored and re-embedded (and overwritten).

Vectors are stored as little-endian float32 bytes. They are derived from code
and leak information about it; if app.security.crypto is available they are
encrypted with AAD "embedding_cache.vector" (see _seal/_open).

Query-time embeddings use QueryEmbeddingLRU (in-process only, no DB).
"""

from __future__ import annotations

import hashlib
import logging
import struct
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import Protocol

logger = logging.getLogger(__name__)

_AAD = b"embedding_cache.vector"
_TOUCH_CHUNK = 1000


def cache_key(model: str, revision: str, text: str) -> str:
    raw = (model + "@" + revision).encode("utf-8") + b"\0" + text.encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def pack_vector(vec: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_vector(blob: bytes, dims: int) -> list[float] | None:
    if len(blob) != dims * 4:
        return None
    return list(struct.unpack(f"<{dims}f", blob))


# ---- optional encryption (app.security.crypto, when present) ----

def _crypto():
    try:
        from app.security import crypto  # type: ignore[attr-defined]
    except Exception:
        return None
    return crypto


def _seal(blob: bytes) -> bytes:
    crypto = _crypto()
    if crypto is None or not hasattr(crypto, "encrypt_bytes"):
        return blob
    return crypto.encrypt_bytes(blob, aad=_AAD)


def _open(blob: bytes) -> bytes | None:
    crypto = _crypto()
    if crypto is None or not hasattr(crypto, "decrypt_bytes"):
        return blob
    try:
        return crypto.decrypt_bytes(blob, aad=_AAD)
    except Exception:
        logger.debug("embedding cache entry failed to decrypt; treating as miss", exc_info=True)
        return None


# ---- stores ----

class EmbeddingCacheStore(Protocol):
    def get_many(self, keys: list[str]) -> dict[str, tuple[int, bytes]]: ...
    def put_many(self, rows: list[tuple[str, str, int, bytes]]) -> None: ...
    def touch(self, keys: list[str]) -> None: ...
    def prune(self, ttl_days: int) -> int: ...


class InMemoryEmbeddingCacheStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        # key -> (model, dims, blob, last_used_at epoch seconds)
        self._rows: dict[str, tuple[str, int, bytes, float]] = {}

    def get_many(self, keys: list[str]) -> dict[str, tuple[int, bytes]]:
        with self._lock:
            return {k: (r[1], r[2]) for k in keys if (r := self._rows.get(k)) is not None}

    def put_many(self, rows: list[tuple[str, str, int, bytes]]) -> None:
        now = time.time()
        with self._lock:
            for key, model, dims, blob in rows:
                existing = self._rows.get(key)
                # ON CONFLICT DO NOTHING, except a corrupt (dims-mismatched)
                # row is replaced — same as the Postgres store.
                if existing is None or existing[1] != dims or len(existing[2]) != len(blob):
                    self._rows[key] = (model, dims, blob, now)

    def touch(self, keys: list[str]) -> None:
        now = time.time()
        with self._lock:
            for k in keys:
                r = self._rows.get(k)
                if r is not None:
                    self._rows[k] = (r[0], r[1], r[2], now)

    def prune(self, ttl_days: int) -> int:
        cutoff = time.time() - ttl_days * 86400
        with self._lock:
            stale = [k for k, r in self._rows.items() if r[3] < cutoff]
            for k in stale:
                del self._rows[k]
        return len(stale)

    def __len__(self) -> int:
        return len(self._rows)


class PostgresEmbeddingCacheStore:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._schema_ready = False

    def _connect(self):
        import psycopg

        return psycopg.connect(self._dsn)

    def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS embedding_cache (
                        key          TEXT PRIMARY KEY,
                        model        TEXT NOT NULL,
                        dims         INT NOT NULL,
                        vector       BYTEA NOT NULL,
                        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        last_used_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS embedding_cache_last_used_idx "
                    "ON embedding_cache (last_used_at)"
                )
            conn.commit()
        self._schema_ready = True

    def get_many(self, keys: list[str]) -> dict[str, tuple[int, bytes]]:
        if not keys:
            return {}
        self._ensure_schema()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT key, dims, vector FROM embedding_cache WHERE key = ANY(%s)",
                    (list(keys),),
                )
                return {k: (int(d), bytes(v)) for k, d, v in cur.fetchall()}

    def put_many(self, rows: list[tuple[str, str, int, bytes]]) -> None:
        if not rows:
            return
        self._ensure_schema()
        with self._connect() as conn:
            with conn.cursor() as cur:
                # A row whose dims don't match what we just embedded is
                # corrupt/stale for this key — overwrite it; otherwise keep the
                # first writer (concurrent builds embed identical vectors).
                cur.executemany(
                    """
                    INSERT INTO embedding_cache (key, model, dims, vector)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (key) DO UPDATE
                        SET model = EXCLUDED.model, dims = EXCLUDED.dims,
                            vector = EXCLUDED.vector, last_used_at = NOW()
                        WHERE embedding_cache.dims <> EXCLUDED.dims
                           OR octet_length(embedding_cache.vector) <> octet_length(EXCLUDED.vector)
                    """,
                    rows,
                )
            conn.commit()

    def touch(self, keys: list[str]) -> None:
        if not keys:
            return
        self._ensure_schema()
        with self._connect() as conn:
            with conn.cursor() as cur:
                for i in range(0, len(keys), _TOUCH_CHUNK):
                    cur.execute(
                        "UPDATE embedding_cache SET last_used_at = NOW() WHERE key = ANY(%s)",
                        (list(keys[i:i + _TOUCH_CHUNK]),),
                    )
            conn.commit()

    def prune(self, ttl_days: int) -> int:
        self._ensure_schema()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM embedding_cache WHERE last_used_at < NOW() - make_interval(days => %s)",
                    (ttl_days,),
                )
                deleted = cur.rowcount
            conn.commit()
        return deleted


# ---- cache front ----

class EmbeddingCache:
    """Wraps a batch embed function: look up all keys in one query, embed only
    the misses, store them, bump last_used_at for the hits. Any store error
    degrades to plain embedding (the cache is an optimization, never a
    dependency)."""

    def __init__(self, store: EmbeddingCacheStore) -> None:
        self.store = store
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def reset_stats(self) -> None:
        with self._lock:
            self.hits = 0
            self.misses = 0

    def stats(self) -> dict[str, float | int]:
        with self._lock:
            hits, misses = self.hits, self.misses
        total = hits + misses
        return {
            "cache_hits": hits,
            "cache_misses": misses,
            "cache_hit_rate": round(hits / total, 4) if total else 0.0,
        }

    def _record(self, hits: int, misses: int) -> None:
        with self._lock:
            self.hits += hits
            self.misses += misses
        try:
            from app.core.prom_metrics import EMBEDDING_CACHE_HITS, EMBEDDING_CACHE_MISSES

            if hits:
                EMBEDDING_CACHE_HITS.inc(hits)
            if misses:
                EMBEDDING_CACHE_MISSES.inc(misses)
        except Exception:
            logger.debug("embedding cache metrics unavailable", exc_info=True)

    def embed(
        self,
        texts: list[str],
        embed_fn: Callable[[list[str]], list[list[float]]],
        *,
        model: str,
        revision: str,
        dims: int,
    ) -> list[list[float]]:
        if not texts:
            return []
        keys = [cache_key(model, revision, t) for t in texts]
        try:
            found = self.store.get_many(list(dict.fromkeys(keys)))
        except Exception:
            logger.warning("embedding cache lookup failed; embedding all %d texts", len(texts), exc_info=True)
            found = {}

        out: list[list[float] | None] = [None] * len(texts)
        hit_keys: list[str] = []
        for i, k in enumerate(keys):
            entry = found.get(k)
            if entry is None:
                continue
            stored_dims, blob = entry
            if stored_dims != dims:
                continue
            plain = _open(blob)
            vec = unpack_vector(plain, dims) if plain is not None else None
            if vec is None:
                continue
            out[i] = vec
            hit_keys.append(k)

        miss_idx = [i for i, v in enumerate(out) if v is None]
        if miss_idx:
            # Dedupe identical texts inside the batch — embed once.
            uniq: dict[str, int] = {}
            for i in miss_idx:
                uniq.setdefault(keys[i], i)
            uniq_items = list(uniq.items())
            vecs = embed_fn([texts[i] for _, i in uniq_items])
            by_key = {k: list(map(float, v)) for (k, _), v in zip(uniq_items, vecs, strict=True)}
            for i in miss_idx:
                out[i] = by_key[keys[i]]
            rows = [
                (k, model, dims, _seal(pack_vector(v)))
                for k, v in by_key.items()
                if len(v) == dims
            ]
            try:
                self.store.put_many(rows)
            except Exception:
                logger.warning("embedding cache insert failed (%d rows)", len(rows), exc_info=True)

        if hit_keys:
            try:
                self.store.touch(list(dict.fromkeys(hit_keys)))
            except Exception:
                logger.debug("embedding cache touch failed", exc_info=True)

        self._record(len(texts) - len(miss_idx), len(miss_idx))
        return out  # type: ignore[return-value]

    def prune(self, ttl_days: int) -> int:
        deleted = self.store.prune(ttl_days)
        logger.info("Embedding cache prune (ttl=%dd): %d rows", ttl_days, deleted)
        return deleted


class QueryEmbeddingLRU:
    """Small in-process LRU for query-time embeddings (no DB round trip)."""

    def __init__(self, maxsize: int = 512) -> None:
        self.maxsize = maxsize
        self._data: OrderedDict[str, list[float]] = OrderedDict()
        self._lock = threading.Lock()

    def get_or_compute(self, key: str, compute: Callable[[], list[float]]) -> list[float]:
        if self.maxsize <= 0:
            return compute()
        with self._lock:
            vec = self._data.get(key)
            if vec is not None:
                self._data.move_to_end(key)
                return vec
        vec = compute()
        with self._lock:
            self._data[key] = vec
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)
        return vec

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


# ---- process-wide singleton ----

_CACHE: EmbeddingCache | None = None
_CACHE_LOCK = threading.Lock()


def get_embedding_cache() -> EmbeddingCache | None:
    """None when EMBED_CACHE_ENABLED=false. Postgres-backed when the index
    metadata backend is postgres, else an in-process dict."""
    global _CACHE
    from app.core.config import settings

    if not getattr(settings, "embed_cache_enabled", True):
        return None
    with _CACHE_LOCK:
        if _CACHE is None:
            if settings.index_metadata_backend == "postgres":
                _CACHE = EmbeddingCache(PostgresEmbeddingCacheStore(settings.postgres_dsn))
            else:
                _CACHE = EmbeddingCache(InMemoryEmbeddingCacheStore())
        return _CACHE


def set_embedding_cache(cache: EmbeddingCache | None) -> None:
    """Test hook / explicit override."""
    global _CACHE
    with _CACHE_LOCK:
        _CACHE = cache


def prune_embedding_cache(ttl_days: int | None = None) -> int:
    from app.core.config import settings

    cache = get_embedding_cache()
    if cache is None:
        return 0
    days = ttl_days if ttl_days is not None else int(getattr(settings, "embed_cache_ttl_days", 30))
    return cache.prune(days)
