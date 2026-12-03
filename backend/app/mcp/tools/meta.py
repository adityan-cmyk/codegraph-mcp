"""Index metadata tools: index meta/coverage, graph stats, crate graph.

Read-only: no write, index, file, cargo, or mutation operations
(the submit_* feedback tools write only to the feedback tables).
"""

import logging

from app.mcp.tools._common import _sccs
from app.rag.retrieval.graph import graph_index
from app.rag.retrieval.semantic import semantic_index

logger = logging.getLogger(__name__)


def get_graph_stats() -> dict[str, object]:
    """Get current graph index statistics — total nodes and edges. Read-only, safe to call anytime. graph_nodes = real symbols + bare edge-target nodes (unresolved callees — scaffolding); real_symbols counts only extracted symbols (file summaries, module exports, and trivial constants excluded), and excluded_from_graph reconciles those against get_index_meta's total_symbols chunk count."""
    stats = dict(graph_index.get_stats())
    try:
        from app.core.index_store import index_metadata_store
        snapshot = index_metadata_store.load_snapshot()
        if snapshot:
            stats["total_symbols_all_chunks"] = len(snapshot.chunks)
            # Reconcile against REAL symbols only — bare edge-target nodes
            # would push the naive subtraction negative (smoke caught this).
            stats["excluded_from_graph"] = len(snapshot.chunks) - stats.get("real_symbols", stats.get("graph_nodes", len(snapshot.chunks)))
            stats["exclusion_note"] = "file summaries, module exports, trivial constants, keyword-named parser artifacts"
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)
    return stats


def get_crate_graph(crate: str = "", language: str = "", repo: str = "") -> dict[str, object]:
    """Workspace crate/package dependencies — Rust: Cargo.toml path deps and workspace-inherited deps between crates; Python: pyproject.toml/setup.cfg packages; Java: Maven pom.xml modules / Gradle settings.gradle includes; TypeScript/JS: package.json workspaces / pnpm-workspace.yaml — with dependents and module-level cycles. Cross-crate/package changes are riskier: a unit with many internal dependents has a wider blast radius. Call without arguments for the full workspace summary with cycles (Rust first; other indexed languages when there is no Cargo workspace); pass a crate/package name (e.g. 'common') for its dependencies, dependents, and cycle membership; pass language='python'|'java'|'typescript' to pick a non-Rust manifest graph. Multi-repo servers: manifests are read from one repository — pass repo (default: the first configured repo). Read-only, safe to call anytime."""
    from app.core.repos import UnknownRepoError, get_repo, is_multi_repo, repo_error

    language = (language or "").strip().lower()
    repo_path = None
    if is_multi_repo():
        try:
            cfg = get_repo((repo or "").strip() or None)
        except UnknownRepoError as exc:
            return repo_error(exc)
        result = _crate_graph_for(crate, language, cfg.path)
        if isinstance(result, dict):
            result["repo"] = cfg.name
        return result
    if (repo or "").strip():
        try:
            get_repo(repo.strip())
        except UnknownRepoError as exc:
            return repo_error(exc)
    return _crate_graph_for(crate, language, repo_path)


def _crate_graph_for(crate: str, language: str, repo_path: str | None) -> dict[str, object]:
    if language and language not in ("rust", "rs"):
        return _language_module_graph(language, crate, repo_path)
    try:
        from app.rag.ingestion.crate_graph import load_crate_graph, crate_edges
        graph = load_crate_graph(repo_path) if repo_path else load_crate_graph()
    except Exception as exc:
        if not language:
            fallback = _fallback_language_module_graph(crate, repo_path)
            if fallback is not None:
                return fallback
        return {"error": f"crate graph unavailable: {exc}"}

    if not graph:
        if not language:
            fallback = _fallback_language_module_graph(crate, repo_path)
            if fallback is not None:
                return fallback
        return {"error": "no workspace members found — is this a Cargo workspace?"}

    return _crate_graph_summary(graph, crate_edges(graph), crate)


def _fallback_language_module_graph(crate: str, repo_path: str | None = None) -> dict[str, object] | None:
    """No Cargo workspace: answer from the first other indexed language that
    has a manifest graph (CODEGRAPH_LANGUAGES)."""
    try:
        from app.rag.languages import active_languages
    except Exception:
        return None
    for lang in active_languages():
        if lang == "rust":
            continue
        result = _language_module_graph(lang, crate, repo_path)
        if "error" not in result and "note" not in result:
            return result
    return None


def _language_module_graph(language: str, crate: str, repo_path: str | None = None) -> dict[str, object]:
    try:
        from app.rag.languages import get_adapter

        adapter = get_adapter(language)
    except Exception as exc:
        return {"error": str(exc), "language": language}
    if not adapter.supports_manifests:
        return {"note": f"get_crate_graph is not supported for {adapter.name}", "language": adapter.name}
    try:
        from pathlib import Path

        from app.rag.indexing_service import resolve_repository_path

        graph = adapter.load_manifest_graph(Path(resolve_repository_path(repo_path)))
    except Exception as exc:
        return {"error": f"{adapter.name} module graph unavailable: {exc}", "language": adapter.name}
    if not graph:
        return {
            "error": f"no {adapter.name} workspace packages/modules found",
            "language": adapter.name,
            "hint": {
                "python": "looked for pyproject.toml ([project]/[tool.poetry] name) and setup.cfg [metadata] name",
                "java": "looked for pom.xml <artifactId>/<modules> and settings.gradle include(...)",
                "typescript": "looked for package.json 'workspaces' and pnpm-workspace.yaml",
            }.get(adapter.name, ""),
        }
    edges = sorted({(name, dep) for name, info in graph.items() for dep in info["dependencies"]
                    if dep in graph and dep != name})
    result = _crate_graph_summary(graph, edges, crate)
    result["language"] = adapter.name
    result["unit"] = "module" if adapter.name == "java" else "package"
    return result


def _crate_graph_summary(graph: dict, edges: list[tuple[str, str]], crate: str) -> dict[str, object]:


    if crate:
        crate = crate.strip()
        info = graph.get(crate)
        if info is None:
            return {"error": f"unknown crate: {crate}", "known_crates": sorted(graph.keys())[:30]}
        cycle_groups = [c for c in _sccs(edges) if crate in c]
        return {
            "crate": crate,
            "path": info["path"],
            "dependencies": info["dependencies"],
            "dependents": info["dependents"],
            "dependent_count": len(info["dependents"]),
            "cross_crate_risk": (
                "high" if len(info["dependents"]) > 5
                else "medium" if info["dependents"]
                else "leaf — no internal consumers"
            ),
            "cycle_membership": cycle_groups or None,
        }

    cycles = _sccs(edges)
    ranked = sorted(
        ((name, len(info["dependents"])) for name, info in graph.items()),
        key=lambda kv: -kv[1],
    )[:10]
    return {
        "crate_count": len(graph),
        "internal_edges": len(edges),
        "most_depended_on": [{"crate": n, "dependents": d} for n, d in ranked],
        "crate_cycles": [{"crates": c, "size": len(c)} for c in cycles] or None,
        "cycle_note": (
            f"{len(cycles)} crate-level cycle group(s) — circular crate dependencies"
            if cycles else "no crate-level cycles — workspace is a DAG"
        ),
        "crates": {name: {"dependencies": info["dependencies"], "dependents": len(info["dependents"])}
                   for name, info in sorted(graph.items())},
    }


# ============================================================================
# Idea 8: Graph meta — build provenance for trust verification
# ============================================================================

_CLASSIFIER_VERSION = "3"

# single source of truth for the live embedding model — hardcoded copies in
# docs/tools drift (the README bge/MiniLM contradiction came from exactly that)
try:
    from app.rag.retrieval.weaviate_semantic import _EMBED_DIMENSIONS, _EMBED_MODEL_NAME

    _EMBED_MODEL_REF = (_EMBED_MODEL_NAME, _EMBED_DIMENSIONS)
except Exception:  # store-less contexts (tests) keep a sane default
    _EMBED_MODEL_REF = ("unknown", 0)

_USAGE_MODE_WEIGHTS = {
    "pattern_match": 3,
    "construction": 2,
    "field_declaration": 2,
    "trait_impl": 2,
    "type_reference": 1,
    "type_param": 1,
    "import": 0,
    "reference": 0,
}


def compute_coverage(repository_path: str, chunks: list, languages: list[str] | None = None) -> dict[str, object]:
    """Coverage: set difference over one universe of file paths (all .rs
    files, tests included). The old check excluded tests from `disk` but
    counted test + .sql paths in `files_indexed` — different universes, so
    files_indexed (795) > rust_files_on_disk (783) was possible and missing
    test files stayed invisible (missing_count: 0 while
    low_balance_core_tests.rs had 0 symbols)."""
    from pathlib import Path

    from app.rag.ingestion.tree_sitter import is_test_file_path

    repo = Path(repository_path)
    skip_dirs = {".git", "target", "node_modules", "__pycache__"}
    disk = {
        p.relative_to(repo).as_posix()
        for p in repo.rglob("*.rs")
        if not any(part in skip_dirs for part in p.relative_to(repo).parts)
    }
    indexed_rs = {c.file_path for c in chunks if c.file_path.endswith(".rs")}
    missing = sorted(disk - indexed_rs)
    symbol_counts: dict[str, int] = {}
    for c in chunks:
        if c.file_path.endswith(".rs") and c.kind not in ("file_summary", "module_exports"):
            symbol_counts[c.file_path] = symbol_counts.get(c.file_path, 0) + 1
    test_files_zero_symbols = sorted(
        f for f in disk
        if is_test_file_path(f) and symbol_counts.get(f, 0) == 0
    )
    out: dict[str, object] = {
        "rust_files_on_disk": len(disk),
        "files_indexed": len(indexed_rs),
        "missing_from_index": missing[:20],
        "missing_count": len(missing),
        "test_files_zero_symbols": test_files_zero_symbols[:20],
        "test_files_zero_symbols_count": len(test_files_zero_symbols),
    }
    # other indexed languages (CODEGRAPH_LANGUAGES) — absent for rust-only
    try:
        from app.rag.languages import active_languages, get_adapter

        per_lang: dict[str, dict[str, object]] = {}
        for lang in (languages if languages is not None else active_languages()):
            if lang == "rust":
                continue
            adapter = get_adapter(lang)
            on_disk = {p.relative_to(repo).as_posix() for p in adapter.discover(repo)}
            indexed = {c.file_path for c in chunks if c.language == lang}
            lang_missing = sorted(on_disk - indexed)
            per_lang[lang] = {
                "files_on_disk": len(on_disk),
                "files_indexed": len(indexed),
                "missing_from_index": lang_missing[:20],
                "missing_count": len(lang_missing),
            }
        if per_lang:
            out["languages"] = per_lang
    except Exception:
        logger.debug("per-language coverage unavailable", exc_info=True)
    return out


def get_index_meta() -> dict[str, object]:
    """Get graph build metadata — build timestamp, commit hash, commit drift (commits_behind), coverage stats, gen number, and collection info. Use this to verify the graph is fresh and which classifier version was used. Read-only, safe to call anytime."""
    from app.core.index_store import index_metadata_store
    from app.rag.retrieval.graph import graph_index

    snapshot = index_metadata_store.load_snapshot()
    # the serving proxy's gen — _get_current_gen() re-probes Neo4j with
    # retries and can block ~60s when it is down
    gen = getattr(graph_index._active(), "_gen", 0)

    from app.core.repos import is_multi_repo

    multi = is_multi_repo()
    repos_meta: dict[str, dict] | None = _per_repo_meta(snapshot) if multi else None
    try:
        from app.rag.ingestion.git_ingestor import get_last_indexed_commit, get_current_head
        if repos_meta:
            # top-level commit fields mirror the first repo (legacy readers)
            first = next(iter(repos_meta.values()))
            last_commit = first.get("_last_full", "")
            head = first.get("_head_full", "unknown")
        else:
            last_commit = get_last_indexed_commit()
            try:
                head = get_current_head()
            except Exception:
                head = "unknown"
    except Exception:
        last_commit = ""
        head = "unknown"

    weaviate_collection = ""
    if hasattr(graph_index._active(), "_gen"):
        try:
            weaviate_collection = semantic_index.get_active_collection_name()
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)

    # Coverage: files on disk vs indexed — one path universe, tests included.
    coverage = None
    if snapshot and snapshot.repository_path and not multi:
        try:
            coverage = compute_coverage(snapshot.repository_path, snapshot.chunks)
        except Exception:
            coverage = None

    # Commit drift: how many commits HEAD is ahead of the indexed commit.
    commits_behind = None
    if multi:
        behind = [r["commits_behind"] for r in (repos_meta or {}).values() if isinstance(r.get("commits_behind"), int)]
        commits_behind = sum(behind) if behind else None
    elif last_commit and head and head != "unknown" and last_commit != head:
        try:
            import subprocess as _sp

            out = _sp.run(
                ["git", "-C", snapshot.repository_path, "rev-list", "--count", f"{last_commit}..{head}"],
                capture_output=True, text=True, timeout=10,
            )
            if out.returncode == 0 and out.stdout.strip().isdigit():
                commits_behind = int(out.stdout.strip())
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)

    # Symbol-set fingerprint: the commit pointer alone claimed freshness while
    # deleted symbols lingered from another revision. Three-way agreement —
    # stored hash (end of ingest), snapshot rows, live graph — makes "up to
    # date" mean the symbol set really matches.
    from app.schemas.codebase import compute_symbol_set_hash

    snapshot_hash = compute_symbol_set_hash(snapshot.chunks) if snapshot else ""
    stored_hash = (snapshot.symbol_set_hash if snapshot else "") or ""
    graph_hash = ""
    graph_symbol_count = None
    try:
        graph_ids = graph_index.get_symbol_ids()
        graph_symbol_count = len(graph_ids)
        graph_hash = compute_symbol_set_hash(graph_ids)
    except Exception:
        logger.debug("graph symbol-set hash unavailable", exc_info=True)

    hashes_agree = bool(snapshot_hash) and snapshot_hash == graph_hash
    # The stored ingest-time hash is advisory only: it used a different
    # eligibility formula in older builds and would veto freshness forever
    # after any formula change. Live graph-vs-snapshot is the drift detector.
    stored_hash_stale = bool(stored_hash and snapshot_hash and stored_hash != snapshot_hash)
    commit_fresh = bool(last_commit) and head != "unknown" and last_commit == head
    if repos_meta:
        commit_fresh = all(r.get("commit_matches_head") for r in repos_meta.values())
    symbol_set_drift = None
    if snapshot_hash and graph_hash and snapshot_hash != graph_hash:
        from app.schemas.codebase import is_graph_eligible

        symbol_set_drift = {
            "snapshot_symbols": len({c.symbol_id for c in snapshot.chunks if is_graph_eligible(c)}) if snapshot else 0,
            "graph_symbols": graph_symbol_count,
            "hint": "graph and snapshot disagree — stale symbols on one side; run POST /api/index/rebuild to resync",
        }

    result = {
        "graph_gen": gen,
        "classifier_version": _CLASSIFIER_VERSION,
        "last_indexed_commit": last_commit[:12],
        "current_head": head[:12],
        "commits_behind": commits_behind,
        "up_to_date": commit_fresh and hashes_agree,
        "up_to_date_detail": {
            "commit_matches_head": commit_fresh,
            "symbol_sets_match": hashes_agree,
            "symbol_set_hash": (stored_hash or snapshot_hash)[:16],
            "stored_hash_stale": stored_hash_stale,
            "drift": symbol_set_drift,
        },
        "snapshot_created_at": snapshot.created_at.isoformat() if snapshot and snapshot.created_at else None,
        "files_indexed": snapshot.files_indexed if snapshot else 0,
        "total_symbols": len(snapshot.chunks) if snapshot else 0,
        "total_edges": len(snapshot.graph_edges) if snapshot else 0,
        "weaviate_collection": weaviate_collection,
        "embedding_model": _EMBED_MODEL_REF[0],
        "coverage": coverage,
        "embedding_dimensions": _EMBED_MODEL_REF[1],
        "features": [
            "hybrid_bm25_vector_search",
            "chunk_enrichment",
            "usage_mode_classification",
            "risk_factors",
            "change_classification",
            "incremental_ingest",
        ],
    }
    if repos_meta is not None:
        result["features"].append("multi_repo")
        result["repos"] = {
            name: {k: v for k, v in info.items() if not k.startswith("_")} for name, info in repos_meta.items()
        }
    return result


def _per_repo_meta(snapshot) -> dict[str, dict]:
    """Multi-repo freshness + coverage, one entry per configured repo:
    path, branch, last_indexed_commit, current_head, commits_behind,
    commit_matches_head, symbols, files_indexed, coverage."""
    import subprocess as _sp

    from app.core.repos import chunks_of, configured_repos
    from app.rag.ingestion.git_ingestor import get_current_head, get_last_indexed_commit
    from app.rag.languages import configured_languages

    out: dict[str, dict] = {}
    for cfg in configured_repos():
        last = get_last_indexed_commit(cfg.name)
        try:
            head = get_current_head(repo=cfg.name)
        except Exception:
            head = "unknown"
        behind = None
        if last and head != "unknown" and last != head:
            try:
                res = _sp.run(
                    ["git", "-C", cfg.path, "rev-list", "--count", f"{last}..{head}"],  # noqa: S607
                    capture_output=True, text=True, timeout=10,
                )
                if res.returncode == 0 and res.stdout.strip().isdigit():
                    behind = int(res.stdout.strip())
            except Exception:
                logger.debug("non-fatal error swallowed", exc_info=True)
        elif last and last == head:
            behind = 0
        chunks = chunks_of(snapshot.chunks, cfg.name) if snapshot else []
        coverage = None
        if snapshot:
            try:
                langs = [lang for lang in configured_languages(cfg.path, cfg.languages)]
                coverage = compute_coverage(cfg.path, chunks, languages=langs)
            except Exception:
                logger.debug("coverage unavailable for repo %s", cfg.name, exc_info=True)
        out[cfg.name] = {
            "path": cfg.path,
            "branch": cfg.branch,
            "last_indexed_commit": last[:12],
            "current_head": head[:12],
            "commits_behind": behind,
            "commit_matches_head": bool(last) and head != "unknown" and last == head,
            "symbols": len(chunks),
            "files_indexed": len({c.file_path for c in chunks}),
            "coverage": coverage,
            "_last_full": last,
            "_head_full": head,
        }
    return out
