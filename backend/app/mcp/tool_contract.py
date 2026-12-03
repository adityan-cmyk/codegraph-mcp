"""MCP tool-surface metadata (2025-06-18 spec) and dependency-free argument checks.

Kept beside readonly_server.py so the registry there stays handler + schema:
- titles and behavioural annotations advertised in tools/list,
- outputSchema for tools whose response shape is stable enough to declare
  (those tools also return ``structuredContent`` next to the unchanged text
  content),
- validation of tools/call arguments against the declared inputSchema basics
  (unknown and missing-required arguments) BEFORE dispatch, so a bad call is a
  JSON-RPC -32602 instead of a handler TypeError.

Output schemas are deliberately permissive (no ``required``, extra properties
allowed): every tool can also answer ``{"error": ..., "hint": ...}``, and
additive fields must not invalidate a pinned client. They document the stable
core of the shape, not every key.
"""

import inspect
from typing import Any

from app.mcp.tools_doc import MUTATING_TOOLS

TOOL_TITLES: dict[str, str] = {
    "search": "Search Symbols (name / batch / fuzzy / semantic)",
    "blast_radius": "Blast Radius (single, detailed, or batch)",
    "get_blast_radius": "Get Blast Radius",
    "traverse_graph": "Traverse Dependency Graph",
    "get_graph_stats": "Graph Statistics",
    "search_symbols": "Search Symbols by Name",
    "search_symbols_batch": "Batch Symbol Search",
    "find_field_access": "Find Field Readers and Writers",
    "find_string_producers": "Find String Literal Producers",
    "find_route_consumers": "Find HTTP Route Consumers",
    "batch_blast_radius": "Batch Blast Radius",
    "get_symbol_content": "Get Symbol Source",
    "semantic_search": "Semantic Code Search",
    "find_dependency_path": "Find Dependency Path",
    "submit_search_feedback": "Submit Search Feedback",
    "get_reinforcement_stats": "Reinforcement Statistics",
    "submit_ai_feedback": "Submit PR-Review Feedback",
    "search_symbols_enhanced": "Fuzzy Symbol Search",
    "analyze_pr_diff": "Analyze PR Diff",
    "get_blast_radius_detailed": "Detailed Blast Radius",
    "get_index_meta": "Index Metadata and Freshness",
    "get_symbols_in_file": "Symbols in File",
    "make_decision": "Decision Model Judgment",
    "find_warnings_in_blast_radius": "Warnings in Blast Radius",
    "resolve_stacktrace": "Resolve Stacktrace",
    "recent_changes_near": "Recent Changes Near Symbol",
    "get_crate_graph": "Crate / Module Dependency Graph",
    "find_cycles": "Find Module Cycles",
    "find_hotspots": "Find Hotspots",
    "get_tests_for_symbol": "Tests Covering Symbol",
    "find_dead_code": "Find Dead Code",
    "diff_modules": "Diff Counterpart Modules",
}

# consolidated tool -> the per-mode tools it dispatches to (kept as aliases)
CONSOLIDATED_ALIASES: dict[str, tuple[str, ...]] = {
    "search": ("search_symbols", "search_symbols_batch", "search_symbols_enhanced", "semantic_search"),
    "blast_radius": ("get_blast_radius", "get_blast_radius_detailed", "batch_blast_radius"),
}


def tool_annotations(name: str) -> dict[str, Any]:
    """MCP ToolAnnotations: everything is a closed-world graph read, except
    the submit_* tools, which append to the feedback tables (never destroy)."""
    annotations: dict[str, Any] = {"title": TOOL_TITLES.get(name, name)}
    if name in MUTATING_TOOLS:
        annotations.update(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
    else:
        annotations.update(readOnlyHint=True, idempotentHint=True, openWorldHint=False)
    return annotations


_STR = {"type": "string"}
_INT = {"type": "integer"}
_BOOL = {"type": "boolean"}
_OBJ = {"type": "object"}
_STR_LIST = {"type": "array", "items": _STR}
_COMMON = {
    "error": {**_STR, "description": "Present only when the call could not be answered"},
    "hint": _STR,
    "index_warning": {**_OBJ, "description": "Present when the index is stale relative to HEAD"},
}

OUTPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    "search_symbols": {
        "type": "object",
        "properties": {
            "query": _STR,
            "matches": _INT,
            "symbols": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "symbol_id": _STR,
                        "short_name": _STR,
                        "has_calls": _BOOL,
                        "has_uses": _BOOL,
                        "has_callers": _BOOL,
                        "has_users": _BOOL,
                        "repo": {**_STR, "description": "Multi-repo servers only: the symbol's repository"},
                    },
                },
            },
            **_COMMON,
        },
    },
    "semantic_search": {
        "type": "object",
        "properties": {
            "query": _STR,
            "query_id": {**_STR, "description": "Pass to submit_search_feedback to attribute feedback"},
            "matches": _INT,
            "timed_out": _BOOL,
            "fallback_used": _STR,
            "expansion_applied": _BOOL,
            "low_relevance": _BOOL,
            "low_relevance_note": {"type": ["string", "null"]},
            "results": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "symbol_id": _STR,
                        "score": {"type": "number"},
                        "original_score": {"type": "number"},
                        "boost": {"type": "number"},
                        "file_path": _STR,
                        "content_preview": _STR,
                        "match_type": _STR,
                        "repo": {**_STR, "description": "Multi-repo servers only: the symbol's repository"},
                    },
                },
            },
            **_COMMON,
        },
    },
    "get_blast_radius": {
        "type": "object",
        "properties": {
            "symbol_id": _STR,
            "upstream": {**_STR_LIST, "description": "Direct callers (CALLS edges); omitted when summary_only"},
            "downstream": {**_STR_LIST, "description": "Direct callees; omitted when summary_only"},
            "used_by": {**_STR_LIST, "description": "Type-references to this symbol; omitted when summary_only"},
            "uses": {**_STR_LIST, "description": "Types this symbol uses; omitted when summary_only"},
            "used_by_modes": _OBJ,
            "uses_modes": _OBJ,
            "upstream_modes": {**_OBJ, "description": "{caller: [usage_modes]} for CALLS edges that carry modes (e.g. http_route)"},
            "downstream_modes": {**_OBJ, "description": "{callee: [usage_modes]} for CALLS edges that carry modes (e.g. http_route)"},
            "risk_score": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
            "risk_factors": _OBJ,
            "callers_direct_count": _INT,
            "type_reference_count": _INT,
            "test_caller_count": _INT,
            "total_upstream": _INT,
            "total_downstream": _INT,
            "total_used_by": _INT,
            "total_uses": _INT,
            "total_connections": _INT,
            "connection_breakdown": _OBJ,
            "count_semantics": _OBJ,
            "visibility": _STR,
            "usage_mode_summary": _OBJ,
            "kind": _STR,
            "file_path": _STR,
            **_COMMON,
        },
    },
    "get_index_meta": {
        "type": "object",
        "properties": {
            "graph_gen": _INT,
            "classifier_version": _STR,
            "last_indexed_commit": _STR,
            "current_head": _STR,
            "commits_behind": {"type": ["integer", "null"]},
            "up_to_date": _BOOL,
            "up_to_date_detail": _OBJ,
            "snapshot_created_at": {"type": ["string", "null"]},
            "files_indexed": _INT,
            "total_symbols": _INT,
            "total_edges": _INT,
            "weaviate_collection": _STR,
            "embedding_model": _STR,
            "embedding_dimensions": _INT,
            "coverage": {"type": ["object", "null"]},
            "features": _STR_LIST,
            "repos": {**_OBJ, "description": "Multi-repo servers only: {repo: {path, branch, last_indexed_commit, "
                                             "current_head, commits_behind, commit_matches_head, symbols, "
                                             "files_indexed, coverage}}"},
            **_COMMON,
        },
    },
}


def validate_arguments(schema: dict, arguments: dict, handler: Any) -> tuple[dict, str | None]:
    """Check tools/call arguments against the inputSchema basics.

    Returns (arguments to dispatch, error message or None). Rejects arguments
    the schema does not declare and missing required ones. Types are NOT
    checked: several handlers deliberately coerce sloppy-but-common client
    shapes (e.g. stringified JSON objects), and rejecting those would break
    working clients. A schema default fills a missing argument only where the
    handler itself has no default (the schema advertises it as optional)."""
    props: dict = schema.get("properties", {})
    unknown = sorted(set(arguments) - set(props))
    if unknown:
        return arguments, (
            f"Invalid params: unknown argument(s) {', '.join(unknown)}; "
            f"accepted: {', '.join(sorted(props)) or '(none)'}"
        )
    missing = [name for name in schema.get("required", []) if name not in arguments]
    if missing:
        return arguments, f"Invalid params: missing required argument(s) {', '.join(missing)}"
    filled = dict(arguments)
    try:
        params = inspect.signature(handler).parameters
    except (TypeError, ValueError):
        return filled, None
    for name, param in params.items():
        if name not in filled and param.default is inspect.Parameter.empty and "default" in props.get(name, {}):
            filled[name] = props[name]["default"]
    return filled, None
