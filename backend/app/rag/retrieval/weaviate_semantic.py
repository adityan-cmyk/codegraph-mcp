import logging
import os
import threading
import uuid

from sentence_transformers import SentenceTransformer

import weaviate
from weaviate.classes.config import Configure, DataType, Property, Tokenization
from weaviate.classes.query import Filter, MetadataQuery

from app.schemas.codebase import CodeChunk, SemanticMatch

logger = logging.getLogger(__name__)

_UUID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_DNS, "oncall-assistant.local")

_EMBED_MODEL = None
_EMBED_MODEL_NAME = "BAAI/bge-base-en-v1.5"
# Hub commit the model is pinned to. The Dockerfile preloads exactly this
# revision (same EMBED_MODEL_REVISION build arg/env), so runtime loads hit the
# baked cache instead of resolving "main" — a re-pushed repo can't silently
# change the vectors. Bump both together and re-index.
_EMBED_MODEL_DEFAULT_REVISION = "a5beb1e3e68b9ab74eb54cfd186867f64f240e1a"
_EMBED_MODEL_REVISION = os.environ.get("EMBED_MODEL_REVISION") or _EMBED_MODEL_DEFAULT_REVISION
_EMBED_DIMENSIONS = 768
# index_meta_kv key holding the serving collection — written on every swap.
_ACTIVE_COLLECTION_META_KEY = "weaviate_active_collection"


def _get_embed_model():
    global _EMBED_MODEL
    if _EMBED_MODEL is None:
        logger.info("Loading sentence-transformers model (%s@%s)...", _EMBED_MODEL_NAME, _EMBED_MODEL_REVISION)
        _EMBED_MODEL = SentenceTransformer(_EMBED_MODEL_NAME, revision=_EMBED_MODEL_REVISION)
        logger.info("Model loaded: %s (dim=%d)", _EMBED_MODEL_NAME, _EMBED_DIMENSIONS)
    return _EMBED_MODEL


def _enrich_text(symbol_id: str, content: str) -> str:
    return f"module: {symbol_id}\n{content}"


def embed_texts(texts: list[str]) -> list[list[float]]:
    model = _get_embed_model()
    vecs = model.encode(
        texts,
        convert_to_numpy=True,
        normalize_embeddings=True,
        show_progress_bar=False,
        batch_size=64,
    )
    return vecs.tolist()


def embed_texts_cached(texts: list[str]) -> list[list[float]]:
    """embed_texts through the persistent embedding cache (keyed on the exact
    model input text + model name + revision); falls back to plain embedding
    when the cache is disabled."""
    from app.rag.embedding_cache import get_embedding_cache

    cache = get_embedding_cache()
    if cache is None:
        return embed_texts(texts)
    return cache.embed(
        texts, embed_texts,
        model=_EMBED_MODEL_NAME, revision=_EMBED_MODEL_REVISION, dims=_EMBED_DIMENSIONS,
    )


_QUERY_LRU = None


def embed_text(text: str) -> list[float]:
    """Query-time embedding: small in-process LRU, no DB round trip."""
    global _QUERY_LRU
    from app.rag.embedding_cache import QueryEmbeddingLRU, cache_key

    if _QUERY_LRU is None:
        from app.core.config import settings

        _QUERY_LRU = QueryEmbeddingLRU(int(getattr(settings, "embed_query_lru_size", 512)))
    key = cache_key(_EMBED_MODEL_NAME, _EMBED_MODEL_REVISION, text)
    return _QUERY_LRU.get_or_compute(key, lambda: embed_texts([text])[0])


def _code_chunk_schema():
    return [
        Property(name="symbol_id", data_type=DataType.TEXT, tokenization=Tokenization.FIELD),
        Property(name="file_path", data_type=DataType.TEXT, tokenization=Tokenization.FIELD),
        Property(name="language", data_type=DataType.TEXT, tokenization=Tokenization.FIELD),
        Property(name="kind", data_type=DataType.TEXT, tokenization=Tokenization.FIELD),
        Property(name="content", data_type=DataType.TEXT, tokenization=Tokenization.WORD),
        Property(name="start_line", data_type=DataType.INT),
        Property(name="end_line", data_type=DataType.INT),
        # multi-repo: the repository a chunk belongs to (filterable)
        Property(name="repo", data_type=DataType.TEXT, tokenization=Tokenization.FIELD),
    ]



def _obj_score(obj) -> float:
    """Distance -> score, but never lie: hybrid BM25 hits carry no vector
    distance (None), and `None or 0.0` used to turn them into flat 1.0s."""
    dist = getattr(obj.metadata, "distance", None) if obj.metadata else None
    if dist is not None:
        return max(0.0, 1.0 - float(dist))
    raw = getattr(obj.metadata, "score", None) if obj.metadata else None
    if isinstance(raw, (int, float)):
        return max(0.0, min(1.0, float(raw)))
    return 0.5

class WeaviateSemanticIndex:
    def __init__(self, url: str = "http://localhost:8080") -> None:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        self._host = parsed.hostname or "localhost"
        self._port = parsed.port or 8080
        self._client = None
        self._active_collection = "CodeChunk"
        self._shadow_collection: str | None = None
        self._lock = threading.Lock()
        self._collection_history: list[str] = []
        self._rolled_back_from: str | None = None
        self._progress_total = 0
        self._progress_done = 0
        self._progress_cache_hits = 0
        self._progress_cache_misses = 0

    def _load_persisted_active_collection(self) -> str | None:
        try:
            from app.core.index_store import index_metadata_store

            return index_metadata_store.get_meta(_ACTIVE_COLLECTION_META_KEY)
        except Exception:
            logger.warning("Could not read persisted active collection", exc_info=True)
            return None

    def _persist_active_collection(self, name: str) -> None:
        try:
            from app.core.index_store import index_metadata_store

            index_metadata_store.set_meta(_ACTIVE_COLLECTION_META_KEY, name)
        except Exception:
            logger.warning("Could not persist active collection '%s'", name, exc_info=True)

    def _load_startup_collection(self) -> str | None:
        """active_build pointer first; the index_meta_kv mirror only when the
        pointer is absent or the mirror was clearly written later (an image
        without the pointer swapped last)."""
        from app.indexer.pointer import choose_startup_value, read_pointer_safe

        pointer = read_pointer_safe()
        mirror_value, mirror_at = None, None
        try:
            from app.core.index_store import index_metadata_store

            entry = index_metadata_store.get_meta_entry(_ACTIVE_COLLECTION_META_KEY)
            if entry:
                mirror_value, mirror_at = entry
        except Exception:
            logger.warning("Could not read persisted active collection", exc_info=True)
        return choose_startup_value(
            pointer.weaviate_collection if pointer else None,
            pointer.updated_at if pointer else None,
            mirror_value, mirror_at, what="weaviate_collection",
        )

    def _detect_active_collection(self) -> str:
        try:
            client = self._get_client()
            collections = client.collections.list_all()
            # The pointer persisted at swap time wins. The count heuristic
            # below is only a fallback for stores predating it — it picked a
            # half-built shadow that happened to hold more objects.
            persisted = self._load_startup_collection()
            if persisted and persisted in collections:
                return persisted
            if persisted:
                logger.warning("Persisted active collection '%s' is missing — falling back to heuristic", persisted)
            if "CodeChunk" not in collections and "CodeChunkB" in collections:
                logger.info("CodeChunk missing, CodeChunkB exists — using CodeChunkB as active")
                return "CodeChunkB"
            if "CodeChunk" in collections and "CodeChunkB" in collections:
                cc = client.collections.get("CodeChunk")
                ccb = client.collections.get("CodeChunkB")
                cc_count = cc.aggregate.over_all().total_count
                ccb_count = ccb.aggregate.over_all().total_count
                if ccb_count > cc_count:
                    logger.info("CodeChunkB has %d objects vs CodeChunk has %d — using CodeChunkB", ccb_count, cc_count)
                    return "CodeChunkB"
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)
        return "CodeChunk"

    def _get_client(self):
        if self._client is None:
            from weaviate.classes.init import AdditionalConfig, Auth, Timeout

            from app.core.config import settings as _settings

            # API-key auth (compose: AUTHENTICATION_APIKEY_*, anonymous
            # access disabled). Unset = anonymous, for local dev only.
            api_key = _settings.weaviate_api_key
            self._client = weaviate.connect_to_local(
                host=self._host,
                port=self._port,
                auth_credentials=Auth.api_key(api_key) if api_key else None,
                additional_config=AdditionalConfig(
                    timeout=Timeout(init=60, query=180, insert=600),
                ),
            )
            self._ensure_schema()
            self._active_collection = self._detect_active_collection()
        return self._client

    def _create_code_chunk_collection(self, name: str) -> None:
        client = self._get_client()
        collections = client.collections.list_all()
        if name not in collections:
            client.collections.create(
                name=name,
                properties=_code_chunk_schema(),
                vectorizer_config=Configure.Vectorizer.none(),
            )
            return
        self._ensure_repo_property(name)

    def _ensure_repo_property(self, name: str) -> None:
        """Collections created before multi-repo lack `repo`: add it (objects
        written before keep it unset — a repo filter needs a full re-index,
        which switching to several repos requires anyway)."""
        try:
            collection = self._get_client().collections.get(name)
            existing = {p.name for p in collection.config.get().properties}
            if "repo" not in existing:
                collection.config.add_property(
                    Property(name="repo", data_type=DataType.TEXT, tokenization=Tokenization.FIELD)
                )
        except Exception:
            logger.debug("could not add repo property to %s", name, exc_info=True)

    def _ensure_schema(self) -> None:
        if self._client is None:
            return
        self._create_code_chunk_collection(self._active_collection)

    # ---- zero-downtime rebuild ----

    def next_shadow_collection_name(self) -> str:
        return "CodeChunkB" if self._active_collection == "CodeChunk" else "CodeChunk"

    def get_shadow_collection_name(self) -> str | None:
        return self._shadow_collection

    def follow_collection(self, name: str) -> bool:
        """Serve reads from `name` because the active-build pointer says so
        (API process, INDEXER_MODE=external). Read-only: persists nothing,
        creates nothing. Refuses a collection that does not exist."""
        try:
            if name not in self._get_client().collections.list_all():
                logger.error("Active-build pointer names collection '%s' but it does not exist — not following", name)
                return False
        except Exception:
            logger.warning("Could not list collections — not following '%s' yet", name, exc_info=True)
            return False
        with self._lock:
            old = self._active_collection
            self._active_collection = name
            self._collection_history = []  # the writer owns rollback
            if hasattr(self, '_collection_cache'):
                self._collection_cache.pop(old, None)
        logger.warning("Following active-build pointer: collection '%s' -> '%s'", old, name)
        return True

    def begin_rebuild(self) -> None:
        """Create a shadow collection so reads keep hitting the old one.

        Retention: the shadow name IS the previous build's collection (the two
        names alternate), so the previous collection — the rollback target —
        survives until exactly this point: the NEXT rebuild's begin. Refused
        while a live API process still reports serving that collection
        (external indexer: a server that has not followed the pointer yet)."""
        from app.indexer.retention import wait_until_unserved

        _gens, unserved = wait_until_unserved(collection=self.next_shadow_collection_name())
        if not unserved:
            raise RuntimeError(
                f"collection '{self.next_shadow_collection_name()}' is still served by a live API process — "
                "refusing to wipe it for a shadow rebuild"
            )
        with self._lock:
            shadow_name = "CodeChunkB" if self._active_collection == "CodeChunk" else "CodeChunk"
            # about to be wiped — no longer a rollback target
            self._collection_history = [c for c in self._collection_history if c != shadow_name]
            self._rolled_back_from = None
            try:
                self._get_client().collections.delete(shadow_name)
            except Exception:
                logger.debug("non-fatal error swallowed", exc_info=True)
            self._create_code_chunk_collection(shadow_name)
            self._shadow_collection = shadow_name
            logger.info(
                "Shadow collection '%s' created for zero-downtime rebuild (active: '%s')",
                shadow_name, self._active_collection,
            )

    def commit_rebuild(self) -> None:
        """Atomically swap shadow -> active. Old collection is kept for rollback."""
        with self._lock:
            if not self._shadow_collection:
                logger.warning("commit_rebuild called but no shadow collection is set")
                return
            old = self._active_collection
            # Only the immediately previous collection still holds data (the
            # other name is the one just committed), so history depth is 1.
            self._collection_history = [old]
            self._active_collection = self._shadow_collection
            self._shadow_collection = None
            if hasattr(self, '_collection_cache'):
                self._collection_cache.pop(old, None)
            self._persist_active_collection(self._active_collection)
            logger.info(
                "Swapped active collection '%s' -> '%s' (old kept for rollback, history depth=%d)",
                old, self._active_collection, len(self._collection_history),
            )

    def abort_rebuild(self) -> None:
        """Abandon an in-flight shadow rebuild. Without this a failed rebuild
        left _shadow_collection set and every later incremental upsert/delete
        went to the invisible shadow. Best-effort deletes the shadow."""
        with self._lock:
            shadow = self._shadow_collection
            self._shadow_collection = None
            if not shadow:
                return
            if hasattr(self, '_collection_cache'):
                self._collection_cache.pop(shadow, None)
            try:
                self._get_client().collections.delete(shadow)
            except Exception:
                logger.warning("Failed to delete aborted shadow collection '%s'", shadow, exc_info=True)
            logger.warning("Aborted semantic rebuild — shadow '%s' discarded, '%s' still active",
                           shadow, self._active_collection)

    def _retained_previous_collection(self) -> str | None:
        """The other collection name when it still exists with data — the
        rollback target after a restart emptied the in-process history."""
        other = "CodeChunkB" if self._active_collection == "CodeChunk" else "CodeChunk"
        if other == self._rolled_back_from:
            return None  # that is the NEWER build we just rolled back from
        try:
            client = self._get_client()
            if other not in client.collections.list_all():
                return None
            total = client.collections.get(other).aggregate.over_all().total_count
            return other if total else None
        except Exception:
            logger.warning("Could not inspect retained collection '%s'", other, exc_info=True)
            return None

    def rollback_collection(self) -> str | None:
        """Rollback to the previous active collection. Returns the restored name or None.

        Refuses while a shadow rebuild is in flight: the shadow reuses the
        previous collection's name, so "rolling back" would serve it half-built."""
        with self._lock:
            if self._shadow_collection:
                logger.warning("Rollback refused: shadow rebuild into '%s' in progress", self._shadow_collection)
                return None
            if not self._collection_history:
                retained = self._retained_previous_collection()
                if retained is None:
                    logger.warning("Rollback attempted but no collection history available")
                    return None
                self._collection_history.append(retained)
            current = self._active_collection
            previous = self._collection_history.pop()
            self._rolled_back_from = current
            self._active_collection = previous
            self._persist_active_collection(previous)
            logger.warning("Rolled back collection '%s' -> '%s'", current, previous)
            return previous

    def get_active_collection_name(self) -> str:
        return self._active_collection

    def reset(self) -> None:
        """Reset all documents (test helper)."""
        from app.core.test_guard import refuse_reset_under_pytest
        refuse_reset_under_pytest("Weaviate semantic index")
        self.reset_documents()

    def reset_documents(self) -> None:
        """Empty the index via the shadow pattern: swap to a fresh, empty
        collection (the old one stays in history for rollback). Beginning
        without committing left a dangling shadow that swallowed every later
        write."""
        self.begin_rebuild()
        self.commit_rebuild()

    # ---- writes ----

    def _get_collection(self, name: str):
        if not hasattr(self, '_collection_cache'):
            self._collection_cache = {}
        if name not in self._collection_cache:
            self._collection_cache[name] = self._get_client().collections.get(name)
        return self._collection_cache[name]

    def upsert_chunks(self, chunks: list[CodeChunk]) -> None:
        from app.core.repos import chunk_repo

        write_name = self._shadow_collection or self._active_collection
        collection = self._get_collection(write_name)
        batch_size = 20
        embed_batch_size = 64

        self._progress_total = len(chunks)
        self._progress_done = 0
        self._progress_cache_hits = 0
        self._progress_cache_misses = 0
        from app.rag.embedding_cache import get_embedding_cache

        cache = get_embedding_cache()
        for i in range(0, len(chunks), embed_batch_size):
            batch_chunks = chunks[i:i + embed_batch_size]
            # The cache key is the exact enriched model input, not raw content.
            enriched = [_enrich_text(c.symbol_id, c.content) for c in batch_chunks]
            before = (cache.hits, cache.misses) if cache is not None else (0, 0)
            embeddings = embed_texts_cached(enriched)
            if cache is not None:
                self._progress_cache_hits += max(0, cache.hits - before[0])
                self._progress_cache_misses += max(0, cache.misses - before[1])

            with collection.batch.fixed_size(batch_size=batch_size) as batch:
                for chunk, vec in zip(batch_chunks, embeddings, strict=False):
                    obj_uuid = str(uuid.uuid5(_UUID_NAMESPACE, chunk.symbol_id))
                    batch.add_object(
                        properties={
                            "symbol_id": chunk.symbol_id,
                            "file_path": chunk.file_path,
                            "language": chunk.language,
                            "kind": chunk.kind,
                            "content": chunk.content,
                            "start_line": chunk.start_line,
                            "end_line": chunk.end_line,
                            "repo": chunk_repo(chunk),
                        },
                        uuid=obj_uuid,
                        vector=vec,
                    )
            failed = batch.number_errors
            if failed:
                logger.warning("Batch insert: %d objects failed out of %d chunks (batch %d)", failed, len(batch_chunks), i // embed_batch_size)
            try:
                from app.core.prom_metrics import BUILD_BATCHES
                BUILD_BATCHES.inc()
            except Exception:
                logger.debug("non-fatal error swallowed", exc_info=True)
            logger.info("Embedded and inserted %d/%d chunks (collection: %s)", min(i + embed_batch_size, len(chunks)), len(chunks), write_name)
            self._progress_done = min(i + embed_batch_size, len(chunks))

    def delete_chunks(self, symbol_ids: list[str]) -> None:
        """Remove chunks for symbols deleted from source — incremental updates
        used to upsert only, leaving deleted symbols searchable forever."""
        if not symbol_ids:
            return
        write_name = self._shadow_collection or self._active_collection
        collection = self._get_collection(write_name)
        for sid in symbol_ids:
            obj_uuid = str(uuid.uuid5(_UUID_NAMESPACE, sid))
            try:
                collection.data.delete_by_id(obj_uuid)
            except Exception:
                logger.debug("delete_chunks: %s not in %s", sid, write_name, exc_info=True)

    def get_rebuild_progress(self) -> dict | None:
        """Embedding progress for an in-flight rebuild, else None."""
        total = getattr(self, "_progress_total", 0)
        done = getattr(self, "_progress_done", 0)
        if not total or done >= total:
            return None
        hits = getattr(self, "_progress_cache_hits", 0)
        misses = getattr(self, "_progress_cache_misses", 0)
        looked_up = hits + misses
        return {
            "chunks_done": done,
            "chunks_total": total,
            "percent": round(100.0 * done / total, 1),
            "embedding_cache_hits": hits,
            "embedding_cache_misses": misses,
            "embedding_cache_hit_rate": round(hits / looked_up, 4) if looked_up else None,
        }

    # ---- reads (always hit active collection) ----

    def query_chunks(self, query: str, limit: int = 5, collection_name: str | None = None,
                     repo: str | None = None) -> list[SemanticMatch]:
        """Hybrid search on the active collection — or on `collection_name`
        (the pre-swap eval gate scores the shadow before it is promoted).
        repo: restrict to one repository (multi-repo `repo` property)."""
        collection = self._get_client().collections.get(collection_name or self._active_collection)
        query_vec = embed_text(query)

        kwargs: dict = {}
        if repo:
            kwargs["filters"] = Filter.by_property("repo").equal(repo)
        response = collection.query.hybrid(
            query=query,
            vector=query_vec,
            alpha=0.5,
            limit=limit,
            return_metadata=MetadataQuery(distance=True, score=True),
            **kwargs,
        )

        results: list[SemanticMatch] = []
        for obj in response.objects:
            score = _obj_score(obj)
            results.append(
                SemanticMatch(
                    symbol_id=obj.properties["symbol_id"],
                    score=score,
                    content=obj.properties["content"],
                    source=obj.properties["file_path"],
                )
            )
        return results

    def get_stats(self) -> dict[str, int]:
        try:
            chunks = self._get_client().collections.get(self._active_collection)
            chunk_agg = chunks.aggregate.over_all()
            return {
                "semantic_documents": chunk_agg.total_count if hasattr(chunk_agg, 'total_count') else 0,
                "resolved_error_documents": 0,
            }
        except Exception:
            return {"semantic_documents": 0, "resolved_error_documents": 0}

    def has_symbol(self, symbol_id: str) -> bool:
        collection = self._get_client().collections.get(self._active_collection)
        try:
            response = collection.query.fetch_objects(
                filters=Filter.by_property("symbol_id").equal(symbol_id),
                limit=1,
            )
            return len(response.objects) > 0
        except Exception:
            return False

    def get_chunk(self, symbol_id: str) -> CodeChunk | None:
        collection = self._get_client().collections.get(self._active_collection)
        try:
            response = collection.query.fetch_objects(
                filters=Filter.by_property("symbol_id").equal(symbol_id),
                limit=1,
            )
            if not response.objects:
                return None
            obj = response.objects[0]
            return CodeChunk(
                symbol_id=obj.properties["symbol_id"],
                file_path=obj.properties["file_path"],
                language=obj.properties["language"],
                kind=obj.properties["kind"],
                content=obj.properties["content"],
                start_line=obj.properties["start_line"],
                end_line=obj.properties["end_line"],
                repo=_multi_repo_name(obj.properties.get("repo")),
            )
        except Exception:
            return None

    def close(self) -> None:
        if self._client is not None:
            self._client.close()


def _multi_repo_name(value) -> str:
    """CodeChunk.repo from the stored property: set only with several repos
    (single-repo chunks keep repo='' exactly as before)."""
    try:
        from app.core.repos import is_multi_repo

        return str(value or "") if is_multi_repo() else ""
    except Exception:
        return ""
