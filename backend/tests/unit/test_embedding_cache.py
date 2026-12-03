import time
import unittest

from app.rag import embedding_cache as ec
from app.rag.embedding_cache import (
    EmbeddingCache,
    InMemoryEmbeddingCacheStore,
    QueryEmbeddingLRU,
    cache_key,
    pack_vector,
)

DIMS = 4


class FakeEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return [[float(len(t)), 1.0, 2.0, 3.0] for t in texts]

    @property
    def embedded(self) -> list[str]:
        return [t for call in self.calls for t in call]


def _embed(cache, fn, texts, *, model="m", revision="r1", dims=DIMS):
    return cache.embed(texts, fn, model=model, revision=revision, dims=dims)


class EmbeddingCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryEmbeddingCacheStore()
        self.cache = EmbeddingCache(self.store)

    def test_key_is_model_revision_and_exact_text(self) -> None:
        k = cache_key("m", "r1", "abc")
        self.assertEqual(k, cache_key("m", "r1", "abc"))
        self.assertNotEqual(k, cache_key("m", "r2", "abc"))
        self.assertNotEqual(k, cache_key("m2", "r1", "abc"))
        self.assertNotEqual(k, cache_key("m", "r1", "abc "))

    def test_misses_are_embedded_and_stored(self) -> None:
        fn = FakeEmbedder()
        out = _embed(self.cache, fn, ["a", "bb"])
        self.assertEqual(fn.embedded, ["a", "bb"])
        self.assertEqual(out, [[1.0, 1.0, 2.0, 3.0], [2.0, 1.0, 2.0, 3.0]])
        self.assertEqual(len(self.store), 2)
        self.assertEqual(self.cache.stats()["cache_misses"], 2)

    def test_hits_skip_embedding(self) -> None:
        fn = FakeEmbedder()
        _embed(self.cache, fn, ["a", "bb"])
        fn2 = FakeEmbedder()
        out = _embed(self.cache, fn2, ["bb", "ccc", "a"])
        self.assertEqual(fn2.embedded, ["ccc"])  # only the miss
        self.assertEqual([v[0] for v in out], [2.0, 3.0, 1.0])  # order preserved
        stats = self.cache.stats()
        self.assertEqual((stats["cache_hits"], stats["cache_misses"]), (2, 3))

    def test_duplicate_texts_in_batch_embedded_once(self) -> None:
        fn = FakeEmbedder()
        out = _embed(self.cache, fn, ["x", "x", "x"])
        self.assertEqual(fn.embedded, ["x"])
        self.assertEqual(len(out), 3)

    def test_model_revision_change_misses(self) -> None:
        _embed(self.cache, FakeEmbedder(), ["a"], revision="r1")
        fn = FakeEmbedder()
        _embed(self.cache, fn, ["a"], revision="r2")
        self.assertEqual(fn.embedded, ["a"])
        fn3 = FakeEmbedder()
        _embed(self.cache, fn3, ["a"], model="other", revision="r1")
        self.assertEqual(fn3.embedded, ["a"])

    def test_dims_mismatch_entry_ignored_and_replaced(self) -> None:
        key = cache_key("m", "r1", "a")
        # stored with wrong dims column
        self.store.put_many([(key, "m", 3, pack_vector([9.0, 9.0, 9.0]))])
        fn = FakeEmbedder()
        out = _embed(self.cache, fn, ["a"])
        self.assertEqual(fn.embedded, ["a"])
        self.assertEqual(out[0], [1.0, 1.0, 2.0, 3.0])
        # corrupt row was overwritten → next lookup hits
        fn2 = FakeEmbedder()
        _embed(self.cache, fn2, ["a"])
        self.assertEqual(fn2.embedded, [])

    def test_byte_length_mismatch_ignored(self) -> None:
        key = cache_key("m", "r1", "a")
        self.store._rows[key] = ("m", DIMS, b"\x00" * 7, time.time())
        fn = FakeEmbedder()
        _embed(self.cache, fn, ["a"])
        self.assertEqual(fn.embedded, ["a"])

    def test_store_failure_degrades_to_plain_embedding(self) -> None:
        class Broken(InMemoryEmbeddingCacheStore):
            def get_many(self, keys):
                raise RuntimeError("db down")

            def put_many(self, rows):
                raise RuntimeError("db down")

        cache = EmbeddingCache(Broken())
        fn = FakeEmbedder()
        out = _embed(cache, fn, ["a", "b"])
        self.assertEqual(len(out), 2)
        self.assertEqual(fn.embedded, ["a", "b"])

    def test_hits_touch_last_used(self) -> None:
        _embed(self.cache, FakeEmbedder(), ["a"])
        key = cache_key("m", "r1", "a")
        m, d, b, _ = self.store._rows[key]
        self.store._rows[key] = (m, d, b, 0.0)
        _embed(self.cache, FakeEmbedder(), ["a"])
        self.assertGreater(self.store._rows[key][3], 0.0)

    def test_prune_removes_only_stale(self) -> None:
        _embed(self.cache, FakeEmbedder(), ["old", "new"])
        old = cache_key("m", "r1", "old")
        m, d, b, _ = self.store._rows[old]
        self.store._rows[old] = (m, d, b, time.time() - 31 * 86400)
        self.assertEqual(self.cache.prune(30), 1)
        self.assertNotIn(old, self.store._rows)
        self.assertIn(cache_key("m", "r1", "new"), self.store._rows)

    def test_prune_embedding_cache_uses_singleton(self) -> None:
        ec.set_embedding_cache(self.cache)
        try:
            _embed(self.cache, FakeEmbedder(), ["old"])
            old = cache_key("m", "r1", "old")
            m, d, b, _ = self.store._rows[old]
            self.store._rows[old] = (m, d, b, time.time() - 40 * 86400)
            self.assertEqual(ec.prune_embedding_cache(), 1)
        finally:
            ec.set_embedding_cache(None)

    def test_metrics_counters_increment(self) -> None:
        from app.core.prom_metrics import EMBEDDING_CACHE_HITS, EMBEDDING_CACHE_MISSES

        h0 = EMBEDDING_CACHE_HITS._value.get()
        m0 = EMBEDDING_CACHE_MISSES._value.get()
        _embed(self.cache, FakeEmbedder(), ["a"])
        _embed(self.cache, FakeEmbedder(), ["a"])
        self.assertEqual(EMBEDDING_CACHE_HITS._value.get() - h0, 1)
        self.assertEqual(EMBEDDING_CACHE_MISSES._value.get() - m0, 1)


class QueryLRUTests(unittest.TestCase):
    def test_lru_evicts_and_reuses(self) -> None:
        lru = QueryEmbeddingLRU(maxsize=2)
        calls: list[str] = []

        def comp(k):
            return lambda: calls.append(k) or [1.0]

        lru.get_or_compute("a", comp("a"))
        lru.get_or_compute("b", comp("b"))
        lru.get_or_compute("a", comp("a"))  # hit, a most recent
        lru.get_or_compute("c", comp("c"))  # evicts b
        lru.get_or_compute("b", comp("b"))
        self.assertEqual(calls, ["a", "b", "c", "b"])


class WeaviateIntegrationTests(unittest.TestCase):
    def test_upsert_uses_cache_and_reports_hit_rate(self) -> None:
        try:
            from app.rag.retrieval import weaviate_semantic as ws
        except ImportError as exc:  # pragma: no cover - optional heavy deps
            self.skipTest(f"weaviate deps unavailable: {exc}")
        from unittest import mock

        from app.schemas.codebase import CodeChunk

        cache = EmbeddingCache(InMemoryEmbeddingCacheStore())
        ec.set_embedding_cache(cache)
        embedded: list[str] = []

        def fake_embed(texts):
            embedded.extend(texts)
            return [[0.0] * ws._EMBED_DIMENSIONS for _ in texts]

        class FakeBatch:
            number_errors = 0

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def add_object(self, **kw):
                pass

        coll = mock.MagicMock()
        coll.batch.fixed_size.return_value = FakeBatch()
        idx = ws.WeaviateSemanticIndex("http://localhost:1")
        idx._collection_cache = {"CodeChunk": coll}

        def chunk(i):
            return CodeChunk(
                symbol_id=f"s{i}", file_path="f.rs", language="rust", kind="function",
                content=f"fn s{i}() {{}}", start_line=1, end_line=2,
            )

        seen_progress = []
        orig_add = FakeBatch.add_object

        def spy_add(self_, **kw):
            seen_progress.append(idx.get_rebuild_progress())
            return orig_add(self_, **kw)

        try:
            with mock.patch.object(ws, "embed_texts", side_effect=fake_embed), \
                    mock.patch.object(FakeBatch, "add_object", spy_add):
                idx.upsert_chunks([chunk(i) for i in range(3)])
                self.assertEqual(len(embedded), 3)
                self.assertTrue(embedded[0].startswith("module: s0\n"))  # enriched text is keyed
                embedded.clear()
                idx.upsert_chunks([chunk(i) for i in range(4)] * 20)  # 80 chunks, 2 batches
                self.assertEqual(embedded, ["module: s3\nfn s3() {}"])
            prog = [p for p in seen_progress if p and p.get("embedding_cache_hit_rate") is not None]
            self.assertTrue(prog)
            # batch 1: s3 x16 miss (per text), 48 hits; batch 2: 16 hits
            self.assertEqual(prog[-1]["embedding_cache_hit_rate"], 0.8)
        finally:
            ec.set_embedding_cache(None)


if __name__ == "__main__":
    unittest.main()
