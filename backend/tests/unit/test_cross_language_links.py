"""Cross-language HTTP links: route handlers <-> HTTP client call sites.

Pure extraction/linking tests use http_links.edges_from_sources (in-memory
tree); the indexing tests run a full index of a temp repo against the
in-memory backends forced by tests/unit/conftest.py.
"""

import importlib.util
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.core.index_store import index_metadata_store
from app.rag.retrieval.graph import graph_index
from app.rag.retrieval.semantic import semantic_index

HAS_TS = importlib.util.find_spec("tree_sitter_language_pack") is not None
needs_ts = unittest.skipUnless(HAS_TS, "tree-sitter-language-pack not installed")

FASTAPI_REACT = {
    "backend/app/api/users.py": (
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix=\"/users\")\n\n"
        "@router.get(\"/{user_id}\")\n"
        "async def get_user(user_id: int):\n"
        "    return {}\n\n"
        "@router.post(\"\")\n"
        "async def create_user():\n"
        "    return {}\n"
    ),
    "backend/app/main.py": (
        "from fastapi import FastAPI\n"
        "from app.api import users\n"
        "app = FastAPI()\n"
        "app.include_router(users.router, prefix=\"/api\")\n"
    ),
    "web/src/UserCard.tsx": (
        "export function UserCard({ id }) {\n"
        "  const r = fetch(`/api/users/${id}`);\n"
        "  return <div />;\n"
        "}\n"
        "export async function createUser(body) {\n"
        "  return fetch(\"/api/users/\", { method: \"POST\", body });\n"
        "}\n"
    ),
}

SPRING_AXIOS = {
    "svc/src/main/java/com/acme/OrderController.java": (
        "package com.acme;\n"
        "@RestController\n"
        "@RequestMapping(\"/api/orders\")\n"
        "public class OrderController {\n"
        "  @GetMapping(\"/{id}\")\n"
        "  public Order get(@PathVariable Long id) { return null; }\n"
        "  @RequestMapping(value = \"/{id}/cancel\", method = RequestMethod.POST)\n"
        "  public void cancel(@PathVariable Long id) {}\n"
        "}\n"
    ),
    "web/src/orders.ts": (
        "import axios from \"axios\";\n"
        "export const loadOrder = async (id: string) => axios.get(`${API_BASE}/api/orders/${id}?full=1`);\n"
        "export const cancelOrder = async (id: string) => axios.post(`/api/orders/${id}/cancel`, {});\n"
    ),
}

EXPRESS_HTTPX = {
    "node/src/routes/items.ts": (
        "import { Router } from 'express';\n"
        "const router = Router();\n"
        "export async function getItem(req, res) { res.json({}); }\n"
        "router.get('/items/:id', getItem);\n"
        "export default router;\n"
    ),
    "node/src/server.ts": (
        "import express from 'express';\n"
        "import itemsRouter from './routes/items';\n"
        "const app = express();\n"
        "app.use('/v2', itemsRouter);\n"
    ),
    "worker/sync.py": (
        "import httpx\n\n"
        "def sync_item(item_id):\n"
        "    return httpx.get(f\"{BASE_URL}/v2/items/{item_id}\")\n"
    ),
}


def _links(files, base_prefixes=""):
    from app.rag.languages.http_links import edges_from_sources

    _chunks, edges = edges_from_sources(files, base_prefixes=base_prefixes)
    return {(e.source_symbol_id, e.target_symbol_id): e.usage_modes for e in edges}


class NormalizationTest(unittest.TestCase):
    def test_normalize_path(self) -> None:
        from app.rag.languages.http_links import normalize_path

        cases = {
            "/api/users/${id}": "/api/users/{}",
            "`/x`": None,  # not a bare path
            "https://svc.internal:8080/a/b/?q=1#frag": "/a/b",
            "/a/<int:id>/": "/a/{}",
            "/a/:id/edit": "/a/{}/edit",
            "{BASE_URL}/a/{item_id}": "/a/{}",
            "${API}/a/${x.y}/b": "/a/{}/b",
            "/a/[id]/[...slug]": "/a/{}/{}",
            "/a/%s": "/a/{}",
            "/a/{id:int}": "/a/{}",
            "/a//b/": "/a/b",
            "/": "/",
            "users": None,
            "{}": None,
        }
        for raw, want in cases.items():
            self.assertEqual(normalize_path(raw), want, raw)

    def test_route_side_and_matching(self) -> None:
        from app.rag.languages.http_links import join_paths, normalize_route_path, parse_base_prefixes, path_matches, path_variants

        self.assertEqual(normalize_route_path(join_paths("/api", "/users", "")), "/api/users")
        self.assertEqual(normalize_route_path(join_paths("", "")), "/")
        self.assertTrue(path_matches("/users/{}", "/users/42"))
        self.assertFalse(path_matches("/users/{}", "/users/42/x"))
        self.assertEqual(parse_base_prefixes(" /api/, ,/v1"), ["/api", "/v1"])
        self.assertEqual(path_variants("/api/x", ["/api"]), {"/x"})
        self.assertEqual(path_variants("/apix", ["/api"]), set())

    def test_route_label_roundtrip(self) -> None:
        from app.rag.languages.http_links import parse_route_label, route_label

        self.assertEqual(parse_route_label(route_label("GET", "/a/{}")), ("GET", "/a/{}"))
        self.assertEqual(parse_route_label(route_label(None, "/a")), (None, "/a"))
        self.assertIsNone(parse_route_label("construction"))


@needs_ts
class LinkExtractionTest(unittest.TestCase):
    def test_fastapi_router_prefix_and_react_fetch_template(self) -> None:
        links = _links(FASTAPI_REACT)
        self.assertEqual(
            links[("web/src/UserCard::UserCard", "backend.app.api.users::get_user")],
            ["http_route", "route:GET /api/users/{}"],
        )
        self.assertIn(("web/src/UserCard::createUser", "backend.app.api.users::create_user"), links)
        # method filters: GET fetch never reaches the POST handler
        self.assertNotIn(("web/src/UserCard::UserCard", "backend.app.api.users::create_user"), links)

    def test_spring_controller_and_axios(self) -> None:
        links = _links(SPRING_AXIOS)
        self.assertIn(("web/src/orders::loadOrder", "com.acme::OrderController::get"), links)
        self.assertEqual(
            links[("web/src/orders::cancelOrder", "com.acme::OrderController::cancel")],
            ["http_route", "route:POST /api/orders/{}/cancel"],
        )
        self.assertNotIn(("web/src/orders::loadOrder", "com.acme::OrderController::cancel"), links)

    def test_express_route_and_python_httpx(self) -> None:
        links = _links(EXPRESS_HTTPX)
        self.assertEqual(
            links[("worker.sync::sync_item", "node/src/routes/items::getItem")],
            ["http_route", "route:GET /v2/items/{}"],
        )

    def test_ambiguous_matches_dropped(self) -> None:
        def tree(n):
            files = {
                f"svc{i}/handlers.py": f"@app.get(\"/dup\")\ndef h{i}():\n    return 1\n" for i in range(n)
            }
            files["web/src/c.ts"] = "export function callDup() { return fetch('/dup'); }\n"
            return files

        self.assertEqual(len(_links(tree(3))), 3)  # <= MAX_HANDLERS: kept
        self.assertEqual(_links(tree(4)), {})      # > MAX_HANDLERS: dropped, never guessed

    def test_base_prefix_and_concrete_segments(self) -> None:
        files = {
            "api/routes.py": "@app.get('/things/{tid}')\ndef thing(tid):\n    return 1\n",
            "web/src/c.ts": "export function load() { return fetch('/api/things/7'); }\n",
        }
        self.assertEqual(_links(files), {})
        self.assertIn(("web/src/c::load", "api.routes::thing"), _links(files, base_prefixes="/api"))

    def test_more_frameworks(self) -> None:
        files = {
            "crates/web/src/routes.rs": (
                "#[get(\"/health/{id}\")]\n"
                "async fn health(path: web::Path<u32>) -> impl Responder { \"\" }\n\n"
                "pub fn app() -> Router {\n"
                "    Router::new().route(\"/x/:id\", get(list_x).post(create_x)).nest(\"/v1\", v1_router())\n"
                "}\n\n"
                "pub fn v1_router() -> Router {\n"
                "    Router::new().route(\"/things\", get(list_things))\n"
                "}\n\n"
                "async fn list_x() {}\nasync fn create_x() {}\nasync fn list_things() {}\n"
            ),
            "crates/cli/src/client.rs": (
                "pub async fn call(client: &reqwest::Client, base: &str, id: u32) {\n"
                "    client.post(format!(\"{}/x/{}\", base, id)).send().await;\n"
                "    client.get(format!(\"{base}/v1/things\")).send().await;\n"
                "}\n"
            ),
            "web/app/api/users/[id]/route.ts": "export async function DELETE(req: Request) { return Response.json({}) }\n",
            "flaskapp/views.py": (
                "from flask import Blueprint\nimport requests\n"
                "bp = Blueprint('items', __name__, url_prefix='/items')\n\n"
                "@bp.route('/<int:item_id>', methods=['GET'])\n"
                "def item(item_id):\n    return ''\n\n"
                "def drop_user(uid):\n    return requests.delete('http://web/api/users/%s' % uid)\n"
            ),
            "jsvc/src/main/java/com/acme/ItemsClient.java": (
                "package com.acme;\n@FeignClient(name = \"items\")\npublic interface ItemsClient {\n"
                "  @GetMapping(\"/items/{id}\")\n  Item get(@PathVariable(\"id\") Long id);\n}\n"
            ),
        }
        links = _links(files)
        self.assertIn(("crates::cli::client::call", "crates::web::routes::create_x"), links)
        self.assertIn(("crates::cli::client::call", "crates::web::routes::list_things"), links)  # .nest prefix
        self.assertNotIn(("crates::cli::client::call", "crates::web::routes::list_x"), links)    # POST != GET
        self.assertIn(("flaskapp.views::drop_user", "web/app/api/users/[id]/route::DELETE"), links)
        self.assertIn(("com.acme::ItemsClient::get", "flaskapp.views::item"), links)

    def test_route_decorators_are_not_clients(self) -> None:
        files = {
            "a/api.py": "@router.get('/p')\ndef p():\n    return 1\n",
            "b/api.py": "@client.get('/p')\ndef q():\n    return 1\n",
        }
        # `@client.get` is still a decorator (producer), never a client call
        self.assertEqual(_links(files), {})


@needs_ts
class IndexIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        semantic_index.reset()
        graph_index.reset()
        index_metadata_store.reset()
        from app.rag.languages import reset_caches

        reset_caches()

    def _index(self, files, languages="python,typescript", links="auto"):
        from app.rag.indexing_service import index_rust_repository

        with TemporaryDirectory() as d:
            for rel, text in files.items():
                p = Path(d) / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text, encoding="utf-8")
            with patch("app.rag.indexing_service.settings.indexing_allowed_roots", [d]), patch(
                "app.rag.indexing_service.settings.codebase_root_path", d
            ), patch("app.core.config.settings.codegraph_languages", languages), patch(
                "app.core.config.settings.codegraph_http_links", links
            ):
                index_rust_repository(d)
        return index_metadata_store.load_snapshot()

    def test_edges_reach_graph_and_tool(self) -> None:
        snap = self._index(FASTAPI_REACT)
        http = [e for e in snap.graph_edges if "http_route" in e.usage_modes]
        self.assertTrue(any(e.target_symbol_id == "backend.app.api.users::get_user" for e in http))
        self.assertTrue(all(e.relation == "calls" for e in http))
        # plain CALLS in the graph: blast radius crosses the boundary
        br = graph_index.get_blast_radius("backend.app.api.users::get_user")
        self.assertIn("web/src/UserCard::UserCard", br.upstream)

        from app.mcp.tools.routes import find_route_consumers

        with patch("app.mcp.tools.routes._stale_index_warning", return_value=None):
            by_handler = find_route_consumers(symbol_id="backend.app.api.users::get_user")
            by_route = find_route_consumers(route="GET /api/users/42")
            by_client = find_route_consumers(symbol_id="web/src/UserCard::createUser")
            wrong_method = find_route_consumers(route="/api/users/{id}", method="DELETE")
            missing = find_route_consumers()
        self.assertEqual(by_handler["role"], "handler")
        self.assertEqual(by_handler["clients"], ["web/src/UserCard::UserCard"])
        self.assertEqual(by_route["handlers"], ["backend.app.api.users::get_user"])
        self.assertEqual(by_route["links"][0]["client_file_path"], "web/src/UserCard.tsx")
        self.assertEqual(by_client["role"], "client")
        self.assertEqual(by_client["handlers"], ["backend.app.api.users::create_user"])
        self.assertEqual(wrong_method["matches"], 0)
        self.assertIn("error", missing)

    def test_disabled_setting(self) -> None:
        snap = self._index(FASTAPI_REACT, links="false")
        self.assertFalse([e for e in snap.graph_edges if "http_route" in e.usage_modes])

    def test_registered_as_read_only_tool(self) -> None:
        from app.mcp import readonly_server
        from app.mcp.tool_contract import tool_annotations

        self.assertIn("find_route_consumers", readonly_server._TOOLS)
        ann = tool_annotations("find_route_consumers")
        self.assertTrue(ann["readOnlyHint"])
        self.assertEqual(ann["title"], "Find HTTP Route Consumers")


if __name__ == "__main__":
    unittest.main()
