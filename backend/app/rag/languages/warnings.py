"""Metal-detector patterns for the non-Rust languages.

Same contract as app/rag/ingestion/observations.py (precision over recall):
every detector is a narrow pattern. Kinds reuse the Rust vocabulary where the
meaning is the same (todo/fixme/hack/xxx, error_swallow, stub_fn,
commented_code) and add:

  broad_except       bare `except:` / `except BaseException` (python), catch (Throwable) (java)
  suppressed_warning @SuppressWarnings (java), @ts-ignore / @ts-nocheck /
                     eslint-disable (ts), `# type: ignore` / `# noqa` (python)
  type_escape        `as any` / `<any>` casts (ts)
"""

from __future__ import annotations

import re

from app.rag.ingestion.observations import Observation
from app.schemas.codebase import CodeChunk

_HASH_TODO = re.compile(r"#\s*(TODO|FIXME|HACK|XXX)\b[:\s]*(.*)", re.IGNORECASE)
_SLASH_TODO = re.compile(r"(?://|/\*+|^\s*\*)\s*(TODO|FIXME|HACK|XXX)\b[:\s]*(.*)", re.IGNORECASE)

# python
_PY_BARE_EXCEPT = re.compile(r"^\s*except\s*:")
_PY_BASE_EXCEPT = re.compile(r"^\s*except\s+\(?\s*BaseException\b")
_PY_EXCEPT_PASS = re.compile(
    r"^[ \t]*except\b[^:\n]*:[ \t]*(?:#[^\n]*)?\n(?:[ \t]*(?:#[^\n]*)?\n)*[ \t]*(?:pass|\.\.\.|continue)[ \t]*(?:#[^\n]*)?$",
    re.MULTILINE,
)
_PY_SUPPRESS = re.compile(r"#\s*(type:\s*ignore|noqa|pragma:\s*no cover|pylint:\s*disable)\b")
_PY_STUB_BODY = re.compile(r"^(pass|\.\.\.|raise NotImplementedError(\(.*\))?)$")
_PY_CODE_COMMENT = re.compile(r"^\s*#\s*(def |class |import |from \w+ import|return\b|if .*:$|for .*:$|\w+\s*=\s*\S|\w+\(.*\)$)")

# java / ts (brace languages)
_EMPTY_CATCH = re.compile(r"\bcatch\s*(?:\([^)]*\))?\s*\{\s*(?:(?://[^\n]*\n\s*)|(?:/\*.*?\*/\s*))*\}", re.DOTALL)
_JAVA_THROWABLE = re.compile(r"\bcatch\s*\(\s*(?:final\s+)?(?:java\.lang\.)?Throwable\b")
_JAVA_SUPPRESS = re.compile(r"@SuppressWarnings\b")
_JAVA_STUB = re.compile(r"throw\s+new\s+(?:UnsupportedOperationException|NotImplementedException)\s*\(")
_TS_IGNORE = re.compile(r"(@ts-ignore|@ts-nocheck|@ts-expect-error|eslint-disable(?:-next-line|-line)?)\b")
_TS_ANY = re.compile(r"\bas\s+any\b|<any>")
_TS_STUB = re.compile(r"throw\s+new\s+Error\(\s*['\"`](?:not implemented|todo|unimplemented)", re.IGNORECASE)
_SLASH_CODE_COMMENT = re.compile(r"^\s*//\s*(?:(?:const|let|var|return|function|class|import|if|for|await)\b|\w+(?:\.\w+)*\(.*\)\s*;?\s*$|[{}]\s*$)")


def _attach(out: list[Observation], chunks: list[CodeChunk], body_kinds) -> list[Observation]:
    spans = sorted(
        (c for c in chunks if c.kind in body_kinds and c.start_line and c.end_line),
        key=lambda c: c.start_line,
    )
    for o in out:
        best = None
        for c in spans:
            if c.start_line <= o.line <= c.end_line:
                if best is None or c.start_line >= best.start_line:
                    best = c
            elif c.start_line > o.line:
                break
        o.symbol_id = best.symbol_id if best else None
    return out


def _todos(lines: list[str], rel: str, pattern: re.Pattern) -> list[Observation]:
    out = []
    for i, line in enumerate(lines, start=1):
        m = pattern.search(line)
        if m:
            detail = (m.group(2) or "").strip() or line.strip()
            out.append(Observation(rel, i, m.group(1).lower(), detail[:200]))
    return out


def _line_of(source: str, offset: int) -> int:
    return source.count("\n", 0, offset) + 1


def _comment_runs(lines: list[str], rel: str, comment_re: re.Pattern, code_re: re.Pattern, todo_re: re.Pattern) -> list[Observation]:
    out: list[Observation] = []
    i = 0
    while i < len(lines):
        if not comment_re.match(lines[i]) or todo_re.search(lines[i]):
            i += 1
            continue
        j = i
        while j < len(lines) and comment_re.match(lines[j]) and not todo_re.search(lines[j]):
            j += 1
        run = lines[i:j]
        if len(run) >= 3:
            codeish = sum(1 for ln in run if code_re.match(ln))
            if codeish >= 2 and codeish >= (len(run) + 1) // 2:
                out.append(Observation(rel, i + 1, "commented_code", " ".join(ln.strip() for ln in run[:3])[:200]))
        i = max(j, i + 1)
    return out


def python_observations(source: str, rel: str, chunks: list[CodeChunk], body_kinds) -> list[Observation]:
    lines = source.split("\n")
    out = _todos(lines, rel, _HASH_TODO)
    for i, line in enumerate(lines, start=1):
        if _PY_BARE_EXCEPT.match(line) or _PY_BASE_EXCEPT.match(line):
            out.append(Observation(rel, i, "broad_except", line.strip()[:200]))
        m = _PY_SUPPRESS.search(line)
        if m:
            out.append(Observation(rel, i, "suppressed_warning", line.strip()[:200]))
    for m in _PY_EXCEPT_PASS.finditer(source):
        out.append(Observation(rel, _line_of(source, m.start()), "error_swallow",
                               " ".join(m.group(0).split())[:200]))
    out.extend(_comment_runs(lines, rel, re.compile(r"^\s*#"), _PY_CODE_COMMENT, _HASH_TODO))
    for c in chunks:
        if c.kind not in ("fn", "method"):
            continue
        body = _python_body_lines(c.content)
        if body and all(_PY_STUB_BODY.match(b) for b in body):
            out.append(Observation(rel, c.start_line, "stub_fn", f"body is only {body[0][:60]}"))
    return _attach(out, chunks, body_kinds)


def _python_body_lines(content: str) -> list[str]:
    lines = content.split("\n")
    # drop decorators + signature (up to the line ending in ':')
    idx = 0
    while idx < len(lines) and not re.search(r"\)\s*(->[^:]*)?:\s*(#.*)?$|^\s*(async\s+)?def\s+\w+.*:\s*$", lines[idx]):
        idx += 1
    body = [ln.strip() for ln in lines[idx + 1:] if ln.strip() and not ln.strip().startswith("#")]
    # docstring-only bodies are stubs too
    if body and body[0][:3] in ('"""', "'''"):
        quote = body[0][:3]
        if body[0].count(quote) >= 2 and len(body[0]) > 3:
            body = body[1:]
        else:
            k = 1
            while k < len(body) and quote not in body[k]:
                k += 1
            body = body[k + 1:]
    return body


def _brace_common(source: str, rel: str, lines: list[str]) -> list[Observation]:
    out = _todos(lines, rel, _SLASH_TODO)
    for m in _EMPTY_CATCH.finditer(source):
        out.append(Observation(rel, _line_of(source, m.start()), "error_swallow",
                               " ".join(m.group(0).split())[:200]))
    out.extend(_comment_runs(lines, rel, re.compile(r"^\s*//"), _SLASH_CODE_COMMENT, _SLASH_TODO))
    return out


def java_observations(source: str, rel: str, chunks: list[CodeChunk], body_kinds) -> list[Observation]:
    lines = source.split("\n")
    out = _brace_common(source, rel, lines)
    for i, line in enumerate(lines, start=1):
        if _JAVA_THROWABLE.search(line):
            out.append(Observation(rel, i, "broad_except", line.strip()[:200]))
        if _JAVA_SUPPRESS.search(line):
            out.append(Observation(rel, i, "suppressed_warning", line.strip()[:200]))
    for c in chunks:
        if c.kind in ("method", "constructor") and _JAVA_STUB.search(c.content) and c.content.count(";") <= 1:
            out.append(Observation(rel, c.start_line, "stub_fn", "body only throws UnsupportedOperationException"))
    return _attach(out, chunks, body_kinds)


def ts_observations(source: str, rel: str, chunks: list[CodeChunk], body_kinds) -> list[Observation]:
    lines = source.split("\n")
    out = _brace_common(source, rel, lines)
    for i, line in enumerate(lines, start=1):
        if _TS_IGNORE.search(line):
            out.append(Observation(rel, i, "suppressed_warning", line.strip()[:200]))
        if _TS_ANY.search(line):
            out.append(Observation(rel, i, "type_escape", line.strip()[:200]))
    for c in chunks:
        if c.kind in ("fn", "method", "hook", "component") and _TS_STUB.search(c.content) and c.content.count(";") <= 1:
            out.append(Observation(rel, c.start_line, "stub_fn", "body only throws 'not implemented'"))
    return _attach(out, chunks, body_kinds)
