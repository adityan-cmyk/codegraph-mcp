"""Incremental git ingestor — detects new commits and reindexes only changed files + their dependents."""

import logging
import re
import subprocess

from app.rag.indexing_service import incremental_update_symbols, resolve_repository_path
from app.rag.retrieval.graph import graph_index
from app.core.index_store import index_metadata_store

logger = logging.getLogger(__name__)

# Commit refs reaching git argv come from the snapshot DB and rev-parse —
# only full/abbreviated hex shas are accepted, so a corrupted or hostile
# value can never be read as an option or a revision expression.
_COMMIT_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")


def _validate_commit(ref: str) -> str:
    if not _COMMIT_SHA.match(ref or ""):
        raise ValueError(f"invalid commit ref: {ref!r}")
    return ref


def _repo_path_arg(repository_path: str | None, repo: str | None) -> str | None:
    """repo name -> its configured path (multi-repo); else repository_path."""
    if repo:
        from app.core.repos import get_repo

        return get_repo(repo).path or repository_path
    return repository_path


def get_current_head(repository_path: str | None = None, repo: str | None = None) -> str:
    repo_path = resolve_repository_path(_repo_path_arg(repository_path, repo))
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git rev-parse failed: {result.stderr.strip()}")
    return result.stdout.strip()


def get_last_indexed_commit(repo: str | None = None) -> str:
    """The active snapshot's indexed commit — per repo with several repos
    (repo None there = the first repo, mirrored in last_indexed_commit)."""
    snapshot = index_metadata_store.load_snapshot()
    if not snapshot:
        return ""
    if repo:
        from app.core.repos import is_multi_repo

        if is_multi_repo():
            return (snapshot.repo_commits or {}).get(repo, "")
    return snapshot.last_indexed_commit


def _repo_languages_for_path(repository_path) -> str | None:
    """A CODEGRAPH_REPOS entry's own `languages` for the repo at this path."""
    if repository_path is None:
        return None
    try:
        from pathlib import Path

        from app.core.repos import configured_repos, is_multi_repo

        if not is_multi_repo():
            return None
        target = Path(repository_path).expanduser().resolve()
        for repo in configured_repos():
            if repo.path and Path(repo.path).expanduser().resolve() == target:
                return repo.languages
    except Exception:
        logger.debug("repo language lookup failed", exc_info=True)
    return None


def _source_filter(repository_path=None):
    """Enabled-language source predicate (CODEGRAPH_LANGUAGES or the repo's
    own languages; default .rs)."""
    from app.rag.languages import source_path_filter

    languages = _repo_languages_for_path(repository_path)
    if languages:
        return source_path_filter(repository_path, languages)
    return source_path_filter(repository_path)


def parse_name_status(output: str, is_source=None) -> tuple[list[str], list[str]]:
    """Parse `git diff --name-status -z` output into (changed, deleted) source
    paths of the enabled languages (default: .rs).

    A rename (R) or copy (C) record carries old and new paths: the new path
    is changed, and for R the OLD path is deleted. `--name-only` listed only
    the new path, so a renamed file's symbols lingered under the old path.
    """
    if is_source is None:
        is_source = _source_filter()
    changed: list[str] = []
    deleted: list[str] = []
    fields = output.split("\0")
    i = 0
    while i < len(fields):
        status = fields[i].strip()
        i += 1
        if not status:
            continue
        kind = status[0]
        if kind in ("R", "C"):
            old_path = fields[i] if i < len(fields) else ""
            new_path = fields[i + 1] if i + 1 < len(fields) else ""
            i += 2
            if kind == "R" and is_source(old_path):
                deleted.append(old_path)
            if is_source(new_path):
                changed.append(new_path)
            continue
        path = fields[i] if i < len(fields) else ""
        i += 1
        if not is_source(path):
            continue
        if kind == "D":
            deleted.append(path)
        else:
            changed.append(path)
    return sorted(set(changed)), sorted(set(deleted))


def get_changed_and_deleted_files(from_commit: str, repository_path: str | None = None) -> tuple[list[str], list[str]]:
    """(changed, deleted) .rs files between from_commit and HEAD, renames
    split into delete-old + change-new."""
    repo_path = resolve_repository_path(repository_path)
    if not from_commit:
        return [], []
    _validate_commit(from_commit)
    result = subprocess.run(
        ["git", "diff", "--name-status", "-z", "-M", f"{from_commit}..HEAD", "--"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git diff failed: {result.stderr.strip()}")
    return parse_name_status(result.stdout, _source_filter(repo_path))


def get_changed_files(from_commit: str, repository_path: str | None = None) -> list[str]:
    return get_changed_and_deleted_files(from_commit, repository_path)[0]


def get_deleted_files(from_commit: str, repository_path: str | None = None) -> list[str]:
    return get_changed_and_deleted_files(from_commit, repository_path)[1]


def _expand_with_dependents(changed_files: list[str], repo: str | None = None) -> list[str]:
    """Walk the graph to find all files that depend on changed files.

    If File B changes, File A (which calls or uses B) must also be re-embedded
    because its semantic context has changed. Without this, a Sev-1 incident in
    File A would retrieve stale vectors. Multi-repo: paths are `repo`'s;
    dependents in other repos (HTTP links) are not re-extracted here.
    """
    snapshot = index_metadata_store.load_snapshot()
    if snapshot is None:
        return changed_files

    changed_set = set(changed_files)

    chunks = snapshot.chunks
    if repo:
        from app.core.repos import chunks_of

        chunks = chunks_of(chunks, repo)
    symbol_to_file: dict[str, str] = {}
    changed_symbols: list[str] = []
    for chunk in chunks:
        symbol_to_file[chunk.symbol_id] = chunk.file_path
        if chunk.file_path in changed_set:
            changed_symbols.append(chunk.symbol_id)

    dependent_files: set[str] = set()
    for symbol_id in changed_symbols:
        neighborhood = graph_index.get_blast_radius(symbol_id)
        for caller in neighborhood.upstream + neighborhood.used_by:
            caller_file = symbol_to_file.get(caller)
            if caller_file and caller_file not in changed_set:
                dependent_files.add(caller_file)

    if dependent_files:
        logger.info(
            "Blast-radius expansion: %d changed files + %d dependent files = %d total",
            len(changed_files), len(dependent_files), len(changed_files) + len(dependent_files),
        )

    return sorted(changed_set | dependent_files)


def ingest_incremental(repository_path: str | None = None, repo: str | None = None) -> dict[str, object]:
    """Incremental git sync. Multi-repo: `repo` (or a repository_path that
    is one of CODEGRAPH_REPOS) syncs that repo against its own last indexed
    commit; neither syncs every repo in turn."""
    from app.core.repos import UnknownRepoError, configured_repos, is_multi_repo

    if not is_multi_repo():
        return _ingest_one(repository_path, None)
    try:
        if repo:
            from app.core.repos import get_repo

            cfg = get_repo(repo)
            return _ingest_one(cfg.path, cfg.name)
        if repository_path:
            target = resolve_repository_path(repository_path)
            for cfg in configured_repos():
                if resolve_repository_path(cfg.path) == target:
                    return _ingest_one(cfg.path, cfg.name)
            return {"status": "error", "error": "repository_path is not one of the configured CODEGRAPH_REPOS"}
    except UnknownRepoError as exc:
        return {"status": "error", "error": str(exc)}
    results: dict[str, dict] = {}
    for cfg in configured_repos():
        try:
            result = _ingest_one(cfg.path, cfg.name)
        except Exception as exc:
            logger.error("Incremental ingest of repo %s failed", cfg.name, exc_info=True)
            result = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
        results[cfg.name] = result
        if result.get("status") == "full_reindex_complete":
            break  # the full build indexed every repo
    errors = {name: r.get("error") for name, r in results.items() if r.get("status") == "error"}
    out: dict[str, object] = {"status": "multi_repo", "repos": results}
    if errors:
        out["status"] = "error"
        out["error"] = "; ".join(f"{name}: {err}" for name, err in errors.items())
    return out


def _ingest_one(repository_path: str | None, repo: str | None) -> dict[str, object]:
    """One repository's sync (repo None = single-repo mode, historical)."""
    last_commit = get_last_indexed_commit(repo)
    if not last_commit:
        logger.info("No previous indexed commit — running full reindex")
        try:
            from app.rag.indexing_service import index_rust_repository
            repo_path = resolve_repository_path(repository_path)
            result = index_rust_repository(None if repo else str(repo_path))
            head = get_current_head(repository_path)
            return {
                "status": "full_reindex_complete",
                "symbols_indexed": result.symbols_indexed,
                "files_indexed": result.files_indexed,
                "graph_nodes": result.graph_nodes,
                "graph_edges": result.graph_edges,
                "head_commit": head,
            }
        except Exception as exc:
            logger.error("Full reindex failed: %s", exc)
            return {"status": "error", "error": str(exc)}

    try:
        head_commit = get_current_head(repository_path)
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

    if head_commit == last_commit:
        from app.core.notifications import notify_sync_up_to_date
        notify_sync_up_to_date(head_commit)
        return {"status": "up_to_date", "last_commit": last_commit, "head_commit": head_commit}

    try:
        _validate_commit(last_commit)
        _validate_commit(head_commit)
        directly_changed, deleted = get_changed_and_deleted_files(last_commit, repository_path)
    except (ValueError, RuntimeError) as exc:
        return {"status": "error", "error": str(exc)}

    if not directly_changed and not deleted:
        _update_last_commit(head_commit, repo)
        from app.core.notifications import notify_sync_up_to_date
        notify_sync_up_to_date(head_commit)
        return {"status": "up_to_date", "last_commit": last_commit, "head_commit": head_commit}

    # Deleted paths (incl. the old side of renames) go through the same
    # incremental pass — it treats a missing file as deleted and drops its
    # symbols from snapshot, graph, Weaviate and observations. Their callers
    # are dependents too.
    changed = sorted(set(
        _expand_with_dependents(directly_changed + deleted, repo) if repo
        else _expand_with_dependents(directly_changed + deleted)
    ) | set(deleted))

    logger.info(
        "Incremental ingest: %d directly changed + dependents = %d total, %d deleted (from %s to %s)",
        len(directly_changed), len(changed), len(deleted), last_commit[:8], head_commit[:8],
    )

    from app.core.notifications import notify_build_started, notify_build_completed, notify_build_failed
    import subprocess as _sp
    import time as _time
    _start = _time.time()

    def _git_log_messages() -> list[str]:
        try:
            repo_path = resolve_repository_path(repository_path)
            out = _sp.run(
                ["git", "log", "--oneline", f"{last_commit}..{head_commit}", "--"],
                cwd=repo_path, capture_output=True, text=True, timeout=30, check=False,
            )
            return [l.strip() for l in out.stdout.splitlines() if l.strip()][:30]
        except Exception:
            return []

    def _high_impact_symbols() -> list[dict]:
        """Find changed symbols with the most callers — these matter most for PR review."""
        try:
            from app.rag.retrieval.graph import graph_index
            snapshot = index_metadata_store.load_snapshot()
            if snapshot is None:
                return []
            changed_set = set(directly_changed)
            impacted = []
            from app.core.repos import chunks_of

            for chunk in (chunks_of(snapshot.chunks, repo) if repo else snapshot.chunks):
                if chunk.file_path in changed_set:
                    nb = graph_index.get_blast_radius(chunk.symbol_id)
                    callers = len(nb.upstream) + len(nb.used_by)
                    if callers >= 5:
                        impacted.append({"symbol_id": chunk.symbol_id, "callers": callers})
            return sorted(impacted, key=lambda s: -s["callers"])
        except Exception:
            return []

    notify_build_started(
        "incremental",
        total_symbols=len(changed) * 15,  # rough estimate: ~15 symbols per file
        from_commit=last_commit,
        to_commit=head_commit,
        files_changed=len(directly_changed),
        trigger="nightly_sync",
    )

    try:
        if changed:
            result = (incremental_update_symbols(changed, repository_path, repo=repo) if repo
                      else incremental_update_symbols(changed, repository_path))
            logger.info(
                "Incremental reindex complete: %d symbols, %d edges",
                result.symbols_indexed, result.graph_edges,
            )
            try:
                from app.core.prom_metrics import BUILD_DURATION_MS
                BUILD_DURATION_MS.labels(build_type="incremental").observe((_time.time() - _start) * 1000)
            except Exception:
                logger.debug("non-fatal error swallowed", exc_info=True)
            notify_build_completed(
                "incremental",
                graph_nodes=result.graph_nodes,
                graph_edges=result.graph_edges,
                semantic_documents=result.semantic_documents,
                duration_sec=_time.time() - _start,
                from_commit=last_commit,
                to_commit=head_commit,
                trigger="nightly_sync",
                commit_messages=_git_log_messages(),
                changed_files=directly_changed,
                high_impact_symbols=_high_impact_symbols(),
            )
    except Exception as exc:
        notify_build_failed("incremental", str(exc), trigger="nightly_sync")
        raise

    _update_last_commit(head_commit, repo)

    # git data changed — cached churn-dependent answers are stale now
    try:
        from app.core.query_cache import invalidate_tags

        invalidate_tags("git")
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)

    out = {
        "status": "incremental_update",
        "from_commit": last_commit,
        "to_commit": head_commit,
        "directly_changed_files": directly_changed,
        "dependent_files": sorted(set(changed) - set(directly_changed)),
        "total_reindexed": len(changed),
        "deleted_files": deleted,
    }
    if repo:
        out["repo"] = repo
    return out


def _update_last_commit(commit: str, repo: str | None = None) -> None:
    # Targeted pointer update — this used to rewrite the entire snapshot.
    if repo:
        from app.core.repos import default_repo_name

        index_metadata_store.update_repo_commit(repo, commit, mirror_legacy=repo == default_repo_name())
        return
    index_metadata_store.update_last_indexed_commit(commit)


_HISTORY_CACHE: dict[str, tuple[float, list[dict[str, object]]]] = {}


def get_recent_history(days: int = 30, repository_path: str | None = None) -> list[dict[str, object]]:
    """All commits in the last N days, each with the files it touched.
    Cached for 5 minutes — find_hotspots and recent_changes_near share it,
    and agent sessions hit both within minutes of each other."""
    import time as _time

    repo_path = resolve_repository_path(repository_path)
    key = f"{repo_path}:{days}"
    now = _time.monotonic()
    cached = _HISTORY_CACHE.get(key)
    if cached and now - cached[0] < 300:
        return cached[1]

    result = subprocess.run(
        ["git", "log", f"--since={days} days ago", "--format=%H%x1f%ci%x1f%an%x1f%s", "--name-only"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    commits: list[dict[str, object]] = []
    if result.returncode == 0:
        current: dict[str, object] | None = None
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            if "\x1f" in line:
                hash_, date, author, subject = line.split("\x1f", 3)
                current = {"hash": hash_, "date": date, "author": author, "subject": subject, "files": []}
                commits.append(current)
            elif current is not None:
                current["files"].append(line.strip())
    _HISTORY_CACHE[key] = (now, commits)
    return commits


def get_co_change_pairs(days: int = 30, repository_path: str | None = None, min_count: int = 3) -> dict[tuple[str, str], int]:
    """File pairs that change together (same commit), counted over the window.

    Co-change coupling is a dependency the compiler can't see: files that
    ship together usually need reviewing together.
    """
    pair_counts: dict[tuple[str, str], int] = {}
    is_source = _source_filter(repository_path)
    for commit in get_recent_history(days, repository_path):
        files = sorted({f for f in commit.get("files") or [] if is_source(f)})
        for i, a in enumerate(files):
            for b in files[i + 1:]:
                pair_counts[(a, b)] = pair_counts.get((a, b), 0) + 1
    return {pair: n for pair, n in pair_counts.items() if n >= min_count}


def get_ownership(days: int = 30, repository_path: str | None = None) -> dict[str, dict]:
    """Per-file author concentration — top author, their share, total commits.

    A churny file owned by one person is a bus-factor risk: knowledge
    concentrated, review bottlenecked.
    """
    author_counts: dict[str, dict[str, int]] = {}
    is_source = _source_filter(repository_path)
    for commit in get_recent_history(days, repository_path):
        author = commit.get("author") or "unknown"
        for f in commit.get("files") or []:
            if not is_source(f):
                continue
            author_counts.setdefault(f, {})
            author_counts[f][author] = author_counts[f].get(author, 0) + 1
    out: dict[str, dict] = {}
    for f, counts in author_counts.items():
        total = sum(counts.values())
        top_author, top_n = max(counts.items(), key=lambda kv: kv[1])
        out[f] = {
            "top_author": top_author,
            "top_author_share": round(top_n / total, 2) if total else 0.0,
            "total_commits": total,
            "author_count": len(counts),
        }
    return out


def get_file_churn(days: int = 30, repository_path: str | None = None) -> dict[str, int]:
    """Commit count per file over the last N days."""
    churn: dict[str, int] = {}
    is_source = _source_filter(repository_path)
    for commit in get_recent_history(days, repository_path):
        for f in commit["files"]:
            if is_source(f):
                churn[f] = churn.get(f, 0) + 1
    return churn
