# Languages

The graph indexes **Rust** by default. Python, Java, and TypeScript/JavaScript
(including React) are opt-in through one setting. Rust output with the
default setting is byte-for-byte what it was before multi-language support
(pinned by `tests/unit/test_languages_rust_regression.py`).

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `CODEGRAPH_LANGUAGES` | `rust` | Comma list of `rust`, `python`, `java`, `typescript` (also `.js/.jsx/.tsx/.mjs/.cjs`), or `auto` to detect from the files in the repo. Aliases: `py`, `ts`, `tsx`, `js`, `javascript`, `react`. |
| `CODEGRAPH_SCIP_LANGUAGES` | *(empty)* | Languages whose edges get SCIP refinement. Empty: `rust` when `SCIP_REFINE_ENABLED=true`, otherwise none. `none` turns it off. Listing languages here turns refinement on for them without `SCIP_REFINE_ENABLED`. |
| `SCIP_INDEX_DIR` | *(empty)* | Directory holding `index-<lang>.scip` (`index-rust.scip`, `index-python.scip`, `index-java.scip`, `index-typescript.scip`). |
| `SCIP_INDEX_PATH` | *(empty)* | Legacy single Rust index. When set, it takes precedence over `SCIP_INDEX_DIR/index-rust.scip`. |
| `CODEGRAPH_HTTP_LINKS` | `auto` | Cross-language HTTP links (see [HTTP links](#cross-language-http-links)). `true`/`false`, or `auto`: on whenever an enabled language has route extraction (all four do; a repo without both sides gets no edges). |
| `CODEGRAPH_HTTP_BASE_PREFIXES` | *(empty)* | Comma list of path prefixes a proxy strips before the backend, e.g. `/api`: a client's `/api/users/{}` then also matches a handler's `/users/{}` (exact matches win). |

`auto` walks the repo once (skipping `.git`, `node_modules`, `target`,
virtualenvs, `dist`/`build`, and similar directories; the result is cached for
5 minutes) and enables every language with at least one source file. An empty
tree falls back to `rust`.

Python, Java, and TypeScript use real tree-sitter grammars from
`tree-sitter-language-pack`, which is imported only when one of those
languages is enabled. If the package is missing, indexing fails with:

```
CODEGRAPH_LANGUAGES includes java but tree-sitter-language-pack is not installed — regenerate requirements.txt (scripts/lock-requirements.sh)
```

`tree-sitter-language-pack` 1.x downloads each grammar the first time it is
used. Prefetch the grammars when you build the image (`python -c "import
tree_sitter_language_pack as t; [t.get_parser(g) for g in ('python','java','typescript','tsx','javascript')]"`),
because a container without network access can't download them at index time.

The compose backend service needs the new variables passed through, for
example `CODEGRAPH_LANGUAGES: "${CODEGRAPH_LANGUAGES:-rust}"` and
`SCIP_INDEX_DIR: /scip-data`.

## Symbol ids

Every language uses `<module>::<Name>[::<member>…]`. Graph tools derive the
short name from the segment after the last `::`, so all languages share the
`::` separator. Only the module part uses the language's own notation, and it
never contains `::`.

| Language | Module part | Examples |
|---|---|---|
| rust | file path, `src` dropped, `::`-joined (unchanged) | `crates::billing::settle::process_payment` |
| python | dotted path, leading `src/` and trailing `__init__` dropped | `acme.billing.service::BillingService::charge`, `acme.util.helpers::fmt` |
| java | `package` declaration (path-derived when missing, without `src/main/java`) | `com.acme.billing::InvoiceService::total`, `com.acme.billing::InvoiceService::Inner::run` |
| typescript | path without extension | `src/components/Button::Button`, `src/hooks/useAuth::useAuth`, `src/api/client::ApiClient::get` |

Other id rules:

- Java overloads share one id and merge into one graph node.
- A TypeScript `export default function () {}` with no name gets the id `…::default`.
- Files with no definitions (scripts, `main.tsx`) get a `…::module` chunk, the same fallback Rust uses.
- With several repositories (`CODEGRAPH_REPOS`, see [operations.md](operations.md#multiple-repositories)) every id gets a `<repo>//` prefix in front of the module part (`web//src/components/Button::Button`); short names and the `::` rules above are unchanged. Each repo can set its own `languages` and `scip_dir` (`<scip_dir>/index-<lang>.scip`), and HTTP links connect clients and route handlers across repos.
- Every chunk, and every Weaviate document built from it, carries `language=<name>`. The graph metadata for non-Rust symbols includes `language` too. The Neo4j writer (`neo4j_graph.py`) stores a fixed property set, so it doesn't persist that field yet, but the module prefix of the symbol id identifies the language.

## What each adapter extracts

| | Symbols (chunk `kind`) | Tests (`is_test`) |
|---|---|---|
| **python** | `class`; module-level `fn`; `method` (including methods of nested classes). Decorators are part of the span. Nested functions stay inside the enclosing chunk. | Files named `test_*.py`, `*_test.py`, or `conftest.py`, and anything under `tests/` or `test/`. `unittest.TestCase` subclasses and their methods, anywhere. |
| **java** | `class`, `interface` (including `@interface`), `enum`, `record`, `method`, `constructor`. Nested types nest in the id. | Anything under `src/test/`; files named `*Test.java`, `*Tests.java`, or `*IT.java`; methods annotated `@Test`, `@ParameterizedTest`, `@RepeatedTest`, `@TestFactory`, or `@TestTemplate`, plus their class. |
| **typescript** | `fn` (declarations and arrow/function-expression consts); `component`; `hook` (`use[A-Z0-9]…`); `class`; `method` (including arrow-function class fields); `interface`; `type`; `enum`. In test files, each top-level `describe`/`it`/`test` call becomes a `test` chunk. `.d.ts` and `*.min.js` files are skipped. | Files named `*.test.*` or `*.spec.*`, and anything under `__tests__/`. |

A TypeScript symbol is a React **component** when it is a PascalCase function
or const that returns JSX, is typed `React.FC`/`FC`/`FunctionComponent`, or
is wrapped in `memo`/`forwardRef`. Classes extending
`(React.)Component`/`PureComponent` are components too.

## Edges

The adapters record each symbol's references (calls, constructions, type
annotations, `extends`/`implements`, JSX, hooks, and decorators). Once every
file is extracted, `app/rag/languages/resolve.py` resolves them, trying these
rules in order:

1. `self`/`cls`/`this`: a member of the enclosing class.
2. A module-alias qualifier (`helpers.fmt()`, `import * as u`): that module.
3. A class qualifier (`Foo.bar()`, Java statics).
4. Same file.
5. Explicit imports (`from x import y as z`, `import { A } from './a'`, default imports, `import com.x.Foo`, static imports). An import from outside the repo (`react`, `os`, `java.util`) stops resolution, so `useState` never binds to a same-named local symbol.
6. Same module, which covers Java's same-package classes and wildcard imports.
7. A globally unique name.

Ambiguous references are dropped rather than guessed. Only symbols of the
same language are candidates. The resolved references map to graph edges
like this:

| Reference | Edge |
|---|---|
| call / hook call / decorator to a function or method | `CALLS` |
| call or `new` of a class | `USES`, mode `construction` |
| `<Component />` | `USES`, mode `jsx_render` |
| type annotation | `USES`, mode `type_reference` |
| `extends` / `implements` / Python base class | `USES`, mode `inheritance` |

Pass `usage_modes_filter=["jsx_render"]` to `get_blast_radius` to list
everything that renders a component.

Incremental git sync (`git_ingestor`) re-extracts changed files of every
enabled language, and churn, ownership, and co-change statistics count them
too. Edges into a modified file survive, and the modified file's outgoing
edges are re-resolved against the whole index.

## MCP tools per language

| Tool | rust | python | java | typescript |
|---|---|---|---|---|
| `analyze_pr_diff` | yes | `def`/`class` decls, hunk context | class/method decls | function/class/interface/type/enum, arrow consts, `memo`/`forwardRef` |
| `find_warnings_in_blast_radius` | full Rust detector set | `todo`…, `error_swallow` (`except…: pass`), `broad_except` (bare `except`, `BaseException`), `suppressed_warning` (`# type: ignore`, `# noqa`), `stub_fn` (`pass`/`...`/`raise NotImplementedError`), `commented_code` | `todo`…, `error_swallow` (empty catch), `broad_except` (`catch (Throwable)`), `suppressed_warning` (`@SuppressWarnings`), `stub_fn`, `commented_code` | `todo`…, `error_swallow` (empty catch), `suppressed_warning` (`@ts-ignore`, `@ts-nocheck`, `@ts-expect-error`, `eslint-disable`), `type_escape` (`as any`), `stub_fn`, `commented_code` |
| `resolve_stacktrace` | `file.rs:LINE` | `File "x.py", line N, in f` | `at com.x.Foo.bar(Foo.java:42)` (package becomes path) | `at fn (src/x.ts:10:5)`, `webpack:///./src/x.tsx:L:C` |
| `get_crate_graph` | Cargo workspace | `pyproject.toml` / `setup.cfg` packages | Maven `pom.xml` modules, Gradle `settings.gradle` includes | `package.json` workspaces, `pnpm-workspace.yaml` |
| `get_tests_for_symbol` | yes | yes (`assert`, `self.assert*`, `pytest.raises` lines) | yes (`assert*`, `assertThat`, `verify`) | yes (`expect(…)`) |
| `get_index_meta` coverage | `rust_files_on_disk` | `coverage.languages.python` | `coverage.languages.java` | `coverage.languages.typescript` |

Some behavior to expect from the tools:

- Absolute or package-relative stack-frame paths match indexed files on whole path segments, and the longest match wins. When two indexed files tie, the tool reports the ambiguity instead of picking one.
- `get_crate_graph(language=…)` selects a manifest graph. With no argument, it falls back to the first indexed non-Rust language when the repo has no Cargo workspace. An unsupported language returns a `not supported for <lang>` note.
- The Rust-only tools (`find_field_access` on Rust struct syntax, `find_string_producers`' Rust/SQL comparison) still work on any indexed text, but they were designed for Rust.

## SCIP refinement for other languages

Generate one index per language. Write each file to `SCIP_INDEX_DIR`, which
is `scip-data/` in compose:

```bash
# Python: scip-python (Sourcegraph)
npx @sourcegraph/scip-python index . --project-name=<name> --output scip-data/index-python.scip

# TypeScript / JavaScript (needs tsconfig.json; for plain JS use --infer-tsconfig)
npx @sourcegraph/scip-typescript index --output scip-data/index-typescript.scip

# Java (Maven / Gradle / sbt; uses the build to resolve the classpath)
scip-java index --output scip-data/index-java.scip

# Rust (existing script; writes scip-data/index.scip = SCIP_INDEX_PATH)
bash scripts/generate-scip.sh
```

Then set, for example, `CODEGRAPH_SCIP_LANGUAGES=rust,python` and
`SCIP_INDEX_DIR=/scip-data`.

The refinement works like the Rust path. The extractor's chunk line ranges
decide which symbol contains each reference, and SCIP supplies the resolved
target. SCIP adds edges to the extractor's edges instead of replacing them,
and an index too stale to match the current symbols is skipped. Descriptors
like `` `pkg.mod`/Class#method(). `` and `` src/`Button.tsx`/Button. `` are
parsed generically. Non-Rust SCIP ranges are treated as 0-based.

## Cross-language HTTP links

Blast radius normally stops at the process boundary. With
`CODEGRAPH_HTTP_LINKS` on, indexing extracts route handlers (producers) and
HTTP client call sites (consumers) from every enabled language and links them:

```
client_symbol -[CALLS, usage_modes ["http_route", "route:GET /api/users/{}"]]-> handler_symbol
```

They are ordinary `CALLS` edges, so `get_blast_radius`, `traverse_graph`, and
`find_dependency_path` cross from a React component into the FastAPI handler
(or from one service into another) with no extra flags. The Neo4j/in-memory
graph stores CALLS without usage modes; the `http_route` mode and the
`route:<METHOD> <path>` labels live on the snapshot edge, which is what
`find_route_consumers` reads (route or handler -> clients, client -> handlers).
Code: `app/rag/languages/http_links.py`; the indexing hook is
`http_links.make_scanner` / `safe_link` in `index_rust_repository` and
`http_links.incremental_edges` in `incremental_update_symbols`.

### Coverage

| Language | Producers (route handlers) | Consumers (clients) |
|---|---|---|
| python | FastAPI / Starlette / Flask decorators `@x.get("/p")`, `@x.route("/p", methods=[...])`, `@x.api_route`; `APIRouter(prefix=)` and `Blueprint(url_prefix=)`; `include_router(r, prefix=)` / `register_blueprint(bp, url_prefix=)` composed across files through imports (nested routers too); Starlette `Route("/p", endpoint)` | `requests` / `httpx` / sessions / clients (`.get/.post/...`, `.request("GET", url)`), names ending in `client`/`session`/`http`/`api` or assigned from `httpx.Client`, `AsyncClient`, `requests.Session`, `TestClient`, `aiohttp.ClientSession`; literal, f-string, `%`, `.format` and `base + "/p"` URLs |
| java | Spring `@GetMapping`/`@PostMapping`/`@PutMapping`/`@PatchMapping`/`@DeleteMapping`/`@RequestMapping(method=)` under a class-level `@RequestMapping`; JAX-RS `@Path` + `@GET`/`@POST`/... | WebClient `.get().uri("/p")` (method from the chain or `.method(HttpMethod.X)`), RestTemplate `getForObject`/`postForEntity`/`exchange(.., HttpMethod.X, ..)`/...; `@FeignClient` interface mappings |
| typescript | Express-style `app.get("/p", handler)` / `router.post(...)` on `express()` / `Router()` vars (named or inline handlers inside a function), `app.use("/prefix", router)` across files; Next.js `app/**/route.ts` exported `GET`/`POST`/..., `pages/api/**` default export | `fetch` / `$fetch` / `ofetch` / `useSWR` / `useFetch` (method from `{ method: "POST" }`), `axios.get/post/...`, `axios.create()` instances and axios-like names (`api`, `http`, `client`, `this.http`) |
| rust | actix `#[get("/p")]` / `#[route("/p", method = "GET")]`; axum `.route("/p", get(h).post(h2))` with `.nest("/prefix", f())` / `.merge(f())` | reqwest `client.get(format!(..))`, `reqwest::get(..)` |

Not covered (documented gaps): actix `web::scope` / `web::resource(..).route(..)`;
Starlette `Mount`; Express handlers inlined at module level (no enclosing
symbol to link); Express `router.route("/p").get(..)`; Spring `@FeignClient(path=)`
and `RouterFunction` DSL; Django URLconf; GraphQL / gRPC; URLs built entirely at
runtime (`fetch(url)`), or with a relative path and an `axios.create({baseURL})`.

### Normalization and matching

Both sides are normalized the same way: scheme/host, query string, fragment,
and trailing slash are stripped; every path parameter (`{id}`, `{id:int}`,
`:id`, `<int:id>`, `${expr}`, f-string `{expr}`, `[id]`, `[...slug]`, `%s`)
becomes `{}`; a leading placeholder (a base-URL variable such as
`${API_BASE}/x` or `f"{BASE_URL}/x"`) is dropped. A link needs the same
normalized path (a concrete client segment such as `/users/42` also matches
`/users/{}`), and the same method — an unknown method on either side (`fetch`
with a non-literal `method`, Express `all`, Next.js `pages/api`) matches any.
Then `CODEGRAPH_HTTP_BASE_PREFIXES` variants are tried. A client call matching
more than 3 distinct handlers is dropped as ambiguous, never guessed.

Incremental syncs relink the modified files' clients against routes from the
whole tree; a route added in a sync picks up unmodified clients at the next
full index.

## Known gaps

- Python: no type inference, so `obj.method()` on an untyped receiver resolves only when `method` is globally unique. Re-exports through `__init__.py` resolve by name. Dynamic dispatch, `getattr`, and monkey-patching are invisible.
- Java: overloads share one node. Calls on fields or locals (`repo.save()`) resolve by unique method name, not by declared type. Lombok-generated members, annotation processors, and reflection are invisible.
- TypeScript: `tsconfig` `paths` aliases other than `@/` and `~/` (both mapped to `src/`) are treated as external packages. `require()` and dynamic `import()` aren't followed. HOCs other than `memo`/`forwardRef`/`observer` aren't recognized as components. Two files that differ only by extension (`x.ts` and `x.tsx`) share a module id.
- `find_dead_code` excludes ids containing `test` and `::main` only, so for non-Rust languages expect framework entry points (route handlers, Spring beans, React roots) among the results.
- The non-Rust warning detectors are line and regex based, so text inside string literals can trigger them.
