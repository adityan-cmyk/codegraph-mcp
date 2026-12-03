"""Golden-eval gate: refuse to promote a full build that ranks worse.

Before a full graph+semantic build is swapped in, the candidate (the shadow
Weaviate collection + the new Neo4j gen) and the serving build are scored on
the SAME golden set with the SAME retrieval function (raw hybrid search
against each collection). If the candidate's MRR is more than
EVAL_GATE_MAX_DROP (absolute) below the serving build's and the golden set
has at least EVAL_GATE_MIN_CASES pairs, the swap is refused.

Why the baseline is measured live rather than read from build_registry:
the recorded quality_score is hit@10 of the full agent pipeline (boosts,
expansions, graph fallback) on whatever the golden set was at the time — a
different metric, a different pipeline and a different population. Scoring
both sides now, identically, compares like with like. The recorded score
is still reported for context and the candidate's gate MRR is stored in the
promoted build's metadata.

Fail-open on infrastructure only: an empty/small golden set, an eval that
raises, or a search error rate above _MAX_ERROR_RATE on either side is a
"skip" (logged and recorded in the build metadata), never a refusal — the
gate must not block builds because Postgres hiccuped. A real quality drop
is a "refuse".
"""

import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

from app.core.config import settings

logger = logging.getLogger(__name__)

# more than this share of failed searches on either side = infra problem
_MAX_ERROR_RATE = 0.2

ALLOW = "allow"
REFUSE = "refuse"
SKIP = "skip"


@dataclass
class GateDecision:
    verdict: str
    reason: str
    cases: int = 0
    candidate: dict = field(default_factory=dict)
    baseline: dict = field(default_factory=dict)
    max_drop: float = 0.0
    min_cases: int = 0

    @property
    def refused(self) -> bool:
        return self.verdict == REFUSE

    def to_metadata(self) -> dict:
        """Compact form stored in build_registry.metadata['eval_gate']."""
        out = asdict(self)
        for side in ("candidate", "baseline"):
            out[side] = {k: v for k, v in (out[side] or {}).items() if k not in ("misses", "by_provenance")}
        return out


def _summary(score: dict) -> dict:
    return {k: score.get(k) for k in ("golden_pairs", "mrr", "hit_at_5", "hit_at_10", "search_errors", "by_provenance")}


def evaluate_promotion(
    candidate_search: Callable[[str, int], list[str]],
    baseline_search: Callable[[str, int], list[str]],
    has_symbol: Callable[[str], bool],
    *,
    golden_loader: Callable | None = None,
    enabled: bool | None = None,
    max_drop: float | None = None,
    min_cases: int | None = None,
    limit: int = 200,
    top_k: int = 10,
) -> GateDecision:
    from app.rag.reinforcement import golden_eval

    enabled = settings.eval_gate_enabled if enabled is None else enabled
    max_drop = settings.eval_gate_max_drop if max_drop is None else max_drop
    min_cases = settings.eval_gate_min_cases if min_cases is None else min_cases
    base = {"max_drop": max_drop, "min_cases": min_cases}

    if not enabled:
        return GateDecision(SKIP, "eval gate disabled (EVAL_GATE_ENABLED=false)", **base)

    loader = golden_loader or golden_eval.build_golden_set
    try:
        golden = list(loader(has_symbol))[:limit]
    except Exception as exc:
        logger.warning("Eval gate SKIPPED — golden set unavailable: %s", exc, exc_info=True)
        return GateDecision(SKIP, f"golden set unavailable: {type(exc).__name__}: {exc}"[:300], **base)
    if len(golden) < min_cases:
        logger.warning("Eval gate SKIPPED — golden set has %d cases (< %d)", len(golden), min_cases)
        return GateDecision(SKIP, f"golden set too small ({len(golden)} < {min_cases} cases)", cases=len(golden), **base)

    try:
        candidate = golden_eval.score_golden(golden, candidate_search, top_k=top_k)
        baseline = golden_eval.score_golden(golden, baseline_search, top_k=top_k)
    except Exception as exc:
        logger.warning("Eval gate SKIPPED — eval raised: %s", exc, exc_info=True)
        return GateDecision(SKIP, f"eval error: {type(exc).__name__}: {exc}"[:300], cases=len(golden), **base)

    n = len(golden)
    for label, score in (("candidate", candidate), ("baseline", baseline)):
        if score.get("search_errors", 0) > _MAX_ERROR_RATE * n:
            logger.warning("Eval gate SKIPPED — %s search failed for %d/%d queries", label, score["search_errors"], n)
            return GateDecision(
                SKIP, f"{label} search errors {score['search_errors']}/{n} — eval infra problem",
                cases=n, candidate=_summary(candidate), baseline=_summary(baseline), **base,
            )

    drop = float(baseline["mrr"]) - float(candidate["mrr"])
    detail = f"MRR candidate {candidate['mrr']:.4f} vs serving {baseline['mrr']:.4f} (drop {drop:+.4f}, max {max_drop:.4f}, {n} cases)"
    if drop > max_drop:
        logger.error("Eval gate REFUSED promotion: %s", detail)
        return GateDecision(REFUSE, detail, cases=n, candidate=_summary(candidate), baseline=_summary(baseline), **base)
    logger.info("Eval gate allowed promotion: %s", detail)
    return GateDecision(ALLOW, detail, cases=n, candidate=_summary(candidate), baseline=_summary(baseline), **base)
