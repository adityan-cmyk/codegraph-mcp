"""Indexed repositories: configuration and symbol-id namespacing.

CODEGRAPH_REPOS (JSON list) makes one server index several repositories
into one graph generation / Weaviate collection / snapshot::

    [{"name": "backend", "path": "/repos/backend", "branch": "main",
      "languages": "python", "scip_dir": "/scip-data/backend"},
     {"name": "web", "path": "/repos/web", "languages": "auto"}]

Unset -> one implicit repo named CODEGRAPH_REPO_NAME (default "default") at
CODEBASE_ROOT_PATH / CODEBASE_GIT_BRANCH, and everything behaves exactly as
before (symbol ids unprefixed, tool outputs unchanged).

Identity with more than one repo: ``<repo>//<existing id>``.

Why ``//``: it can never occur in an existing id. Rust ids are ``::``
joined; Python/Java module parts are dotted; TypeScript module parts are
normalized repo-relative paths, which have single ``/`` separators only;
SQL ids are ``sql::…``; SCIP descriptors (``#``, ``.``, backticks) never
reach ids. Repo names are restricted to ``[A-Za-z0-9][A-Za-z0-9_.-]*``
(no ``:`` / ``/``), so the prefix is unambiguous to strip, and it sits in
front of the first ``::`` segment — the short name (last ``::`` segment),
``_short_name`` pairs and module-level grouping keep working unchanged.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

REPO_SEP = "//"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


class RepoConfigError(ValueError):
    """CODEGRAPH_REPOS is malformed."""


class UnknownRepoError(ValueError):
    """A tool/API `repo` argument names no configured repository."""


@dataclass(frozen=True)
class RepoConfig:
    name: str
    path: str
    branch: str = "main"
    # None -> CODEGRAPH_LANGUAGES
    languages: str | None = None
    scip_dir: str | None = None
    implicit: bool = False

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {"name": self.name, "path": self.path, "branch": self.branch}
        if self.languages:
            out["languages"] = self.languages
        if self.scip_dir:
            out["scip_dir"] = self.scip_dir
        return out


def _settings():
    from app.core.config import settings

    return settings


def valid_repo_name(name: str) -> bool:
    return bool(_NAME_RE.match(name or ""))


def parse_repos(raw: str | list | None, *, default_name: str = "default", default_path: str | None = None,
                default_branch: str = "main") -> tuple[RepoConfig, ...]:
    """CODEGRAPH_REPOS -> repo configs (validated). Empty -> the implicit repo."""
    if isinstance(raw, str):
        raw = raw.strip()
    if not raw:
        name = (default_name or "default").strip() or "default"
        if not valid_repo_name(name):
            raise RepoConfigError(f"CODEGRAPH_REPO_NAME {name!r} is not a valid repo name ([A-Za-z0-9][A-Za-z0-9_.-]*)")
        return (RepoConfig(name=name, path=default_path or "", branch=default_branch or "main", implicit=True),)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RepoConfigError(f"CODEGRAPH_REPOS is not valid JSON: {exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise RepoConfigError("CODEGRAPH_REPOS must be a non-empty JSON list of {name, path, ...} objects")
    out: list[RepoConfig] = []
    seen_names: set[str] = set()
    seen_paths: set[str] = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise RepoConfigError(f"CODEGRAPH_REPOS[{i}] must be an object")
        unknown = set(item) - {"name", "path", "branch", "languages", "scip_dir"}
        if unknown:
            raise RepoConfigError(f"CODEGRAPH_REPOS[{i}]: unknown key(s) {', '.join(sorted(unknown))}")
        name = str(item.get("name") or "").strip()
        path = str(item.get("path") or "").strip()
        if not valid_repo_name(name):
            raise RepoConfigError(
                f"CODEGRAPH_REPOS[{i}].name {name!r} is invalid — use [A-Za-z0-9][A-Za-z0-9_.-]* (max 63 chars)"
            )
        if not path:
            raise RepoConfigError(f"CODEGRAPH_REPOS[{i}] ({name}): path is required")
        if name in seen_names:
            raise RepoConfigError(f"CODEGRAPH_REPOS: duplicate repo name {name!r}")
        norm = str(Path(path).expanduser())
        if norm in seen_paths:
            raise RepoConfigError(f"CODEGRAPH_REPOS: path {path!r} is configured twice")
        seen_names.add(name)
        seen_paths.add(norm)
        languages = item.get("languages")
        if languages is not None and not isinstance(languages, str):
            raise RepoConfigError(f"CODEGRAPH_REPOS[{i}] ({name}): languages must be a string like 'rust,python' or 'auto'")
        if languages:
            from app.rag.languages import parse_language_list

            parse_language_list(languages)  # raises UnknownLanguageError early
        scip_dir = item.get("scip_dir")
        out.append(RepoConfig(
            name=name, path=path, branch=str(item.get("branch") or "main").strip() or "main",
            languages=(languages.strip() or None) if isinstance(languages, str) else None,
            scip_dir=str(scip_dir).strip() or None if scip_dir else None,
        ))
    return tuple(out)


_CACHE_LOCK = threading.Lock()
_CACHE: tuple[tuple, tuple[RepoConfig, ...]] | None = None


def configured_repos() -> tuple[RepoConfig, ...]:
    """The indexed repositories (cached per settings values)."""
    global _CACHE
    s = _settings()
    key = (
        getattr(s, "codegraph_repos", "") or "",
        getattr(s, "codegraph_repo_name", "default") or "default",
        getattr(s, "codebase_root_path", None),
        getattr(s, "codebase_git_branch", "main") or "main",
    )
    cached = _CACHE
    if cached is not None and cached[0] == key:
        return cached[1]
    with _CACHE_LOCK:
        repos = parse_repos(key[0], default_name=key[1], default_path=key[2], default_branch=key[3])
        _CACHE = (key, repos)
    return repos


def reset_cache() -> None:
    global _CACHE
    _CACHE = None


def is_multi_repo() -> bool:
    return len(configured_repos()) > 1


def repo_names() -> list[str]:
    return [r.name for r in configured_repos()]


def default_repo_name() -> str:
    return configured_repos()[0].name


def get_repo(name: str | None) -> RepoConfig:
    """Repo by name; None/'' -> the first (only, in single-repo mode)."""
    repos = configured_repos()
    if not name:
        return repos[0]
    for r in repos:
        if r.name == name:
            return r
    raise UnknownRepoError(f"unknown repo {name!r} — configured repos: {', '.join(r.name for r in repos)}")


def resolve_repo_arg(repo: str | None) -> str | None:
    """Validate a tool's optional `repo` filter. None/'' -> None (no filter).
    Raises UnknownRepoError for a name that is not configured."""
    name = (repo or "").strip()
    if not name:
        return None
    return get_repo(name).name


def repo_error(exc: Exception) -> dict[str, object]:
    return {"error": str(exc), "hint": f"configured repos: {', '.join(repo_names())}"}


# --- symbol ids -----------------------------------------------------------------


def qualify(repo: str | None, local_id: str) -> str:
    """Local id -> stored id: `<repo>//<id>` with >1 repo, unchanged otherwise."""
    if not repo or not is_multi_repo() or not local_id:
        return local_id
    if has_repo_prefix(local_id):
        return local_id
    return f"{repo}{REPO_SEP}{local_id}"


def has_repo_prefix(symbol_id: str) -> bool:
    head, sep, _rest = (symbol_id or "").partition(REPO_SEP)
    return bool(sep) and valid_repo_name(head) and "::" not in head


def split_id(symbol_id: str) -> tuple[str | None, str]:
    """(repo, local id) — repo None for an unprefixed id."""
    if has_repo_prefix(symbol_id):
        head, _sep, rest = symbol_id.partition(REPO_SEP)
        return head, rest
    return None, symbol_id


def local_id(symbol_id: str) -> str:
    return split_id(symbol_id)[1]


def repo_of(symbol_id: str) -> str:
    """The repo a stored id belongs to (the only repo in single-repo mode)."""
    repo, _ = split_id(symbol_id)
    if repo is not None:
        return repo
    return default_repo_name()


def id_prefix(repo: str | None) -> str | None:
    """Stored-id prefix selecting one repo, or None (no filtering needed):
    single-repo mode never filters (there is nothing else to exclude)."""
    if not repo or not is_multi_repo():
        return None
    return f"{repo}{REPO_SEP}"


def in_repo(symbol_id: str, repo: str | None) -> bool:
    prefix = id_prefix(repo)
    return prefix is None or (symbol_id or "").startswith(prefix)


def file_key(repo: str | None, file_path: str) -> str:
    """Repo-qualified file key for per-file maps that span repos (SCIP
    coverage, observations). Plain path in single-repo mode."""
    if not repo or not is_multi_repo():
        return file_path
    return f"{repo}{REPO_SEP}{file_path}"


# --- chunks / edges ---------------------------------------------------------------


def chunk_repo(chunk) -> str:
    """Repo name of a chunk: its `repo` field, else its id prefix, else the
    (only) configured repo."""
    name = getattr(chunk, "repo", "") or ""
    if name:
        return name
    return repo_of(getattr(chunk, "symbol_id", "") or "")


def qualify_chunk(chunk, repo: str):
    """Extractor chunk (local id) -> stored chunk (repo-prefixed id + repo)."""
    if not is_multi_repo():
        return chunk
    return chunk.model_copy(update={"symbol_id": qualify(repo, chunk.symbol_id), "repo": repo})


def localize_chunk(chunk):
    """Stored chunk -> the extractor's local view (id without repo prefix)."""
    repo, local = split_id(chunk.symbol_id)
    if repo is None:
        return chunk
    return chunk.model_copy(update={"symbol_id": local, "repo": repo})


def qualify_edge(edge, repo: str):
    if not is_multi_repo():
        return edge
    return edge.model_copy(update={
        "source_symbol_id": qualify(repo, edge.source_symbol_id),
        "target_symbol_id": qualify(repo, edge.target_symbol_id),
        "repo": repo,
    })


def chunks_of(chunks, repo: str) -> list:
    """Chunks of one repo (all of them in single-repo mode)."""
    if not is_multi_repo():
        return list(chunks)
    return [c for c in chunks if chunk_repo(c) == repo]


def annotate(results: list, key: str = "symbol_id") -> list:
    """Add a `repo` field to result dicts — multi-repo mode only, so single-
    repo outputs stay byte-for-byte what they were."""
    if not is_multi_repo():
        return results
    for r in results:
        if isinstance(r, dict) and r.get(key):
            r.setdefault("repo", repo_of(str(r[key])))
    return results


def repo_for_paths(paths: list[str], *, snapshot_files: dict[str, set[str]] | None = None) -> tuple[str | None, dict[str, int]]:
    """Infer which repo a set of repo-relative paths (a diff) belongs to:
    score = paths indexed under that repo or present in its checkout. A
    unique best score wins; (None, scores) when nothing matches or it ties."""
    scores: dict[str, int] = {}
    for repo in configured_repos():
        indexed = (snapshot_files or {}).get(repo.name, set())
        root = Path(repo.path) if repo.path else None
        score = 0
        for p in paths:
            if not p:
                continue
            if p in indexed:
                score += 1
                continue
            try:
                if root is not None and (root / p).is_file():
                    score += 1
            except OSError:
                continue
        scores[repo.name] = score
    if not scores:
        return None, scores
    best = max(scores.values())
    winners = [n for n, v in scores.items() if v == best]
    if best <= 0 or len(winners) != 1:
        return None, scores
    return winners[0], scores
