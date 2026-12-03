"""Postgres-backed feedback store for reinforcement learning.

Stores per-query, per-symbol feedback from agents and computes
boost/penalty weights that are applied during semantic search reranking.
"""

import logging
import threading
from datetime import UTC, datetime

import psycopg
from psycopg.rows import dict_row

from app.core.config import settings

logger = logging.getLogger(__name__)

_DSN = settings.postgres_dsn
_schema_lock = threading.Lock()
_schema_ready = False


def _connect():
    return psycopg.connect(_DSN, row_factory=dict_row)


def _ensure_schema():
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS search_feedback (
                        id           SERIAL PRIMARY KEY,
                        query_text   TEXT NOT NULL,
                        symbol_id    TEXT NOT NULL,
                        original_score DOUBLE PRECISION NOT NULL,
                        feedback     SMALLINT NOT NULL,
                        reason       TEXT,
                        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS sf_symbol_idx ON search_feedback(symbol_id)"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS sf_query_idx ON search_feedback(query_text)"
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS symbol_reinforcement (
                        symbol_id      TEXT PRIMARY KEY,
                        positive_count INT DEFAULT 0,
                        negative_count INT DEFAULT 0,
                        boost_weight   DOUBLE PRECISION DEFAULT 0.0,
                        last_updated   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS query_expansion (
                        query_text      TEXT NOT NULL,
                        expansion_term  TEXT NOT NULL,
                        weight          DOUBLE PRECISION DEFAULT 1.0,
                        positive_count  INT DEFAULT 0,
                        last_seen       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        PRIMARY KEY (query_text, expansion_term)
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS query_patterns (
                        id              SERIAL PRIMARY KEY,
                        query_text      TEXT NOT NULL,
                        symbol_id       TEXT NOT NULL,
                        was_helpful     BOOLEAN,
                        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS qp_query_idx ON query_patterns(query_text)"
                )
                # Caller identity on externally submitted votes — the key for
                # per-identity dedupe and daily caps (NULL = internal signal).
                cur.execute(
                    "ALTER TABLE search_feedback ADD COLUMN IF NOT EXISTS identity TEXT"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS sf_identity_idx ON search_feedback(identity, created_at)"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS sf_created_idx ON search_feedback(created_at)"
                )
                # query_patterns used to get one row per boosted hit per
                # search — unbounded growth. One row per (query, symbol) with
                # a hit counter instead; collapse legacy duplicates once,
                # preserving their count, before the unique index goes on.
                cur.execute(
                    "ALTER TABLE query_patterns ADD COLUMN IF NOT EXISTS hit_count INT NOT NULL DEFAULT 1"
                )
                cur.execute(
                    "ALTER TABLE query_patterns ADD COLUMN IF NOT EXISTS last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW()"
                )
                cur.execute(
                    """
                    UPDATE query_patterns q SET hit_count = d.n, last_seen = d.last_seen
                    FROM (
                        SELECT MIN(id) AS id, SUM(hit_count) AS n, MAX(created_at) AS last_seen
                        FROM query_patterns
                        GROUP BY query_text, symbol_id
                        HAVING COUNT(*) > 1
                    ) d
                    WHERE q.id = d.id
                    """
                )
                cur.execute(
                    """
                    DELETE FROM query_patterns a USING query_patterns b
                    WHERE a.id > b.id AND a.query_text = b.query_text AND a.symbol_id = b.symbol_id
                    """
                )
                cur.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS qp_query_symbol_uidx ON query_patterns(query_text, symbol_id)"
                )
            conn.commit()
        _schema_ready = True
        logger.info("Reinforcement feedback schema ready")


# Index artifacts are not rankable symbols — they must never collect boosts.
# (A module_exports pseudo-symbol once accumulated 19 positives and sat at #4
# in the top-boosted list; every exposure collected more +1s. Entrenchment.)
PSEUDO_SYMBOL_NAMES = frozenset({"file_summary", "module_exports", "fn", "let", "match", "if", "_", "Relation"})

# Negative asymmetry: positives compound through exposure (rich-get-richer —
# a boosted symbol surfaces more, collects more +1s), while negatives are
# deliberate corrections. A 19:1 positive pileup needs ~19 -1s to neutralize
# at k=1; k=2 halves the entrenchment without letting one -1 dominate.
NEGATIVE_WEIGHT = 2


# External votes (MCP submit_search_feedback, REST /simple, click-through)
# are anonymous-ish and self-asserted — without limits one client can loop
# +1s onto a symbol and own the ranking. One vote per identity per
# (query, symbol) per window, and a daily cap per identity.
VOTE_DEDUPE_HOURS = 24
VOTE_DAILY_CAP = 100
QUERY_TEXT_MAX = 200
QUERY_LEVEL_KEY_MAX = 80


def is_pseudo_symbol(symbol_id: str) -> bool:
    return symbol_id.split("::")[-1] in PSEUDO_SYMBOL_NAMES


def normalize_query(query_text: str) -> str:
    """Lowercased, whitespace-collapsed, length-capped query text."""
    return " ".join((query_text or "").lower().split())[:QUERY_TEXT_MAX]


def query_level_symbol_id(query_text: str) -> str:
    """Pseudo symbol id for query-level gap votes. Normalized and capped so
    trivially different spellings of one query don't each mint a new
    symbol_reinforcement row."""
    return f"_query_level:{normalize_query(query_text)[:QUERY_LEVEL_KEY_MAX]}"


def _count_vote_rejection(reason: str) -> None:
    try:
        from app.core.prom_metrics import FEEDBACK_REJECTED

        FEEDBACK_REJECTED.labels(kind="vote", reason=reason).inc()
    except Exception:
        logger.debug("non-fatal error swallowed", exc_info=True)


def is_known_symbol(symbol_id: str) -> bool:
    """True only if the symbol exists in the graph index. Index errors count
    as unknown — a vote we can't verify must not move a weight. Only the
    vote paths call this, so a miss is counted as an unknown_symbol rejection."""
    try:
        from app.rag.retrieval.graph import graph_index

        known = bool(graph_index.has_symbol(symbol_id))
    except Exception:
        logger.debug("symbol existence check failed for %s", symbol_id, exc_info=True)
        known = False
    if not known:
        _count_vote_rejection("unknown_symbol")
    return known


def record_feedback(
    query_text: str,
    symbol_id: str,
    original_score: float,
    feedback: int,
    reason: str | None = None,
    update_expansion: bool = True,
    identity: str | None = None,
) -> str:
    """Store a single feedback signal (+1 positive, -1 negative).

    update_expansion=False skips the query_expansion write — used for internal
    sync paths (pseudo-queries like '_ai_feedback') so they don't pollute the
    expansion table for real queries.

    identity: set for EXTERNAL votes (the caller's per-user key id or client
    IP). Enables dedupe (one vote per identity per query+symbol within
    VOTE_DEDUPE_HOURS) and the VOTE_DAILY_CAP. Internal signals pass None.

    Returns "recorded", "duplicate", "rate_limited", or "rejected"."""
    if is_pseudo_symbol(symbol_id):
        logger.info(
            "Rejected feedback on pseudo-symbol %s — index artifacts are not rankable",
            symbol_id,
        )
        _count_vote_rejection("pseudo_symbol")
        return "rejected"
    _ensure_schema()
    fb = 1 if feedback > 0 else -1
    if identity is not None:
        query_text = (query_text or "")[:QUERY_TEXT_MAX]
    with _connect() as conn:
        with conn.cursor() as cur:
            if identity is not None:
                # Serialize this identity's votes so check-then-insert is
                # atomic — two concurrent duplicates can't both pass.
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (identity,))
                cur.execute(
                    """
                    SELECT COUNT(*) AS n FROM search_feedback
                    WHERE identity = %s AND symbol_id = %s
                      AND lower(btrim(regexp_replace(query_text, '\\s+', ' ', 'g'))) = %s
                      AND created_at > NOW() - make_interval(hours => %s)
                    """,
                    (identity, symbol_id, normalize_query(query_text), VOTE_DEDUPE_HOURS),
                )
                if cur.fetchone()["n"] > 0:
                    logger.info("Duplicate vote dropped: identity=%s symbol=%s", identity, symbol_id)
                    _count_vote_rejection("duplicate")
                    return "duplicate"
                cur.execute(
                    """
                    SELECT COUNT(*) AS n FROM search_feedback
                    WHERE identity = %s AND created_at > NOW() - INTERVAL '24 hours'
                    """,
                    (identity,),
                )
                if cur.fetchone()["n"] >= VOTE_DAILY_CAP:
                    logger.warning("Vote cap reached for identity=%s — dropping vote", identity)
                    _count_vote_rejection("rate_limited")
                    return "rate_limited"
            cur.execute(
                """
                INSERT INTO search_feedback (query_text, symbol_id, original_score, feedback, reason, identity)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (query_text, symbol_id, original_score, fb, reason, identity),
            )
            cur.execute(
                """
                INSERT INTO symbol_reinforcement (symbol_id, positive_count, negative_count, boost_weight, last_updated)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (symbol_id) DO UPDATE SET
                    positive_count = symbol_reinforcement.positive_count + EXCLUDED.positive_count,
                    negative_count = symbol_reinforcement.negative_count + EXCLUDED.negative_count,
                    boost_weight = (
                        CASE
                            WHEN (symbol_reinforcement.positive_count + EXCLUDED.positive_count
                                  + symbol_reinforcement.negative_count + EXCLUDED.negative_count) = 0
                            THEN 0.0
                            ELSE (symbol_reinforcement.positive_count + EXCLUDED.positive_count
                                  - (symbol_reinforcement.negative_count + EXCLUDED.negative_count)::FLOAT * %s)
                                 / (symbol_reinforcement.positive_count + EXCLUDED.positive_count
                                    + (symbol_reinforcement.negative_count + EXCLUDED.negative_count)::FLOAT * %s + 5)
                        END
                    ),
                    last_updated = %s
                """,
                (
                    symbol_id,
                    1 if fb > 0 else 0,
                    0 if fb > 0 else 1,
                    0.0,
                    datetime.now(UTC),
                    NEGATIVE_WEIGHT,
                    NEGATIVE_WEIGHT,
                    datetime.now(UTC),
                ),
            )

            if fb > 0 and update_expansion:
                short_name = symbol_id.split("::")[-1]
                cur.execute(
                    """
                    INSERT INTO query_expansion (query_text, expansion_term, weight, positive_count, last_seen)
                    VALUES (%s, %s, 1.0, 1, %s)
                    ON CONFLICT (query_text, expansion_term) DO UPDATE SET
                        positive_count = query_expansion.positive_count + 1,
                        weight = LEAST(query_expansion.weight + 0.1, 3.0),
                        last_seen = EXCLUDED.last_seen
                    """,
                    (query_text, short_name, datetime.now(UTC)),
                )
        conn.commit()
    logger.info("Feedback recorded: query=%r symbol=%s feedback=%+d", query_text[:60], symbol_id, fb)
    return "recorded"


def compute_boost_weight(positive: int, negative: int) -> float:
    """Laplace-smoothed signed vote score in [-1, 1], negatives weighted 2x.

    (p - k*n) / (p + k*n + 5) with k = NEGATIVE_WEIGHT. Zero votes -> 0
    (neutral); a single vote moves the weight by only 1/6; the weight
    converges toward ±1 as votes pile up. The negative asymmetry counters
    rich-get-richer entrenchment: positives compound through exposure (a
    boosted symbol surfaces more and collects more +1s), while negatives are
    deliberate corrections. Must stay in sync with the SQL in
    record_feedback().
    """
    neg = NEGATIVE_WEIGHT * negative
    total = positive + neg
    if total <= 0:
        return 0.0
    return (positive - neg) / (total + 5)


def get_boost_weights() -> dict[str, float]:
    """Return {symbol_id: boost_weight} for all symbols with feedback."""
    _ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT symbol_id, boost_weight
                FROM symbol_reinforcement
                WHERE boost_weight != 0.0
                """
            )
            return {row["symbol_id"]: float(row["boost_weight"]) for row in cur.fetchall()}


def get_query_expansions(query_text: str) -> list[tuple[str, float]]:
    """Return [(expansion_term, weight), ...] for a given query."""
    _ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT expansion_term, weight
                FROM query_expansion
                WHERE query_text = %s AND weight > 1.0
                ORDER BY weight DESC
                LIMIT 5
                """,
                (query_text,),
            )
            return [(row["expansion_term"], float(row["weight"])) for row in cur.fetchall()]


def get_reinforcement_stats() -> dict[str, object]:
    _ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM search_feedback")
            total = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) AS n FROM symbol_reinforcement WHERE boost_weight > 0")
            boosted = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) AS n FROM symbol_reinforcement WHERE boost_weight < 0")
            penalized = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) AS n FROM query_expansion")
            expansion_rows = cur.fetchone()["n"]
            # Only weight > 1.0 expansions are ever APPLIED at query time
            # (get_query_expansions) — repeat-validated terms for the exact
            # same query text. Raw rows include first-touch weight-1.0 terms
            # that never fire. Reporting only the raw count made the counter
            # and the expansion_applied flag disagree.
            cur.execute("SELECT COUNT(*) AS n FROM query_expansion WHERE weight > 1.0")
            expansions = cur.fetchone()["n"]
            cur.execute(
                """
                SELECT symbol_id, boost_weight, positive_count, negative_count
                FROM symbol_reinforcement
                WHERE boost_weight != 0.0
                ORDER BY ABS(boost_weight) DESC
                LIMIT 10
                """
            )
            top = cur.fetchall()
    return {
        "total_feedback": total,
        "boosted_symbols": boosted,
        "penalized_symbols": penalized,
        "query_expansions": expansions,
        "query_expansion_rows_raw": expansion_rows,
        "top_adjusted_symbols": [
            {
                "symbol_id": r["symbol_id"],
                "boost_weight": round(float(r["boost_weight"]), 4),
                "positive": r["positive_count"],
                "negative": r["negative_count"],
            }
            for r in top
        ],
    }


def record_query_pattern(query_text: str, helpful_symbols: list[str]) -> None:
    """Record which symbols were helpful for a given query (Idea 9).

    Upserts one row per (query, symbol) and bumps hit_count — never one row
    per search."""
    _ensure_schema()
    if not helpful_symbols:
        return
    query_text = (query_text or "")[:QUERY_TEXT_MAX]
    with _connect() as conn:
        with conn.cursor() as cur:
            for sid in dict.fromkeys(helpful_symbols):
                cur.execute(
                    """
                    INSERT INTO query_patterns (query_text, symbol_id, was_helpful, hit_count, last_seen)
                    VALUES (%s, %s, TRUE, 1, NOW())
                    ON CONFLICT (query_text, symbol_id) DO UPDATE SET
                        hit_count = query_patterns.hit_count + 1,
                        last_seen = EXCLUDED.last_seen
                    """,
                    (query_text, sid),
                )
        conn.commit()


def get_similar_query_boosts(query_text: str, limit: int = 5) -> dict[str, float]:
    """Find symbols that were helpful for similar past queries (Idea 9).

    Returns {symbol_id: boost_weight} for symbols that past agents
    found helpful for queries similar to the given one.
    """
    _ensure_schema()
    query_lower = query_text.lower()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT symbol_id, SUM(hit_count) AS freq
                FROM query_patterns
                WHERE was_helpful = TRUE
                  AND (LOWER(query_text) = %s OR LOWER(query_text) LIKE %s)
                GROUP BY symbol_id
                ORDER BY freq DESC
                LIMIT %s
                """,
                (query_lower, f"%{query_lower[:40]}%", limit),
            )
            rows = cur.fetchall()
    return {row["symbol_id"]: min(0.1 * row["freq"], 0.3) for row in rows}


def get_search_feedback_window(hours: int = 24, limit: int = 10) -> dict[str, object]:
    """Search-quality feedback in the window — counts plus recent rows.
    Positive = feedback > 0, negative = feedback < 0."""
    _ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS n,
                       COUNT(*) FILTER (WHERE feedback > 0) AS positive,
                       COUNT(*) FILTER (WHERE feedback < 0) AS negative
                FROM search_feedback
                WHERE created_at > NOW() - (%s || ' hours')::interval
                """,
                (str(hours),),
            )
            counts = cur.fetchone()
            cur.execute(
                """
                SELECT query_text, symbol_id, feedback, reason, created_at
                FROM search_feedback
                WHERE created_at > NOW() - (%s || ' hours')::interval
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (str(hours), limit),
            )
            return {
                "total": counts["n"],
                "positive": counts["positive"],
                "negative": counts["negative"],
                "recent": cur.fetchall(),
            }


def prune_old_rows(retention_days: int = 180) -> dict[str, int]:
    """Retention: drop raw vote rows, query patterns, and query-level gap
    pseudo-symbols older than the window. Aggregated symbol weights for real
    symbols are kept — they already absorbed the votes."""
    _ensure_schema()
    deleted: dict[str, int] = {}
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM search_feedback WHERE created_at < NOW() - make_interval(days => %s)",
                (retention_days,),
            )
            deleted["search_feedback"] = cur.rowcount
            cur.execute(
                "DELETE FROM query_patterns WHERE last_seen < NOW() - make_interval(days => %s)",
                (retention_days,),
            )
            deleted["query_patterns"] = cur.rowcount
            cur.execute(
                """
                DELETE FROM symbol_reinforcement
                WHERE symbol_id LIKE '\\_query\\_level:%%'
                  AND last_updated < NOW() - make_interval(days => %s)
                """,
                (retention_days,),
            )
            deleted["query_level_symbols"] = cur.rowcount
        conn.commit()
    logger.info("Feedback retention prune: %s", deleted)
    return deleted
