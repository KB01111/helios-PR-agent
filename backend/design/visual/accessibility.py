"""Accessibility verification & baseline-vs-candidate regression diffing.

Consumes axe-core scan payloads plus explicit keyboard/focus/dialog verification
results, separates newly introduced violations from pre-existing accessibility
debt, and evaluates repository blocking policy honestly without claiming
comprehensive WCAG compliance from automated scanning alone.
"""
from __future__ import annotations

from typing import Any, Iterable

from .models import (
    AccessibilityDiff,
    AccessibilityViolation,
    WCAG_AUTOMATED_DISCLAIMER,
)

IMPACT_ORDER: dict[str, int] = {
    "critical": 0,
    "serious": 1,
    "moderate": 2,
    "minor": 3,
    "unknown": 4,
}
DEFAULT_BLOCKING_IMPACTS: tuple[str, ...] = ("critical", "serious")


def parse_axe_violations(
    raw_results: dict[str, Any] | list[dict[str, Any]] | None,
    *,
    route: str = "/",
    viewport: str = "desktop",
    theme: str = "light",
    source: str = "axe-core",
) -> list[AccessibilityViolation]:
    """Normalize raw axe-core ``violations`` array (or Helios fallback records)."""
    if not raw_results:
        return []
    if isinstance(raw_results, dict):
        items = raw_results.get("violations") or []
    elif isinstance(raw_results, list):
        items = raw_results
    else:
        return []

    out: list[AccessibilityViolation] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        rule_id = str(item.get("id") or item.get("rule_id") or "").strip()
        if not rule_id:
            continue
        raw_impact = str(item.get("impact") or "moderate").strip().lower()
        impact = raw_impact if raw_impact in IMPACT_ORDER else "unknown"
        nodes = item.get("nodes") or []
        targets: list[str] = []
        if isinstance(nodes, list):
            for node in nodes:
                if isinstance(node, dict):
                    raw_t = node.get("target") or []
                    if isinstance(raw_t, list):
                        targets.extend(str(t) for t in raw_t if str(t).strip())
                    elif isinstance(raw_t, str) and raw_t.strip():
                        targets.append(raw_t.strip())
        raw_targets = item.get("targets")
        if isinstance(raw_targets, list):
            targets.extend(str(t) for t in raw_targets if str(t).strip())
        deduped_targets = sorted(dict.fromkeys(targets))[:20]

        src = source if source in ("axe-core", "keyboard-check", "dom-fallback") else "axe-core"
        violation = AccessibilityViolation(
            rule_id=rule_id,
            impact=impact,  # type: ignore[arg-type]
            help=str(item.get("help") or "")[:300],
            description=str(item.get("description") or "")[:600],
            help_url=str(item.get("helpUrl") or item.get("help_url") or "")[:400],
            targets=deduped_targets,
            route=route,
            viewport=viewport,
            theme=theme,
            source=src,  # type: ignore[arg-type]
        )
        if violation.fingerprint not in seen:
            seen.add(violation.fingerprint)
            out.append(violation)

    out.sort(key=lambda v: (IMPACT_ORDER.get(v.impact, 9), v.rule_id, v.route, v.viewport))
    return out


def diff_accessibility(
    baseline_violations: Iterable[AccessibilityViolation] | None,
    candidate_violations: Iterable[AccessibilityViolation],
    *,
    baseline_available: bool = True,
    candidate_scanned: bool = True,
    keyboard_checks_passed: int = 0,
    keyboard_checks_failed: int = 0,
    blocking_impacts: Iterable[str] = DEFAULT_BLOCKING_IMPACTS,
    block_preexisting: bool = False,
    ignored_rules: Iterable[str] = (),
    scanner_engine: str = "axe-core",
) -> AccessibilityDiff:
    """Compare baseline and candidate accessibility violations deterministically.

    Separates newly introduced violations (regressions) from pre-existing debt so
    unrelated PRs are not blocked by existing debt unless ``block_preexisting=True``.
    """
    ignored = {str(r).strip().lower() for r in ignored_rules if str(r).strip()}
    block_set = {str(i).strip().lower() for i in blocking_impacts if str(i).strip()}

    cand_list = [v for v in candidate_violations if v.rule_id.lower() not in ignored]
    notes: list[str] = []

    if not candidate_scanned:
        notes.append("Candidate accessibility scan did not complete.")
        return AccessibilityDiff(
            scan_complete=False,
            scanner_engine=scanner_engine,
            keyboard_checks_passed=keyboard_checks_passed,
            keyboard_checks_failed=keyboard_checks_failed,
            notes=notes,
            wcag_disclaimer=WCAG_AUTOMATED_DISCLAIMER,
        )

    if not baseline_available or baseline_violations is None:
        # Without a baseline (e.g., new route), every candidate violation is newly introduced on that surface.
        notes.append(
            "Baseline accessibility scan was unavailable (e.g., newly introduced route); "
            "candidate violations are evaluated directly."
        )
        new_violations = list(cand_list)
        preexisting: list[AccessibilityViolation] = []
        resolved: list[AccessibilityViolation] = []
    else:
        base_list = [v for v in baseline_violations if v.rule_id.lower() not in ignored]
        base_by_fp = {v.fingerprint: v for v in base_list}
        cand_by_fp = {v.fingerprint: v for v in cand_list}
        new_violations = [v for fp, v in cand_by_fp.items() if fp not in base_by_fp]
        preexisting = [v for fp, v in cand_by_fp.items() if fp in base_by_fp]
        resolved = [v for fp, v in base_by_fp.items() if fp not in cand_by_fp]

    new_violations.sort(key=lambda v: (IMPACT_ORDER.get(v.impact, 9), v.rule_id, v.route))
    preexisting.sort(key=lambda v: (IMPACT_ORDER.get(v.impact, 9), v.rule_id, v.route))
    resolved.sort(key=lambda v: (IMPACT_ORDER.get(v.impact, 9), v.rule_id, v.route))

    blocking_new = sum(1 for v in new_violations if v.impact in block_set)
    if block_preexisting:
        blocking_new += sum(1 for v in preexisting if v.impact in block_set)
    if keyboard_checks_failed > 0:
        blocking_new += keyboard_checks_failed
        notes.append(f"{keyboard_checks_failed} keyboard/focus accessibility check(s) failed.")

    if preexisting and not block_preexisting:
        notes.append(
            f"{len(preexisting)} pre-existing accessibility violation(s) recorded as non-blocking debt."
        )

    return AccessibilityDiff(
        scan_complete=True,
        scanner_engine=scanner_engine,
        new_violations=new_violations,
        preexisting_violations=preexisting,
        resolved_violations=resolved,
        keyboard_checks_passed=keyboard_checks_passed,
        keyboard_checks_failed=keyboard_checks_failed,
        blocking_new_violations=blocking_new,
        notes=notes,
        wcag_disclaimer=WCAG_AUTOMATED_DISCLAIMER,
    )


def merge_accessibility_diffs(diffs: Iterable[AccessibilityDiff]) -> AccessibilityDiff:
    """Aggregate per-checkpoint accessibility diffs into a PR-level summary."""
    diff_list = [d for d in diffs if d is not None]
    if not diff_list:
        return AccessibilityDiff(scan_complete=False, notes=["No accessibility scans executed."])

    seen_new: dict[str, AccessibilityViolation] = {}
    seen_pre: dict[str, AccessibilityViolation] = {}
    seen_res: dict[str, AccessibilityViolation] = {}
    kb_pass = 0
    kb_fail = 0
    blocking = 0
    notes: list[str] = []
    all_complete = True
    engines: set[str] = set()

    for d in diff_list:
        if not d.scan_complete:
            all_complete = False
        engines.add(d.scanner_engine)
        for v in d.new_violations:
            seen_new[v.fingerprint] = v
        for v in d.preexisting_violations:
            seen_pre[v.fingerprint] = v
        for v in d.resolved_violations:
            seen_res[v.fingerprint] = v
        kb_pass += d.keyboard_checks_passed
        kb_fail += d.keyboard_checks_failed
        blocking += d.blocking_new_violations
        for n in d.notes:
            if n not in notes:
                notes.append(n)

    return AccessibilityDiff(
        scan_complete=all_complete,
        scanner_engine=", ".join(sorted(engines)) or "axe-core",
        new_violations=sorted(seen_new.values(), key=lambda v: (IMPACT_ORDER.get(v.impact, 9), v.rule_id)),
        preexisting_violations=sorted(seen_pre.values(), key=lambda v: (IMPACT_ORDER.get(v.impact, 9), v.rule_id)),
        resolved_violations=sorted(seen_res.values(), key=lambda v: (IMPACT_ORDER.get(v.impact, 9), v.rule_id)),
        keyboard_checks_passed=kb_pass,
        keyboard_checks_failed=kb_fail,
        blocking_new_violations=blocking,
        notes=notes,
        wcag_disclaimer=WCAG_AUTOMATED_DISCLAIMER,
    )
