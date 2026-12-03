"""Module/package graphs from non-Cargo manifests — the get_crate_graph
equivalent for Python, Java, and JS/TS monorepos.

Every loader returns the crate_graph shape:
    {name: {"path", "manifest", "module_prefix", "dependencies", "dependents"}}
with dependencies restricted to OTHER in-repo modules (registry deps are
external and ignored, exactly like crates.io deps in crate_graph).

  python  every pyproject.toml / setup.cfg (excluding venvs): [project].name,
          [tool.poetry].name; deps = [project].dependencies,
          [tool.poetry.dependencies] (incl. path deps), setup.cfg
          install_requires — matched by normalized name.
  java    Maven: pom.xml <artifactId> + <modules>; deps = <dependency>
          artifactIds. Gradle: settings.gradle(.kts) include(...); deps =
          project(':x') references in each module's build.gradle(.kts).
  ts      package.json "workspaces" (array or {packages}) and
          pnpm-workspace.yaml globs; deps = dependencies / devDependencies /
          peerDependencies names that are workspace packages.
"""

from __future__ import annotations

import json
import logging
import re
import xml.etree.ElementTree as ET  # noqa: S405 — repo-local manifests, no entity expansion in stdlib ET
from pathlib import Path

logger = logging.getLogger(__name__)

_SKIP = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", "build", "dist", "target", ".tox", "site-packages"})


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower().strip()


def _finish(graph: dict[str, dict]) -> dict[str, dict]:
    for name, info in graph.items():
        info["dependencies"] = sorted({d for d in info["dependencies"] if d in graph and d != name})
        info["dependents"] = []
    for name, info in graph.items():
        for dep in info["dependencies"]:
            graph[dep]["dependents"].append(name)
    for info in graph.values():
        info["dependents"].sort()
    return graph


def _find(root: Path, filename: str, max_depth: int = 6) -> list[Path]:
    out: list[Path] = []
    for path in root.rglob(filename):
        rel = path.relative_to(root).parts
        if len(rel) > max_depth + 1 or any(p in _SKIP for p in rel[:-1]):
            continue
        out.append(path)
    return sorted(out)


def _dep_name(spec: str) -> str:
    m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", spec)
    return _norm(m.group(1)) if m else ""


def load_python_manifests(root: Path) -> dict[str, dict]:
    import configparser
    import tomllib

    raw: dict[str, dict] = {}
    for manifest in _find(root, "pyproject.toml"):
        try:
            data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("manifests: bad %s: %s", manifest, exc)
            continue
        project = data.get("project") or {}
        poetry = (data.get("tool") or {}).get("poetry") or {}
        name = project.get("name") or poetry.get("name")
        if not name:
            continue
        deps = [_dep_name(d) for d in project.get("dependencies") or []]
        for group in (project.get("optional-dependencies") or {}).values():
            deps.extend(_dep_name(d) for d in group)
        for dep_name, spec in (poetry.get("dependencies") or {}).items():
            deps.append(_norm(dep_name))
            if isinstance(spec, dict) and "path" in spec:
                deps.append(("path", str((manifest.parent / spec["path"]).resolve())))
        raw[_norm(name)] = {"dir": manifest.parent, "manifest": manifest, "deps": deps}
    for manifest in _find(root, "setup.cfg"):
        cfg = configparser.ConfigParser()
        try:
            cfg.read(manifest, encoding="utf-8")
        except Exception as exc:
            logger.warning("manifests: bad %s: %s", manifest, exc)
            continue
        name = cfg.get("metadata", "name", fallback="")
        if not name or _norm(name) in raw:
            continue
        reqs = cfg.get("options", "install_requires", fallback="")
        raw[_norm(name)] = {"dir": manifest.parent, "manifest": manifest,
                            "deps": [_dep_name(r) for r in reqs.splitlines() if r.strip()]}
    by_dir = {str(v["dir"].resolve()): k for k, v in raw.items()}
    graph: dict[str, dict] = {}
    for name, info in raw.items():
        deps = set()
        for d in info["deps"]:
            if isinstance(d, tuple):
                if d[1] in by_dir:
                    deps.add(by_dir[d[1]])
            elif d:
                deps.add(d)
        rel_dir = info["dir"].relative_to(root).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        graph[name] = {
            "path": rel_dir or ".",
            "manifest": info["manifest"].relative_to(root).as_posix(),
            "module_prefix": name.replace("-", "_"),
            "dependencies": sorted(deps),
        }
    return _finish(graph)


def _xml_children(elem, tag: str):
    for child in elem:
        if child.tag.split("}")[-1] == tag:
            yield child


def _xml_text(elem, tag: str) -> str:
    for child in _xml_children(elem, tag):
        return (child.text or "").strip()
    return ""


def load_java_manifests(root: Path) -> dict[str, dict]:
    graph: dict[str, dict] = {}
    for pom in _find(root, "pom.xml"):
        try:
            tree = ET.parse(pom)  # noqa: S314
        except Exception as exc:
            logger.warning("manifests: bad %s: %s", pom, exc)
            continue
        proj = tree.getroot()
        artifact = _xml_text(proj, "artifactId")
        if not artifact:
            continue
        deps: set[str] = set()
        for deps_el in _xml_children(proj, "dependencies"):
            for dep in _xml_children(deps_el, "dependency"):
                a = _xml_text(dep, "artifactId")
                if a:
                    deps.add(a)
        rel_dir = pom.parent.relative_to(root).as_posix()
        graph[artifact] = {
            "path": rel_dir,
            "manifest": pom.relative_to(root).as_posix(),
            "module_prefix": "",
            "dependencies": sorted(deps),
            "build_tool": "maven",
        }
    for settings_name in ("settings.gradle", "settings.gradle.kts"):
        settings = root / settings_name
        if not settings.is_file():
            continue
        text = settings.read_text(encoding="utf-8", errors="replace")
        includes = re.findall(r"['\"](:?[\w.:-]+)['\"]", " ".join(re.findall(r"include\s*\(?([^\n)]*)\)?", text)))
        for inc in includes:
            name = inc.lstrip(":")
            mod_dir = root / name.replace(":", "/")
            deps: set[str] = set()
            for build_name in ("build.gradle", "build.gradle.kts"):
                build = mod_dir / build_name
                if build.is_file():
                    btxt = build.read_text(encoding="utf-8", errors="replace")
                    deps |= {d.lstrip(":") for d in re.findall(r"project\s*\(\s*(?:path\s*[:=]\s*)?['\"](:?[\w.:-]+)['\"]", btxt)}
            graph.setdefault(name, {
                "path": name.replace(":", "/"),
                "manifest": settings_name,
                "module_prefix": "",
                "dependencies": sorted(deps),
                "build_tool": "gradle",
            })
    return _finish(graph)


def _workspace_globs(root: Path) -> list[str]:
    globs: list[str] = []
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        ws = data.get("workspaces")
        if isinstance(ws, dict):
            ws = ws.get("packages")
        if isinstance(ws, list):
            globs.extend(str(g) for g in ws)
    pnpm = root / "pnpm-workspace.yaml"
    if pnpm.is_file():
        for line in pnpm.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"\s*-\s*['\"]?([^'\"#]+?)['\"]?\s*$", line)
            if m and not m.group(1).startswith("!"):
                globs.append(m.group(1).strip())
    return globs


def load_js_workspaces(root: Path) -> dict[str, dict]:
    pkg_dirs: list[Path] = []
    for pattern in _workspace_globs(root):
        pattern = pattern.rstrip("/")
        for d in sorted(root.glob(pattern)):
            if d.is_dir() and (d / "package.json").is_file() and "node_modules" not in d.parts:
                pkg_dirs.append(d)
    graph: dict[str, dict] = {}
    for d in pkg_dirs:
        try:
            data = json.loads((d / "package.json").read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("manifests: bad %s/package.json: %s", d, exc)
            continue
        name = data.get("name")
        if not name:
            continue
        deps: set[str] = set()
        for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            deps |= set((data.get(section) or {}).keys())
        rel_dir = d.relative_to(root).as_posix()
        graph[name] = {
            "path": rel_dir,
            "manifest": f"{rel_dir}/package.json",
            "module_prefix": rel_dir + "/",
            "dependencies": sorted(deps),
        }
    return _finish(graph)
