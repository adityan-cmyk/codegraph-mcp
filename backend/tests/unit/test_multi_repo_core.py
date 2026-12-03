"""Multi-repo (CODEGRAPH_REPOS): config, id namespacing, single-repo
regression, same-path/same-name repos not colliding, repo filters on the
search/file tools. Full indexes run against the in-memory backends forced by
tests/unit/conftest.py."""

import json
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.core import repos
from app.core.config import settings
from app.core.index_store import index_metadata_store
from app.rag.retrieval.graph import graph_index
from app.rag.retrieval.semantic import semantic_index

RUST_LIB = (
    "pub fn handle() {\n"
    "    helper();\n"
    "}\n"
    "\n"
    "fn helper() {\n"
    "    let x = 1;\n"
    "}\n"
)


def write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def reset_all() -> None:
    semantic_index.reset()
    graph_index.reset()
    index_metadata_store.reset()
    from app.rag.languages import reset_caches

    reset_caches()
    repos.reset_cache()


@contextmanager
def repo_env(root: str, cfg: list[dict] | None, languages: str = "rust", links: str = "auto",
             codebase_root: str | None = None):
    """CODEGRAPH_REPOS=cfg (None = unset) with `root` as the only allowed root."""
    with ExitStack() as stack:
        stack.enter_context(patch.object(settings, "codegraph_repos", json.dumps(cfg) if cfg else ""))
        stack.enter_context(patch.object(settings, "indexing_allowed_roots", [root]))
        stack.enter_context(patch.object(settings, "codebase_root_path", codebase_root))
        stack.enter_context(patch.object(settings, "codegraph_languages", languages))
        stack.enter_context(patch.object(settings, "codegraph_http_links", links))
        stack.enter_context(patch("app.mcp.tools._common._stale_index_warning", return_value=None))
        repos.reset_cache()
        try:
            yield
        finally:
            repos.reset_cache()


class SeparatorAndConfigTests(unittest.TestCase):
    def tearDown(self) -> None:
        repos.reset_cache()

    def test_unset_is_one_implicit_repo(self) -> None:
        with patch.object(settings, "codegraph_repos", ""), patch.object(settings, "codegraph_repo_name", "core"), \
                patch.object(settings, "codebase_root_path", "/repos/codebase"):
            repos.reset_cache()
            cfgs = repos.configured_repos()
            self.assertEqual(len(cfgs), 1)
            self.assertEqual((cfgs[0].name, cfgs[0].path, cfgs[0].implicit), ("core", "/repos/codebase", True))
            self.assertFalse(repos.is_multi_repo())
            # single repo: ids never get a prefix
            self.assertEqual(repos.qualify("core", "crates::x::Foo"), "crates::x::Foo")
            self.assertIsNone(repos.id_prefix("core"))
            self.assertEqual(repos.repo_of("crates::x::Foo"), "core")

    def test_separator_round_trip_and_short_names(self) -> None:
        cfg = [{"name": "api", "path": "/repos/api"}, {"name": "web-app.v2", "path": "/repos/web"}]
        with patch.object(settings, "codegraph_repos", json.dumps(cfg)):
            repos.reset_cache()
            for local in ("crates::billing::settle::process_payment", "acme.billing.service::BillingService::charge",
                          "com.acme.billing::InvoiceService::total", "src/components/Button::Button",
                          "sql::column::users::id"):
                stored = repos.qualify("web-app.v2", local)
                self.assertEqual(stored, f"web-app.v2//{local}")
                self.assertEqual(repos.split_id(stored), ("web-app.v2", local))
                self.assertEqual(stored.split("::")[-1], local.split("::")[-1], "short name unchanged")
                # no existing id syntax contains the separator
                self.assertFalse(repos.has_repo_prefix(local))
                self.assertEqual(repos.qualify("web-app.v2", stored), stored, "idempotent")
            from app.rag.indexing_service import _symbol_name

            self.assertEqual(_symbol_name("api//crates::x::Foo"), "Foo")
            self.assertEqual(repos.repo_of("api//crates::x::Foo"), "api")

    def test_invalid_configs_rejected(self) -> None:
        bad = [
            "not json",
            json.dumps({"name": "a", "path": "/x"}),
            json.dumps([{"name": "a/b", "path": "/x"}]),
            json.dumps([{"name": "a:b", "path": "/x"}]),
            json.dumps([{"name": "a", "path": "/x"}, {"name": "a", "path": "/y"}]),
            json.dumps([{"name": "a", "path": "/x"}, {"name": "b", "path": "/x"}]),
            json.dumps([{"name": "a"}]),
            json.dumps([{"name": "a", "path": "/x", "lang": "rust"}]),
        ]
        for raw in bad:
            with self.assertRaises(repos.RepoConfigError, msg=raw):
                repos.parse_repos(raw)
        from app.rag.languages import UnknownLanguageError

        with self.assertRaises(UnknownLanguageError):
            repos.parse_repos(json.dumps([{"name": "a", "path": "/x", "languages": "cobol"}]))

    def test_repo_paths_must_be_within_allowed_roots(self) -> None:
        from app.rag.indexing_service import IndexingSecurityError, index_rust_repository

        reset_all()
        with TemporaryDirectory() as allowed, TemporaryDirectory() as outside:
            write_tree(Path(allowed) / "a", {"src/lib.rs": RUST_LIB})
            write_tree(Path(outside), {"src/lib.rs": RUST_LIB})
            cfg = [{"name": "a", "path": f"{allowed}/a"}, {"name": "b", "path": outside}]
            with repo_env(allowed, cfg), self.assertRaises(IndexingSecurityError):
                index_rust_repository()
        self.assertIsNone(index_metadata_store.load_snapshot())


class SingleRepoRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_all()

    def test_ids_and_tool_outputs_unchanged(self) -> None:
        from app.mcp.tools.content import get_symbols_in_file
        from app.mcp.tools.search import search_symbols
        from app.rag.indexing_service import index_rust_repository

        with TemporaryDirectory() as d:
            write_tree(Path(d), {"src/lib.rs": RUST_LIB})
            with repo_env(d, None, codebase_root=d):
                index_rust_repository(d)
                snap = index_metadata_store.load_snapshot()
                ids = {c.symbol_id for c in snap.chunks}
                self.assertIn("lib::handle", ids)
                self.assertFalse(any("//" in i for i in ids))
                self.assertTrue(all(c.repo == "" for c in snap.chunks))
                self.assertEqual(snap.repo_commits, {})
                # model dumps carry no repo key (golden digests stay identical)
                self.assertNotIn("repo", snap.chunks[0].model_dump())
                self.assertNotIn("repo", snap.graph_edges[0].model_dump())
                plain = search_symbols("helper")
                self.assertEqual(plain["symbols"][0]["symbol_id"], "lib::helper")
                self.assertNotIn("repo", plain["symbols"][0])
                # the implicit repo's name is accepted and changes nothing
                self.assertEqual(search_symbols("helper", repo="default"), plain)
                self.assertIn("error", search_symbols("helper", repo="other"))
                in_file = get_symbols_in_file("src/lib.rs")
                self.assertNotIn("repo", in_file)
                self.assertEqual({x["symbol_id"] for x in in_file["symbols"] if x["kind"] != "file_summary"},
                                 {"lib::handle", "lib::helper"})
                self.assertEqual(graph_index.get_blast_radius("lib::helper").upstream, ["lib::handle"])


class TwoReposTests(unittest.TestCase):
    """Same file path + same symbol names in two repos."""

    def setUp(self) -> None:
        reset_all()
        self._tmp = TemporaryDirectory()
        self.root = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        for name in ("alpha", "beta"):
            write_tree(Path(self.root) / name, {"src/lib.rs": RUST_LIB})
        write_tree(Path(self.root) / "alpha", {"src/only_alpha.rs": "pub fn alpha_only() {\n    let y = 2;\n}\n"})
        self.cfg = [{"name": "alpha", "path": f"{self.root}/alpha"}, {"name": "beta", "path": f"{self.root}/beta"}]

    def _index(self):
        from app.rag.indexing_service import index_rust_repository

        index_rust_repository()
        return index_metadata_store.load_snapshot()

    def test_ids_prefixed_and_isolated(self) -> None:
        with repo_env(self.root, self.cfg):
            snap = self._index()
            ids = {c.symbol_id for c in snap.chunks}
            for name in ("alpha", "beta"):
                self.assertIn(f"{name}//lib::handle", ids)
                self.assertIn(f"{name}//lib::helper", ids)
            self.assertEqual({c.repo for c in snap.chunks}, {"alpha", "beta"})
            self.assertTrue(all(c.symbol_id.startswith(c.repo + "//") for c in snap.chunks))
            # file paths stay repo-relative
            self.assertEqual({c.file_path for c in snap.chunks if c.repo == "beta"}, {"src/lib.rs"})
            # no edge crosses repos (only http_route links may)
            for e in snap.graph_edges:
                self.assertEqual(e.source_symbol_id.split("//")[0], e.target_symbol_id.split("//")[0])
                self.assertEqual(e.repo, e.source_symbol_id.split("//")[0])
            self.assertEqual(graph_index.get_blast_radius("alpha//lib::helper").upstream, ["alpha//lib::handle"])
            self.assertEqual(graph_index.get_blast_radius("beta//lib::helper").upstream, ["beta//lib::handle"])
            self.assertEqual(set(snap.repo_commits), {"alpha", "beta"})
            self.assertEqual(snap.files_indexed, 3)

    def test_search_tools_repo_filter(self) -> None:
        from app.mcp.tools.search import search, search_symbols, search_symbols_batch, search_symbols_enhanced

        with repo_env(self.root, self.cfg):
            self._index()
            both = search_symbols("helper")
            self.assertEqual(sorted(s["symbol_id"] for s in both["symbols"]), ["alpha//lib::helper", "beta//lib::helper"])
            self.assertEqual({s["repo"] for s in both["symbols"]}, {"alpha", "beta"})
            only_b = search_symbols("helper", repo="beta")
            self.assertEqual([s["symbol_id"] for s in only_b["symbols"]], ["beta//lib::helper"])
            self.assertEqual(only_b["symbols"][0]["repo"], "beta")
            self.assertEqual(search(query="helper", repo="beta"), only_b)
            batch = search_symbols_batch(["helper", "alpha_only"], repo="beta")
            self.assertEqual([s["symbol_id"] for s in batch["results"]["helper"]], ["beta//lib::helper"])
            self.assertEqual(batch["unresolved"], ["alpha_only"])
            fuzzy = search_symbols_enhanced("only_alpha.rs", repo="alpha")
            self.assertEqual({s["repo"] for s in fuzzy["symbols"]}, {"alpha"})
            self.assertEqual(search_symbols_enhanced("only_alpha.rs", repo="beta")["matches"], 0)
            err = search_symbols("helper", repo="gamma")
            self.assertIn("unknown repo 'gamma'", err["error"])
            self.assertIn("alpha, beta", err["hint"])

    def test_semantic_search_repo_filter(self) -> None:
        from app.mcp.tools.search import semantic_search

        with repo_env(self.root, self.cfg):
            snap = self._index()
            semantic_index.upsert_chunks(snap.chunks)
            out = semantic_search("helper handle", limit=10, repo="alpha")
            self.assertTrue(out["results"])
            self.assertTrue(all(r["symbol_id"].startswith("alpha//") for r in out["results"]))
            self.assertTrue(all(r["repo"] == "alpha" for r in out["results"]))
            unfiltered = semantic_search("helper handle", limit=10)
            self.assertEqual({r["repo"] for r in unfiltered["results"]}, {"alpha", "beta"})

    def test_get_symbols_in_file_requires_repo_when_ambiguous(self) -> None:
        from app.mcp.tools.content import get_symbols_in_file

        with repo_env(self.root, self.cfg):
            self._index()
            amb = get_symbols_in_file("src/lib.rs")
            self.assertIn("several repos", amb["error"])
            self.assertEqual(amb["repos"], ["alpha", "beta"])
            beta = get_symbols_in_file("src/lib.rs", repo="beta")
            self.assertEqual(beta["repo"], "beta")
            self.assertEqual({s["symbol_id"] for s in beta["symbols"] if s["kind"] != "file_summary"},
                             {"beta//lib::handle", "beta//lib::helper"})
            inferred = get_symbols_in_file("src/only_alpha.rs")
            self.assertEqual(inferred["repo"], "alpha")
            self.assertIn("alpha//only_alpha::alpha_only", [s["symbol_id"] for s in inferred["symbols"]])
            self.assertTrue(all(s["symbol_id"].startswith("alpha//") for s in inferred["symbols"]))

    def test_cycles_and_dead_code_prefixes(self) -> None:
        from app.mcp.tools.quality import find_cycles

        with repo_env(self.root, self.cfg):
            self._index()
            self.assertIn("error", find_cycles(repo="nope"))
            self.assertEqual(find_cycles(repo="alpha")["cycle_count"], 0)
            modules = {m for pair in graph_index.get_module_edges() for m in pair}
            self.assertTrue(all("//" in m for m in modules))


if __name__ == "__main__":
    unittest.main()
