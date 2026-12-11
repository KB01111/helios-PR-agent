"""Verification planning and outcome classification (standalone).

Three concerns, all deterministic:

1. ``classify_test_outcome`` — collapse a test's run history into one outcome
   class. A pass/fail mix is LIKELY_FLAKY; infra failures and timeouts are
   never silently reported as code failures (or passes).
2. ``plan_verification`` — map impact flags to required verification
   categories, escalating to full verification for high/critical risk.
3. ``compare_perf`` — median/p95 perf comparison that refuses to claim an
   improvement (or regression) without comparable, low-variance samples.
   Missing or tiny sample sets are ``not_measured``/``inconclusive``.
"""

from __future__ import annotations

import math
import statistics
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class TestOutcomeClass(str, Enum):
    PASSED = "PASSED"
    DETERMINISTIC_FAILURE = "DETERMINISTIC_FAILURE"
    LIKELY_FLAKY = "LIKELY_FLAKY"
    INFRA_FAILURE = "INFRA_FAILURE"
    TIMED_OUT = "TIMED_OUT"
    NOT_EXECUTED = "NOT_EXECUTED"
    UNKNOWN = "UNKNOWN"


TestOutcome = TestOutcomeClass  # alias

_NOT_EXECUTED_WORDS = frozenset({"not_executed", "skipped", "skip", "not_run", "pending"})
_TIMEOUT_WORDS = frozenset({"timeout", "timed_out"})


def _run_kind(entry: Any) -> str:
    """Normalize one history entry to pass/fail/timeout/not_executed/unknown."""
    if not isinstance(entry, dict):
        return "unknown"
    outcome = entry.get("outcome")
    if outcome is None:
        outcome = entry.get("status") or entry.get("result")
    word = str(outcome or "").strip().lower()
    if word in ("passed", "pass", "ok", "success"):
        return "pass"
    if word in ("failed", "failure", "fail", "error"):
        return "fail"
    if word in _TIMEOUT_WORDS:
        return "timeout"
    if word in _NOT_EXECUTED_WORDS:
        return "not_executed"
    code = entry.get("exit_code")
    if isinstance(code, int) and not isinstance(code, bool):
        if code == 0:
            return "pass"
        if code == 124:  # conventional timeout exit code
            return "timeout"
        return "fail"
    return "unknown"


def classify_test_outcome(history: list[dict[str, Any]]) -> TestOutcomeClass:
    """Classify one test's history ``[{"outcome", "exit_code", "infra"}, ...]``.

    Precedence: any infra flag -> INFRA_FAILURE; timeouts dominate unless
    mixed with a pass (then the pass/timeout-or-fail mix is LIKELY_FLAKY);
    pass+fail mix -> LIKELY_FLAKY (callers should retain the first failure
    as evidence — the class alone does not carry it); all fail ->
    DETERMINISTIC_FAILURE; all pass -> PASSED; empty/all-skipped ->
    NOT_EXECUTED; anything unrecognizable -> UNKNOWN.
    """
    entries = [h for h in (history or []) if isinstance(h, dict)]
    if any(h.get("infra") for h in entries):
        return TestOutcomeClass.INFRA_FAILURE
    kinds = {_run_kind(h) for h in entries}
    real = kinds - {"not_executed", "unknown"}
    if not real:
        return TestOutcomeClass.UNKNOWN if "unknown" in kinds else TestOutcomeClass.NOT_EXECUTED
    has_pass = "pass" in real
    has_fail = "fail" in real
    has_timeout = "timeout" in real
    if "unknown" in kinds and not (has_fail and not has_pass and not has_timeout):
        # Unknown outcomes are never discarded before a pass: pass+unknown
        # (and any unknown mix without a deterministic failure) is UNKNOWN.
        return TestOutcomeClass.UNKNOWN
    if has_timeout and has_pass:
        return TestOutcomeClass.LIKELY_FLAKY
    if has_timeout:
        return TestOutcomeClass.TIMED_OUT
    if has_pass and has_fail:
        return TestOutcomeClass.LIKELY_FLAKY
    if has_fail:
        return TestOutcomeClass.DETERMINISTIC_FAILURE
    if has_pass:
        return TestOutcomeClass.PASSED
    return TestOutcomeClass.UNKNOWN


# ---------------------------------------------------------------------------
# Verification planning
# ---------------------------------------------------------------------------

class VerificationPlan(BaseModel):
    required_categories: list[str] = Field(default_factory=list)
    commands: list[str] = Field(default_factory=list)
    level: str = "targeted"
    targeted_tests: list[str] = Field(default_factory=list)
    rationale: list[str] = Field(default_factory=list)


# (flag substrings, category, command, rationale)
_FLAG_TABLE: tuple[tuple[tuple[str, ...], str, str, str], ...] = (
    (("logic", "code_change", "core_logic"), "unit",
     "pytest -q (unit tests for changed logic)",
     "logic change requires unit tests"),
    (("logic", "type"), "types",
     "run type checker (mypy/pyright/tsc as configured)",
     "logic change requires type checking"),
    (("shared_util", "shared util", "util", "common_lib"), "dependent",
     "pytest -q (tests dependent on changed shared utilities)",
     "shared utility change requires dependent-test coverage"),
    (("public_api", "api", "contract"), "contract",
     "run contract/API compatibility tests",
     "public API change requires contract verification"),
    (("migration", "db", "database", "schema"), "migration",
     "run migration tests against a disposable database",
     "db/migration change requires migration verification"),
    (("auth", "permission", "authorization", "access_control"), "permissions",
     "run authorization/permission tests",
     "auth/permission change requires permission verification"),
    (("race", "concurrency", "threading", "async_shared"), "race",
     "run race/concurrency tests repeatedly (e.g. -count=20, --forked repeats)",
     "concurrency change requires repeated race verification"),
    (("cross_service", "integration", "service_boundary"), "integration",
     "run cross-service integration tests",
     "cross-service change requires integration verification"),
    (("ui", "visual", "frontend"), "visual",
     "capture UI and run visual-diff checks",
     "UI change requires visual verification"),
    (("perf_sensitive", "performance", "perf"), "benchmarks",
     "run benchmarks and compare against baseline (compare_perf)",
     "perf-sensitive change requires benchmark comparison"),
    (("dependency", "security", "vuln"), "security",
     "run dependency/security audit (e.g. pip-audit/osv)",
     "dependency/security change requires security audit"),
)


def plan_verification(
    impact_flags: Any,
    *,
    risk_band: str,
    budget_verification_level: str = "targeted",
) -> VerificationPlan:
    """Plan verification categories for a set of impact flags.

    Flags are matched by substring (case-insensitive) against the plan
    table. High/critical risk always escalates the level to ``"full"``;
    otherwise the budget level applies (invalid values fall back to
    ``"targeted"``). With no recognizable flags, baseline unit
    verification is planned.
    """
    flags = [str(f).strip().lower() for f in (impact_flags or ()) if str(f).strip()]
    band = str(getattr(risk_band, "value", risk_band) or "").strip().lower()
    if band in ("high", "critical"):
        level = "full"
    else:
        level = str(budget_verification_level or "targeted").strip().lower()
        if level not in ("full", "targeted", "none"):
            level = "targeted"

    categories: list[str] = []
    commands: list[str] = []
    targeted: list[str] = []
    rationale: list[str] = []
    for needles, category, command, why in _FLAG_TABLE:
        if any(needle in flag for flag in flags for needle in needles):
            if category in categories:
                continue
            categories.append(category)
            commands.append(command)
            targeted.append(f"{category} tests for impacted modules")
            rationale.append(why)
    if not categories:
        categories = ["unit"]
        commands = ["pytest -q (unit tests for changed logic)"]
        targeted = ["unit tests for impacted modules"]
        rationale.append("no specific impact flags; baseline unit verification")
    if level == "full" and band in ("high", "critical"):
        rationale.append(f"risk band '{band}' escalates verification to full")
    return VerificationPlan(
        required_categories=categories,
        commands=commands,
        level=level,
        targeted_tests=targeted,
        rationale=rationale,
    )


# ---------------------------------------------------------------------------
# Performance comparison
# ---------------------------------------------------------------------------

class PerfSamples(BaseModel):
    baseline_ms: list[float] = Field(default_factory=list)
    candidate_ms: list[float] = Field(default_factory=list)
    name: str | None = None
    unit: str = "ms"


class PerfComparison(BaseModel):
    median_baseline: float | None = None
    median_candidate: float | None = None
    p95_baseline: float | None = None
    p95_candidate: float | None = None
    deltas: dict[str, float] = Field(default_factory=dict)
    variance: dict[str, float] = Field(default_factory=dict)
    sample_counts: dict[str, int] = Field(default_factory=dict)
    verdict: str = "not_measured"  # improved | regressed | inconclusive | not_measured
    rationale: str = ""


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = rank - lo
    return float(sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac)


def _float_list(vals: Any) -> list[float]:
    out: list[float] = []
    for v in vals or []:
        try:
            out.append(float(v))
        except OverflowError:
            out.append(math.inf)  # huge int: treat as non-finite, never crash
        except (TypeError, ValueError):
            continue
    return out


def _as_samples(value: Any) -> list[float]:
    if isinstance(value, PerfSamples):
        return _float_list(value.baseline_ms)  # replaced by caller for candidate side
    if isinstance(value, (list, tuple)):
        return _float_list(value)
    return []


def compare_perf(
    baseline: Any,
    candidate: Any,
    *,
    threshold_pct: float = 10.0,
    warmup_dropped: int = 0,
) -> PerfComparison:
    """Compare baseline vs candidate timings; never over-claim from weak data.

    Each side may be a ``PerfSamples`` (its respective field is used), a raw
    list of numbers, or a ``{"baseline_ms": ..., "candidate_ms": ...}`` dict
    when passed as the single ``baseline`` argument with ``candidate=None``.
    ``warmup_dropped`` leading samples are discarded from each side.
    Verdicts: <3 samples on either side -> ``not_measured`` (zero) or
    ``inconclusive`` (1-2); IQR/median > 0.5 on either side ->
    ``inconclusive``; otherwise median delta beyond ``threshold_pct``
    decides ``regressed``/``improved``, inside the band ``inconclusive``.
    """
    drop = max(0, int(warmup_dropped))
    if candidate is None and isinstance(baseline, dict):
        base_vals = _as_samples(baseline.get("baseline_ms") or [])
        cand_vals = _as_samples(baseline.get("candidate_ms") or [])
    elif isinstance(baseline, PerfSamples) and isinstance(candidate, PerfSamples):
        base_vals = _float_list(baseline.baseline_ms)
        cand_vals = _float_list(candidate.candidate_ms)
    elif isinstance(baseline, PerfSamples) and candidate is not None and not isinstance(candidate, PerfSamples):
        base_vals = _float_list(baseline.baseline_ms)
        cand_vals = _as_samples(candidate)
    elif isinstance(candidate, PerfSamples):
        base_vals = _as_samples(baseline)
        cand_vals = _float_list(candidate.candidate_ms)
    else:
        base_vals = _as_samples(baseline)
        cand_vals = _as_samples(candidate)
    base_vals = base_vals[drop:]
    cand_vals = cand_vals[drop:]
    counts = {"baseline": len(base_vals), "candidate": len(cand_vals)}
    if any(not math.isfinite(v) for v in base_vals + cand_vals):
        # Non-finite samples would poison median/IQR with NaN: refuse to claim.
        return PerfComparison(
            sample_counts=counts,
            verdict="inconclusive",
            rationale="non-finite samples present",
        )

    def _stats(vals: list[float]) -> dict[str, float]:
        if not vals:
            return {"median": 0.0, "p95": 0.0, "iqr_rel": 0.0}
        s = sorted(vals)
        med = float(statistics.median(s))
        iqr = _percentile(s, 75) - _percentile(s, 25)
        return {
            "median": med,
            "p95": _percentile(s, 95),
            "iqr_rel": (iqr / med) if med else 0.0,
        }

    bs, cs = _stats(base_vals), _stats(cand_vals)
    variance = {
        "baseline_iqr_rel": round(bs["iqr_rel"], 6),
        "candidate_iqr_rel": round(cs["iqr_rel"], 6),
    }
    base = PerfComparison(
        median_baseline=bs["median"] if base_vals else None,
        median_candidate=cs["median"] if cand_vals else None,
        p95_baseline=bs["p95"] if base_vals else None,
        p95_candidate=cs["p95"] if cand_vals else None,
        deltas={},
        variance=variance,
        sample_counts=counts,
        verdict="not_measured",
    )
    if not base_vals or not cand_vals:
        return base
    if len(base_vals) < 3 or len(cand_vals) < 3:
        base.verdict = "inconclusive"
        return base
    if bs["median"] == 0 or cs["median"] == 0:
        base.verdict = "inconclusive"
        return base
    median_delta = (cs["median"] - bs["median"]) / bs["median"] * 100.0
    p95_delta = (cs["p95"] - bs["p95"]) / bs["p95"] * 100.0 if bs["p95"] else 0.0
    base.deltas = {"median_pct": round(median_delta, 4), "p95_pct": round(p95_delta, 4)}
    if bs["iqr_rel"] > 0.5 or cs["iqr_rel"] > 0.5:
        base.verdict = "inconclusive"
    elif median_delta > threshold_pct:
        base.verdict = "regressed"
    elif median_delta < -threshold_pct:
        base.verdict = "improved"
    else:
        base.verdict = "inconclusive"
    return base
