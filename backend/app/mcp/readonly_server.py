"""Stateless read-only MCP server for opencode agent consumption.

Implements the MCP JSON-RPC protocol over HTTP without session management.
Each request is self-contained — no session IDs are generated or tracked.
This means server restarts don't break connected clients.

Only graph read operations (blast radius + traversal) are exposed.
No write, index, file, cargo, or mutation tools are available.
"""

import asyncio
import inspect
import json
import logging
import threading
import time
import traceback
from typing import Any

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from app.core.client_ip import client_ip as _shared_client_ip, is_trusted_proxy as _shared_is_trusted_proxy
from app.core.rate_limit import BodySizeLimitMiddleware
from app.mcp.tool_contract import OUTPUT_SCHEMAS, TOOL_TITLES, tool_annotations, validate_arguments
from app.mcp.tools.blast_radius import (
    batch_blast_radius,
    blast_radius,
    find_dependency_path,
    get_blast_radius,
    get_blast_radius_detailed,
    traverse_graph,
)
from app.mcp.tools.content import find_field_access, find_string_producers, get_symbol_content, get_symbols_in_file
from app.mcp.tools.decision import make_decision
from app.mcp.tools.feedback import get_reinforcement_stats, submit_ai_feedback, submit_search_feedback
from app.mcp.tools.meta import get_crate_graph, get_graph_stats, get_index_meta
from app.mcp.tools.pr import analyze_pr_diff, recent_changes_near, resolve_stacktrace
from app.mcp.tools.quality import (
    diff_modules,
    find_cycles,
    find_dead_code,
    find_hotspots,
    find_warnings_in_blast_radius,
    get_tests_for_symbol,
)
from app.mcp.tools.routes import find_route_consumers
from app.mcp.tools.search import (
    search,
    search_symbols,
    search_symbols_batch,
    search_symbols_enhanced,
    semantic_search,
)

logger = logging.getLogger(__name__)

_SERVER_INFO = {
    "name": "oncall-graph",
    "version": "2.0.0",
}

_INSTRUCTIONS = "Read-only code graph: blast-radius, traversal, semantic search, feedback."

# newest first: the fallback when a client asks for a version we don't speak
_PROTOCOL_VERSION = "2025-06-18"
_SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})

_CAPABILITIES = {"tools": {"listChanged": True}, "prompts": {"listChanged": False}}

# Bump on ANY breaking response-shape change (field removed/renamed, type
# changed). Additive changes bump the minor. Agents can pin against this.
# 1.3.0: get_crate_graph.language, new warning kinds, multi-language stacktraces
# 1.4.0: consolidated `search` + `blast_radius` tools (old names kept as
#        aliases), tools/list title/annotations/outputSchema, structuredContent
#        for tools with an outputSchema, -32602 on unknown/missing arguments,
#        traverse_graph advertises exclude_shared_state_types
# 1.5.0: analyze_pr_diff.overlay (in-memory post-PR overlay; response gains
#        an `overlay` section, existing fields unchanged)
# 1.6.0: find_route_consumers (cross-language HTTP client -> route handler
#        links; CALLS edges with usage mode http_route)
# 1.7.0: multi-repo (CODEGRAPH_REPOS): optional `repo` argument on search*,
#        semantic_search, find_hotspots, find_dead_code, find_cycles,
#        get_symbols_in_file, analyze_pr_diff, get_crate_graph; additive
#        `repo` fields and get_index_meta.repos (multi-repo servers only —
#        single-repo outputs unchanged)
TOOL_SCHEMA_VERSION = "1.7.0"

_PR_REVIEW_PROMPT = """You are reviewing a pull request against the indexed codebase (Rust by default; Python, Java, and TypeScript/React when enabled via CODEGRAPH_LANGUAGES) using the oncall-graph MCP tools. Work through this sequence and report findings with file:line references:

1. VERIFY THE INDEX — call get_index_meta. If the commit is more than ~50 commits behind HEAD, say so and weigh your confidence accordingly.
2. PARSE THE DIFF — call analyze_pr_diff with the full git diff text. It classifies changes (new/signature_change/body_only/deleted) and resolves them to symbol ids.
3. RESOLVE AMBIGUITIES — for unresolved symbols in the diff, call search_symbols (partial name) then search_symbols_enhanced (file paths, fuzzy, multi-word) if the first returns 0.
4. BLAST RADIUS — for each modified/deleted symbol with callers, call get_blast_radius. Filter with usage_modes_filter=['pattern_match', 'construction'] when you only need structural dependents. Note risk_score and risk_factors. Test callers are excluded from risk — call get_tests_for_symbol to see regression coverage.
5. WARNINGS — call find_warnings_in_blast_radius for the top-risk symbols: TODO/FIXME comments, swallowed errors, stub functions, dead code, panic paths.
6. RECENT ACTIVITY — call recent_changes_near for symbols others touched recently (merge-conflict and coordination risk).
7. READ THE CODE — get_symbol_content for the highest-risk symbols (page with start_line/end_line on long ones).
8. VERDICT — group findings by severity: breakage risks (signature changes with many production callers), behavior risks (body-only changes in hotspots), and hygiene (dead code, stubs, missing tests). For each: symbol, file:line, why it matters, what to verify.
9. FEEDBACK — submit_ai_feedback with tools you called, which results helped, what you expected but didn't find, rating 1-5. This is how the index improves.

Rules: never fabricate symbol ids — only cite what tools returned. get_blast_radius conflates nothing: callers (CALLS) and type references (USES) are separate numbers. If a tool errors, say so; do not guess."""

_PROMPTS: dict[str, Any] = {
    "pr_review": {
        "name": "pr_review",
        "description": "Structured PR-review workflow over the dependency graph: verify index freshness, analyze the diff, expand blast radius, check warnings, tests, and recent activity, then report severity-grouped findings and submit feedback.",
        "arguments": [
            {
                "name": "diff",
                "description": "The full git diff text of the pull request",
                "required": True,
            },
        ],
        "messages": [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": _PR_REVIEW_PROMPT + "\n\nThe PR diff to review:\n\n```diff\n{diff}\n```",
                },
            },
        ],
    },
}

_TOOLS: dict[str, Any] = {
    # Consolidated entry points. They dispatch to the per-mode tools below,
    # which stay registered under their original names as aliases.
    "search": {
        "handler": search,
        "description": inspect.getdoc(search) or "",
        "schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Name fragment (name/fuzzy), natural-language description (semantic), or a single name (batch)",
                },
                "mode": {
                    "type": "string",
                    "enum": ["name", "batch", "fuzzy", "semantic"],
                    "description": "name = search_symbols, batch = search_symbols_batch, fuzzy = search_symbols_enhanced, semantic = semantic_search",
                    "default": "name",
                },
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "mode='batch' only: the name fragments to resolve in one call",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results (per name in batch mode). Defaults to the mode's dedicated tool default: name/fuzzy 20, batch 5, semantic 10",
                    "minimum": 1,
                },
                "repo": {
                    "type": "string",
                    "description": "Optional: restrict to one indexed repository (multi-repo servers, CODEGRAPH_REPOS; ids are then '<repo>//<id>'). '' = all repos",
                },
            },
            "required": [],
        },
    },
    "blast_radius": {
        "handler": blast_radius,
        "description": inspect.getdoc(blast_radius) or "",
        "schema": {
            "type": "object",
            "properties": {
                "symbol_id": {
                    "type": "string",
                    "description": "One full symbol path, e.g. 'crates::catalog::client::CatalogClient' (exclusive with symbol_ids)",
                },
                "symbol_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Several symbol paths at once — batch mode with a shared-dependency summary (exclusive with symbol_id)",
                },
                "detailed": {
                    "type": "boolean",
                    "description": "Single symbol only: per-edge confidence scores and usage modes (get_blast_radius_detailed)",
                    "default": False,
                },
                "summary_only": {
                    "type": "boolean",
                    "description": "Counts grouped by module + risk score without full symbol lists",
                    "default": False,
                },
                "usage_modes_filter": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["pattern_match", "construction", "field_declaration", "trait_impl", "type_param", "import", "type_reference"]},
                    "description": "Single symbol only: keep only used_by/uses edges with these usage modes, e.g. ['pattern_match', 'construction']",
                    "default": [],
                },
                "exclude_shared_state_types": {
                    "type": "boolean",
                    "description": "Single symbol only: filter god-types (GlobalState-like, >50 type-references) from the type expansion",
                    "default": True,
                },
                "resolve_names": {
                    "type": "boolean",
                    "description": "symbol_ids only: resolve partial names (e.g. 'CatalogClient') to full symbol_ids first",
                    "default": False,
                },
            },
            "required": [],
        },
    },
    "get_blast_radius": {
        "handler": get_blast_radius,
        "description": inspect.getdoc(get_blast_radius) or "",
        "schema": {
            "type": "object",
            "properties": {
                "symbol_id": {
                    "type": "string",
                    "description": "Full symbol path, e.g. 'crates::catalog::client::CatalogClient'",
                },
                "usage_modes_filter": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["pattern_match", "construction", "field_declaration", "trait_impl", "type_param", "import", "type_reference"]},
                    "description": "Filter used_by/uses edges to only those with matching usage modes. E.g. ['pattern_match', 'construction'] returns only callers that pattern-match or construct this type.",
                    "default": [],
                },
                "summary_only": {
                    "type": "boolean",
                    "description": "Return counts grouped by module + risk score WITHOUT full symbol lists. Use for widely-used symbols where the full output would be huge.",
                    "default": False,
                },
                "exclude_shared_state_types": {
                    "type": "boolean",
                    "description": "Filter god-types (GlobalState-like types with >50 type-references) from the type expansion. Default true — set false to include them.",
                    "default": True,
                },
            },
            "required": ["symbol_id"],
        },
    },
    "traverse_graph": {
        "handler": traverse_graph,
        "description": inspect.getdoc(traverse_graph) or "",
        "schema": {
            "type": "object",
            "properties": {
                "symbol_id": {
                    "type": "string",
                    "description": "Full symbol path",
                },
                "depth": {
                    "type": "integer",
                    "description": "How many hops to traverse (default 1, max 5)",
                    "default": 1,
                    "minimum": 1,
                    "maximum": 5,
                },
                "summary_only": {
                    "type": "boolean",
                    "description": "Return only counts per hop, not full neighborhood data. Use when you only need blast radius size.",
                    "default": False,
                },
                "exclude_shared_state_types": {
                    "type": "boolean",
                    "description": "Filter god-types (GlobalState-like types with >50 type-references) from the expansion. Default true — set false to include them.",
                    "default": True,
                },
            },
            "required": ["symbol_id"],
        },
    },
    "get_graph_stats": {
        "handler": get_graph_stats,
        "description": inspect.getdoc(get_graph_stats) or "",
        "schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    "search_symbols": {
        "handler": search_symbols,
        "description": inspect.getdoc(search_symbols) or "",
        "schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Partial symbol name to search for (e.g. 'CatalogClient', 'process_review')",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results to return (default 20, max 50)",
                    "default": 20,
                    "minimum": 1,
                    "maximum": 50,
                },
                "repo": {
                    "type": "string",
                    "description": "Optional: restrict to one indexed repository (multi-repo servers, CODEGRAPH_REPOS; ids are then '<repo>//<id>'). '' = all repos",
                },
            },
            "required": ["query"],
        },
    },
    "search_symbols_batch": {
        "handler": search_symbols_batch,
        "description": inspect.getdoc(search_symbols_batch) or "",
        "schema": {
            "type": "object",
            "properties": {
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Partial names to resolve in one call (max 40)",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results per query (default 5, max 20)",
                    "default": 5,
                    "minimum": 1,
                    "maximum": 20,
                },
                "repo": {
                    "type": "string",
                    "description": "Optional: restrict to one indexed repository (multi-repo servers, CODEGRAPH_REPOS; ids are then '<repo>//<id>'). '' = all repos",
                },
            },
            "required": ["queries"],
        },
    },
    "find_field_access": {
        "handler": find_field_access,
        "description": inspect.getdoc(find_field_access) or "",
        "schema": {
            "type": "object",
            "properties": {
                "struct_name": {
                    "type": "string",
                    "description": "Struct name, e.g. 'LedgerEntry' ('' scans all structs)",
                    "default": "",
                },
                "field": {
                    "type": "string",
                    "description": "Field name, e.g. 'external_ref_id'",
                },
            },
            "required": ["field"],
        },
    },
    "find_string_producers": {
        "handler": find_string_producers,
        "description": inspect.getdoc(find_string_producers) or "",
        "schema": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "String fragment, e.g. 'REF-', 'EXT-REF'",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max producer sites (default 30, max 100)",
                    "default": 30,
                    "minimum": 1,
                    "maximum": 100,
                },
            },
            "required": ["pattern"],
        },
    },
    "find_route_consumers": {
        "handler": find_route_consumers,
        "description": inspect.getdoc(find_route_consumers) or "",
        "schema": {
            "type": "object",
            "properties": {
                "route": {
                    "type": "string",
                    "description": "Route, optionally with method: 'GET /api/users/{id}', '/api/users/42'",
                    "default": "",
                },
                "symbol_id": {
                    "type": "string",
                    "description": "A route handler (-> its clients) or an HTTP-client symbol (-> its handlers)",
                    "default": "",
                },
                "method": {
                    "type": "string",
                    "description": "HTTP method filter (GET, POST, ...); '' matches any",
                    "default": "",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max links returned (default 50, max 200)",
                    "default": 50,
                    "minimum": 1,
                    "maximum": 200,
                },
            },
        },
    },
    "batch_blast_radius": {
        "handler": batch_blast_radius,
        "description": inspect.getdoc(batch_blast_radius) or "",
        "schema": {
            "type": "object",
            "properties": {
                "symbol_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of full symbol_ids (or partial names with resolve_names=true)",
                },
                "summary_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "Counts + risk only, no full neighbor lists",
                },
                "resolve_names": {
                    "type": "boolean",
                    "default": False,
                    "description": "Accept partial names and resolve each via search first",
                },
            },
            "required": ["symbol_ids"],
        },
    },
    "get_symbol_content": {
        "handler": get_symbol_content,
        "description": inspect.getdoc(get_symbol_content) or "",
        "schema": {
            "type": "object",
            "properties": {
                "symbol_id": {
                    "type": "string",
                    "description": "Full symbol path",
                },
                "start_line": {
                    "type": "integer",
                    "description": "Page start — absolute file line within the symbol's range (for truncated 500+ line symbols)",
                },
                "end_line": {
                    "type": "integer",
                    "description": "Page end — absolute file line within the symbol's range",
                },
            },
            "required": ["symbol_id"],
        },
    },
    "semantic_search": {
        "handler": semantic_search,
        "description": inspect.getdoc(semantic_search) or "",
        "schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural language query (e.g. 'payment validation', 'account closure')",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results (default 10, max 25)",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 25,
                },
                "repo": {
                    "type": "string",
                    "description": "Optional: restrict to one indexed repository (multi-repo servers, CODEGRAPH_REPOS; ids are then '<repo>//<id>'). '' = all repos",
                },
            },
            "required": ["query"],
        },
    },
    "find_dependency_path": {
        "handler": find_dependency_path,
        "description": inspect.getdoc(find_dependency_path) or "",
        "schema": {
            "type": "object",
            "properties": {
                "from_symbol": {
                    "type": "string",
                    "description": "Starting symbol_id",
                },
                "to_symbol": {
                    "type": "string",
                    "description": "Target symbol_id",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "Max hops to search (default 5, max 10)",
                    "default": 5,
                    "minimum": 1,
                    "maximum": 10,
                },
            },
            "required": ["from_symbol", "to_symbol"],
        },
    },
    "submit_search_feedback": {
        "handler": submit_search_feedback,
        "description": inspect.getdoc(submit_search_feedback) or "",
        "schema": {
            "type": "object",
            "properties": {
                "query_text": {
                    "type": "string",
                    "description": "The original search query that was used (required)",
                },
                "symbol_id": {
                    "type": "string",
                    "description": "The symbol_id from the search result being rated. Omit for query-level feedback (entire result set was poor).",
                    "default": "",
                },
                "feedback": {
                    "type": "integer",
                    "description": "1 = helpful, -1 = not helpful, 0 = query-level only (no specific symbol). Omit if just reporting a bad query.",
                    "enum": [1, -1, 0],
                    "default": 0,
                },
                "original_score": {
                    "type": "number",
                    "description": "The original_score from the search result (optional)",
                    "default": 0.0,
                },
                "reason": {
                    "type": "string",
                    "description": "Why the result was helpful or not. For query-level feedback, explain what you expected but didn't find.",
                    "default": "",
                },
            },
            "required": ["query_text"],
        },
    },
    "get_reinforcement_stats": {
        "handler": get_reinforcement_stats,
        "description": inspect.getdoc(get_reinforcement_stats) or "",
        "schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    "submit_ai_feedback": {
        "handler": submit_ai_feedback,
        "description": inspect.getdoc(submit_ai_feedback) or "",
        "schema": {
            "type": "object",
            "properties": {
                "client_id": {"type": "string", "description": "Identifier for your opencode client (optional)", "default": ""},
                "pr_context": {"type": "string", "description": "PR title, branch, or URL being reviewed", "default": ""},
                "tools_called": {
                    "type": "array",
                    "description": "List of MCP tools you called during this review",
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": {"type": "string"},
                            "args": {"type": "object"},
                            "result_summary": {"type": "string"},
                        },
                    },
                    "default": [],
                },
                "results_used": {
                    "type": "array",
                    "description": "Which symbols/results you actually used and whether they were helpful",
                    "items": {
                        "type": "object",
                        "properties": {
                            "symbol_id": {"type": "string"},
                            "file_path": {"type": "string"},
                            "helpful": {"type": "boolean"},
                            "notes": {"type": "string"},
                        },
                    },
                    "default": [],
                },
                "results_expected": {"type": "string", "description": "What you expected to find but didn't", "default": ""},
                "quality_rating": {"type": "integer", "description": "1-5 overall rating of MCP tool output quality", "minimum": 1, "maximum": 5, "default": 0},
                "improvement_suggestions": {"type": "string", "description": "What could be better about the MCP tools or search results", "default": ""},
                "tool_wins": {
                    "type": "array",
                    "description": "Attribute each review finding to the tool that produced it — per-tool value, not just one overall rating",
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": {"type": "string"},
                            "finding": {"type": "string"},
                            "symbol_id": {"type": "string"},
                        },
                    },
                    "default": [],
                },
            },
            "required": [],
        },
    },
    "search_symbols_enhanced": {
        "handler": search_symbols_enhanced,
        "description": inspect.getdoc(search_symbols_enhanced) or "",
        "schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Partial symbol name or file path"},
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 50},
                "search_files": {"type": "boolean", "default": True, "description": "Also search file paths"},
                "fuzzy": {"type": "boolean", "default": True, "description": "Enable fuzzy name matching"},
                "repo": {"type": "string", "description": "Optional: restrict to one indexed repository (multi-repo servers). '' = all repos"},
            },
            "required": ["query"],
        },
    },
    "analyze_pr_diff": {
        "handler": analyze_pr_diff,
        "description": inspect.getdoc(analyze_pr_diff) or "",
        "schema": {
            "type": "object",
            "properties": {
                "diff_text": {"type": "string", "description": "Full git diff text"},
                "max_symbols": {"type": "integer", "default": 10, "minimum": 1, "maximum": 30},
                "pr_mode": {"type": "boolean", "default": True, "description": "Classify removed/added/renamed/modified and resolve removed+renamed against master"},
                "overlay": {"type": "boolean", "default": True, "description": "Rebuild post-PR files in memory (checkout + diff) to find added/removed symbols, signature changes, and NEW callers the PR introduces"},
                "repo": {"type": "string", "description": "Repository the diff belongs to (multi-repo servers). Omitted: inferred from the diff's paths; an ambiguous diff is an error with a hint"},
            },
            "required": ["diff_text"],
        },
    },
    "get_blast_radius_detailed": {
        "handler": get_blast_radius_detailed,
        "description": inspect.getdoc(get_blast_radius_detailed) or "",
        "schema": {
            "type": "object",
            "properties": {
                "symbol_id": {"type": "string", "description": "Full symbol path"},
            },
            "required": ["symbol_id"],
        },
    },
    "get_index_meta": {
        "handler": get_index_meta,
        "description": inspect.getdoc(get_index_meta) or "",
        "schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    "get_symbols_in_file": {
        "handler": get_symbols_in_file,
        "description": inspect.getdoc(get_symbols_in_file) or "",
        "schema": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "File path like 'crates/common/src/redis/wrapper.rs'",
                },
                "repo": {
                    "type": "string",
                    "description": "Repository the file belongs to (multi-repo servers). Required only when the same path exists in several repos; otherwise inferred",
                },
            },
            "required": ["file_path"],
        },
    },
    "make_decision": {
        "handler": make_decision,
        "description": inspect.getdoc(make_decision) or "",
        "schema": {
            "type": "object",
            "properties": {
                "state": {
                    "type": "string",
                    "description": "The text or JSON to judge, max 2000 chars",
                },
                "questions": {
                    "type": "object",
                    "description": "Up to 8 named questions. Each: {type: 'noul'|'score'|'choice', instructions: string, criteria: object (choice) or array of labels (score)}. noul returns a yes/no probability, score ranks on the spectrum, choice picks one value.",
                },
            },
            "required": ["state", "questions"],
        },
    },
    "find_warnings_in_blast_radius": {
        "handler": find_warnings_in_blast_radius,
        "description": inspect.getdoc(find_warnings_in_blast_radius) or "",
        "schema": {
            "type": "object",
            "properties": {
                "symbol_id": {
                    "type": "string",
                    "description": "Full symbol_id, e.g. 'crates::billing::core::close_accounts_batch'",
                },
                "radius": {
                    "type": "integer",
                    "description": "Dependency hops to include (default 2, max 3)",
                },
                "kinds": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["todo", "fixme", "hack", "xxx", "commented_code", "error_swallow", "fail_open", "stub_fn", "unsafe_block", "ffi_boundary", "panic_path", "unwrap_density", "dropped_future", "error_mask", "constant_return", "broad_except", "suppressed_warning", "type_escape"]},
                    "description": "Filter by warning kind (default: all)",
                },
            },
            "required": ["symbol_id"],
        },
    },
    "resolve_stacktrace": {
        "handler": resolve_stacktrace,
        "description": inspect.getdoc(resolve_stacktrace) or "",
        "schema": {
            "type": "object",
            "properties": {
                "stacktrace": {
                    "type": "string",
                    "description": "Raw stacktrace or log text: Rust file.rs:line frames, Python tracebacks, Java 'at pkg.Cls.m(Cls.java:N)', JS/TS 'at fn (file.ts:L:C)' (non-Rust formats when that language is indexed)",
                },
                "include_neighborhood": {
                    "type": "boolean",
                    "description": "Add callers/risk per frame (default false)",
                },
            },
            "required": ["stacktrace"],
        },
    },
    "recent_changes_near": {
        "handler": recent_changes_near,
        "description": inspect.getdoc(recent_changes_near) or "",
        "schema": {
            "type": "object",
            "properties": {
                "symbol_id": {
                    "type": "string",
                    "description": "Full symbol id, e.g. 'crates::billing::settle::process_payment'",
                },
                "days": {
                    "type": "integer",
                    "description": "Lookback window in days (default 14, max 180)",
                },
                "include_blast_radius": {
                    "type": "boolean",
                    "description": "Also check files of 1-hop callers/callees/type-referencers (default true)",
                },
            },
            "required": ["symbol_id"],
        },
    },
    "get_crate_graph": {
        "handler": get_crate_graph,
        "description": inspect.getdoc(get_crate_graph) or "",
        "schema": {
            "type": "object",
            "properties": {
                "crate": {
                    "type": "string",
                    "description": "Optional crate/package name (e.g. 'common') for a single-unit view; omit for the workspace summary",
                },
                "language": {
                    "type": "string",
                    "enum": ["", "rust", "python", "java", "typescript"],
                    "description": "Optional: manifest graph to read — rust (Cargo, default), python (pyproject/setup.cfg), java (Maven/Gradle), typescript (package.json workspaces)",
                },
                "repo": {
                    "type": "string",
                    "description": "Optional: repository whose manifests to read (multi-repo servers; default: the first configured repo)",
                },
            },
            "required": [],
        },
    },
    "find_cycles": {
        "handler": find_cycles,
        "description": inspect.getdoc(find_cycles) or "",
        "schema": {
            "type": "object",
            "properties": {
                "min_size": {
                    "type": "integer",
                    "description": "Minimum modules per cycle (default 2)",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max cycles to return (default 10, max 30)",
                },
                "repo": {
                    "type": "string",
                    "description": "Optional: only modules of one indexed repository (multi-repo servers)",
                },
            },
            "required": [],
        },
    },
    "find_hotspots": {
        "handler": find_hotspots,
        "description": inspect.getdoc(find_hotspots) or "",
        "schema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "Churn window in days (default 30)",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max hotspots to return (default 15, max 50)",
                },
                "min_churn": {
                    "type": "integer",
                    "description": "Minimum commits in window for a file to qualify (default 3)",
                },
                "module_prefix": {
                    "type": "string",
                    "description": "Scope to a module prefix, e.g. 'crates::wallet'",
                },
                "repo": {
                    "type": "string",
                    "description": "Optional: one indexed repository's git history and symbols (multi-repo servers); '' = every repo, each hotspot tagged with its repo",
                },
            },
            "required": [],
        },
    },
    "get_tests_for_symbol": {
        "handler": get_tests_for_symbol,
        "description": inspect.getdoc(get_tests_for_symbol) or "",
        "schema": {
            "type": "object",
            "properties": {
                "symbol_id": {
                    "type": "string",
                    "description": "Full symbol id, e.g. 'crates::billing::settle::process_payment'",
                },
                "depth": {
                    "type": "integer",
                    "default": 1,
                    "minimum": 1,
                    "maximum": 3,
                    "description": "1 = direct tests; 2 = also tests of direct callers (transitive coverage); 3 = one more hop",
                },
                "include_assertions": {
                    "type": "boolean",
                    "default": True,
                    "description": "Return assert/expect/panic lines from matched tests",
                },
            },
            "required": ["symbol_id"],
        },
    },
    "find_dead_code": {
        "handler": find_dead_code,
        "description": inspect.getdoc(find_dead_code) or "",
        "schema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Max symbols to return (default 50, max 200)",
                },
                "module_prefix": {
                    "type": "string",
                    "description": "Scope to a module prefix, e.g. 'crates::wallet'",
                },
                "repo": {
                    "type": "string",
                    "description": "Optional: one indexed repository (multi-repo servers); module_prefix is then relative to it",
                },
            },
            "required": [],
        },
    },
    "diff_modules": {
        "handler": diff_modules,
        "description": inspect.getdoc(diff_modules) or "",
        "schema": {
            "type": "object",
            "properties": {
                "module_a": {
                    "type": "string",
                    "description": "First module prefix, e.g. 'dashboard::product::mis_report'",
                },
                "module_b": {
                    "type": "string",
                    "description": "Second module prefix (the counterpart)",
                },
            },
            "required": ["module_a", "module_b"],
        },
    },
}

def _build_tools_list() -> list[dict]:
    """tools/list payload (MCP 2025-06-18 Tool shape), built once at import:
    title + annotations for every tool, outputSchema where declared, and the
    inputSchema closed to undeclared arguments (tools/call enforces it)."""
    tools = []
    for name, spec in _TOOLS.items():
        entry: dict[str, Any] = {
            "name": name,
            "title": TOOL_TITLES.get(name, name),
            "description": spec["description"],
            "inputSchema": {**spec["schema"], "additionalProperties": False},
            "annotations": tool_annotations(name),
        }
        if name in OUTPUT_SCHEMAS:
            entry["outputSchema"] = OUTPUT_SCHEMAS[name]
        tools.append(entry)
    return tools


_TOOLS_LIST = _build_tools_list()

# Human-facing tool directory (GET / on port 8002). Hand-written here: the
# short description and response_shape per tool. Generated from _TOOLS at
# import (see _build_directory_tools): the tool list itself, the argument
# docs, and descriptions for tools with no hand entry — so the directory can
# never advertise a stale argument or miss a registered tool.
_DIRECTORY = {
    "server": _SERVER_INFO["name"],
    "access": "read-only",
    "description": "Code dependency graph index for blast-radius and traversal queries. No write access.",
    "tools": [
        {
            "name": "search_symbols",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Search for symbols by partial name match. USE THIS FIRST when you don't know the exact symbol_id.",
            "response_shape": {
                "query": "string",
                "matches": "int",
                "symbols": [{"symbol_id": "string", "short_name": "string", "has_calls": "bool", "has_uses": "bool", "has_callers": "bool", "has_users": "bool"}],
            },
        },
        {
            "name": "search_symbols_batch",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Resolve many partial names in ONE call — same per-name results as search_symbols, one round trip instead of N.",
            "response_shape": {
                "queries_resolved": "int",
                "results": {"query": "symbol[]"},
                "unresolved": "string[]",
                "calls_saved": "int",
            },
        },
        {
            "name": "find_field_access",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Readers and writers of a struct field without grep — 'who reads LedgerEntry.external_ref_id'.",
            "response_shape": {
                "readers_count": "int",
                "writers_count": "int",
                "readers": "array[object] — symbol_id, file_path, line, snippet, access",
                "writers": "array[object] — symbol_id, file_path, line, snippet, access",
            },
        },
        {
            "name": "find_string_producers",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Every symbol producing a string literal with the given fragment — catches two producers of one format disagreeing (Rust 'EXT-REF-' vs SQL 'REF-').",
            "response_shape": {
                "producers_count": "int",
                "producers": "array[object] — symbol_id, kind, file_path, line, literal, in_format_macro",
                "note": "warns when multiple distinct literals share one prefix",
            },
        },
        {
            "name": "find_route_consumers",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "HTTP clients <-> server route handlers across languages — 'who calls GET /api/users/{id}', or a handler's clients / a client's handlers.",
            "response_shape": {
                "role": "string — route|handler|client|both|none",
                "matches": "int",
                "clients": "string[]",
                "handlers": "string[]",
                "routes": "string[] — 'METHOD /normalized/{}/path'",
                "links": "array[object] — client_symbol_id, handler_symbol_id, method, route, client_file_path, handler_file_path, handler_line",
            },
        },
        {
            "name": "get_blast_radius",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Get immediate callers, callees, type-users, and used-types for a symbol. Includes risk_factors (formula, thresholds, reasons), usage_modes per edge (pattern_match, construction, field_declaration, trait_impl, type_param, import), and optional usage_modes_filter to return only specific edge types.",
            "response_shape": {
                "symbol_id": "string",
                "kind": "string",
                "file_path": "string",
                "start_line": "int",
                "end_line": "int",
                "upstream": "string[] — functions that call this symbol",
                "downstream": "string[] — functions this symbol calls",
                "used_by": "string[] — types that use this symbol",
                "uses": "string[] — types this symbol uses",
                "used_by_modes": "object — {symbol_id: [usage_modes]} per used_by edge",
                "uses_modes": "object — {symbol_id: [usage_modes]} per uses edge",
                "upstream_modes": "object — {caller: [usage_modes]} for CALLS edges that carry modes (cross-language HTTP links: ['http_route', 'route:GET /api/users/{}']); plain calls are absent",
                "downstream_modes": "object — {callee: [usage_modes]} for mode-carrying CALLS edges (http_route links to route handlers)",
                "usage_mode_summary": "object — {mode: count} across all edges",
                "total_connections": "int",
                "risk_score": "string — low|medium|high|critical",
                "risk_factors": "object — {score, total_connections, upstream_callers, downstream_callees, formula, reasons[]}",
            },
        },
        {
            "name": "batch_blast_radius",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Get blast radius for multiple symbols at once. Returns combined impact analysis.",
            "response_shape": {
                "queried_symbols": "int",
                "results": "BlastRadius[]",
                "combined_impact": {"total_unique_callers": "int", "total_unique_callees": "int", "combined_risk_score": "string"},
            },
        },
        {
            "name": "get_symbol_content",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Get the source code content of a symbol.",
            "response_shape": {
                "symbol_id": "string",
                "kind": "string",
                "file_path": "string",
                "start_line": "int",
                "end_line": "int",
                "content": "string — source code (max 8000 chars)",
                "truncated": "bool",
            },
        },
        {
            "name": "semantic_search",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Search the codebase by meaning. Find all code related to a concept.",
            "response_shape": {
                "query": "string",
                "matches": "int",
                "results": [{"symbol_id": "string", "score": "float", "file_path": "string", "content_preview": "string"}],
            },
        },
        {
            "name": "find_dependency_path",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Find the shortest dependency path between two symbols.",
            "response_shape": {
                "from": "string",
                "to": "string",
                "path_found": "bool",
                "path_length": "int",
                "path": "string[]",
                "readable_path": "string — A -> B -> C",
            },
        },
        {
            "name": "traverse_graph",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Multi-hop dependency traversal from a symbol up to N hops. Supports summary_only mode for compact output (counts per hop only).",
            "response_shape": {
                "root_symbol": "string",
                "depth": "int",
                "symbols_visited": "int — number of neighborhoods returned (max 50)",
                "total_reachable_symbols": "int — unique symbols across all neighborhoods",
                "truncated": "bool — whether neighborhoods were capped at 50",
                "neighborhoods": "GraphNeighborhood[] — per symbol: upstream/downstream/used_by/uses plus used_by_modes, uses_modes, upstream_modes and downstream_modes ({neighbor: [usage_modes]}, restricted to the neighbors returned; upstream_modes/downstream_modes list only mode-carrying CALLS edges, e.g. http_route links) (omitted if summary_only=true)",
                "summary": "array — [{hop, symbol_id, upstream_count, downstream_count, used_by_count, uses_count}] (only if summary_only=true)",
            },
        },
        {
            "name": "get_graph_stats",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Get total graph nodes and edges. No arguments needed.",
            "response_shape": {
                "graph_nodes": "int",
                "graph_edges": "int",
            },
        },
        {
            "name": "submit_search_feedback",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Submit feedback on semantic_search results to improve future search quality. Call after reviewing results — +1 for helpful, -1 for not helpful.",
            "response_shape": {
                "status": "string",
                "query_text": "string",
                "symbol_id": "string",
                "feedback": "int",
            },
        },
        {
            "name": "recent_changes_near",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Commits from the last N days touching a symbol directly or through its blast radius.",
            "response_shape": {
                "direct_commits": "array[object] — hash, date, author, subject, touched",
                "blast_radius_commits": "array[object]",
                "direct_commit_count": "int",
                "blast_radius_commit_count": "int",
            },
        },
        {
            "name": "get_crate_graph",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Workspace crate dependencies from Cargo.toml — deps, dependents, cross-crate risk, crate-level cycles.",
            "response_shape": {
                "crate_count": "int",
                "internal_edges": "int",
                "most_depended_on": "array[object]",
                "crate_cycles": "array[object] | null",
                "crates": "object",
            },
        },
        {
            "name": "find_cycles",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Strongly connected components in the module-level dependency graph — circular dependencies.",
            "response_shape": {
                "cycle_count": "int",
                "cycles": "array[object] — modules, module_count, internal_edges",
            },
        },
        {
            "name": "find_hotspots",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Rank files by churn x connectivity x missing test coverage — where regressions are most likely.",
            "response_shape": {
                "hotspots": "array[object] — file_path, score, components, anchor_symbol",
                "method": "string",
            },
        },
        {
            "name": "get_tests_for_symbol",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Find tests covering a symbol — test fns that call it or reference its type. Use before changing a symbol to see regression coverage.",
            "response_shape": {
                "symbol_id": "string",
                "tests_calling": "array[object] — symbol_id, file_path, start_line, end_line, relation=calls",
                "tests_referencing_type": "array[object] — same shape, relation=type_reference",
                "test_count": "int",
                "test_files": "array[string]",
                "coverage_note": "string",
            },
        },
        {
            "name": "get_reinforcement_stats",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Get reinforcement learning statistics — feedback count, boosted/penalized symbols, query expansions.",
            "response_shape": {
                "total_feedback": "int",
                "boosted_symbols": "int",
                "penalized_symbols": "int",
                "query_expansions": "int",
                "top_adjusted_symbols": "array",
            },
        },
        {
            "name": "submit_ai_feedback",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Submit full post-analysis feedback summary after PR review. This is the PRIMARY feedback mechanism — call after your entire review.",
            "response_shape": {
                "feedback_id": "string",
                "status": "string — pending",
            },
        },
        {
            "name": "search_symbols_enhanced",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Enhanced symbol search with file path matching and fuzzy name resolution. Use when search_symbols returns 0 matches — searches file paths, short names, and partial matches.",
            "response_shape": {
                "query": "string",
                "matches": "int",
                "symbols": [{"symbol_id": "string", "short_name": "string", "file_path": "string", "match_type": "string — exact|fuzzy|file_path"}],
            },
        },
        {
            "name": "analyze_pr_diff",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Analyze a git diff and return changed symbols with blast radius AND change classification in one call. Parses diff for function/struct/trait names, classifies change types (new, signature_change, body_only, trait_impl, struct_field, deleted), resolves them against the graph, and gets blast radius for each.",
            "response_shape": {
                "changed_files": "string[]",
                "resolved_symbols": [{"symbol_id": "string", "change_type": "string — new|signature_change|body_only|trait_impl|struct_field|deleted", "change_details": "string", "risk_score": "string", "risk_factors": "object", "total_connections": "int"}],
                "new_symbols_not_in_index": "array",
                "deleted_symbols": "array",
                "high_risk_symbols": "array — symbols with high/critical risk",
                "change_type_breakdown": "object — {change_type: count}",
                "summary": "object",
            },
        },
        {
            "name": "get_blast_radius_detailed",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Get blast radius with confidence scores AND usage modes on each edge. Confidence: 'high' = direct caller/callee, 'medium' = type reference. Usage modes: pattern_match, construction, field_declaration, trait_impl, type_param, import, type_reference. Use when you need to know how each caller uses the symbol.",
            "response_shape": {
                "symbol_id": "string",
                "risk_score": "string — low|medium|high|critical",
                "risk_factors": "object — {score, total_connections, upstream_callers, downstream_callees, formula, reasons[]}",
                "upstream": [{"symbol_id": "string", "confidence": "string — high|medium|low", "edge_type": "calls", "via": "string — scip|regex", "usage_modes": "string[] — only on mode-carrying CALLS edges (from upstream_modes), e.g. ['http_route', 'route:GET /api/users/{}']"}],
                "downstream": [{"symbol_id": "string", "confidence": "string — high|medium|low", "edge_type": "calls", "via": "string — scip|regex", "usage_modes": "string[] — only on mode-carrying CALLS edges (from downstream_modes)"}],
                "used_by": [{"symbol_id": "string", "confidence": "string — high|medium|low", "edge_type": "type_reference", "usage_modes": "string[] — pattern_match|construction|field_declaration|trait_impl|type_param|import|type_reference"}],
                "uses": [{"symbol_id": "string", "confidence": "string — high|medium|low", "edge_type": "type_reference", "usage_modes": "string[]"}],
                "total_connections": "int",
                "confidence_summary": "object — {high_confidence_edges, medium_confidence_edges, overall_confidence}",
            },
        },
        {
            "name": "get_index_meta",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Get graph build metadata — build timestamp, commit hash, classifier version, gen number, collection info. Use this to verify the graph is fresh and which classifier version was used.",
            "response_shape": {
                "graph_gen": "int — current generation number",
                "classifier_version": "string — usage mode classifier version",
                "last_indexed_commit": "string — short commit hash",
                "current_head": "string — short commit hash",
                "up_to_date": "bool — whether graph matches HEAD",
                "snapshot_created_at": "string — ISO timestamp",
                "files_indexed": "int",
                "total_symbols": "int",
                "total_edges": "int",
                "weaviate_collection": "string — active collection name",
                "embedding_model": "string",
                "embedding_dimensions": "int",
                "features": "string[] — list of enabled features",
            },
        },
        {
            "name": "get_symbols_in_file",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "List all symbols defined in a file. Use to resolve a diff's file path to exact symbols — avoids guessing symbol names.",
            "response_shape": {
                "file_path": "string",
                "symbols_found": "int",
                "symbols": [{"symbol_id": "string", "kind": "string", "start_line": "int", "end_line": "int"}],
            },
        },
        {
            "name": "make_decision",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Typed judgments (noul yes/no, score, choice) from the local decision model. For decisions worth a ~30s wait — PR risk, triage, gating — not per-message.",
            "response_shape": {"answers": "object — one answer per named question", "model": "string"},
        },
        {
            "name": "find_warnings_in_blast_radius",
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": "Metal detector: TODO/FIXME comments, swallowed errors (let _ =), stub logging-only functions, commented-out code, and fail-open defaults within a symbol's dependency blast radius. Use on hotspots during PR review and incident triage.",
            "response_shape": {
                "symbol_id": "string",
                "radius": "int",
                "symbols_scanned": "int",
                "warnings_total": "int",
                "warnings_by_kind": "object",
                "warnings": "object — symbol_id -> [{kind, file_path, line, detail}]",
            },
        },
    ],
    "rest_endpoints": {
        "GET /blast-radius/{symbol_id}": "Direct REST blast radius query (port 8000)",
        "GET /traverse/{symbol_id}?depth=2": "Direct REST traversal query (port 8000)",
        "GET /stats": "Graph stats (port 8000)",
        "GET /has/{symbol_id}": "Check if symbol exists in graph (port 8000)",
    },
    "usage": "POST to /mcp with MCP JSON-RPC protocol (stateless, no session required).",
}


def _schema_type(prop: dict) -> str:
    typ = prop.get("type", "any")
    if typ == "array":
        return f"{prop.get('items', {}).get('type', 'any')}[]"
    return "int" if typ == "integer" else "bool" if typ == "boolean" else typ


def _schema_arguments(schema: dict) -> dict[str, str]:
    """'name': 'type (required|optional[, default X]) — description', from the
    JSON schema that tools/list advertises."""
    required = set(schema.get("required", []))
    out: dict[str, str] = {}
    for name, prop in schema.get("properties", {}).items():
        flags = ["required" if name in required else "optional"]
        if "default" in prop:
            flags.append(f"default {json.dumps(prop['default'])}")
        text = f"{_schema_type(prop)} ({', '.join(flags)})"
        if prop.get("description"):
            text += f" — {prop['description']}"
        out[name] = text
    return out


def _build_directory_tools(hand_entries: list[dict]) -> list[dict]:
    by_name = {entry["name"]: entry for entry in hand_entries}
    tools = []
    for name, spec in _TOOLS.items():
        hand = by_name.get(name, {})
        doc_summary = str(spec.get("description", "")).split("\n\n")[0]
        tools.append({
            "name": name,
            "endpoint": "/mcp",
            "method": "POST (MCP tools/call)",
            "description": hand.get("description") or " ".join(doc_summary.split()),
            "arguments": _schema_arguments(spec["schema"]),
            "response_shape": hand.get("response_shape", {}),
        })
    return tools


_DIRECTORY["tools"] = _build_directory_tools(_DIRECTORY["tools"])


def _jsonrpc_response(req_id: Any, result: Any) -> Response:
    payload = {"jsonrpc": "2.0", "id": req_id, "result": result}
    return Response(
        content=f"event: message\ndata: {json.dumps(payload)}\n\n",
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


_REDIS_CLIENT = None
_REDIS_URL: str | None = None
_REDIS_LOCK = threading.Lock()


def _redis():
    """Process-wide Redis client for usage tracking / new-client checks.

    One client = one connection pool, instead of Redis.from_url (and a fresh
    TCP connect) per request. Bounded timeouts so a dead Redis costs at most
    ~2s of a worker thread, never an unbounded hang. None when unconfigured."""
    global _REDIS_CLIENT, _REDIS_URL
    from app.core.config import settings

    if not settings.redis_url:
        return None
    with _REDIS_LOCK:
        if _REDIS_CLIENT is None or _REDIS_URL != settings.redis_url:
            import redis as redis_lib

            _REDIS_CLIENT = redis_lib.Redis.from_url(
                settings.redis_url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2
            )
            _REDIS_URL = settings.redis_url
        return _REDIS_CLIENT


def _track_tool_usage(tool_name: str, arguments: dict, user: dict | None = None) -> None:
    """Count MCP tool calls and query text in Redis for the daily digest email.

    `user` (from a per-user key) adds attribution — who is calling what.
    Blocking (Redis I/O) — call via asyncio.to_thread from async code."""
    try:
        from datetime import date

        # labels carry user names and query text — encrypted at rest in Redis
        from app.security.redis_fields import hincr_label

        r = _redis()
        if r is None:
            return
        today = date.today().strftime("%Y%m%d")
        total_key = f"mcp:queries:total:{today}"
        r.incr(total_key)
        r.expire(total_key, 7 * 86400)
        if user:
            user_key = f"mcp:queries:user:{today}"
            hincr_label(r, user_key, f"{user.get('user_name', user.get('id', '?'))}: {tool_name}")

        # first non-empty string among the identifying args (analyze_pr_diff's
        # arg is diff_text); non-str values from a sloppy client are skipped
        query = ""
        for field in ("query", "symbol_id", "diff_text"):
            value = arguments.get(field)
            if isinstance(value, str) and value:
                query = value[:100]
                break
        if query:
            text_key = f"mcp:queries:text:{today}"
            hincr_label(r, text_key, f"{tool_name}: {str(query)[:110]}")
    except Exception:
        logger.debug("Tool usage tracking failed", exc_info=True)


def _jsonrpc_error(req_id: Any, code: int, message: str) -> Response:
    payload = {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}
    return Response(
        content=f"event: message\ndata: {json.dumps(payload)}\n\n",
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


def _jsonrpc_response_plain(req_id: Any, result: Any) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": result})


async def _handle_mcp(request: Request) -> Response:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)

    # JSON-RPC batch (list) and bare scalars are Invalid Request — they used
    # to hit body.get() and surface as an unhandled 500.
    if not isinstance(body, dict):
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
            status_code=400,
        )

    req_id = body.get("id")
    method = body.get("method", "")

    # Notifications (no id — e.g. notifications/initialized) get no response
    # at all per JSON-RPC; replying with -32601 was noisy and technically wrong.
    if "id" not in body:
        return Response(status_code=202)

    accept = request.headers.get("accept", "")
    wants_sse = "text/event-stream" in accept

    def _respond(req_id: Any, result: Any) -> Response:
        if wants_sse:
            return _jsonrpc_response(req_id, result)
        return _jsonrpc_response_plain(req_id, result)

    def _error(req_id: Any, code: int, message: str) -> Response:
        # same transport negotiation as results — a plain-JSON client used to
        # get an SSE-framed error body it could not parse
        if wants_sse:
            return _jsonrpc_error(req_id, code, message)
        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    if method == "initialize":
        params = body.get("params", {})
        client_pv = params.get("protocolVersion", "")
        negotiated_pv = client_pv if client_pv in _SUPPORTED_PROTOCOL_VERSIONS else _PROTOCOL_VERSION

        result = {
            "protocolVersion": negotiated_pv,
            "capabilities": _CAPABILITIES,
            "serverInfo": _SERVER_INFO,
            "instructions": _INSTRUCTIONS,
        }
        return _respond(req_id, result)
    if method == "tools/list":
        return _respond(req_id, {"tools": _TOOLS_LIST, "schemaVersion": TOOL_SCHEMA_VERSION})

    if method == "tools/call":
        params = body.get("params", {})
        tool_name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return _error(req_id, -32602, "Invalid params: 'arguments' must be an object")

        if tool_name not in _TOOLS:
            return _respond(req_id, {
                "content": [{"type": "text", "text": json.dumps({"error": f"Unknown tool: {tool_name}"})}],
                "isError": True,
            })

        # Per-user key scopes: readOnlyHint tools need "read", the submit_*
        # tools "feedback". Shared-token callers (no user) keep full access.
        _scoped_user = getattr(request.state, "user", None)
        if _scoped_user is not None:
            from app.core.scopes import has_scope, tool_scope

            _needed = tool_scope(tool_name)
            if not has_scope(_scoped_user, _needed):
                logger.warning("Per-user key %s lacks scope %r for tool %s", _scoped_user.get("id"), _needed, tool_name)
                return _error(req_id, -32004, f"Forbidden: this key lacks the '{_needed}' scope required by {tool_name}")

        handler = _TOOLS[tool_name]["handler"]
        arguments, invalid = validate_arguments(_TOOLS[tool_name]["schema"], arguments, handler)
        if invalid:
            return _error(req_id, -32602, f"{invalid} (tool: {tool_name})")
        import time as _t

        from app.core.request_context import request_identity

        # Caller identity for feedback attribution — handlers only see their
        # arguments; asyncio.to_thread copies this context into the worker.
        _user = getattr(request.state, "user", None)
        request_identity.set(f"mcp-user-{_user['id']}" if _user else f"mcp-ip-{_client_key(request)}")

        from app.core.prom_metrics import MCP_TOOL_CALLS, MCP_TOOL_LATENCY_MS

        _start = _t.monotonic()
        try:
            if inspect.iscoroutinefunction(handler):
                result = await handler(**arguments)
            else:
                result = await asyncio.to_thread(handler, **arguments)
            MCP_TOOL_LATENCY_MS.labels(tool=tool_name).observe((_t.monotonic() - _start) * 1000)
            MCP_TOOL_CALLS.labels(tool=tool_name, status="ok").inc()
            await asyncio.to_thread(_track_tool_usage, tool_name, arguments, getattr(request.state, "user", None))
            text = json.dumps(result, default=str)
            response: dict[str, Any] = {
                "content": [{"type": "text", "text": text}],
                "isError": False,
            }
            if tool_name in OUTPUT_SCHEMAS and isinstance(result, dict):
                # same payload as the text block, JSON-normalised (default=str)
                # so structuredContent and text can never disagree
                response["structuredContent"] = json.loads(text)
            return _respond(req_id, response)
        except Exception as exc:
            MCP_TOOL_LATENCY_MS.labels(tool=tool_name).observe((_t.monotonic() - _start) * 1000)
            MCP_TOOL_CALLS.labels(tool=tool_name, status="error").inc()
            logger.exception("Tool %s failed", tool_name)
            payload: dict[str, Any] = {"error": str(exc)}
            from app.core.config import settings as _settings
            if getattr(_settings, "tool_error_tracebacks", False):
                payload["traceback"] = traceback.format_exc()[:2000]
            return _respond(req_id, {
                "content": [{"type": "text", "text": json.dumps(payload)}],
                "isError": True,
            })

    if method == "prompts/list":
        return _respond(req_id, {
            "prompts": [
                {
                    "name": p["name"],
                    "description": p["description"],
                    "arguments": p["arguments"],
                }
                for p in _PROMPTS.values()
            ]
        })

    if method == "prompts/get":
        params = body.get("params", {})
        prompt_name = params.get("name", "")
        if prompt_name not in _PROMPTS:
            return _error(req_id, -32602, f"Unknown prompt: {prompt_name}")
        prompt = _PROMPTS[prompt_name]
        args = params.get("arguments", {}) or {}
        messages = []
        for msg in prompt["messages"]:
            content = dict(msg["content"])
            if content.get("type") == "text":
                try:
                    content["text"] = content["text"].format(**{k: str(v) for k, v in args.items()})
                except (KeyError, IndexError):
                    pass  # argument placeholders absent — deliver as-is
            messages.append({"role": msg["role"], "content": content})
        return _respond(req_id, {"description": prompt["description"], "messages": messages})

    if method == "ping":
        return _respond(req_id, {})

    return _error(req_id, -32601, f"Method not found: {method}")


async def _tool_directory(request: Request) -> JSONResponse:
    return JSONResponse(_DIRECTORY)


async def _health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "server": _SERVER_INFO["name"]})


_routes = [
    Route("/", _tool_directory, methods=["GET"]),
    # POST only: this server is stateless and opens no SSE stream, so GET
    # /mcp is 405 (Allow: POST) per the streamable-HTTP spec rather than a
    # confusing JSON parse error.
    Route("/mcp", _handle_mcp, methods=["POST"]),
    Route("/health", _health, methods=["GET"]),
]


def _is_trusted_proxy(peer: str) -> bool:
    """True when the socket peer may assert X-Forwarded-For.

    Tailscale Funnel's hop is the Docker bridge gateway — only that peer's
    XFF header is believed. Direct LAN clients are NOT trusted proxies: any
    of them could spoof XFF per request and walk around the brute-force
    lockout and per-IP token buckets entirely. (Shared with the REST API's
    admin bucket and RateLimitMiddleware — see app/core/client_ip.py.)
    """
    return _shared_is_trusted_proxy(peer)


def _client_key(request: Request) -> str:
    """Best-effort real client identity for rate limiting and notifications.

    Tailscale Funnel traffic arrives from the Docker bridge gateway socket
    (all funnel users share it), but Funnel sets X-Forwarded-For with the
    real client IP — prefer that, but ONLY when the socket peer is a trusted
    gateway (see _is_trusted_proxy). Direct LAN connections fall back to the
    socket peer; their XFF headers are ignored.
    """
    return _shared_client_ip(request)


class BearerTokenAuthMiddleware(BaseHTTPMiddleware):
    """Bearer token auth + token-bucket rate limiting.

    Security measures:
    - Constant-time bearer token comparison (MCP_AUTH_TOKEN / MCP_AUTH_TOKENS)
    - Per-user keys: scope-checked per tool in tools/call (read / feedback)
    - Token-bucket tool-call limiting per client IP (capacity 60,
      refill 1/s — no fixed-window boundary bursts)
    - Per-IP rate limiting on failed attempts (max 5 per 60s, then 5min lockout)
    - All denied attempts logged with client IP and timestamp
    - /health endpoint is exempt (so monitoring works without a token)
    """

    _failed_attempts: dict[str, list[float]] = {}
    _last_sweep: float = 0.0
    _SWEEP_INTERVAL = 300
    _MAX_ATTEMPTS = 5
    _WINDOW_SEC = 60
    _LOCKOUT_SEC = 300
    _TOOL_CAPACITY = 60
    _TOOL_REFILL_PER_SEC = 1.0
    _settings_cache: tuple[float, tuple[int, float]] = (0.0, (60, 1.0))

    def _current_bucket_shape(self) -> tuple[int, float]:
        """Runtime-tunable via /api/admin/rate-limit (Postgres admin_settings),
        cached 30s in-process — no per-request store hit. Blocking on a cache
        miss — call via asyncio.to_thread from async code."""
        import time as _time

        now = _time.monotonic()
        if now - self._settings_cache[0] < 30:
            return self._settings_cache[1]
        capacity, refill = self._TOOL_CAPACITY, self._TOOL_REFILL_PER_SEC
        try:
            from app.api.routers.admin import get_setting

            capacity = int(get_setting("mcp_capacity", self._TOOL_CAPACITY))
            refill = float(get_setting("mcp_refill", self._TOOL_REFILL_PER_SEC))
        except Exception:
            logger.debug("non-fatal error swallowed", exc_info=True)
        BearerTokenAuthMiddleware._settings_cache = (now, (capacity, refill))
        return capacity, refill

    def _tool_rate_limited(self, identity: str, capacity: int, refill: float) -> tuple[bool, float]:
        from app.core.token_bucket import take_tokens

        return take_tokens(f"mcp:{identity}", capacity, refill)

    def _sweep_failed_attempts(self, now: float) -> None:
        """Drop IPs whose failures have all aged past the lockout — otherwise
        every IP that ever failed once stays in memory forever."""
        cls = BearerTokenAuthMiddleware
        if now - cls._last_sweep < self._SWEEP_INTERVAL:
            return
        cls._last_sweep = now
        stale = [
            ip for ip, attempts in list(self._failed_attempts.items())
            if not attempts or now - attempts[-1] >= self._LOCKOUT_SEC
        ]
        for ip in stale:
            self._failed_attempts.pop(ip, None)

    def _is_rate_limited(self, client_ip: str) -> bool:
        now = time.time()
        self._sweep_failed_attempts(now)
        attempts = self._failed_attempts.get(client_ip)
        if not attempts:
            return False
        attempts = [t for t in attempts if now - t < self._LOCKOUT_SEC]
        if attempts:
            self._failed_attempts[client_ip] = attempts
        else:
            self._failed_attempts.pop(client_ip, None)
        recent = [t for t in attempts if now - t < self._WINDOW_SEC]
        return len(recent) >= self._MAX_ATTEMPTS

    def _record_failure(self, client_ip: str) -> None:
        self._failed_attempts.setdefault(client_ip, []).append(time.time())

    def _notify_new_client_if_needed(self, client_ip: str, request: Request) -> None:
        """Send an email the first time an IP successfully authenticates.

        Blocking (Redis + SMTP) — call via asyncio.to_thread from async code."""
        try:
            r = _redis()
            if r is None:
                return
            key = "mcp:known_client_ips"
            is_new = r.sadd(key, client_ip) == 1
            # Refresh TTL on every authenticated request so the set stays
            # alive while in use — prevents mass re-notifications after expiry.
            r.expire(key, 60 * 60 * 24 * 90)
            if is_new:
                from app.core.notifications import notify_new_client
                user = getattr(request.state, "user", None)
                notify_new_client(
                    client_ip=client_ip,
                    path=str(request.url.path),
                    user_agent=request.headers.get("user-agent", ""),
                    user_name=user.get("user_name") if user else "",
                    user_email=user.get("user_email") if user else "",
                )
        except Exception:
            logger.debug("New-client notification check failed", exc_info=True)

    async def dispatch(self, request: Request, call_next):
        from app.core.config import settings

        if request.url.path == "/health":
            return await call_next(request)

        from app.core.scopes import match_shared, mcp_shared_tokens

        # MCP_AUTH_TOKEN + MCP_AUTH_TOKENS (comma list): rotation without downtime
        tokens = mcp_shared_tokens()
        if not tokens:
            if settings.environment == "local":
                return await call_next(request)
            logger.error("MCP_AUTH_TOKEN unset in environment=%s — refusing (fail-closed)", settings.environment)
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32003, "message": "Server auth not configured"}},
                status_code=503,
            )

        client_ip = _client_key(request)

        if self._is_rate_limited(client_ip):
            logger.warning("Auth rate-limited for IP %s — possible brute force", client_ip)
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Too many failed attempts"}},
                status_code=429,
                headers={"Retry-After": str(self._LOCKOUT_SEC)},
            )

        auth = request.headers.get("authorization", "")
        provided = ""
        if auth.startswith("Bearer "):
            provided = auth[7:]

        # Per-user keys layer on top of the shared token: same auth gate, but
        # the identity (and thus the rate-limit bucket) is the person, not the
        # IP — and usage/feedback can be attributed to a real user.
        user = None
        shared_ok = match_shared(provided, tokens)
        if provided and not shared_ok:
            from app.core.client_tokens import resolve_user_token

            # Postgres lookup — keep it off the event loop
            user = await asyncio.to_thread(resolve_user_token, provided)

        # UAM resolution removed with the user-action model: the MCP bearer
        # token is the single shared credential again; the rate-limit bucket
        # is keyed per client IP (or per user, when a per-user key is used).
        if shared_ok or user is not None:
            identity = f"mcp-user-{user['id']}" if user else f"mcp-ip-{client_ip}"
            # Authenticated tool-call rate limiting — token bucket per client
            # IP. Protects the process (and in-flight builds) from agent load
            # tests and runaway loops — the GIL means unbounded concurrent
            # tool calls starve embedding and indexing threads.
            if request.method == "POST" and request.url.path.endswith("/mcp"):
                capacity, refill = await asyncio.to_thread(self._current_bucket_shape)
                allowed, retry_after = self._tool_rate_limited(identity, capacity, refill)
                if not allowed:
                    logger.warning("Tool-call rate limit hit for %s", identity)
                    return JSONResponse(
                        {
                            "jsonrpc": "2.0", "id": None,
                            "error": {
                                "code": -32002,
                                "message": (
                                    f"Rate limit: burst capacity {capacity} calls, "
                                    f"sustained {int(refill * 60)}/min "
                                    f"(token bucket, retry in {int(retry_after)}s)"
                                ),
                            },
                        },
                        status_code=429,
                        headers={"Retry-After": str(int(retry_after))},
                    )
            request.state.user = user
            from app.core.audit import audit_actor

            audit_actor.set(f"user_key:{user['id']}" if user else f"mcp-shared-token@{client_ip}")
            await asyncio.to_thread(self._notify_new_client_if_needed, client_ip, request)
            return await call_next(request)

        self._record_failure(client_ip)
        logger.warning("Auth failed for IP %s (path=%s)", client_ip, request.url.path)
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Unauthorized"}},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )


def _warn_if_auth_disabled():
    from app.core.scopes import mcp_shared_tokens

    if not mcp_shared_tokens():
        logger.warning(
            "=" * 70 + "\n"
            "WARNING: MCP_AUTH_TOKEN is not set — the MCP server accepts\n"
            "unauthenticated requests, including feedback submissions that can\n"
            "trigger rebuilds. Set MCP_AUTH_TOKEN before exposing port 8002.\n" + "=" * 70
        )


_app = Starlette(
    routes=_routes,
    # Auth outermost: unauthenticated callers are refused before we buffer
    # anything. Body cap inside it: same 10MB limit as the REST API (413).
    middleware=[Middleware(BearerTokenAuthMiddleware), Middleware(BodySizeLimitMiddleware)],
)

_warn_if_auth_disabled()


def create_readonly_mcp_server():
    """Return the Starlette app. Kept for API compatibility with main.py."""
    return _app


readonly_mcp_server = _app
