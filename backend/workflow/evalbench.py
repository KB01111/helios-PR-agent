"""HeliosBench-style evaluator (standalone, stdlib + pydantic only).

No fabricated results: the caller supplies the expected cases and the keys
actually found, and :func:`evaluate` derives precision/recall from those
inputs alone. Precision/recall are ``None`` when their denominator is 0 --
an empty denominator is never reported as a fake 0.0 (or 1.0).

Calibration note: historical PR replay fixtures (38/40/41) must be curated
from real PR data and are NOT included/fabricated here. Only the synthetic,
clearly-labelled :func:`seeded_cases` catalog lives in this module.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

__all__ = [
    "BenchCase",
    "BenchResult",
    "BenchReport",
    "evaluate",
    "seeded_cases",
    "SEEDED_CATEGORIES",
]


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
