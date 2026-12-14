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
        blocking_incomplete = max(0, int(keyboard_checks_failed))
        if blocking_incomplete > 0:
            notes.append(f"{blocking_incomplete} keyboard/focus accessibility check(s) failed.")
        return AccessibilityDiff(
            scan_complete=False,
            scanner_engine=scanner_engine,
            keyboard_checks_passed=keyboard_checks_passed,
            keyboard_checks_failed=keyboard_checks_failed,
            blocking_new_violations=blocking_incomplete,
            notes=notes,
            wcag_disclaimer=WCAG_AUTOMATED_DISCLAIMER,
        )

    def _expand_nodes(
        violations: list[AccessibilityViolation],
    ) -> dict[tuple[str, str, str, str, str, str, str], AccessibilityViolation]:
        """Expand rule records into stable (rule, impact, route, viewport, theme, source, node_target) keys."""
        by_node: dict[tuple[str, str, str, str, str, str, str], AccessibilityViolation] = {}
        for v in violations:
            node_targets = [t.strip() for t in v.targets if t and t.strip()] or [""]
            for target in node_targets:
                key = (
                    v.rule_id.strip().lower(),
                    v.impact,
                    v.route,
                    v.viewport,
                    v.theme,
                    v.source,
                    target,
                )
                by_node[key] = v
        return by_node

    def _group_nodes(
        items: list[tuple[tuple[str, str, str, str, str, str, str], AccessibilityViolation]],
    ) -> list[AccessibilityViolation]:
        """Re-group classified node identities by rule/surface for display."""
        grouped: dict[tuple[str, str, str, str, str, str], tuple[AccessibilityViolation, list[str]]] = {}
        for key, proto in items:
            group_key = key[:6]
            target = key[6]
            if group_key not in grouped:
                grouped[group_key] = (proto, [])
            if target and target not in grouped[group_key][1]:
                grouped[group_key][1].append(target)
        out: list[AccessibilityViolation] = []
        for proto, targets in grouped.values():
            sorted_targets = sorted(targets)[:20]
            out.append(
                AccessibilityViolation(
                    rule_id=proto.rule_id,
                    impact=proto.impact,
                    help=proto.help,
                    description=proto.description,
                    help_url=proto.help_url,
                    targets=sorted_targets,
                    route=proto.route,
                    viewport=proto.viewport,
                    theme=proto.theme,
                    source=proto.source,
                )
            )
        return out

    if not baseline_available or baseline_violations is None:
        # Without a baseline (e.g., new route), every candidate violation is newly introduced on that surface.
        notes.append(
            "Baseline accessibility scan was unavailable (e.g., newly introduced route); "
            "candidate violations are evaluated directly."
        )
        new_violations = _group_nodes(list(_expand_nodes(cand_list).items()))
        preexisting: list[AccessibilityViolation] = []
        resolved: list[AccessibilityViolation] = []
    else:
        base_list = [v for v in baseline_violations if v.rule_id.lower() not in ignored]
        base_nodes = _expand_nodes(base_list)
        cand_nodes = _expand_nodes(cand_list)
        new_violations = _group_nodes([(k, v) for k, v in cand_nodes.items() if k not in base_nodes])
        preexisting = _group_nodes([(k, v) for k, v in cand_nodes.items() if k in base_nodes])
        resolved = _group_nodes([(k, v) for k, v in base_nodes.items() if k not in cand_nodes])

    new_violations = [
        v.model_copy(update={"blocking": v.impact in block_set}) for v in new_violations
    ]
    preexisting = [
        v.model_copy(update={"blocking": bool(block_preexisting and v.impact in block_set)}) for v in preexisting
    ]

    new_violations.sort(key=lambda v: (IMPACT_ORDER.get(v.impact, 9), v.rule_id, v.route))
    preexisting.sort(key=lambda v: (IMPACT_ORDER.get(v.impact, 9), v.rule_id, v.route))
    resolved.sort(key=lambda v: (IMPACT_ORDER.get(v.impact, 9), v.rule_id, v.route))

    blocking_new = sum(1 for v in new_violations if v.blocking) + sum(1 for v in preexisting if v.blocking)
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
    seen_blocking_fps: set[str] = set()
    legacy_blocking_extra = 0
    kb_pass = 0
    kb_fail = 0
    notes: list[str] = []
    all_complete = True
    engines: set[str] = set()

    for d in diff_list:
        if not d.scan_complete:
            all_complete = False
        engines.add(d.scanner_engine)
        diff_marked_blocking = 0
        for v in d.new_violations:
            existing = seen_new.get(v.fingerprint)
            merged_v = v if existing is None or (v.blocking and not existing.blocking) else existing
            seen_new[v.fingerprint] = merged_v
            if v.blocking:
                seen_blocking_fps.add(v.fingerprint)
                diff_marked_blocking += 1
        for v in d.preexisting_violations:
            existing = seen_pre.get(v.fingerprint)
            merged_v = v if existing is None or (v.blocking and not existing.blocking) else existing
            seen_pre[v.fingerprint] = merged_v
            if v.blocking:
                seen_blocking_fps.add(v.fingerprint)
                diff_marked_blocking += 1
        for v in d.resolved_violations:
            seen_res[v.fingerprint] = v
        # Preserve blocking counts from manually constructed diffs that did not flag violations individually.
        non_kb_blocking = max(0, d.blocking_new_violations - d.keyboard_checks_failed)
        if non_kb_blocking > 0 and diff_marked_blocking == 0:
            legacy_blocking_extra += non_kb_blocking
        kb_pass += d.keyboard_checks_passed
        kb_fail += d.keyboard_checks_failed
        for n in d.notes:
            if n not in notes:
                notes.append(n)

    blocking = len(seen_blocking_fps) + legacy_blocking_extra + kb_fail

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
