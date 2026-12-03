"""Language adapter registry.

CODEGRAPH_LANGUAGES selects what gets indexed: a comma list of
rust,python,java,typescript (typescript also covers .js/.jsx/.tsx) or
``auto`` (detect from the files present). Default ``rust`` keeps the
pre-adapter behavior byte-for-byte.

CODEGRAPH_SCIP_LANGUAGES selects which languages get SCIP-refined edges
(default: rust when SCIP_REFINE_ENABLED, else none). Index files:
SCIP_INDEX_PATH (rust, legacy) or SCIP_INDEX_DIR/index-<lang>.scip.

See docs/languages.md.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

from app.rag.languages.base import FileExtraction, LanguageAdapter, Ref, StackFrame

logger = logging.getLogger(__name__)

SUPPORTED_LANGUAGES: tuple[str, ...] = ("rust", "python", "java", "typescript")
_ALIASES = {
    "rs": "rust", "py": "python", "python3": "python", "ts": "typescript", "tsx": "typescript",
    "js": "typescript", "jsx": "typescript", "javascript": "typescript", "react": "typescript",
}
TREE_SITTER_LANGUAGES = frozenset({"python", "java", "typescript"})

_ADAPTERS: dict[str, LanguageAdapter] = {}
_ADAPTER_LOCK = threading.Lock()

__all__ = [
    "FileExtraction", "LanguageAdapter", "Ref", "StackFrame", "SUPPORTED_LANGUAGES",
    "get_adapter", "parse_language_list", "configured_languages", "enabled_adapters",
    "adapter_for_path", "detect_languages", "scip_languages", "scip_index_path_for",
    "active_languages", "reset_caches", "source_path_filter",
]


class UnknownLanguageError(ValueError):
    pass


def get_adapter(name: str) -> LanguageAdapter:
    name = _ALIASES.get(name.strip().lower(), name.strip().lower())
    adapter = _ADAPTERS.get(name)
    if adapter is not None:
        return adapter
    with _ADAPTER_LOCK:
        adapter = _ADAPTERS.get(name)
        if adapter is not None:
            return adapter
        if name == "rust":
            from app.rag.languages.rust import RustAdapter as cls
        elif name == "python":
            from app.rag.languages.python import PythonAdapter as cls
        elif name == "java":
            from app.rag.languages.java import JavaAdapter as cls
        elif name == "typescript":
            from app.rag.languages.typescript import TypeScriptAdapter as cls
        else:
            raise UnknownLanguageError(
                f"unknown language {name!r} in CODEGRAPH_LANGUAGES — supported: {', '.join(SUPPORTED_LANGUAGES)}, auto"
            )
        adapter = cls()
        _ADAPTERS[name] = adapter
        return adapter


def parse_language_list(raw: str | list[str] | None) -> list[str]:
    """'rust, py,TS' -> ['rust', 'python', 'typescript'] (validated, ordered, deduped).
    'auto' is returned as ['auto']."""
    if raw is None:
        return ["rust"]
    items = raw if isinstance(raw, list) else str(raw).split(",")
    out: list[str] = []
    for item in items:
        name = str(item).strip().lower()
        if not name:
            continue
        if name == "auto":
            return ["auto"]
        name = _ALIASES.get(name, name)
        if name not in SUPPORTED_LANGUAGES:
            raise UnknownLanguageError(
                f"unknown language {name!r} in CODEGRAPH_LANGUAGES — supported: {', '.join(SUPPORTED_LANGUAGES)}, auto"
            )
        if name not in out:
            out.append(name)
    return out or ["rust"]


def _settings():
    from app.core.config import settings

    return settings


def detect_languages(repository_path: Path | str) -> list[str]:
    """Languages with at least one source file in the repo (skip dirs pruned).
    Falls back to ['rust'] for an empty tree."""
    root = Path(repository_path)
    ext_map: dict[str, str] = {}
    skip: set[str] = set()
    for lang in SUPPORTED_LANGUAGES:
        adapter = get_adapter(lang)
        for ext in adapter.extensions:
            ext_map[ext] = lang
        skip |= adapter.skip_dirs
    found: set[str] = set()
    for _dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for f in filenames:
            ext = os.path.splitext(f)[1]
            lang = ext_map.get(ext)
            if lang and lang not in found and get_adapter(lang).handles(f):
                found.add(lang)
        if len(found) == len(SUPPORTED_LANGUAGES):
            break
    return [lang for lang in SUPPORTED_LANGUAGES if lang in found] or ["rust"]


_DETECT_CACHE: dict[str, tuple[float, list[str]]] = {}
_DETECT_TTL = 300.0


def _detect_cached(root: Path | str) -> list[str]:
    key = str(Path(root).resolve())
    now = time.monotonic()
    hit = _DETECT_CACHE.get(key)
    if hit is not None and now - hit[0] < _DETECT_TTL:
        return hit[1]
    langs = detect_languages(key)
    _DETECT_CACHE[key] = (now, langs)
    return langs


def configured_languages(repository_path: Path | str | None = None, languages: str | None = None) -> list[str]:
    """`languages` overrides CODEGRAPH_LANGUAGES (a CODEGRAPH_REPOS entry's
    own "languages"); None = the global setting."""
    raw = languages if languages else getattr(_settings(), "codegraph_languages", "rust")
    langs = parse_language_list(raw)
    if langs == ["auto"]:
        root = repository_path or getattr(_settings(), "codebase_root_path", None)
        if not root:
            return ["rust"]
        return _detect_cached(root)
    return langs


def source_path_filter(repository_path: Path | str | None = None, languages: str | None = None):
    """Predicate: is this repo-relative path a source file of an enabled
    language? (git incremental sync / churn — no tree-sitter needed)."""
    adapters = [get_adapter(lang) for lang in configured_languages(repository_path, languages)]
    if [a.name for a in adapters] == ["rust"]:
        return lambda path: path.endswith(".rs")
    return lambda path: any(a.handles(path) for a in adapters)


def check_dependencies(languages: list[str]) -> None:
    """Raise a clear error when a tree-sitter language is enabled but
    tree-sitter-language-pack is missing."""
    from app.rag.languages._treesitter import ensure_available

    for lang in languages:
        if lang in TREE_SITTER_LANGUAGES:
            ensure_available(lang)


def enabled_adapters(repository_path: Path | str | None = None, languages: str | None = None) -> list[LanguageAdapter]:
    langs = configured_languages(repository_path, languages)
    check_dependencies(langs)
    return [get_adapter(lang) for lang in langs]


def adapter_for_path(rel_path: str, adapters: list[LanguageAdapter] | None = None) -> LanguageAdapter | None:
    for adapter in adapters if adapters is not None else [get_adapter(lang) for lang in SUPPORTED_LANGUAGES]:
        if adapter.handles(rel_path):
            return adapter
    return None


# --- runtime (MCP tool) view -------------------------------------------------

_ACTIVE_CACHE: tuple[float, str, list[str]] = (0.0, "", [])
_ACTIVE_TTL = 120.0


def active_languages() -> list[str]:
    """Languages the MCP tools should dispatch over. Explicit
    CODEGRAPH_LANGUAGES wins (no I/O — the default 'rust' costs nothing);
    'auto' reads the languages present in the indexed snapshot."""
    global _ACTIVE_CACHE
    raw = getattr(_settings(), "codegraph_languages", "rust")
    multi = _multi_repo_languages(raw)
    if multi is not None:
        if "auto" not in multi:
            return multi
        raw = f"{raw}|{','.join(multi)}"
        langs = ["auto"]
    else:
        try:
            langs = parse_language_list(raw)
        except UnknownLanguageError:
            return ["rust"]
    if langs != ["auto"]:
        return langs
    now = time.monotonic()
    if _ACTIVE_CACHE[1] == raw and now - _ACTIVE_CACHE[0] < _ACTIVE_TTL and _ACTIVE_CACHE[2]:
        return _ACTIVE_CACHE[2]
    found: set[str] = set()
    try:
        from app.core.index_store import index_metadata_store

        snapshot = index_metadata_store.load_snapshot()
        for c in (snapshot.chunks if snapshot else []):
            if c.language in SUPPORTED_LANGUAGES:
                found.add(c.language)
    except Exception:
        logger.debug("active_languages: snapshot unavailable", exc_info=True)
    result = [lang for lang in SUPPORTED_LANGUAGES if lang in found] or ["rust"]
    _ACTIVE_CACHE = (now, raw, result)
    return result


def _multi_repo_languages(global_raw: str) -> list[str] | None:
    """Union of the per-repo language lists with several repos (None in
    single-repo mode); contains 'auto' when any repo detects its languages."""
    try:
        from app.core.repos import configured_repos

        repos = configured_repos()
    except Exception:
        return None
    if len(repos) < 2:
        return None
    out: list[str] = []
    for repo in repos:
        try:
            langs = parse_language_list(repo.languages or global_raw)
        except UnknownLanguageError:
            langs = ["rust"]
        for lang in langs:
            if lang not in out:
                out.append(lang)
    if "auto" in out:
        return ["auto"]
    return [lang for lang in SUPPORTED_LANGUAGES if lang in out]


def reset_caches() -> None:
    global _ACTIVE_CACHE
    _ACTIVE_CACHE = (0.0, "", [])
    _DETECT_CACHE.clear()


# --- SCIP ---------------------------------------------------------------------


def scip_languages() -> list[str]:
    s = _settings()
    raw = (getattr(s, "codegraph_scip_languages", "") or "").strip()
    if not raw:
        return ["rust"] if getattr(s, "scip_refine_enabled", False) else []
    if raw.lower() in ("none", "off", "false"):
        return []
    return [lang for lang in parse_language_list(raw) if lang != "auto"]


def scip_index_path_for(language: str, index_dir: str | None = None) -> str:
    """index_dir: a CODEGRAPH_REPOS entry's scip_dir (multi-repo) — then only
    <index_dir>/index-<lang>.scip is used (no legacy SCIP_INDEX_PATH)."""
    if index_dir:
        return os.path.join(index_dir, f"index-{language}.scip")
    s = _settings()
    index_dir = getattr(s, "scip_index_dir", "") or ""
    if language == "rust":
        legacy = getattr(s, "scip_index_path", "") or ""
        if legacy:
            return legacy
    if not index_dir:
        return ""
    return os.path.join(index_dir, f"index-{language}.scip")
