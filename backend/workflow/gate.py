"""Deterministic merge gate (standalone, stdlib + pydantic only).

Pure, fail-closed precedence — a numeric *score* is deliberately NOT an
input to this gate (contrast the legacy publisher, where ``passes_gate``
combines score with blockers); a high score can never override a blocker,
and unknown/incomplete required signals can never yield MERGE_READY.

Precedence (first match wins; all detected blockers are still listed):

    STALE                    head_sha != current_head_sha (work is for an old head)
    > BLOCKED                merge conflicts, failing checks, critical open
                             blockers, changes requested, unknown-confidence
                             blockers
    > WAITING_FOR_CI         pending checks
    > WAITING_FOR_REVIEW     collection incomplete, approvals below required,
                             or unresolved threads when resolution is required
    > VERIFICATION_INCOMPLETE  incomplete signals, incomplete manifest,
                             verification level "none", or bad evidence
    > HUMAN_APPROVAL_REQUIRED  safety flagged and not safety-approved
                             (when no hard blocker above already fired)
    > NOT_READY              remaining soft issues (non-critical open
                             blockers, unresolved threads not required-resolved)
    > MERGE_READY
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class GateStatus(str, Enum):
    MERGE_READY = "MERGE_READY"
    NOT_READY = "NOT_READY"
    BLOCKED = "BLOCKED"
    WAITING_FOR_CI = "WAITING_FOR_CI"
    WAITING_FOR_REVIEW = "WAITING_FOR_REVIEW"
    VERIFICATION_INCOMPLETE = "VERIFICATION_INCOMPLETE"
    HUMAN_APPROVAL_REQUIRED = "HUMAN_APPROVAL_REQUIRED"
    STALE = "STALE"


class GateBlocker(BaseModel):
    code: str
    text: str
    evidence_ids: list[str] = Field(default_factory=list)


class GateDecision(BaseModel):
    status: GateStatus
    blockers: list[GateBlocker] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    head_sha: str
    policy_version: str = "gate-v1"
    incomplete: list[str] = Field(default_factory=list)
    computed_at: str = Field(default_factory=_now_iso)


_CRITICAL_SEVERITIES = frozenset({"critical", "blocker"})


def _name(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        for key in ("name", "title", "code", "id", "context"):
            if item.get(key):
                return str(item[key])
        return str(item)
    for attr in ("name", "title", "code"):
        val = getattr(item, attr, None)
        if val and not callable(val):
            return str(val)
    return str(item)


def _severity(item: Any) -> str:
    if isinstance(item, dict):
        raw = item.get("severity") or item.get("kind") or ""
    else:
        raw = getattr(item, "severity", None) or getattr(item, "kind", None) or ""
    return str(raw).strip().lower()


def evaluate_gate(
    *,
    head_sha: str,
    current_head_sha: str | None = None,
    failing_checks: Any = (),
    pending_checks: Any = (),
    open_blockers: Any = (),
    approvals_on_head: int = 0,
    required_approvals: int = 0,
    changes_requested: int = 0,
    unresolved_threads: int = 0,
    required_threads_resolved: bool = False,
    safety_flagged: bool = False,
    safety_approved: bool = False,
    incomplete_signals: Any = (),
    manifest_complete: bool = True,
    collection_complete: bool = True,
    verification_level: str | None = None,
    verification_evidence_ok: bool = True,
    has_conflicts: bool = False,
    unknown_confidence_blockers: int = 0,
) -> GateDecision:
    """Evaluate the merge gate for ``head_sha``. Pure and fail-closed.

    ``verification_level=None`` means the caller did not specify whether
    verification ran — that is UNKNOWN evidence and fails closed to
    VERIFICATION_INCOMPLETE. An explicit ``"none"`` (verification required
    but none performed) likewise yields VERIFICATION_INCOMPLETE; only
    ``"full"`` / ``"targeted"`` count as satisfied levels. Unknown required
    signals (``incomplete_signals``) can never yield MERGE_READY.
    Any ``verification_level`` outside the allowlist {full, targeted, none}
    (including "unknown", "" or garbage) is incomplete/unknown.
    """
    failing = [_name(c) for c in (failing_checks or ())]
    pending = [_name(c) for c in (pending_checks or ())]
    blockers_in = list(open_blockers or ())
    incomplete_in = [_name(s) for s in (incomplete_signals or ())]

    blockers: list[GateBlocker] = []
    warnings: list[str] = []
    incomplete: list[str] = list(incomplete_in)

    stale = current_head_sha is not None and str(current_head_sha) != str(head_sha)
    if stale:
        blockers.append(GateBlocker(
            code="stale_head",
            text=f"gate evaluated for {head_sha} but current head is {current_head_sha}",
            evidence_ids=[str(head_sha), str(current_head_sha)],
        ))

    critical_blockers = [_name(b) for b in blockers_in if _severity(b) in _CRITICAL_SEVERITIES]
    soft_blockers = [_name(b) for b in blockers_in if _severity(b) not in _CRITICAL_SEVERITIES]

    hard_blocked = False
    if has_conflicts:
        hard_blocked = True
        blockers.append(GateBlocker(code="merge_conflicts", text="PR has merge conflicts"))
    if failing:
        hard_blocked = True
        blockers.append(GateBlocker(
            code="failing_checks", text=f"{len(failing)} failing check(s)", evidence_ids=failing,
        ))
    if critical_blockers:
        hard_blocked = True
        blockers.append(GateBlocker(
            code="critical_blocker", text=f"{len(critical_blockers)} critical open blocker(s)",
            evidence_ids=critical_blockers,
        ))
    if changes_requested and int(changes_requested) > 0:
        hard_blocked = True
        blockers.append(GateBlocker(
            code="changes_requested", text=f"{int(changes_requested)} reviewer(s) requested changes",
        ))
    if unknown_confidence_blockers and int(unknown_confidence_blockers) > 0:
        hard_blocked = True
        blockers.append(GateBlocker(
            code="unknown_confidence_blocker",
            text=f"{int(unknown_confidence_blockers)} blocker(s) with unknown confidence",
        ))

    waiting_ci = bool(pending)
    if waiting_ci:
        blockers.append(GateBlocker(
            code="pending_checks", text=f"{len(pending)} pending check(s)", evidence_ids=pending,
        ))

    approvals_short = int(required_approvals or 0) > 0 and int(approvals_on_head or 0) < int(required_approvals)
    threads_required_unresolved = bool(required_threads_resolved) and int(unresolved_threads or 0) > 0
    waiting_review = (not collection_complete) or approvals_short or threads_required_unresolved
    if not collection_complete:
        blockers.append(GateBlocker(code="collection_incomplete", text="external review collection incomplete"))
        if "collection_incomplete" not in incomplete:
            incomplete.append("collection_incomplete")
    if approvals_short:
        blockers.append(GateBlocker(
            code="insufficient_approvals",
            text=f"{int(approvals_on_head or 0)}/{int(required_approvals)} required approvals on head",
        ))
    if threads_required_unresolved:
        blockers.append(GateBlocker(
            code="unresolved_required_threads",
            text=f"{int(unresolved_threads)} unresolved thread(s) must be resolved",
        ))

    verification_incomplete = bool(incomplete_in) or (not manifest_complete)
    if not manifest_complete and "manifest_incomplete" not in incomplete:
        incomplete.append("manifest_incomplete")
        blockers.append(GateBlocker(code="manifest_incomplete", text="manifest is incomplete"))
    if verification_level is None:
        # Caller did not say whether verification ran: unknown evidence
        # fails closed (a bare evaluate_gate(head_sha=...) can never be
        # MERGE_READY on defaults alone).
        verification_incomplete = True
        if "verification_level_unknown" not in incomplete:
            incomplete.append("verification_level_unknown")
        blockers.append(GateBlocker(
            code="verification_unknown",
            text="verification level unknown (caller did not specify)",
        ))
    elif str(verification_level).strip().lower() == "none":
        verification_incomplete = True
        incomplete.append("verification_level_none")
        blockers.append(GateBlocker(
            code="verification_missing", text="required verification level is 'none' (not performed)",
        ))
    elif str(verification_level).strip().lower() not in ("full", "targeted"):
        # Allowlist: any other string ("unknown", "", garbage, ...) is
        # unrecognized evidence and fails closed as unknown.
        verification_incomplete = True
        if "verification_level_unknown" not in incomplete:
            incomplete.append("verification_level_unknown")
        blockers.append(GateBlocker(
            code="verification_unknown",
            text=f"unrecognized verification level: {verification_level!r}",
        ))
    if not verification_evidence_ok:
        verification_incomplete = True
        incomplete.append("verification_evidence_not_ok")
        blockers.append(GateBlocker(
            code="verification_evidence", text="verification evidence is missing or not ok",
        ))
    if incomplete_in:
        blockers.append(GateBlocker(
            code="incomplete_signal", text=f"{len(incomplete_in)} incomplete signal(s)",
            evidence_ids=incomplete_in,
        ))

    human_required = bool(safety_flagged) and not safety_approved
    if human_required:
        blockers.append(GateBlocker(
            code="safety_unapproved", text="safety-flagged change requires human approval",
        ))
    elif safety_flagged and safety_approved:
        warnings.append("safety_flagged_but_approved")

    soft_issues = bool(soft_blockers) or (int(unresolved_threads or 0) > 0 and not required_threads_resolved)
    if soft_blockers:
        blockers.append(GateBlocker(
            code="open_blocker", text=f"{len(soft_blockers)} open blocker(s)", evidence_ids=soft_blockers,
        ))
    if int(unresolved_threads or 0) > 0 and not required_threads_resolved:
        blockers.append(GateBlocker(
            code="unresolved_threads",
            text=f"{int(unresolved_threads)} unresolved thread(s) (resolution not required)",
        ))

    if stale:
        status = GateStatus.STALE
    elif hard_blocked:
        status = GateStatus.BLOCKED
    elif waiting_ci:
        status = GateStatus.WAITING_FOR_CI
    elif waiting_review:
        status = GateStatus.WAITING_FOR_REVIEW
    elif verification_incomplete:
        status = GateStatus.VERIFICATION_INCOMPLETE
    elif human_required:
        status = GateStatus.HUMAN_APPROVAL_REQUIRED
    elif soft_issues:
        status = GateStatus.NOT_READY
    else:
        status = GateStatus.MERGE_READY

    return GateDecision(
        status=status,
        blockers=blockers,
        warnings=warnings,
        head_sha=str(head_sha),
        incomplete=incomplete,
    )


# ---------------------------------------------------------------------------
# Live-signal adapter + opt-in enforcement
# ---------------------------------------------------------------------------

GATE_MODES = ("shadow", "enforce")


def gate_mode(repo_value: Any = None) -> str:
    """Resolve the gate mode: repo config ``workflow_gate`` > ``HELIOS_GATE_MODE`` > ``shadow``.

    ``enforce`` makes the published readiness conclusion require
    ``MERGE_READY`` *in addition to* the legacy score gate — enforcement can
    only make the published result stricter, never looser.
    """
    import os

    for raw in (repo_value, os.environ.get("HELIOS_GATE_MODE")):
        value = "" if raw is None else str(raw).strip().lower()
        if value and value not in GATE_MODES:
            raise ValueError("workflow gate mode must be shadow or enforce")
        if value in GATE_MODES:
            return value
    return "shadow"


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def gate_from_merge_signals(
    signals: Any,
    *,
    head_sha: str,
    current_head_sha: str | None = None,
    manifest_complete: bool,
    review_complete: bool,
    require_approval: bool = False,
) -> GateDecision:
    """Evaluate the gate from live ``MergeSignals`` (dict or model).

    Mapping (all fail closed):

    * critical open findings and failing ``mode: error`` custom checks are
      critical blockers; other open major findings are soft blockers.
    * ``collection_complete`` = PR Agent's own review is recorded for this
      head (``review_complete``); external reviewers are not required.
    * verification = ``targeted`` only when at least one external check
      succeeded on head and none are failing or pending; otherwise ``none``.
    """
    open_blockers: list[dict[str, str]] = []
    for f in _get(signals, "open_findings", []) or []:
        sev = str(_get(f, "severity", "") or "").lower()
        if sev in ("critical", "major"):
            open_blockers.append({
                "name": str(_get(f, "title", "") or _get(f, "fingerprint", "") or "finding"),
                "severity": "critical" if sev == "critical" else "major",
            })
    for c in _get(signals, "custom_check_failures", []) or []:
        open_blockers.append({
            "name": f"custom check: {_get(c, 'name', 'check')}",
            "severity": "critical" if str(_get(c, "mode", "")) == "error" else "minor",
        })
    for m in _get(signals, "blocking_memory_violations", []) or []:
        open_blockers.append({"name": str(_get(m, "text", "") or "memory rule"), "severity": "critical"})
    failing = list(_get(signals, "failing_checks", []) or [])
    pending = list(_get(signals, "pending_checks", []) or [])
    passed = int(_get(signals, "passed_checks", 0) or 0)
    verification = "targeted" if passed > 0 and not failing and not pending else "none"
    return evaluate_gate(
        head_sha=head_sha,
        current_head_sha=current_head_sha,
        failing_checks=failing,
        pending_checks=pending,
        open_blockers=open_blockers,
        approvals_on_head=int(_get(signals, "head_approvals", 0) or 0),
        required_approvals=1 if require_approval else 0,
        changes_requested=int(_get(signals, "changes_requested", 0) or 0),
        unresolved_threads=int(_get(signals, "unresolved_threads", 0) or 0),
        safety_flagged=bool(_get(signals, "safety_flagged", False)),
        safety_approved=bool(_get(signals, "safety_human_approved", False)),
        incomplete_signals=list(_get(signals, "incomplete_signals", []) or []),
        manifest_complete=manifest_complete,
        collection_complete=review_complete,
        verification_level=verification,
        has_conflicts=bool(_get(signals, "has_conflicts", False)),
    )
