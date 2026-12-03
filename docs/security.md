# Security

Supply chain, hardening, access control, and admin surfaces for codegraph-mcp.

## Contents
- [Security measures](#security) — supply chain, container hardening, API security, rate limiting
- [Access control](#access-control)
- [Query cache](#query-cache)
- [Admin surfaces](#admin-surfaces) — user-key form, Grafana, break-glass token

---

## Security

### Supply Chain

| Measure | Status |
|---|---|
| **pip hash-pinning** | `requirements.txt` generated with `pip-compile --generate-hashes`, installed with `--require-hashes` |
| **Rust toolchain** | Backend image: `cargo` from Debian apt (signed repo). `generate-scip.sh` gets rust-analyzer via `rustup component add` (checked against the channel manifest); `semver-checks.sh` builds cargo-semver-checks with `cargo install --locked` (crates.io checksums). No unverified binary downloads |
| **Model preload** | Embedding model `BAAI/bge-base-en-v1.5` downloaded at build time, pinned to hub revision `EMBED_MODEL_REVISION` (a commit sha) — files are not separately hash-checked |
| **Optional deps** | `langfuse` is outside the hash-locked requirements, so it is opt-in (`--build-arg INSTALL_LANGFUSE=true`); the default image is hash-verified only |
| **Image tags** | Third-party images pinned to explicit version tags (no `:latest`); postgres/redis/neo4j track a major version. Renovate (`renovate.json`, `docker:pinDigests`) adds and refreshes `@sha256` digest pins in `docker-compose.yml` and both Dockerfiles; datastore majors are never bumped automatically |
| **Dependency updates** | Renovate, weekly: minor/patch/digest updates grouped into one PR, majors need dashboard approval. Python: the `pip-compile` manager edits `backend/requirements.in` and re-runs the lock file's header command so `requirements.txt` hashes are regenerated in the same PR; CI `lock-check` (the real lock script, linux container + CUDA guard) must pass — if it does not, re-run `./scripts/lock-requirements.sh` on the PR branch. `torch` (`+cpu` from the PyTorch index) is excluded and bumped manually with `--upgrade-package torch`. No Dependabot |
| **SBOM** | CI job `image-scan`: syft (`anchore/sbom-action`) SPDX-JSON SBOM of the backend image on every push/PR, uploaded as workflow artifact `sbom-backend.spdx.json` |
| **Container scanning** | CI job `image-scan`: Trivy image scan (OS + library packages); fails on any **CRITICAL** vulnerability that has a fix (`ignore-unfixed`) |
| **Dependency audit** | CI job `pip-audit`: `pip-audit --disable-pip --require-hashes` over `backend/requirements.txt` (pins audited as locked; the `+cpu` torch pin has no PyPI advisory record and is reported as skipped) |
| **Image signing** | CI job `sign-image` (optional): on push to `main` only, after every other job passed, and only when the repository variable `SIGN_IMAGES=true` — pushes `ghcr.io/<owner>/<repo>/backend:<sha>`, signs the digest with cosign keyless (GitHub OIDC → Fulcio, Rekor transparency log) and attaches a signed SPDX SBOM attestation. `id-token: write` / `packages: write` are granted to that job alone |
| **CI actions** | Every third-party action pinned by commit SHA (resolved from its release tag; tag in the trailing comment), refreshed by Renovate. Workflow token defaults to `contents: read` |
| **Secret scanning** | Not in this repo's CI — enable GitHub secret scanning / push protection in the repository settings |

Verify a signed image:

```bash
cosign verify ghcr.io/<owner>/<repo>/backend@sha256:<digest> \
  --certificate-identity-regexp '^https://github.com/<owner>/<repo>/.github/workflows/ci.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
cosign verify-attestation --type spdxjson <same flags> ghcr.io/<owner>/<repo>/backend@sha256:<digest>
```

> **CI note**: `.github/workflows/ci.yml` runs pinned `ruff` lint, the lock-consistency check, the network-isolated unit suite, and the supply-chain jobs above. It is in addition to the on-prem pipeline (unit suite against the candidate image in the deployer, functional smoke after every deploy, automatic rollback to last-good on failure). The on-prem deployer builds its own image; it does not consume the GHCR image or check its signature.

### Container Hardening

| Measure | Implementation |
|---|---|
| Non-root user | `appuser` in backend and reranker images (system UID, `/sbin/nologin` shell). The bind-mounted `./logs` must be writable by that UID |
| `no-new-privileges` | Backend: prevents privilege escalation via setuid binaries |
| `tmpfs /tmp` | Backend: `/tmp` is tmpfs (the rootfs itself is **not** read-only) |
| `cap_drop: ALL` | Backend: all Linux capabilities dropped |
| Datastore ports | Postgres, Redis, Neo4j and Weaviate publish on `127.0.0.1` only — reachable from the host, not the LAN |
| Fail-closed auth | Compose sets `ENVIRONMENT=production` unless overridden: unset `API_AUTH_TOKEN`/`MCP_AUTH_TOKEN` refuse startup / requests. Only `ENVIRONMENT=local` allows running without tokens |
| Resource limits | CPU and memory limits on all services |
| Concurrency limits | `--limit-concurrency 100` + `--timeout-keep-alive 30` on uvicorn |

### API Security

| Measure | Implementation |
|---|---|
| Bearer token auth | `AuthMiddleware` on all `/api/` routes (configurable via `API_AUTH_TOKEN`) |
| MCP bearer auth | `BearerTokenAuthMiddleware` on all MCP endpoints — constant-time compare, per-IP lockout after 5 failed attempts/min, `/health` exempt only (configurable via `MCP_AUTH_TOKEN`) |
| Trusted host check | `TrustedHostMiddleware` rejects unknown host headers |
| Rate limiting | Per-IP, per-endpoint-class: index/admin=5/min, mutation=20/min, default=100/min |
| Request size limit | 10MB max request body (413 on exceed) |
| CORS | Configurable allowed origins (default: localhost only) |
| Unset tokens | Outside `ENVIRONMENT=local` the backend refuses to start (and auth refuses requests) when a token is unset |

**Tool safety model**: 24 of the 26 MCP tools are strictly read-only (graph queries, semantic search, diff analysis, decision-model judgments — they cannot mutate any index or data). The remaining two — `submit_search_feedback` and `submit_ai_feedback` — are write tools: they record feedback in Postgres and can (indirectly, at accepted-feedback thresholds) trigger index rebuilds. They require the MCP bearer token like everything else, but do not treat them as side-effect-free.

### Rate Limiting

**MCP tool calls** — token buckets per client IP (default capacity 60 burst, 1/s sustained refill; with a single shared token, per-IP is the only meaningful identity): no fixed-window boundary bursts, exact `Retry-After` on 429. Runtime-tunable without restart via `PUT /api/admin/rate-limit?capacity=&refill_per_sec=` (new calls within 30s).

**REST API** — per-IP, per-endpoint-class fixed limits (index/admin 5/min, mutations 20/min, default 100/min) plus per-IP auth-failure lockout (5 fails/min). 429 responses include `Retry-After`.

---



---

## Access control

Single shared bearer token per surface — a deliberate choice for a small internal team (a per-user roles/tiers system existed here and was removed as machinery without a purpose).

| Surface | Token | Notes |
|---|---|---|
| MCP (`:8002/mcp`) | `MCP_AUTH_TOKEN` | constant-time compare; per-IP failure lockout (5 fails/min → 5 min) |
| REST (`:8000/api/*`) | `API_AUTH_TOKEN` | same middleware family |
| Admin API `/api/admin/*` | `ADMIN_PANEL_TOKEN` | separate scoped secret; brute-force bucket on the login path |

Token hygiene: all tokens live in a 600-mode gitignored `.env`; rotate by changing the value and recreating the backend (`docker compose up -d backend`). Every failed auth attempt is logged with client IP.

## Query cache

Redis, tagged (`graph`, `git`, `tests`), zlib-compressed, TTL hard-capped at 4h. Graph rebuilds and git syncs invalidate exactly the affected tags. Metrics: `query_cache_*` in Prometheus.

## Admin surfaces

Per-user keys are created from the **User keys** form panel inside Grafana's `overview` dashboard (tailnet/LAN only — the public funnel exposes 8002, not 8000). The panel calls only the backend on the host Grafana was opened from (`http://<that host>:8000`) — there is no fallback to other hosts, so the admin token is never sent anywhere else. The admin panel token is entered at runtime and held in browser memory for the tab's lifetime only — never localStorage, never saved into the dashboard JSON. Every mutation goes through the admin-token-checked `/api/admin/*` endpoints; only SHA-256 hashes of issued keys are stored.

Capabilities: issue/list/revoke per-user keys, rate-limit tuning, query-cache stats + tagged flush, usage tables from the audit trail. The Grafana `overview` dashboard otherwise stays read-only panels (usage, logs, cache health); Grafana HTML sanitization is fully enabled — no HTML panels anywhere.
