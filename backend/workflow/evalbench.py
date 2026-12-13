"""HeliosBench-style evaluator (standalone, stdlib + pydantic only).

No fabricated results: the caller supplies the expected cases and the keys
actually found, and :func:`evaluate` / :func:`evaluate_suite` derive metrics
and Wilson confidence intervals from those inputs alone. Precision, recall,
and rates are ``None`` when their denominator is 0 -- an empty denominator is
never reported as a fake 0.0 (or 1.0).

Calibration note: historical PR replay fixtures (38/40/41) must be curated
from real PR data and are NOT included/fabricated inline in
:func:`seeded_cases`. Curated, git-grounded repository fixtures live in
``backend/workflow/fixtures/historical_prs.json`` and are loaded explicitly via
:func:`load_historical_fixtures` with holdout isolation by default.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterable, Literal

from pydantic import BaseModel, Field

__all__ = [
    "BenchCase",
    "BenchResult",
    "BenchReport",
    "ExpectedDefect",
    "HistoricalFixture",
    "FixtureOutcome",
    "BenchmarkMetrics",
    "BENCHMARK_CONFIGURATIONS",
    "evaluate",
    "seeded_cases",
    "SEEDED_CATEGORIES",
    "load_historical_fixtures",
    "wilson_ci",
    "evaluate_suite",
    "compare_configurations",
]

DEFAULT_FIXTURES_PATH = Path(__file__).resolve().parent / "fixtures" / "historical_prs.json"

BENCHMARK_CONFIGURATIONS: tuple[str, ...] = (
    "helios_native",
    "external_only",
    "helios_plus_external",
    "helios_specialist_validation",
    "helios_full_autonomous",
)


class BenchCase(BaseModel):
    case_id: str
    source: str = "seeded"  # e.g. "pr-40-sync" / "seeded"
    defect_key: str | None = None
    expected_severity: str | None = None


class BenchResult(BaseModel):
    """Per-case outcome record (callers may build these for reporting)."""

    case_id: str
    found: bool = False
    duplicate: bool = False
    false_positive: bool = False


class BenchReport(BaseModel):
    total: int = 0
    found: int = 0
    missed: int = 0
    precision: float | None = None
    recall: float | None = None
    duplicate_rate: float | None = None
    by_severity: dict[str, dict[str, int]] = Field(default_factory=dict)
    false_positives: int = 0
    duplicates: int = 0


# Synthetic catalog categories (deterministic; clearly not real-PR results).
SEEDED_CATEGORIES: tuple[str, ...] = (
    "off_by_one",
    "null_handling",
    "credential_shadowing",
    "permission",
    "esm_cjs",
    "api_contract",
    "cache_invalidation",
    "race",
    "resource_leak",
    "unsafe_migration",
    "n_plus_one",
    "perf_regression",
    "stale_head_mutation",
)

_SEVERITIES: dict[str, str] = {
    "off_by_one": "minor",
    "null_handling": "major",
    "credential_shadowing": "critical",
    "permission": "critical",
    "esm_cjs": "major",
    "api_contract": "major",
    "cache_invalidation": "major",
    "race": "critical",
    "resource_leak": "minor",
    "unsafe_migration": "critical",
    "n_plus_one": "minor",
    "perf_regression": "minor",
    "stale_head_mutation": "major",
}


def seeded_cases() -> list[BenchCase]:
    """Synthetic deterministic defect catalog (not historical results).

    ``case_id`` is ``seeded:<category>`` and ``defect_key`` is the category.
    Historical PR replay fixtures (38/40/41) must be curated from real PR
    data and are NOT included/fabricated here.
    """
    return [
        BenchCase(
            case_id=f"seeded:{category}",
            source="seeded",
            defect_key=category,
            expected_severity=_SEVERITIES.get(category),
        )
        for category in SEEDED_CATEGORIES
    ]


def _as_case(item: Any) -> BenchCase:
    if isinstance(item, BenchCase):
        return item
    if isinstance(item, dict):
        return BenchCase(**item)
    return BenchCase(
        case_id=str(getattr(item, "case_id")),
        source=str(getattr(item, "source", "seeded")),
        defect_key=getattr(item, "defect_key", None),
        expected_severity=getattr(item, "expected_severity", None),
    )


def evaluate(
    cases: Any,
    found_keys: set[str],
    *,
    duplicate_keys: set[str] | None = None,
    fp_keys: set[str] | None = None,
) -> BenchReport:
    """Evaluate found keys against expected cases. Caller supplies everything.

    Definitions:
        - A case is *found* iff its ``defect_key`` (when not None) is in
          ``found_keys``; expected cases (``defect_key`` not None) not found
          are *missed*. ``total`` counts all cases supplied.
        - False positives are reported keys that are not an expected defect
          key, union any explicitly supplied ``fp_keys`` (so a caller may
          flag FPs either by reporting extra keys or via ``fp_keys``).
        - ``precision = found / (found + false_positives)`` and
          ``recall = found / expected``; each is ``None`` when its
          denominator is 0 (never a fabricated 0.0/1.0).
        - ``duplicate_rate = duplicates / len(found_keys)`` where
          duplicates are the distinct ``duplicate_keys`` supplied; ``None``
          when nothing was reported.
        - ``by_severity`` groups expected cases by ``expected_severity``:
          ``{severity: {"total": n, "found": n, "missed": n}}``.
    """
    case_list = [_as_case(c) for c in (cases or [])]
    reported = {str(k) for k in (found_keys or set())}
    dup_supplied = {str(k) for k in (duplicate_keys or set())}
    fp_supplied = {str(k) for k in (fp_keys or set())}

    expected_keys = {
        str(c.defect_key) for c in case_list if c.defect_key is not None
    }
    false_positive_keys = (reported - expected_keys) | fp_supplied

    found = 0
    missed = 0
    expected_total = 0
    by_severity: dict[str, dict[str, int]] = {}
    for case in case_list:
        if case.defect_key is None:
            continue
        expected_total += 1
        is_found = str(case.defect_key) in reported
        if is_found:
            found += 1
        else:
            missed += 1
        severity = str(case.expected_severity).strip().lower() if case.expected_severity else "unknown"
        bucket = by_severity.setdefault(severity, {"total": 0, "found": 0, "missed": 0})
        bucket["total"] += 1
        if is_found:
            bucket["found"] += 1
        else:
            bucket["missed"] += 1

    precision_denom = found + len(false_positive_keys)
    precision = (found / precision_denom) if precision_denom else None
    recall = (found / expected_total) if expected_total else None
    duplicate_rate = (len(dup_supplied) / len(reported)) if reported else None

    return BenchReport(
        total=len(case_list),
        found=found,
        missed=missed,
        precision=precision,
        recall=recall,
        duplicate_rate=duplicate_rate,
        by_severity=by_severity,
        false_positives=len(false_positive_keys),
        duplicates=len(dup_supplied),
    )


# ---------------------------------------------------------------------------
# HeliosBench Real Evaluation Framework (Section 16)
# ---------------------------------------------------------------------------


class ExpectedDefect(BaseModel):
    defect_key: str
    severity: str = "major"
    file: str | None = None
    description: str = ""
    evidence: str = ""


class HistoricalFixture(BaseModel):
    fixture_id: str
    pr_number: int
    title: str
    repo: str = "KB01111/PR-Agent"
    base_sha: str
    head_sha: str
    files: list[str] = Field(default_factory=list)
    expected_defects: list[ExpectedDefect] = Field(default_factory=list)
    known_false_positives: list[str] = Field(default_factory=list)
    expected_verification_outcome: str = "passed"
    severity: str = "major"
    evidence: list[str] = Field(default_factory=list)
    split: Literal["dev", "holdout"] = "dev"
    holdout: bool = False
    ground_truth_source: str = "independently_verified_git_and_tests"


class FixtureOutcome(BaseModel):
    """Optional operational & verification telemetry for one fixture run."""

    fixture_id: str
    repair_attempted: bool = False
    repair_succeeded: bool = False
    regression_introduced: bool = False
    verification_attempted: bool = False
    verification_succeeded: bool = False
    cost_usd: float | None = None
    time_to_merge_readiness_s: float | None = None
    api_calls: int = 0
    sandbox_seconds: float = 0.0
    duplicate_keys: list[str] = Field(default_factory=list)
    false_positive_keys: list[str] = Field(default_factory=list)


class BenchmarkMetrics(BaseModel):
    """Comprehensive HeliosBench suite evaluation report with uncertainty bounds."""

    sample_size: int = 0
    expected_defects: int = 0
    confirmed_findings: int = 0
    missed_defects: int = 0
    false_positives: int = 0
    duplicates: int = 0
    precision: float | None = None
    precision_ci: tuple[float | None, float | None] = (None, None)
    recall: float | None = None
    recall_ci: tuple[float | None, float | None] = (None, None)
    false_positive_rate: float | None = None
    duplicate_finding_rate: float | None = None
    critical_defect_recall: float | None = None
    critical_defect_recall_ci: tuple[float | None, float | None] = (None, None)
    repair_success_rate: float | None = None
    regression_introduction_rate: float | None = None
    verification_success_rate: float | None = None
    cost_per_confirmed_finding: float | None = None
    cost_per_successful_repair: float | None = None
    time_to_merge_readiness_s: float | None = None
    api_calls: int = 0
    sandbox_seconds: float = 0.0
    total_cost_usd: float = 0.0
    by_severity: dict[str, dict[str, int]] = Field(default_factory=dict)
    sample_size_warning: str | None = None


def wilson_ci(
    successes: int,
    total: int,
    *,
    z: float = 1.96,
) -> tuple[float | None, float | None]:
    """Compute a two-sided Wilson score confidence interval.

    Returns ``(None, None)`` when ``total <= 0`` (never fabricates bounds for
    an empty denominator).
    """
    z_val = float(z)
    if not math.isfinite(z_val) or z_val < 0:
        raise ValueError(f"z must be a finite non-negative float, got {z!r}")
    if total <= 0:
        return (None, None)
    if successes < 0 or successes > total:
        raise ValueError(f"successes ({successes}) must be within [0, total ({total})]")
    n = float(total)
    p = float(successes) / n
    z2 = float(z) ** 2
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    margin = (float(z) * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)) / denom
    return (max(0.0, round(center - margin, 6)), min(1.0, round(center + margin, 6)))


def load_historical_fixtures(
    *,
    include_holdout: bool = False,
    fixture_path: str | Path | None = None,
) -> list[HistoricalFixture]:
    """Load curated historical PR fixtures with strict holdout isolation by default."""
    path = Path(fixture_path) if fixture_path is not None else DEFAULT_FIXTURES_PATH
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw_items = payload.get("fixtures", payload) if isinstance(payload, dict) else payload
    fixtures = [HistoricalFixture(**item) for item in raw_items]
    if include_holdout:
        return fixtures
    return [f for f in fixtures if not f.holdout and f.split != "holdout"]


def _as_fixture(item: Any) -> HistoricalFixture:
    if isinstance(item, HistoricalFixture):
        return item
    if isinstance(item, dict):
        return HistoricalFixture(**item)
    raise TypeError(f"Unsupported fixture type: {type(item).__name__}")


def _normalize_outcomes(outcomes: Any) -> dict[str, FixtureOutcome]:
    if not outcomes:
        return {}
    out: dict[str, FixtureOutcome] = {}
    if isinstance(outcomes, dict):
        for fid, val in outcomes.items():
            if isinstance(val, FixtureOutcome):
                out[str(fid)] = val
            elif isinstance(val, dict):
                data = dict(val)
                data.setdefault("fixture_id", str(fid))
                out[str(fid)] = FixtureOutcome(**data)
        return out
    for item in outcomes:
        fo = item if isinstance(item, FixtureOutcome) else FixtureOutcome(**item)
        out[fo.fixture_id] = fo
    return out


def _extract_fixture_prediction(
    fixture: HistoricalFixture,
    predictions: Any,
) -> tuple[set[str], set[str], set[str]]:
    """Return ``(reported_keys, duplicate_keys, explicit_fp_keys)`` for one fixture."""
    if predictions is None:
        return set(), set(), set()
    if isinstance(predictions, dict):
        entry = predictions.get(fixture.fixture_id)
        if entry is None:
            return set(), set(), set()
        if isinstance(entry, dict):
            raw_found = entry.get("found_keys", entry.get("predicted_keys", entry.get("keys", ())))
            raw_dups = entry.get("duplicate_keys", ())
            raw_fps = entry.get("fp_keys", entry.get("false_positive_keys", ()))
            return (
                {str(k) for k in (raw_found or ())},
                {str(k) for k in (raw_dups or ())},
                {str(k) for k in (raw_fps or ())},
            )
        return {str(k) for k in entry}, set(), set()
    # Flat iterable of keys across the whole suite: restrict reported matches + known FPs
    flat = {str(k) for k in predictions}
    expected = {d.defect_key for d in fixture.expected_defects}
    known_fps = set(fixture.known_false_positives)
    matched_or_known = flat & (expected | known_fps)
    return matched_or_known, set(), set()


def evaluate_suite(
    fixtures: Iterable[HistoricalFixture | dict[str, Any]],
    predictions: Any,
    *,
    outcomes: Any = None,
) -> BenchmarkMetrics:
    """Evaluate predictions and optional operational outcomes over historical fixtures."""
    fixture_list = [_as_fixture(f) for f in (fixtures or [])]
    outcome_map = _normalize_outcomes(outcomes)

    expected_total = 0
    confirmed_total = 0
    missed_total = 0
    fp_total = 0
    dup_total = 0
    reported_total = 0
    critical_total = 0
    critical_found = 0
    by_severity: dict[str, dict[str, int]] = {}

    # For flat predictions, track unknown extra keys globally once
    global_expected: set[str] = {
        d.defect_key for f in fixture_list for d in f.expected_defects
    }
    global_known_fps: set[str] = {
        fp for f in fixture_list for fp in f.known_false_positives
    }
    is_flat = predictions is not None and not isinstance(predictions, dict)
    flat_all: set[str] | None = {str(k) for k in predictions} if is_flat else None
    effective_predictions: Any = flat_all if is_flat else predictions

    fixtures_with_confirmed: set[str] = set()
    for fixture in fixture_list:
        reported, dup_keys, explicit_fps = _extract_fixture_prediction(fixture, effective_predictions)
        outcome = outcome_map.get(fixture.fixture_id)
        if outcome is not None:
            dup_keys |= {str(k) for k in outcome.duplicate_keys}
            explicit_fps |= {str(k) for k in outcome.false_positive_keys}

        expected_keys = {d.defect_key for d in fixture.expected_defects}
        fixture_fps = (reported - expected_keys) | explicit_fps
        fp_total += len(fixture_fps)
        dup_total += len(dup_keys)
        reported_total += len(reported)

        for defect in fixture.expected_defects:
            expected_total += 1
            sev = str(defect.severity or "unknown").strip().lower()
            bucket = by_severity.setdefault(sev, {"total": 0, "found": 0, "missed": 0})
            bucket["total"] += 1
            hit = defect.defect_key in reported
            if hit:
                confirmed_total += 1
                fixtures_with_confirmed.add(fixture.fixture_id)
                bucket["found"] += 1
            else:
                missed_total += 1
                bucket["missed"] += 1
            if sev == "critical":
                critical_total += 1
                if hit:
                    critical_found += 1

    if flat_all is not None:
        extra_unmatched = flat_all - global_expected - global_known_fps
        fp_total += len(extra_unmatched)
        reported_total += len(extra_unmatched)

    # Operational & verification telemetry
    repairs_attempted = 0
    repairs_succeeded = 0
    regressions = 0
    verifications_attempted = 0
    verifications_succeeded = 0
    api_calls = 0
    sandbox_seconds = 0.0
    total_cost = 0.0
    has_cost_data = False
    cost_covered_fixtures: set[str] = set()
    fixtures_with_repair_success: set[str] = set()
    readiness_times: list[float] = []

    for fixture in fixture_list:
        oc = outcome_map.get(fixture.fixture_id)
        if oc is None:
            continue
        if oc.repair_attempted:
            repairs_attempted += 1
            if oc.repair_succeeded:
                repairs_succeeded += 1
                fixtures_with_repair_success.add(fixture.fixture_id)
            if oc.regression_introduced:
                regressions += 1
        if oc.verification_attempted:
            verifications_attempted += 1
            if oc.verification_succeeded:
                verifications_succeeded += 1
        api_calls += int(oc.api_calls)
        sandbox_seconds += float(oc.sandbox_seconds)
        if oc.cost_usd is not None:
            has_cost_data = True
            cost_covered_fixtures.add(fixture.fixture_id)
            total_cost += float(oc.cost_usd)
        if oc.time_to_merge_readiness_s is not None:
            readiness_times.append(float(oc.time_to_merge_readiness_s))

    prec_denom = confirmed_total + fp_total
    precision = (confirmed_total / prec_denom) if prec_denom > 0 else None
    precision_ci = wilson_ci(confirmed_total, prec_denom)

    recall = (confirmed_total / expected_total) if expected_total > 0 else None
    recall_ci = wilson_ci(confirmed_total, expected_total)

    false_positive_rate = (fp_total / prec_denom) if prec_denom > 0 else None

    dup_denom = max(reported_total, dup_total) if (reported_total > 0 or dup_total > 0) else 0
    duplicate_finding_rate = (dup_total / dup_denom) if dup_denom > 0 else None

    critical_recall = (critical_found / critical_total) if critical_total > 0 else None
    critical_recall_ci = wilson_ci(critical_found, critical_total)

    repair_success_rate = (repairs_succeeded / repairs_attempted) if repairs_attempted > 0 else None
    regression_rate = (regressions / repairs_attempted) if repairs_attempted > 0 else None
    verification_rate = (
        verifications_succeeded / verifications_attempted
        if verifications_attempted > 0
        else None
    )

    finding_costs_complete = (
        has_cost_data
        and confirmed_total > 0
        and fixtures_with_confirmed.issubset(cost_covered_fixtures)
    )
    repair_costs_complete = (
        has_cost_data
        and repairs_succeeded > 0
        and fixtures_with_repair_success.issubset(cost_covered_fixtures)
    )
    cost_per_finding = (
        round(total_cost / confirmed_total, 6)
        if finding_costs_complete
        else None
    )
    cost_per_repair = (
        round(total_cost / repairs_succeeded, 6)
        if repair_costs_complete
        else None
    )
    mean_readiness = (
        round(sum(readiness_times) / len(readiness_times), 4)
        if readiness_times
        else None
    )

    sample_size = len(fixture_list)
    sample_warning = (
        f"Small sample size (n={sample_size} < 20): confidence intervals are wide; "
        "do not over-interpret point estimates."
        if sample_size < 20
        else None
    )

    return BenchmarkMetrics(
        sample_size=sample_size,
        expected_defects=expected_total,
        confirmed_findings=confirmed_total,
        missed_defects=missed_total,
        false_positives=fp_total,
        duplicates=dup_total,
        precision=precision,
        precision_ci=precision_ci,
        recall=recall,
        recall_ci=recall_ci,
        false_positive_rate=false_positive_rate,
        duplicate_finding_rate=duplicate_finding_rate,
        critical_defect_recall=critical_recall,
        critical_defect_recall_ci=critical_recall_ci,
        repair_success_rate=repair_success_rate,
        regression_introduction_rate=regression_rate,
        verification_success_rate=verification_rate,
        cost_per_confirmed_finding=cost_per_finding,
        cost_per_successful_repair=cost_per_repair,
        time_to_merge_readiness_s=mean_readiness,
        api_calls=api_calls,
        sandbox_seconds=round(sandbox_seconds, 4),
        total_cost_usd=round(total_cost, 6),
        by_severity=by_severity,
        sample_size_warning=sample_warning,
    )


def _f1_score(m: BenchmarkMetrics) -> float | None:
    if m.precision is None or m.recall is None:
        return None
    denom = m.precision + m.recall
    if denom <= 0:
        return 0.0
    return 2.0 * m.precision * m.recall / denom


def compare_configurations(
    fixtures: Iterable[HistoricalFixture | dict[str, Any]],
    config_runs: dict[str, Any],
) -> dict[str, Any]:
    """Compare HeliosBench configurations (e.g. ``helios_native``, ``external_only``,
    ``helios_plus_external``, ``helios_specialist_validation``, ``helios_full_autonomous``).
    """
    fixture_list = [_as_fixture(f) for f in (fixtures or [])]
    evaluated: dict[str, BenchmarkMetrics] = {}

    for name, run in (config_runs or {}).items():
        if isinstance(run, dict) and ("predictions" in run or "outcomes" in run):
            preds = run.get("predictions")
            ocs = run.get("outcomes")
        else:
            preds = run
            ocs = None
        evaluated[str(name)] = evaluate_suite(fixture_list, preds, outcomes=ocs)

    baseline_name = (
        "external_only"
        if "external_only" in evaluated
        else ("helios_native" if "helios_native" in evaluated else (next(iter(evaluated), None)))
    )
    baseline = evaluated.get(baseline_name) if baseline_name else None

    deltas: dict[str, dict[str, float | None]] = {}
    if baseline is not None:
        for name, metrics in evaluated.items():
            row: dict[str, float | None] = {}
            for field_name in (
                "precision",
                "recall",
                "critical_defect_recall",
                "false_positive_rate",
                "repair_success_rate",
                "verification_success_rate",
                "cost_per_confirmed_finding",
            ):
                cur_val = getattr(metrics, field_name)
                base_val = getattr(baseline, field_name)
                row[field_name] = (
                    round(float(cur_val) - float(base_val), 6)
                    if cur_val is not None and base_val is not None
                    else None
                )
            deltas[name] = row

    def _rank(score_fn) -> list[str]:
        scored = [
            (name, score_fn(m))
            for name, m in evaluated.items()
            if score_fn(m) is not None
        ]
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return [name for name, _ in scored]

    sample_size = len(fixture_list)
    return {
        "sample_size": sample_size,
        "sample_size_warning": (
            f"Small sample size (n={sample_size} < 20): confidence intervals are wide; "
            "do not over-interpret point estimates."
            if sample_size < 20
            else None
        ),
        "baseline": baseline_name,
        "expected_configurations": list(BENCHMARK_CONFIGURATIONS),
        "missing_configurations": [
            c for c in BENCHMARK_CONFIGURATIONS if c not in evaluated
        ],
        "configurations": evaluated,
        "deltas_vs_baseline": deltas,
        "ranking_by_f1": _rank(_f1_score),
        "ranking_by_recall": _rank(lambda m: m.recall),
        "ranking_by_precision": _rank(lambda m: m.precision),
    }
