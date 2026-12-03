import asyncio
from fastapi import APIRouter, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from app.core import audit
from app.core.config import settings
from app.rag.indexing_service import EvalGateRefusedError, IndexingSecurityError, RebuildInProgressError, index_rust_repository, replay_indexes_from_storage, resolve_repository_path, semantic_rebuild_is_in_progress, reindex_semantic_only
from app.rag.ingestion.git_ingestor import ingest_incremental, get_last_indexed_commit, get_current_head
from app.rag.retrieval.graph import graph_index
from app.rag.retrieval.semantic import semantic_index
from app.schemas.codebase import GraphQueryResponse, IndexRepositoryRequest, IndexStats, IndexingResult, SemanticQueryRequest, SemanticMatch


router = APIRouter(prefix="/api/index", tags=["indexing"])


class NightlySyncFailure(BaseModel):
    stage: str
    error: str
    detail: str = ""


@router.post("/notify/nightly-sync-failed")
def notify_nightly_sync_failed(payload: NightlySyncFailure) -> dict:
    from app.core.notifications import notify_nightly_sync_failed
    notify_nightly_sync_failed(payload.stage, payload.error, payload.detail)
    return {"notified": True}


@router.post("/digest")
def send_daily_digest() -> dict:
    from app.core.notifications import notify_daily_digest
    notify_daily_digest()
    return {"digest_sent": True}


def _external_indexer() -> bool:
    """INDEXER_MODE=external: this process never mutates indexes — mutation
    endpoints enqueue an index_jobs row for the indexer process and answer
    202 {job_id}; poll GET /api/index/jobs/{job_id}."""
    return settings.indexer_mode == "external"


def _enqueue(kind: str, args: dict | None = None) -> JSONResponse:
    from app.indexer.jobs import enqueue_index_job

    try:
        body = enqueue_index_job(kind, args, requested_by="api")
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail=f"Index job queue unavailable: {exc}") from exc
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=body)


@router.get("/jobs/{job_id}")
def get_index_job(job_id: int) -> dict:
    from app.core.index_store import index_control_store

    job = index_control_store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Index job was not found.")
    return job.to_dict()


@router.post("/repository", response_model=IndexingResult)
async def index_repository(payload: IndexRepositoryRequest) -> IndexingResult:
    from app.core.repos import is_multi_repo

    if _external_indexer() and is_multi_repo():
        # one gen holds every configured repo: validate them all now
        from app.rag.indexing_service import _check_multi_repo_target

        try:
            _check_multi_repo_target(payload.repository_path)
        except IndexingSecurityError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        return _enqueue("full_rebuild", {})
    if _external_indexer():
        # validate here so a bad path is a 403/404 now, not a failed job later
        try:
            target = resolve_repository_path(payload.repository_path)
        except IndexingSecurityError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        if not target.exists():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Repository path was not found.")
        return _enqueue("full_rebuild", {"repository_path": str(target)})
    audit.record("index.rebuild", payload.repository_path, {"mode": "embedded"})
    try:
        return await asyncio.to_thread(index_rust_repository, payload.repository_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Repository path was not found.") from exc
    except IndexingSecurityError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except RebuildInProgressError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except EvalGateRefusedError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/semantic/rebuild", response_model=IndexingResult)
def rebuild_semantic_index() -> IndexingResult:
    if _external_indexer():
        return _enqueue("semantic_rebuild")
    audit.record("index.semantic_rebuild", "", {"mode": "embedded"})
    result = reindex_semantic_only()
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No persisted index snapshot was found.")
    return result


@router.post("/replay", response_model=IndexingResult)
def replay_indexes() -> IndexingResult:
    """Rebuild graph (+ semantic if stale) from the persisted snapshot, IN the
    server process so the graph proxy swaps to the new gen atomically.

    Never rebuild via docker exec python — a side process swaps its own proxy,
    cleanup_other_gens then deletes the gen the live server is reading, and
    every query returns empty (2026-10-19). This endpoint is the supported
    graph-only repair path (semantic is skipped when its collection is current).
    With INDEXER_MODE=external the indexer process runs it and the server
    follows the active-build pointer — the safe form of the same thing."""
    if _external_indexer():
        return _enqueue("replay")
    audit.record("index.replay", "", {"mode": "embedded"})
    try:
        result = replay_indexes_from_storage()
    except RebuildInProgressError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except EvalGateRefusedError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No persisted index snapshot was found.")
    return result


@router.get("/stats", response_model=IndexStats)
def get_index_stats() -> IndexStats:
    semantic_stats = semantic_index.get_stats()
    graph_stats = graph_index.get_stats()
    return IndexStats(
        **semantic_stats,
        **graph_stats,
        semantic_rebuild_in_progress=_rebuild_in_progress(),
    )


def _rebuild_in_progress() -> bool:
    if semantic_rebuild_is_in_progress():
        return True
    if not _external_indexer():
        return False
    try:
        from app.core.index_store import index_control_store

        return index_control_store.has_running_job(("full_rebuild", "semantic_rebuild", "replay"))
    except Exception:
        return False


@router.get("/progress")
def get_index_progress() -> dict:
    """Human-readable progress for any in-flight index build — the 1-2h
    first index shouldn't be a black box."""
    progress: dict[str, object] = {
        "semantic_rebuild_in_progress": _rebuild_in_progress(),
        "indexer_mode": settings.indexer_mode,
    }
    getter = getattr(semantic_index, "get_rebuild_progress", None)
    if getter:
        progress["semantic_rebuild"] = getter()
    return progress


@router.post("/eval/golden")
def run_golden_eval(limit: int = 200) -> dict:
    """Search-quality eval against verified feedback pairs; records the
    score on the active build in the registry. POST: it writes (a GET could
    be replayed by crawlers/prefetchers/link previews)."""
    from app.rag.reinforcement.golden_eval import run_eval

    return run_eval(limit=limit)


@router.get("/eval/golden/stats")
def golden_eval_stats() -> dict:
    from app.rag.reinforcement.golden_eval import get_golden_stats

    return get_golden_stats()


@router.post("/query", response_model=list[SemanticMatch])
def query_semantic_index(payload: SemanticQueryRequest) -> list[SemanticMatch]:
    return semantic_index.query_chunks(payload.query, limit=payload.limit)


@router.get("/graph/{symbol_id}", response_model=GraphQueryResponse)
def get_graph_neighborhood(symbol_id: str, depth: int = 1) -> GraphQueryResponse:
    depth = max(1, min(depth, 5))  # same bound as the MCP traverse_graph tool
    if not semantic_index.has_symbol(symbol_id) and not graph_index.has_symbol(symbol_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Symbol was not found in the current index.")
    try:
        neighborhoods = graph_index.traverse(symbol_id, depth=depth)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return GraphQueryResponse(symbol_id=symbol_id, depth=depth, neighborhoods=neighborhoods)


def _validated_repo(repo: str | None) -> str | None:
    from app.core.repos import UnknownRepoError, resolve_repo_arg

    try:
        return resolve_repo_arg(repo)
    except UnknownRepoError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/ingest")
def incremental_ingest(repo: str | None = None) -> dict:
    """Incremental git sync. Multi-repo (CODEGRAPH_REPOS): ?repo=<name>
    syncs one repository; without it every repository is synced in turn."""
    from app.core.repos import is_multi_repo

    name = _validated_repo(repo) if is_multi_repo() else None
    if _external_indexer():
        return _enqueue("incremental_ingest", {"repo": name} if name else None)
    audit.record("index.ingest", name or "", {"mode": "embedded"})
    try:
        return ingest_incremental(repo=name) if name else ingest_incremental()
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc


@router.get("/ingest/status")
def ingest_status() -> dict:
    from app.core.repos import configured_repos, is_multi_repo

    try:
        head = get_current_head()
    except Exception:
        head = "unknown"
    out: dict[str, object] = {
        "last_indexed_commit": get_last_indexed_commit(),
        "current_head": head,
        "up_to_date": get_last_indexed_commit() == head,
    }
    if is_multi_repo():
        repos: dict[str, dict] = {}
        for cfg in configured_repos():
            try:
                repo_head = get_current_head(repo=cfg.name)
            except Exception:
                repo_head = "unknown"
            last = get_last_indexed_commit(cfg.name)
            repos[cfg.name] = {"last_indexed_commit": last, "current_head": repo_head, "up_to_date": last == repo_head}
        out["repos"] = repos
        out["up_to_date"] = all(r["up_to_date"] for r in repos.values())
    return out