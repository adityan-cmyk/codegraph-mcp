"""Compatibility shim for the pre-split read-only graph MCP tools module.

The tools now live in family modules under ``app.mcp.tools``:

- ``search``        search (consolidated), search_symbols*, semantic_search, sidecar rerank
- ``blast_radius``  blast_radius (consolidated), get_blast_radius*, batch, traverse, dependency path
- ``content``       get_symbol_content, get_symbols_in_file, field access, string producers
- ``quality``       warnings, dead code, cycles, hotspots, tests_for_symbol, diff_modules
- ``pr``            analyze_pr_diff, recent_changes_near, resolve_stacktrace
- ``meta``          get_index_meta, get_graph_stats, crate graph, coverage
- ``feedback``      submit_* feedback, reinforcement stats, click-through mining
- ``decision``      make_decision
- ``_common``       shared helpers, caches and locks

Every name the old module defined is re-exported here, so existing imports
keep working. CAVEAT: patching or rebinding a name on THIS module does not
affect callers inside the family modules (they hold their own bindings) —
patch the defining module instead, e.g.
``patch("app.mcp.tools.search.semantic_search")`` or
``app.mcp.tools._common._TEST_SYMBOLS_CACHE = ...``. Mutable shared state
(e.g. ``_RECENT_SEARCHES``) is the same object and can be mutated through
either name.
"""

import time  # noqa: F401  (re-exported: tests use graph_read_tools.time.monotonic)

from app.mcp.tools._common import (  # noqa: F401
    _attach_stale_warning,
    _BOILERPLATE_SYMBOL_NAMES,
    _BOOST_ALPHA,
    _callers_of,
    _compute_risk_factors,
    _compute_risk_score,
    _filter_noise,
    _FRESHNESS_CACHE,
    _FRESHNESS_TTL,
    _get_symbol_metadata,
    _god_type_blocklist,
    _GOD_TYPES_CACHE,
    _is_noise_symbol,
    _iter_snapshot_chunks,
    _MAX_PER_DIRECTION,
    _MAX_TRAVERSE_NEIGHBORHOODS,
    _repo_filter,
    _repo_freshness,
    _REPO_FRESHNESS_CACHE,
    _sccs,
    _short_name,
    _stale_index_warning,
    _stale_repos_warning,
    _symbol_chunk,
    _test_symbol_ids,
    _TEST_SYMBOLS_CACHE,
)
from app.mcp.tools.search import (  # noqa: F401
    search,
    search_symbols,
    search_symbols_batch,
    search_symbols_enhanced,
    semantic_search,
    _graph_search,
    _rerank_via_sidecar,
)
from app.mcp.tools.content import (  # noqa: F401
    find_field_access,
    find_string_producers,
    get_symbol_content,
    get_symbols_in_file,
)
from app.mcp.tools.blast_radius import (  # noqa: F401
    blast_radius,
    batch_blast_radius,
    find_dependency_path,
    get_blast_radius,
    get_blast_radius_detailed,
    traverse_graph,
    _dependency_dead_end_hints,
    _find_path_bfs,
    _is_config_type,
    _PATH_FILTER_SUFFIXES,
    _upstream_count_for,
)
from app.mcp.tools.quality import (  # noqa: F401
    diff_modules,
    find_cycles,
    find_dead_code,
    find_hotspots,
    find_warnings_in_blast_radius,
    get_tests_for_symbol,
    _ASSERT_RE,
    _extract_assertions,
    _NON_RUST_ASSERT_RE,
    _repo_hotspots,
)
from app.mcp.tools.pr import (  # noqa: F401
    analyze_pr_diff,
    recent_changes_near,
    resolve_stacktrace,
    _infer_diff_repo,
    _resolve_language_frame,
)
from app.mcp.tools.meta import (  # noqa: F401
    compute_coverage,
    get_crate_graph,
    get_graph_stats,
    get_index_meta,
    _CLASSIFIER_VERSION,
    _crate_graph_for,
    _crate_graph_summary,
    _EMBED_MODEL_REF,
    _fallback_language_module_graph,
    _language_module_graph,
    _per_repo_meta,
    _USAGE_MODE_WEIGHTS,
)
from app.mcp.tools.feedback import (  # noqa: F401
    get_reinforcement_stats,
    submit_ai_feedback,
    submit_search_feedback,
    _CLICK_THROUGH_WINDOW_SEC,
    _RECENT_SEARCHES,
    _RECENT_SEARCHES_LOCK,
    _RECENT_SEARCHES_MAX,
    _record_click_through,
    _remember_search,
)
from app.mcp.tools.decision import (  # noqa: F401
    make_decision,
    _DECISION_LOCK,
)
