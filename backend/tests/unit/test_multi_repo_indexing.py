"""Multi-repo indexing flows: cross-repo HTTP route links (TS fetch in a web
repo -> FastAPI route in an api repo), per-repo incremental git sync with
per-repo last_indexed_commit, and analyze_pr_diff repo inference. Temp git
repos + the in-memory backends forced by tests/unit/conftest.py."""

import importlib.util
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.core.index_store import index_metadata_store
from app.rag.retrieval.graph import graph_index
from tests.unit.test_multi_repo_core import RUST_LIB, repo_env, reset_all, write_tree

HAS_TS = importlib.util.find_spec("tree_sitter_language_pack") is not None
needs_ts = unittest.skipUnless(HAS_TS, "tree-sitter-language-pack not installed")

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
}


def git(cwd: Path, *args: str) -> str:
    out = subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=cwd, env=_GIT_ENV,  # noqa: S603,S607
                         check=True, capture_output=True, text=True)
    return out.stdout.strip()


def commit_tree(root: Path, files: dict[str, str], message: str = "change") -> str:
    write_tree(root, files)
    if not (root / ".git").exists():
        git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)
    return git(root, "rev-parse", "HEAD")


API_REPO = {
    "app/api/users.py": (
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix=\"/users\")\n\n"
        "@router.get(\"/{user_id}\")\n"
        "async def get_user(user_id: int):\n"
        "    return {}\n"
    ),
    "app/main.py": (
        "from fastapi import FastAPI\n"
        "from app.api import users\n"
        "app = FastAPI()\n"
        "app.include_router(users.router, prefix=\"/api\")\n"
    ),
}
WEB_REPO = {
    "src/UserCard.tsx": (
        "export function UserCard({ id }) {\n"
        "  const r = fetch(`/api/users/${id}`);\n"
        "  return <div />;\n"
        "}\n"
    ),
}


@needs_ts
class CrossRepoHttpLinkTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_all()
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.web_head = commit_tree(self.root / "web", WEB_REPO)
        commit_tree(self.root / "api", API_REPO)
        self.cfg = [
            {"name": "web", "path": str(self.root / "web"), "languages": "typescript"},
            {"name": "api", "path": str(self.root / "api"), "languages": "python"},
        ]

    def test_ts_fetch_links_to_fastapi_route_in_other_repo(self) -> None:
        from app.mcp.tools.routes import find_route_consumers
        from app.rag.indexing_service import index_rust_repository

        with repo_env(str(self.root), self.cfg):
            index_rust_repository()
            snap = index_metadata_store.load_snapshot()
            http = [e for e in snap.graph_edges if "http_route" in e.usage_modes]
            self.assertIn(("web//src/UserCard::UserCard", "api//app.api.users::get_user"),
                          {(e.source_symbol_id, e.target_symbol_id) for e in http})
            link = next(e for e in http if e.target_symbol_id == "api//app.api.users::get_user")
            self.assertEqual(link.repo, "web")
            self.assertIn("route:GET /api/users/{}", link.usage_modes)
            self.assertIn("web//src/UserCard::UserCard",
                          graph_index.get_blast_radius("api//app.api.users::get_user").upstream)
            with patch("app.mcp.tools.routes._stale_index_warning", return_value=None):
                by_handler = find_route_consumers(symbol_id="api//app.api.users::get_user")
            self.assertEqual(by_handler["clients"], ["web//src/UserCard::UserCard"])

            # incremental sync of the web repo re-links its new client against
            # the api repo's routes
            from app.rag.ingestion.git_ingestor import ingest_incremental

            commit_tree(self.root / "web", {"src/loader.ts": (
                "export async function loadUser(id) {\n"
                "  return fetch(`/api/users/${id}`);\n"
                "}\n"
            )})
            out = ingest_incremental(repo="web")
            self.assertEqual(out["status"], "incremental_update", out)
            snap = index_metadata_store.load_snapshot()
            self.assertIn(("web//src/loader::loadUser", "api//app.api.users::get_user"),
                          {(e.source_symbol_id, e.target_symbol_id) for e in snap.graph_edges
                           if "http_route" in e.usage_modes})
            self.assertIn(("web//src/UserCard::UserCard", "api//app.api.users::get_user"),
                          {(e.source_symbol_id, e.target_symbol_id) for e in snap.graph_edges},
                          "unmodified cross-repo links survive")


class PerRepoIncrementalTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_all()
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.heads = {name: commit_tree(self.root / name, {"src/lib.rs": RUST_LIB}) for name in ("alpha", "beta")}
        self.cfg = [{"name": n, "path": str(self.root / n)} for n in ("alpha", "beta")]

    def test_commits_tracked_per_repo(self) -> None:
        from app.rag.indexing_service import index_rust_repository
        from app.rag.ingestion.git_ingestor import get_last_indexed_commit, ingest_incremental

        with repo_env(str(self.root), self.cfg):
            index_rust_repository()
            snap = index_metadata_store.load_snapshot()
            self.assertEqual(snap.repo_commits, self.heads)
            self.assertEqual(snap.last_indexed_commit, self.heads["alpha"], "legacy field mirrors the first repo")

            new_alpha = commit_tree(self.root / "alpha", {"src/lib.rs": RUST_LIB + "\npub fn added() {\n    helper();\n}\n"})
            out = ingest_incremental(repo="alpha")
            self.assertEqual((out["status"], out["repo"], out["to_commit"]), ("incremental_update", "alpha", new_alpha))
            snap = index_metadata_store.load_snapshot()
            self.assertEqual(snap.repo_commits, {"alpha": new_alpha, "beta": self.heads["beta"]})
            self.assertEqual(get_last_indexed_commit("alpha"), new_alpha)
            self.assertEqual(get_last_indexed_commit("beta"), self.heads["beta"])
            ids = {c.symbol_id for c in snap.chunks}
            self.assertIn("alpha//lib::added", ids)
            self.assertNotIn("beta//lib::added", ids)
            self.assertIn("alpha//lib::added", graph_index.get_blast_radius("alpha//lib::helper").upstream)
            self.assertEqual(graph_index.get_blast_radius("beta//lib::helper").upstream, ["beta//lib::handle"])
            self.assertTrue(all(c.repo for c in snap.chunks))

            # sync everything: beta changed independently, alpha is current
            new_beta = commit_tree(self.root / "beta", {"src/extra.rs": "pub fn extra() {\n    let q = 1;\n}\n"})
            out = ingest_incremental()
            self.assertEqual(out["status"], "multi_repo")
            self.assertEqual(out["repos"]["alpha"]["status"], "up_to_date")
            self.assertEqual(out["repos"]["beta"]["status"], "incremental_update")
            snap = index_metadata_store.load_snapshot()
            self.assertEqual(snap.repo_commits, {"alpha": new_alpha, "beta": new_beta})
            self.assertIn("beta//extra::extra", {c.symbol_id for c in snap.chunks})

            # deletion stays inside its repo
            os.remove(self.root / "beta" / "src" / "extra.rs")
            git(self.root / "beta", "add", "-A")
            git(self.root / "beta", "commit", "-q", "-m", "rm")
            ingest_incremental(repo="beta")
            ids = {c.symbol_id for c in index_metadata_store.load_snapshot().chunks}
            self.assertNotIn("beta//extra::extra", ids)
            self.assertIn("alpha//lib::added", ids)

            self.assertEqual(ingest_incremental(repo="gamma")["status"], "error")

    def test_index_meta_reports_per_repo_freshness(self) -> None:
        from app.mcp.tools.meta import get_index_meta
        from app.rag.indexing_service import index_rust_repository

        with repo_env(str(self.root), self.cfg):
            index_rust_repository()
            commit_tree(self.root / "beta", {"src/more.rs": "pub fn more() {\n    let q = 1;\n}\n"})
            meta = get_index_meta()
            self.assertIn("multi_repo", meta["features"])
            self.assertEqual(set(meta["repos"]), {"alpha", "beta"})
            self.assertTrue(meta["repos"]["alpha"]["commit_matches_head"])
            self.assertEqual(meta["repos"]["alpha"]["commits_behind"], 0)
            self.assertFalse(meta["repos"]["beta"]["commit_matches_head"])
            self.assertEqual(meta["repos"]["beta"]["commits_behind"], 1)
            self.assertEqual(meta["repos"]["beta"]["coverage"]["missing_from_index"], ["src/more.rs"])
            self.assertFalse(meta["up_to_date"])
            self.assertEqual(meta["commits_behind"], 1)

    def test_ingest_endpoint_validates_repo(self) -> None:
        from fastapi import HTTPException

        from app.api.routers.indexing import incremental_ingest

        with repo_env(str(self.root), self.cfg), self.assertRaises(HTTPException) as ctx:
            incremental_ingest(repo="gamma")
        self.assertEqual(ctx.exception.status_code, 404)


class DiffRepoInferenceTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_all()
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        commit_tree(self.root / "alpha", {"src/lib.rs": RUST_LIB,
                                          "src/only_alpha.rs": "pub fn alpha_only() {\n    let y = 2;\n}\n"})
        commit_tree(self.root / "beta", {"src/lib.rs": RUST_LIB})
        self.cfg = [{"name": n, "path": str(self.root / n)} for n in ("alpha", "beta")]

    ONLY_ALPHA_DIFF = (
        "diff --git a/src/only_alpha.rs b/src/only_alpha.rs\n"
        "--- a/src/only_alpha.rs\n"
        "+++ b/src/only_alpha.rs\n"
        "@@ -1,3 +1,4 @@ pub fn alpha_only() {\n"
        " pub fn alpha_only() {\n"
        "     let y = 2;\n"
        "+    let z = 3;\n"
        " }\n"
    )
    SHARED_DIFF = (
        "diff --git a/src/lib.rs b/src/lib.rs\n"
        "--- a/src/lib.rs\n"
        "+++ b/src/lib.rs\n"
        "@@ -4,4 +4,5 @@ fn helper() {\n"
        " \n"
        " fn helper() {\n"
        "     let x = 1;\n"
        "+    let w = 4;\n"
        " }\n"
    )

    def test_infer_explicit_and_ambiguous(self) -> None:
        from app.mcp.tools.pr import analyze_pr_diff
        from app.rag.indexing_service import index_rust_repository

        with repo_env(str(self.root), self.cfg):
            index_rust_repository()
            inferred = analyze_pr_diff(self.ONLY_ALPHA_DIFF)
            self.assertEqual(inferred["repo"], "alpha")
            self.assertEqual([r["symbol_id"] for r in inferred["resolved_symbols"]], ["alpha//only_alpha::alpha_only"])
            self.assertEqual(inferred["overlay"]["repo"], "alpha")
            self.assertEqual([b["symbol_id"] for b in inferred["overlay"]["body_changes"]],
                             ["alpha//only_alpha::alpha_only"])

            ambiguous = analyze_pr_diff(self.SHARED_DIFF)
            self.assertIn("cannot tell which repository", ambiguous["error"])
            self.assertIn("pass repo=<name>", ambiguous["hint"])
            self.assertEqual(ambiguous["repo_match_scores"], {"alpha": 1, "beta": 1})

            beta = analyze_pr_diff(self.SHARED_DIFF, repo="beta")
            self.assertEqual(beta["repo"], "beta")
            self.assertEqual([r["symbol_id"] for r in beta["resolved_symbols"]], ["beta//lib::helper"])
            self.assertEqual(beta["resolved_symbols"][0]["upstream_count"], 1)
            self.assertEqual(beta["overlay"]["blast_radius"][0]["callers"], ["beta//lib::handle"])

            self.assertIn("unknown repo", analyze_pr_diff(self.SHARED_DIFF, repo="gamma")["error"])
            nowhere = analyze_pr_diff(self.SHARED_DIFF.replace("src/lib.rs", "src/missing.rs"))
            self.assertIn("no repo has its paths", nowhere["error"])


if __name__ == "__main__":
    unittest.main()
