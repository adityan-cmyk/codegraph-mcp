"""On-Call Graph backend API + MCP server.

Deployed images are tagged with the git SHA and `last-good` by
scripts/auto-deploy.sh (cron, image-diff based). Rollback:
docker tag on-call-assistance-backend:last-good on-call-assistance-backend:latest
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response

from app.api.routers.feedback import router as feedback_router
from app.api.routers.graph import router as graph_router
from app.api.routers.indexing import router as indexing_router
from app.api.routers.admin import router as admin_router
from app.core.config import settings
from app.core.health import check_all_backends, check_readiness
from app.core.tracing_service import tracing_service
from app.rag.indexing_service import index_rust_repository, replay_indexes_from_storage

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Fail closed at boot outside local: both auth layers fall open when their
    # token is unset, so a half-configured .env must not reach production.
    from app.core.scopes import api_shared_tokens, mcp_shared_tokens

    if settings.environment != "local":
        missing = [
            name for name, val in
            (("MCP_AUTH_TOKEN[S]", mcp_shared_tokens()), ("API_AUTH_TOKEN[S]", api_shared_tokens()))
            if not val
        ]
        if missing:
            raise RuntimeError(
                f"Refusing to start: {', '.join(missing)} unset while ENVIRONMENT={settings.environment}. "
                "Set the tokens or ENVIRONMENT=local."
            )
    # Encryption at rest: raises (refuses to start) outside ENVIRONMENT=local
    # when ENCRYPTION_KEYS / BLIND_INDEX_KEYS are unset or malformed.
    from app.security.crypto import check_boot

    check_boot()
    # CODEGRAPH_REPOS: a malformed list refuses to start (raises here) rather
    # than indexing the wrong thing; every repo's checkout is a git
    # safe.directory (mounted read-only, owned by the host user).
    from app.core.repos import configured_repos, is_multi_repo

    repo_dirs = [r.path for r in configured_repos() if r.path] if is_multi_repo() else (
        [settings.codebase_root_path] if settings.codebase_root_path else []
    )
    for repo_dir in repo_dirs:
        import subprocess
        try:
            subprocess.run(
                ["git", "config", "--global", "--add", "safe.directory", repo_dir],
                capture_output=True,
                check=False,
                timeout=5,
            )
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)

    external_indexer = settings.indexer_mode == "external"
    if external_indexer:
        # The indexer process (python -m app.indexer) owns every index write:
        # startup index/replay, the reinforcement agent and the job queue.
        # This process only serves and follows the active-build pointer.
        logger.info("INDEXER_MODE=external — index writes run in the indexer process; following the active-build pointer")
    elif settings.index_on_startup and (settings.codebase_root_path or is_multi_repo()):
        logger.info("Auto-indexing repository on startup: %s", ", ".join(repo_dirs) or settings.codebase_root_path)
        import asyncio
        asyncio.get_running_loop().run_in_executor(None, index_rust_repository, None)
    elif settings.index_replay_on_startup:
        try:
            replay_indexes_from_storage()
        except Exception:
            # a refused/failed replay must not crash-loop the server — the
            # previous gen keeps serving
            logger.exception("Startup replay failed — serving the existing indexes")

    # Pointer follower: external = rebind to the gen/collection the indexer
    # promoted; embedded = heartbeat only (lets an indexer detect that this
    # process is also a writer) + seed the pointer once.
    try:
        from app.indexer.follower import start_follower

        start_follower(role="api")
    except Exception:
        logger.warning("Failed to start the active-build pointer follower", exc_info=True)

    # Power-loss recovery email: if the host just booted (uptime < 30 min),
    # this start follows a power event — notify with current index stats
    # once the stack settles. Idempotent per boot.
    from app.core.power_events import schedule_power_event_check
    schedule_power_event_check()

    import threading
    import uvicorn
    from app.mcp.readonly_server import readonly_mcp_server

    def _run_readonly_mcp():
        config = uvicorn.Config(
            app=readonly_mcp_server,
            host=settings.readonly_mcp_host,
            port=settings.readonly_mcp_port,
            log_level="warning",
        )
        server = uvicorn.Server(config)
        server.run()

    mcp_thread = threading.Thread(target=_run_readonly_mcp, daemon=True, name="readonly-mcp")
    mcp_thread.start()
    logger.info(
        "Read-only MCP server (stateless) started on %s:%d/mcp",
        settings.readonly_mcp_host,
        settings.readonly_mcp_port,
    )

    if not api_shared_tokens():
        logger.warning(
            "=" * 70 + "\n"
            "WARNING: API_AUTH_TOKEN is not set — the API server on port 8000\n"
            "accepts unauthenticated requests (including reindex/ingest\n"
            "endpoints). Set API_AUTH_TOKEN before exposing port 8000.\n" + "=" * 70
        )

    if not external_indexer:
        try:
            from app.rag.reinforcement.agent import start_agent as start_reinforcement_agent
            start_reinforcement_agent()
        except Exception:
            logger.warning("Failed to start reinforcement agent", exc_info=True)

    yield


app = FastAPI(title="Codegraph MCP API", lifespan=lifespan)

from app.core.auth import AuthMiddleware
from app.core.rate_limit import RateLimitMiddleware
from app.core.structured_logging import TraceIdMiddleware, setup_structured_logging

setup_structured_logging()

app.add_middleware(RateLimitMiddleware)
from app.core.rate_limit import BodySizeLimitMiddleware
app.add_middleware(BodySizeLimitMiddleware)


@app.middleware("http")
async def security_headers(request, call_next):
    """Baseline hardening on every response — no framing, no inline script."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; frame-ancestors 'self'; img-src 'self' data:; "
        "style-src 'self' 'unsafe-inline'; script-src 'self'",
    )
    return response
app.add_middleware(TraceIdMiddleware)
app.add_middleware(AuthMiddleware)


@app.middleware("http")
async def metrics_latency_middleware(request: Request, call_next):
    """Record REST API request latency in ms for all /api routes.

    Labelled by the matched route TEMPLATE (/api/index/graph/{symbol_id}),
    never the raw path — raw paths (symbol ids, scanner junk, 401'd probes)
    are unbounded Prometheus label cardinality. Routing has run by the time
    call_next returns, so scope["route"] is set; anything unrouted (404s,
    requests rejected by outer middleware) is "unmatched"."""
    if request.url.path.startswith("/api/"):
        import time as _t

        from app.core.prom_metrics import API_REQUEST_LATENCY_MS

        start = _t.monotonic()
        try:
            return await call_next(request)
        finally:
            route = request.scope.get("route")
            API_REQUEST_LATENCY_MS.labels(
                method=request.method, path=getattr(route, "path", None) or "unmatched"
            ).observe((_t.monotonic() - start) * 1000)
    return await call_next(request)

from fastapi.middleware.trustedhost import TrustedHostMiddleware
app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts)

from fastapi.middleware.cors import CORSMiddleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins,
    allow_origin_regex=settings.cors_allowed_origin_regex,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Accept", "Authorization", "Content-Type"],
)

app.include_router(indexing_router)
app.include_router(graph_router)
app.include_router(feedback_router)
app.include_router(admin_router)


@app.get("/health")
def healthcheck() -> dict[str, object]:
    return {"status": "ok"}


@app.get("/ready")
def readiness_check() -> dict[str, object]:
    return check_readiness()


@app.get("/api/health/decision-model")
def decision_model_health() -> dict[str, object]:
    """Self-reported decision-model health: ollama reachability, model presence,
    and the configured endpoint. Lets agents and monitors detect make_decision
    regressions without burning a ~30s inference."""
    import httpx

    from app.core.config import settings

    if not settings.systemone_url:
        return {"available": False, "reason": "SYSTEMONE_URL not configured"}
    base = settings.systemone_url.rsplit("/", 2)[0]  # strip /v1/systemone
    try:
        r = httpx.get(f"{base}/api/tags", timeout=5)
        r.raise_for_status()
        models = [m.get("name", "") for m in r.json().get("models", [])]
        want = settings.systemone_model
        present = any(m == want or m.split(":")[0] == want for m in models)
        return {
            "available": present,
            "model": want,
            "models_present": models,
            "endpoint": settings.systemone_url,
            "reason": None if present else f"model '{want}' not pulled on ollama",
        }
    except Exception as exc:
        return {"available": False, "model": settings.systemone_model, "endpoint": settings.systemone_url, "reason": f"{type(exc).__name__}: {exc}"}


@app.get("/api/health")
def detailed_health() -> dict[str, object]:
    return check_all_backends()


@app.get("/api/metrics")
def get_metrics():
    from app.core import ops_gauges
    from app.core.prom_metrics import exposition

    ops_gauges.refresh()  # throttled; index/backup/encryption gauges for alerting
    body, content_type = exposition()
    return Response(content=body, media_type=content_type)


@app.get("/api/tracing/status")
def tracing_status() -> dict[str, object]:
    return {"enabled": tracing_service.is_enabled, "backend": "langfuse" if tracing_service.is_enabled else None}
