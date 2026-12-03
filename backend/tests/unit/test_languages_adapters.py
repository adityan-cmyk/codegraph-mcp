"""Multi-language support: Python / Java / TypeScript adapters, edge
resolution, tool dispatch, settings. Tree-sitter-dependent tests skip when
tree-sitter-language-pack is not installed."""

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.core.index_store import index_metadata_store
from app.rag.retrieval.graph import graph_index
from app.rag.retrieval.semantic import semantic_index

HAS_TS = importlib.util.find_spec("tree_sitter_language_pack") is not None
needs_ts = unittest.skipUnless(HAS_TS, "tree-sitter-language-pack not installed (binary wheel unavailable)")


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def _index(files: dict[str, str], languages: str):
    from app.rag.indexing_service import index_rust_repository

    with TemporaryDirectory() as temp_dir:
        _write(Path(temp_dir), files)
        with patch("app.rag.indexing_service.settings.indexing_allowed_roots", [temp_dir]), patch(
            "app.rag.indexing_service.settings.codebase_root_path", temp_dir
        ), patch("app.core.config.settings.codegraph_languages", languages):
            result = index_rust_repository(temp_dir)
    return result, index_metadata_store.load_snapshot()


def _edges(snapshot) -> set[tuple[str, str, str, tuple[str, ...]]]:
    return {(e.source_symbol_id, e.target_symbol_id, e.relation, tuple(e.usage_modes)) for e in snapshot.graph_edges}


def _has_edge(snapshot, src: str, dst: str, relation: str, mode: str | None = None) -> bool:
    for e in snapshot.graph_edges:
        if e.source_symbol_id == src and e.target_symbol_id == dst and e.relation == relation:
            if mode is None or mode in e.usage_modes:
                return True
    return False


PY_FILES = {
    "src/acme/__init__.py": "",
    "src/acme/billing/__init__.py": "from .service import compute\n",
    "src/acme/billing/models.py": (
        "class Invoice:\n"
        "    amount: int = 0\n"
        "\n"
        "\n"
        "def total(inv):\n"
        "    return inv.amount\n"
    ),
    "src/acme/billing/service.py": (
        "import os\n"
        "from .models import Invoice, total as tot\n"
        "from acme.util import helpers\n"
        "\n"
        "\n"
        "class BillingService:\n"
        "    \"\"\"Bills invoices.\"\"\"\n"
        "\n"
        "    def charge(self, inv: Invoice) -> int:\n"
        "        self._audit(inv)\n"
        "        helpers.fmt(inv)\n"
        "        os.path.join('a', 'b')\n"
        "        return tot(inv)\n"
        "\n"
        "    def _audit(self, inv):\n"
        "        try:\n"
        "            print(inv)\n"
        "        except Exception:\n"
        "            pass\n"
        "\n"
        "\n"
        "def compute(x):\n"
        "    # TODO: validate x\n"
        "    return BillingService().charge(x)\n"
        "\n"
        "\n"
        "def not_done():\n"
        "    raise NotImplementedError\n"
    ),
    "src/acme/util/helpers.py": "def fmt(x):\n    return str(x)\n",
    "tests/test_service.py": (
        "import unittest\n"
        "from acme.billing.service import compute\n"
        "\n"
        "\n"
        "def test_compute():\n"
        "    assert compute(1)\n"
    ),
    "src/acme/billing/legacy_checks.py": (
        "import unittest\n"
        "\n"
        "\n"
        "class LegacyChecks(unittest.TestCase):\n"
        "    def test_it(self):\n"
        "        self.assertTrue(True)\n"
    ),
    # a rust file must be ignored when only python is enabled
    "src/lib.rs": "pub fn rust_only() {}\n",
}

JAVA_FILES = {
    "billing/src/main/java/com/acme/billing/InvoiceService.java": (
        "package com.acme.billing;\n"
        "\n"
        "import com.acme.model.Invoice;\n"
        "import java.util.List;\n"
        "\n"
        "/** Totals invoices. */\n"
        "public class InvoiceService extends BaseService implements Billing {\n"
        "    private final InvoiceRepo repo;\n"
        "\n"
        "    public InvoiceService(InvoiceRepo repo) { this.repo = repo; }\n"
        "\n"
        "    public Invoice total(List<Invoice> xs) {\n"
        "        validate(xs);\n"
        "        Invoice inv = new Invoice();\n"
        "        repo.save(inv);\n"
        "        try { inv.close(); } catch (Throwable t) { }\n"
        "        return inv;\n"
        "    }\n"
        "\n"
        "    @SuppressWarnings(\"unchecked\")\n"
        "    private void validate(List<Invoice> xs) {}\n"
        "}\n"
    ),
    "billing/src/main/java/com/acme/billing/InvoiceRepo.java": (
        "package com.acme.billing;\n\npublic interface InvoiceRepo {\n    void save(com.acme.model.Invoice i);\n}\n"
    ),
    "billing/src/main/java/com/acme/billing/Billing.java": "package com.acme.billing;\n\npublic interface Billing {}\n",
    "billing/src/main/java/com/acme/billing/BaseService.java": (
        "package com.acme.billing;\n\npublic abstract class BaseService {}\n"
    ),
    "model/src/main/java/com/acme/model/Invoice.java": (
        "package com.acme.model;\n\npublic class Invoice {\n    public void close() {}\n}\n"
    ),
    "billing/src/test/java/com/acme/billing/InvoiceServiceTest.java": (
        "package com.acme.billing;\n"
        "\n"
        "import org.junit.jupiter.api.Test;\n"
        "\n"
        "class InvoiceServiceTest {\n"
        "    @Test\n"
        "    void totals() {\n"
        "        new InvoiceService(null).total(null);\n"
        "    }\n"
        "}\n"
    ),
    "pom.xml": (
        "<project xmlns=\"http://maven.apache.org/POM/4.0.0\"><artifactId>parent</artifactId>"
        "<modules><module>billing</module><module>model</module></modules></project>"
    ),
    "billing/pom.xml": (
        "<project xmlns=\"http://maven.apache.org/POM/4.0.0\"><artifactId>billing</artifactId>"
        "<dependencies><dependency><artifactId>model</artifactId></dependency>"
        "<dependency><artifactId>junit-jupiter</artifactId></dependency></dependencies></project>"
    ),
    "model/pom.xml": "<project xmlns=\"http://maven.apache.org/POM/4.0.0\"><artifactId>model</artifactId></project>",
}

TS_FILES = {
    "src/components/Button.tsx": (
        "import React, { useState } from 'react';\n"
        "import { useAuth } from '../hooks/useAuth';\n"
        "import type { Theme } from '../types';\n"
        "\n"
        "export interface ButtonProps { theme: Theme; label: string }\n"
        "\n"
        "export const Button: React.FC<ButtonProps> = ({ label }) => {\n"
        "  const [count] = useState(0);\n"
        "  const user = useAuth();\n"
        "  // @ts-ignore\n"
        "  const x = user as any;\n"
        "  return <button>{label}{count}</button>;\n"
        "};\n"
        "\n"
        "export default function Card() {\n"
        "  return <div><Button label=\"a\" theme=\"dark\" /></div>;\n"
        "}\n"
        "\n"
        "export const Fancy = React.memo(() => null);\n"
    ),
    "src/hooks/useAuth.ts": (
        "import { fetchUser } from '@/api/client';\n"
        "\n"
        "export function useAuth() {\n"
        "  try { return fetchUser(); } catch (e) { }\n"
        "}\n"
    ),
    "src/api/client.ts": (
        "export async function fetchUser() { return 1; }\n"
        "\n"
        "export class ApiClient {\n"
        "  get(): number { return this.load(); }\n"
        "  load = () => 1;\n"
        "}\n"
        "\n"
        "export enum Color { Red, Blue }\n"
    ),
    "src/types.ts": "export type Theme = 'dark' | 'light';\n",
    "src/App.jsx": "import Card from './components/Button';\n\nexport function App() {\n  return <Card />;\n}\n",
    "src/main.tsx": (
        "import { App } from './App';\n"
        "ReactDOM.createRoot(document.getElementById('root')).render(<App />);\n"
    ),
    "src/components/__tests__/Button.test.tsx": (
        "import { Button } from '../Button';\n"
        "describe('Button', () => {\n"
        "  it('renders', () => { render(<Button label='x' theme='dark' />); });\n"
        "});\n"
    ),
    "src/types.d.ts": "declare const X: number;\n",
    "package.json": json.dumps({"name": "root", "workspaces": ["packages/*"]}),
    "packages/ui/package.json": json.dumps({"name": "@acme/ui", "dependencies": {"@acme/core": "*", "react": "18"}}),
    "packages/core/package.json": json.dumps({"name": "@acme/core"}),
}


class _IndexTestBase(unittest.TestCase):
    def setUp(self) -> None:
        semantic_index.reset()
        graph_index.reset()
        index_metadata_store.reset()
        from app.rag.languages import reset_caches

        reset_caches()


@needs_ts
class PythonAdapterTest(_IndexTestBase):
    def test_python_chunks_ids_tests_and_edges(self) -> None:
        result, snap = _index(PY_FILES, "python")
        by_id = {c.symbol_id: c for c in snap.chunks}

        self.assertIn("acme.billing.service::BillingService", by_id)
        self.assertEqual(by_id["acme.billing.service::BillingService"].kind, "class")
        self.assertEqual(by_id["acme.billing.service::BillingService::charge"].kind, "method")
        self.assertEqual(by_id["acme.billing.service::compute"].kind, "fn")
        self.assertEqual(by_id["acme.billing.service::BillingService::_audit"].visibility, "private")
        self.assertTrue(all(c.language == "python" for c in snap.chunks))
        self.assertFalse(any(c.file_path.endswith(".rs") for c in snap.chunks))

        # test detection: test file + unittest.TestCase outside a test file
        self.assertTrue(by_id["tests.test_service::test_compute"].is_test)
        self.assertTrue(by_id["acme.billing.legacy_checks::LegacyChecks::test_it"].is_test)
        self.assertFalse(by_id["acme.billing.service::compute"].is_test)

        charge = "acme.billing.service::BillingService::charge"
        self.assertTrue(_has_edge(snap, charge, "acme.billing.service::BillingService::_audit", "calls"))
        self.assertTrue(_has_edge(snap, charge, "acme.util.helpers::fmt", "calls"))
        self.assertTrue(_has_edge(snap, charge, "acme.billing.models::total", "calls"))  # aliased import
        self.assertTrue(_has_edge(snap, charge, "acme.billing.models::Invoice", "uses", "type_reference"))
        self.assertTrue(_has_edge(snap, "acme.billing.service::compute",
                                  "acme.billing.service::BillingService", "uses", "construction"))
        self.assertTrue(_has_edge(snap, "tests.test_service::test_compute", "acme.billing.service::compute", "calls"))
        # os.path.join is external — no edge to anything named join
        self.assertFalse(any(e.target_symbol_id.endswith("::join") for e in snap.graph_edges))

    def test_python_observations(self) -> None:
        from app.rag.languages import get_adapter

        adapter = get_adapter("python")
        rel = "src/acme/billing/service.py"
        fx = adapter.extract(rel, PY_FILES[rel])
        kinds = {(o.kind, o.symbol_id) for o in adapter.extract_observations(PY_FILES[rel], rel, fx.chunks)}
        self.assertIn(("todo", "acme.billing.service::compute"), kinds)
        self.assertIn(("error_swallow", "acme.billing.service::BillingService::_audit"), kinds)
        self.assertIn(("stub_fn", "acme.billing.service::not_done"), kinds)

    def test_python_stacktrace_resolution(self) -> None:
        from app.mcp.tools.graph_read_tools import resolve_stacktrace

        _index(PY_FILES, "python")
        tb = (
            "Traceback (most recent call last):\n"
            '  File "/srv/app/src/acme/billing/service.py", line 23, in compute\n'
            "    return BillingService().charge(x)\n"
            '  File "/srv/app/src/acme/billing/service.py", line 13, in charge\n'
            "ZeroDivisionError: division by zero\n"
        )
        with patch("app.core.config.settings.codegraph_languages", "python"):
            out = resolve_stacktrace(tb)
        ids = [f.get("symbol_id") for f in out["frames"]]
        self.assertEqual(out["frames_found"], 2)
        self.assertIn("acme.billing.service::compute", ids)
        self.assertIn("acme.billing.service::BillingService::charge", ids)
        self.assertEqual(out["frames"][0]["file_path"], "src/acme/billing/service.py")


@needs_ts
class JavaAdapterTest(_IndexTestBase):
    def test_java_chunks_ids_tests_and_edges(self) -> None:
        _result, snap = _index(JAVA_FILES, "java")
        by_id = {c.symbol_id: c for c in snap.chunks}
        svc = "com.acme.billing::InvoiceService"
        self.assertEqual(by_id[svc].kind, "class")
        self.assertEqual(by_id[f"{svc}::total"].kind, "method")
        self.assertEqual(by_id[f"{svc}::InvoiceService"].kind, "constructor")
        self.assertEqual(by_id["com.acme.billing::InvoiceRepo"].kind, "interface")
        self.assertEqual(by_id[f"{svc}::validate"].visibility, "private")
        self.assertEqual(by_id[f"{svc}::total"].visibility, "pub")
        self.assertTrue(by_id["com.acme.billing::InvoiceServiceTest::totals"].is_test)
        self.assertFalse(by_id[f"{svc}::total"].is_test)
        # per-file summaries: one package, distinct ids
        summaries = [c.symbol_id for c in snap.chunks if c.kind == "file_summary"]
        self.assertEqual(len(summaries), len(set(summaries)))

        self.assertTrue(_has_edge(snap, f"{svc}::total", f"{svc}::validate", "calls"))
        self.assertTrue(_has_edge(snap, f"{svc}::total", "com.acme.billing::InvoiceRepo::save", "calls"))
        self.assertTrue(_has_edge(snap, f"{svc}::total", "com.acme.model::Invoice", "uses", "construction"))
        self.assertTrue(_has_edge(snap, svc, "com.acme.billing::BaseService", "uses", "inheritance"))
        self.assertTrue(_has_edge(snap, svc, "com.acme.billing::Billing", "uses", "inheritance"))
        self.assertTrue(_has_edge(snap, "com.acme.billing::InvoiceServiceTest::totals", f"{svc}::total", "calls"))

    def test_java_warnings_and_stacktrace(self) -> None:
        from app.rag.languages import get_adapter

        adapter = get_adapter("java")
        rel = "billing/src/main/java/com/acme/billing/InvoiceService.java"
        fx = adapter.extract(rel, JAVA_FILES[rel])
        kinds = {o.kind for o in adapter.extract_observations(JAVA_FILES[rel], rel, fx.chunks)}
        self.assertTrue({"broad_except", "error_swallow", "suppressed_warning"} <= kinds)

        frames = adapter.parse_stack_frames(
            "java.lang.NullPointerException\n"
            "\tat com.acme.billing.InvoiceService.total(InvoiceService.java:15)\n"
            "\tat com.acme.billing.InvoiceService$Inner.run(InvoiceService.java:40)\n"
        )
        self.assertEqual(frames[0].file_path, "com/acme/billing/InvoiceService.java")
        self.assertEqual((frames[0].line, frames[0].function), (15, "total"))
        self.assertEqual(frames[1].file_path, "com/acme/billing/InvoiceService.java")

    def test_java_stacktrace_resolves_package_relative_path(self) -> None:
        from app.mcp.tools.graph_read_tools import resolve_stacktrace

        _index(JAVA_FILES, "java")
        with patch("app.core.config.settings.codegraph_languages", "java"):
            out = resolve_stacktrace("\tat com.acme.billing.InvoiceService.total(InvoiceService.java:14)\n")
        self.assertEqual(out["frames"][0]["symbol_id"], "com.acme.billing::InvoiceService::total")

    def test_maven_module_graph(self) -> None:
        from app.rag.languages.manifests import load_java_manifests

        with TemporaryDirectory() as d:
            _write(Path(d), JAVA_FILES)
            graph = load_java_manifests(Path(d))
        self.assertEqual(graph["billing"]["dependencies"], ["model"])
        self.assertEqual(graph["model"]["dependents"], ["billing"])


@needs_ts
class TypeScriptAdapterTest(_IndexTestBase):
    def test_react_components_hooks_and_edges(self) -> None:
        _result, snap = _index(TS_FILES, "typescript")
        by_id = {c.symbol_id: c for c in snap.chunks}
        self.assertEqual(by_id["src/components/Button::Button"].kind, "component")  # React.FC typed
        self.assertEqual(by_id["src/components/Button::Card"].kind, "component")    # returns JSX
        self.assertEqual(by_id["src/components/Button::Fancy"].kind, "component")   # memo()
        self.assertEqual(by_id["src/hooks/useAuth::useAuth"].kind, "hook")
        self.assertEqual(by_id["src/api/client::fetchUser"].kind, "fn")
        self.assertEqual(by_id["src/api/client::ApiClient::load"].kind, "method")   # arrow class field
        self.assertEqual(by_id["src/api/client::Color"].kind, "enum")
        self.assertEqual(by_id["src/types::Theme"].kind, "type")
        self.assertEqual(by_id["src/components/Button::ButtonProps"].kind, "interface")
        self.assertEqual(by_id["src/App::App"].kind, "component")                    # .jsx
        self.assertFalse(any(c.file_path.endswith(".d.ts") for c in snap.chunks))

        test_chunks = [c for c in snap.chunks if c.file_path.endswith("Button.test.tsx") and c.kind == "test"]
        self.assertEqual([c.symbol_id for c in test_chunks],
                         ["src/components/__tests__/Button.test::describe_Button"])
        self.assertTrue(test_chunks[0].is_test)

        self.assertTrue(_has_edge(snap, "src/components/Button::Button", "src/hooks/useAuth::useAuth", "calls"))
        self.assertTrue(_has_edge(snap, "src/components/Button::Card", "src/components/Button::Button",
                                  "uses", "jsx_render"))
        # default import resolves to the default-exported component
        self.assertTrue(_has_edge(snap, "src/App::App", "src/components/Button::Card", "uses", "jsx_render"))
        self.assertTrue(_has_edge(snap, "src/main::module", "src/App::App", "uses", "jsx_render"))
        self.assertTrue(_has_edge(snap, "src/hooks/useAuth::useAuth", "src/api/client::fetchUser", "calls"))  # @/ alias
        self.assertTrue(_has_edge(snap, "src/api/client::ApiClient::get", "src/api/client::ApiClient::load", "calls"))
        self.assertTrue(_has_edge(snap, "src/components/Button::ButtonProps", "src/types::Theme",
                                  "uses", "type_reference"))
        self.assertTrue(_has_edge(snap, "src/components/__tests__/Button.test::describe_Button",
                                  "src/components/Button::Button", "uses", "jsx_render"))
        # useState comes from react — never bound to a repo symbol
        self.assertFalse(any(e.target_symbol_id.endswith("::useState") for e in snap.graph_edges))

    def test_ts_warnings_and_stack_frames(self) -> None:
        from app.rag.languages import get_adapter

        adapter = get_adapter("typescript")
        rel = "src/components/Button.tsx"
        fx = adapter.extract(rel, TS_FILES[rel])
        obs = adapter.extract_observations(TS_FILES[rel], rel, fx.chunks)
        self.assertIn(("suppressed_warning", "src/components/Button::Button"), {(o.kind, o.symbol_id) for o in obs})
        self.assertIn("type_escape", {o.kind for o in obs})
        rel2 = "src/hooks/useAuth.ts"
        fx2 = adapter.extract(rel2, TS_FILES[rel2])
        self.assertIn("error_swallow", {o.kind for o in adapter.extract_observations(TS_FILES[rel2], rel2, fx2.chunks)})

        frames = adapter.parse_stack_frames(
            "TypeError: x is undefined\n"
            "    at useAuth (webpack:///./src/hooks/useAuth.ts:4:20)\n"
            "    at src/components/Button.tsx:9:3\n"
        )
        self.assertEqual([(f.file_path, f.line) for f in frames],
                         [("src/hooks/useAuth.ts", 4), ("src/components/Button.tsx", 9)])
        self.assertEqual(frames[0].function, "useAuth")

    def test_js_workspace_graph_via_tool(self) -> None:
        from app.mcp.tools.graph_read_tools import get_crate_graph

        with TemporaryDirectory() as d:
            _write(Path(d), TS_FILES)
            with patch("app.rag.indexing_service.settings.indexing_allowed_roots", [d]), patch(
                "app.rag.indexing_service.settings.codebase_root_path", d
            ):
                out = get_crate_graph(language="typescript")
                one = get_crate_graph(crate="@acme/core", language="typescript")
        self.assertEqual(out["language"], "typescript")
        self.assertEqual(out["crates"]["@acme/ui"]["dependencies"], ["@acme/core"])
        self.assertEqual(one["dependents"], ["@acme/ui"])


@needs_ts
class DiffAndSyncTest(_IndexTestBase):
    PY_DIFF = (
        "diff --git a/src/acme/billing/service.py b/src/acme/billing/service.py\n"
        "--- a/src/acme/billing/service.py\n"
        "+++ b/src/acme/billing/service.py\n"
        "@@ -20,4 +20,7 @@ def compute(x):\n"
        "-    return BillingService().charge(x)\n"
        "+    return BillingService().charge(x + 1)\n"
        "+\n"
        "+def brand_new(y):\n"
        "+    return y\n"
    )

    def test_python_diff_symbols(self) -> None:
        from app.rag.diff_parser import extract_symbols_from_diff

        with patch("app.core.config.settings.codegraph_languages", "python"):
            out = extract_symbols_from_diff(self.PY_DIFF)
        self.assertIn("brand_new", out["added_symbols"])
        self.assertIn("compute", out["modified_symbols"])
        self.assertEqual(out["change_details"]["brand_new"]["change_type"], "new")
        self.assertEqual(out["change_details"]["compute"]["change_type"], "body_only")

    def test_python_diff_ignored_under_default_rust(self) -> None:
        from app.rag.diff_parser import extract_symbols_from_diff

        out = extract_symbols_from_diff(self.PY_DIFF)
        self.assertEqual(out["added_symbols"], [])
        self.assertEqual(out["modified_symbols"], [])

    def test_git_name_status_filters_by_enabled_languages(self) -> None:
        from app.rag.ingestion.git_ingestor import parse_name_status

        raw = "M\0src/a.rs\0M\0src/b.py\0A\0web/c.tsx\0D\0web/old.d.ts\0R100\0x/old.py\0x/new.py\0"
        self.assertEqual(parse_name_status(raw), (["src/a.rs"], []))
        with patch("app.core.config.settings.codegraph_languages", "rust,python,typescript"):
            changed, deleted = parse_name_status(raw)
        self.assertEqual(changed, ["src/a.rs", "src/b.py", "web/c.tsx", "x/new.py"])
        self.assertEqual(deleted, ["x/old.py"])

    def test_incremental_update_python(self) -> None:
        from app.rag.indexing_service import incremental_update_symbols, index_rust_repository

        with TemporaryDirectory() as d:
            _write(Path(d), PY_FILES)
            with patch("app.rag.indexing_service.settings.indexing_allowed_roots", [d]), patch(
                "app.rag.indexing_service.settings.codebase_root_path", d
            ), patch("app.core.config.settings.codegraph_languages", "python"):
                index_rust_repository(d)
                (Path(d) / "src/acme/util/helpers.py").write_text(
                    "def fmt(x):\n    return pretty(x)\n\n\ndef pretty(x):\n    return str(x)\n", encoding="utf-8")
                incremental_update_symbols(["src/acme/util/helpers.py"], d)
        snap = index_metadata_store.load_snapshot()
        self.assertTrue(_has_edge(snap, "acme.util.helpers::fmt", "acme.util.helpers::pretty", "calls"))
        # edges INTO the modified file survive
        self.assertTrue(_has_edge(snap, "acme.billing.service::BillingService::charge", "acme.util.helpers::fmt", "calls"))


class LanguageSettingsTest(unittest.TestCase):
    def test_parse_language_list(self) -> None:
        from app.rag.languages import UnknownLanguageError, parse_language_list

        self.assertEqual(parse_language_list("rust"), ["rust"])
        self.assertEqual(parse_language_list(" Rust, py ,TSX,javascript"), ["rust", "python", "typescript"])
        self.assertEqual(parse_language_list("auto"), ["auto"])
        self.assertEqual(parse_language_list(""), ["rust"])
        with self.assertRaises(UnknownLanguageError):
            parse_language_list("rust,cobol")

    def test_auto_detection(self) -> None:
        from app.rag.languages import detect_languages

        with TemporaryDirectory() as d:
            _write(Path(d), {
                "a/x.py": "x = 1\n", "web/App.tsx": "", "node_modules/dep/index.js": "",
                "types/only.d.ts": "", "target/debug/build.rs": "",
            })
            self.assertEqual(detect_languages(d), ["python", "typescript"])
            _write(Path(d), {"Foo.java": "class Foo {}\n"})
            self.assertEqual(detect_languages(d), ["python", "java", "typescript"])
        with TemporaryDirectory() as d:
            self.assertEqual(detect_languages(d), ["rust"])

    def test_scip_language_settings(self) -> None:
        from app.rag.languages import scip_index_path_for, scip_languages

        with patch("app.core.config.settings.scip_refine_enabled", False), \
                patch("app.core.config.settings.codegraph_scip_languages", ""):
            self.assertEqual(scip_languages(), [])
        with patch("app.core.config.settings.scip_refine_enabled", True), \
                patch("app.core.config.settings.codegraph_scip_languages", ""):
            self.assertEqual(scip_languages(), ["rust"])
        with patch("app.core.config.settings.codegraph_scip_languages", "python,typescript"), \
                patch("app.core.config.settings.scip_index_dir", "/idx"), \
                patch("app.core.config.settings.scip_index_path", "/legacy/index.scip"):
            self.assertEqual(scip_languages(), ["python", "typescript"])
            self.assertEqual(scip_index_path_for("python"), "/idx/index-python.scip")
            self.assertEqual(scip_index_path_for("rust"), "/legacy/index.scip")

    def test_missing_tree_sitter_gives_clear_error(self) -> None:
        from app.rag.languages import _treesitter, enabled_adapters

        _treesitter._local.parsers = {}
        with patch.dict(sys.modules, {"tree_sitter_language_pack": None}), \
                patch("app.core.config.settings.codegraph_languages", "rust,java"):
            with self.assertRaises(_treesitter.LanguageDependencyError) as ctx:
                enabled_adapters()
        self.assertIn("CODEGRAPH_LANGUAGES includes java but tree-sitter-language-pack is not installed",
                      str(ctx.exception))
        self.assertIn("scripts/lock-requirements.sh", str(ctx.exception))
        _treesitter._local.parsers = {}

    def test_rust_only_never_imports_tree_sitter(self) -> None:
        from app.rag.languages import enabled_adapters

        with patch.dict(sys.modules, {"tree_sitter_language_pack": None}):
            self.assertEqual([a.name for a in enabled_adapters()], ["rust"])

    def test_unsupported_manifest_note(self) -> None:
        from app.mcp.tools.graph_read_tools import get_crate_graph

        out = get_crate_graph(language="cobol")
        self.assertIn("error", out)


class ScipGenericTest(unittest.TestCase):
    def test_descriptor_segments(self) -> None:
        from app.rag.ingestion.scip_ingestor import _descriptor_segments

        self.assertEqual(_descriptor_segments("scip-python python pkg 0.1 `acme.billing.service`/BillingService#charge()."),
                         ["acme.billing.service", "BillingService", "charge"])
        self.assertEqual(_descriptor_segments("semanticdb maven . . com/acme/Foo#bar(+1)."),
                         ["com", "acme", "Foo", "bar"])
        self.assertEqual(_descriptor_segments("scip-typescript npm app 1.0 src/components/`Button.tsx`/Button."),
                         ["src", "components", "Button", "Button"])

    def test_generic_scip_edges(self) -> None:
        from app.rag.ingestion.scip import scip_pb2
        from app.rag.ingestion.scip_ingestor import build_scip_edges
        from app.schemas.codebase import CodeChunk

        def chunk(sid, kind, start, end, path="src/acme/svc.py"):
            return CodeChunk(symbol_id=sid, file_path=path, kind=kind, content="x", start_line=start,
                             end_line=end, language="python")

        chunks = [
            chunk("acme.svc::Svc", "class", 1, 10),
            chunk("acme.svc::Svc::run", "method", 2, 5),
            chunk("acme.util::helper", "fn", 1, 2, path="src/acme/util.py"),
            chunk("acme.models::Invoice", "class", 1, 3, path="src/acme/models.py"),
        ]
        index = scip_pb2.Index()
        doc = index.documents.add()
        doc.relative_path = "src/acme/svc.py"
        occ = doc.occurrences.add()
        occ.symbol = "scip-python python acme 0.1 `acme.util`/helper()."
        occ.range.extend([2, 8, 14])  # 0-based line 2 -> line 3, inside run
        occ2 = doc.occurrences.add()
        occ2.symbol = "scip-python python acme 0.1 `acme.models`/Invoice#"
        occ2.range.extend([3, 4, 11])
        edges, stats = build_scip_edges("", chunks, index=index, language="python")
        self.assertEqual(edges["acme.svc::Svc::run"],
                         [("acme.util::helper", "calls"), ("acme.models::Invoice", "uses")])
        self.assertEqual(stats["files_covered"], 1)


@needs_ts
class AutoModeRustRepoTest(_IndexTestBase):
    def test_auto_on_rust_repo_matches_golden(self) -> None:
        from test_languages_rust_regression import GOLDEN_DIGEST, RUST_FIXTURE, snapshot_digest

        fixture = {k: v for k, v in RUST_FIXTURE.items() if not k.endswith(".tsx")}
        _result, snap = _index(fixture, "rust")
        rust_digest = snapshot_digest(snap)
        semantic_index.reset()
        graph_index.reset()
        index_metadata_store.reset()
        _result, snap_auto = _index(fixture, "auto")
        self.assertEqual(snapshot_digest(snap_auto), rust_digest)
        _result, snap_full = _index(RUST_FIXTURE, "rust")
        self.assertEqual(snapshot_digest(snap_full), GOLDEN_DIGEST)


if __name__ == "__main__":
    unittest.main()
