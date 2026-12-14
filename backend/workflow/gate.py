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
from urllib.parse import quote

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
    visual_verification: Any = None,
    visual_policy_mode: str = "advisory",
    current_base_sha: str | None = None,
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

    # ------------------------------------------------------------------
    # Typed Visual Verification integration (off | advisory | enforce)
    # ------------------------------------------------------------------
    vis_mode = str(getattr(visual_policy_mode, "value", visual_policy_mode) or "advisory").strip().lower()
    if vis_mode not in ("off", "advisory", "enforce"):
        vis_mode = "advisory"
    if vis_mode != "off" and visual_verification is not None:
        v_status = str(
            getattr(_get(visual_verification, "status", ""), "value", _get(visual_verification, "status", ""))
            or ""
        ).strip().upper()
        v_rev = _get(visual_verification, "revision", None)
        v_head = str(_get(v_rev, "head_sha", "") or _get(visual_verification, "head_sha", "") or "").strip()
        # Compare the recorded target-branch tip SHA (base_sha / target_base_sha) against the live target tip.
        # Keep effective_baseline_sha strictly for capture provenance and approval matching.
        v_target_base = str(
            _get(v_rev, "base_sha", "")
            or _get(visual_verification, "target_base_sha", "")
            or _get(visual_verification, "baseline_sha", "")
            or ""
        ).strip()
        v_cov = _get(visual_verification, "coverage", None)
        v_mandatory_complete = (
            bool(getattr(v_cov, "mandatory_complete"))
            if (v_cov is not None and hasattr(v_cov, "mandatory_complete"))
            else (
                not bool(_get(v_cov, "incomplete_file_list", False))
                and not bool(_get(v_cov, "budget_exceeded", False))
                and not bool(_get(v_cov, "provider_unavailable", False))
                and not bool(_get(v_cov, "missing_reasons", []))
                and int(_get(v_cov, "required_completed", 0) or 0) >= int(_get(v_cov, "required_planned", 0) or 0)
            )
            if v_cov is not None
            else (v_status in ("PASSED", "PASSED_WITH_CHANGES", "NOT_APPLICABLE"))
        )
        v_approved = (
            bool(visual_verification.has_valid_approval())
            if hasattr(visual_verification, "has_valid_approval")
            else bool(_get(visual_verification, "approved", False))
        )
        v_blocking_findings = (
            list(visual_verification.blocking_findings)
            if hasattr(visual_verification, "blocking_findings")
            else [f for f in (_get(visual_verification, "findings", []) or []) if _get(f, "blocking", False)]
        )
        v_report_policy = str(
            getattr(_get(visual_verification, "policy_mode", ""), "value", _get(visual_verification, "policy_mode", ""))
            or ""
        ).strip().lower()
        v_plan = _get(visual_verification, "plan", None)
        v_surface_cov = _get(v_cov, "surface_coverage", None) if v_cov is not None else None
        v_surface_status = str(_get(v_surface_cov, "status", "") if v_surface_cov is not None else "").strip().lower()
        v_verified_non_ui = (
            v_report_policy != "off"
            and v_surface_status != "disabled_policy_off"
            and (
                bool(_get(v_plan, "skipped_non_ui", False))
                if v_plan is not None
                else (v_surface_status == "skipped_non_ui" or bool(_get(visual_verification, "verified_non_ui", False)))
            )
        )

        # Head or target-branch base SHA drift invalidates visual evidence (including NOT_APPLICABLE reports).
        v_stale = (
            v_status == "STALE"
            or (bool(v_head) and v_head.lower() != str(head_sha).lower())
            or (bool(current_base_sha) and bool(v_target_base) and v_target_base.lower() != str(current_base_sha).lower())
        )

        if vis_mode == "advisory":
            # Advisory mode preserves non-blocking design-review behavior and surfaces warnings only.
            if v_stale:
                warnings.append("visual_verification_stale")
            elif v_status == "NOT_APPLICABLE":
                pass
            elif v_status == "FAILED":
                warnings.append(f"visual_verification_failed ({len(v_blocking_findings)} finding(s))")
            elif v_status == "INCOMPLETE" or not v_mandatory_complete:
                warnings.append("visual_verification_incomplete")
            elif v_status == "APPROVAL_REQUIRED" and not v_approved:
                warnings.append("visual_changes_pending_human_review")
        elif vis_mode == "enforce":
            # Enforce mode fails closed on stale, unverified NOT_APPLICABLE, failed, incomplete, or unapproved evidence.
            if v_stale:
                stale = True
                blockers.append(GateBlocker(
                    code="visual_evidence_stale",
                    text="visual verification evidence is stale for the current head/base revision",
                    evidence_ids=[x for x in (v_head, v_target_base) if x],
                ))
            elif v_status == "NOT_APPLICABLE":
                if not v_verified_non_ui:
                    verification_incomplete = True
                    if "visual_verification_missing" not in incomplete:
                        incomplete.append("visual_verification_missing")
                    blockers.append(GateBlocker(
                        code="visual_verification_missing",
                        text="visual verification was disabled (mode: off) and did not verify this PR as non-UI",
                    ))
            elif v_status == "PENDING":
                waiting_ci = True
                blockers.append(GateBlocker(
                    code="visual_verification_pending",
                    text="required visual verification is still running",
                ))
            elif v_status == "FAILED" or v_blocking_findings:
                hard_blocked = True
                blockers.append(GateBlocker(
                    code="visual_regression",
                    text=f"confirmed visual/functional/accessibility regression ({len(v_blocking_findings)} blocking)",
                    evidence_ids=[str(_get(f, "finding_id", "") or _get(f, "title", "")) for f in v_blocking_findings[:6]],
                ))
            elif v_status == "INCOMPLETE" or not v_mandatory_complete:
                verification_incomplete = True
                if "visual_verification_incomplete" not in incomplete:
                    incomplete.append("visual_verification_incomplete")
                blockers.append(GateBlocker(
                    code="visual_verification_incomplete",
                    text="mandatory visual verification coverage is incomplete",
                ))
            elif v_status == "APPROVAL_REQUIRED" and not v_approved:
                human_required = True
                blockers.append(GateBlocker(
                    code="visual_approval_required",
                    text="visual changes require authorized human approval bound to current head and evidence digest",
                ))
    elif vis_mode == "enforce" and visual_verification is None:
        # Enforce mode with missing visual evidence fails closed!
        verification_incomplete = True
        if "visual_verification_missing" not in incomplete:
            incomplete.append("visual_verification_missing")
        blockers.append(GateBlocker(
            code="visual_verification_missing",
            text="required visual verification evidence is missing in enforce mode",
        ))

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
    required_approvals: int | None = None,
    required_threads_resolved: bool = False,
    unknown_confidence_blockers: int = 0,
    verification_evidence_ok: bool | None = None,
    risk_band: str = "normal",
    external_collection_complete: bool | None = None,
    sandbox_verification_passed: bool = False,
    visual_verification: Any = None,
    visual_policy_mode: str = "advisory",
    current_base_sha: str | None = None,
) -> GateDecision:
    """Evaluate the gate from live ``MergeSignals`` (dict or model).

    Mapping (all fail closed):

    * critical open findings and failing ``mode: error`` custom checks are
      critical blockers; other open major findings are soft blockers.
    * ``collection_complete`` = PR Agent's own review is recorded for this
      head (``review_complete``) and, when supplied, external review
      collection is complete (``external_collection_complete``).
    * verification = ``full`` when sandbox verification passed (or signals
      explicitly record ``full``) with no failing/pending checks; ``targeted``
      when at least one external check succeeded on head and none are failing
      or pending; otherwise ``none``.
    * High/critical risk bands require ``full`` verification — targeted-only
      verification fails closed to ``VERIFICATION_INCOMPLETE``.
    """
    open_blockers: list[dict[str, str]] = []
    advisory_warnings: list[str] = []
    inferred_unknown_conf = 0
    for f in _get(signals, "open_findings", []) or []:
        sev = str(_get(f, "severity", "") or "").lower()
        if sev in ("critical", "major", "high", "blocker"):
            open_blockers.append({
                "name": str(_get(f, "title", "") or _get(f, "fingerprint", "") or "finding"),
                "severity": "critical" if sev in ("critical", "blocker") else "major",
            })
            if bool(_get(f, "confidence_unknown", False)) or (
                isinstance(f, dict) and "confidence" in f and f["confidence"] is None
            ):
                inferred_unknown_conf += 1
    for c in _get(signals, "custom_check_failures", []) or []:
        check_label = f"custom check: {_get(c, 'name', 'check')}"
        if str(_get(c, "mode", "") or "").strip().lower() == "error":
            open_blockers.append({
                "name": check_label,
                "severity": "critical",
            })
        else:
            advisory_warnings.append(check_label)
    for m in _get(signals, "blocking_memory_violations", []) or []:
        open_blockers.append({"name": str(_get(m, "text", "") or "memory rule"), "severity": "critical"})

    failing = list(_get(signals, "failing_checks", []) or [])
    pending = list(_get(signals, "pending_checks", []) or [])
    passed = int(_get(signals, "passed_checks", 0) or 0)
    incomplete = list(_get(signals, "incomplete_signals", []) or [])

    explicit_level = str(_get(signals, "verification_level", "") or "").strip().lower()
    if not failing and not pending and (sandbox_verification_passed or explicit_level == "full"):
        verification = "full"
    elif passed > 0 and not failing and not pending:
        verification = "targeted"
    else:
        verification = "none"

    band = str(risk_band or "normal").strip().lower()
    evidence_ok = True if verification_evidence_ok is None else bool(verification_evidence_ok)
    if band in ("high", "critical") and verification != "full":
        evidence_ok = False
        if "full_verification_required_for_high_risk" not in incomplete:
            incomplete.append("full_verification_required_for_high_risk")

    collection_ok = bool(review_complete) and (
        True if external_collection_complete is None else bool(external_collection_complete)
    )
    total_unknown_conf = max(int(unknown_confidence_blockers or 0), inferred_unknown_conf)

    resolved_required_approvals = (
        max(0, int(required_approvals))
        if required_approvals is not None
        else (1 if require_approval else 0)
    )
    decision = evaluate_gate(
        head_sha=head_sha,
        current_head_sha=current_head_sha,
        failing_checks=failing,
        pending_checks=pending,
        open_blockers=open_blockers,
        approvals_on_head=int(_get(signals, "head_approvals", 0) or 0),
        required_approvals=resolved_required_approvals,
        changes_requested=int(_get(signals, "changes_requested", 0) or 0),
        unresolved_threads=int(_get(signals, "unresolved_threads", 0) or 0),
        required_threads_resolved=bool(required_threads_resolved),
        safety_flagged=bool(_get(signals, "safety_flagged", False)),
        safety_approved=bool(_get(signals, "safety_human_approved", False)),
        incomplete_signals=incomplete,
        manifest_complete=manifest_complete,
        collection_complete=collection_ok,
        verification_level=verification,
        verification_evidence_ok=evidence_ok,
        has_conflicts=bool(_get(signals, "has_conflicts", False)),
        unknown_confidence_blockers=total_unknown_conf,
        visual_verification=visual_verification,
        visual_policy_mode=visual_policy_mode,
        current_base_sha=current_base_sha or (_get(signals, "base_sha", None) or None),
    )
    if advisory_warnings:
        decision.warnings.extend(advisory_warnings)
    return decision


# ---------------------------------------------------------------------------
# Branch Protection & Ruleset Enforcement Assistant
# ---------------------------------------------------------------------------

_GITHUB_API = "https://api.github.com"

try:
    from merge.publisher import (
        CHECK_RUN_NAME as _PUBLISHER_CHECK_RUN_NAME,
        STATUS_CONTEXT as _PUBLISHER_STATUS_CONTEXT,
    )
except ImportError:
    try:
        from backend.merge.publisher import (  # type: ignore[no-redef]
            CHECK_RUN_NAME as _PUBLISHER_CHECK_RUN_NAME,
            STATUS_CONTEXT as _PUBLISHER_STATUS_CONTEXT,
        )
    except ImportError:
        _PUBLISHER_CHECK_RUN_NAME = "PR Agent · Merge readiness"
        _PUBLISHER_STATUS_CONTEXT = "pr-agent/merge-readiness"

DEFAULT_CHECK_RUN_NAME = _PUBLISHER_CHECK_RUN_NAME
DEFAULT_STATUS_CONTEXT = _PUBLISHER_STATUS_CONTEXT


def default_required_check_name(publication_type: str = "app") -> str:
    """Return the GitHub check/status identity actually emitted by the publisher."""
    kind = str(publication_type or "app").strip().lower()
    if kind in ("pat", "status", "commit_status"):
        return DEFAULT_STATUS_CONTEXT
    return DEFAULT_CHECK_RUN_NAME


class BranchProtectionAudit(BaseModel):
    repo: str
    branch: str
    required_check_name: str = DEFAULT_CHECK_RUN_NAME
    checked: bool = False
    inspection_complete: bool = False
    classic_protection_status: str = "unknown"  # enabled | disabled | unknown
    rulesets_status: str = "unknown"  # enforced | none | unknown
    branch_protection_enabled: bool = False
    ruleset_enforced: bool = False
    check_required: bool = False
    allows_admin_bypass: bool = True
    required_approvals: int = 0
    require_conversation_resolution: bool = False
    enforcement_active: bool = False
    missing_requirements: list[str] = Field(default_factory=list)
    recommended_actions: list[str] = Field(default_factory=list)
    error: str | None = None


def _gh_headers(token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _extract_protection_contexts(rsc: dict[str, Any]) -> set[str]:
    contexts: set[str] = set()
    for c in rsc.get("contexts") or []:
        if isinstance(c, str) and c.strip():
            contexts.add(c.strip())
    for item in rsc.get("checks") or []:
        if isinstance(item, dict) and item.get("context"):
            contexts.add(str(item["context"]).strip())
    return contexts


async def inspect_branch_protection_enforcement(
    http: Any,
    repo: str,
    branch: str,
    *,
    required_check_name: str | None = None,
    publication_type: str = "app",
    token: str | None = None,
) -> BranchProtectionAudit:
    """Audit whether GitHub actually enforces ``required_check_name`` on ``branch``.

    Queries both classic branch protection (``/branches/{branch}/protection``)
    and repository rulesets (``/rules/branches/{branch}``). Handles 404/403
    and transport errors honestly: ``enforcement_active`` is NEVER True unless
    GitHub confirms branch protection or an active ruleset requires the check.
    """
    check_name = (
        str(required_check_name).strip()
        if required_check_name is not None and str(required_check_name).strip()
        else default_required_check_name(publication_type)
    )
    headers = _gh_headers(token)
    branch_enc = quote(str(branch), safe="")
    prot_url = f"{_GITHUB_API}/repos/{repo}/branches/{branch_enc}/protection"
    rules_url = f"{_GITHUB_API}/repos/{repo}/rules/branches/{branch_enc}"

    prot_checked = False
    rules_checked = False
    branch_protection_enabled = False
    ruleset_enforced = False
    check_required = False
    allows_admin_bypass = True
    required_approvals = 0
    require_conversation_resolution = False
    errors: list[str] = []

    # 1. Classic branch protection
    try:
        prot_resp = await http.get(prot_url, headers=headers)
        code = getattr(prot_resp, "status_code", 0)
        if code == 200:
            prot_checked = True
            branch_protection_enabled = True
            data = prot_resp.json()
            if isinstance(data, dict):
                rsc = data.get("required_status_checks")
                if isinstance(rsc, dict):
                    if check_name in _extract_protection_contexts(rsc):
                        check_required = True
                enforce_admins = data.get("enforce_admins")
                if isinstance(enforce_admins, dict) and enforce_admins.get("enabled") is True:
                    allows_admin_bypass = False
                reviews = data.get("required_pull_request_reviews")
                if isinstance(reviews, dict):
                    cnt = reviews.get("required_approving_review_count")
                    if isinstance(cnt, int) and not isinstance(cnt, bool):
                        required_approvals = max(required_approvals, cnt)
                conv = data.get("required_conversation_resolution")
                if isinstance(conv, dict) and conv.get("enabled") is True:
                    require_conversation_resolution = True
        elif code == 404:
            prot_checked = True
            branch_protection_enabled = False
        elif code in (401, 403):
            errors.append(
                f"branch protection inspection forbidden (HTTP {code}); cannot verify enforcement"
            )
        else:
            errors.append(f"branch protection inspection failed (HTTP {code})")
    except Exception as exc:
        errors.append(f"branch protection request error ({type(exc).__name__})")

    # 2. Repository rulesets targeting this branch
    try:
        rules_resp = await http.get(rules_url, headers=headers)
        code = getattr(rules_resp, "status_code", 0)
        if code == 200:
            rules_checked = True
            rules_data = rules_resp.json()
            if isinstance(rules_data, list) and rules_data:
                ruleset_enforced = True
                for rule in rules_data:
                    if not isinstance(rule, dict):
                        continue
                    rtype = str(rule.get("type") or "").strip().lower()
                    params = rule.get("parameters") if isinstance(rule.get("parameters"), dict) else {}
                    if rtype == "required_status_checks":
                        for item in params.get("required_status_checks") or []:
                            if isinstance(item, dict) and str(item.get("context") or "").strip() == check_name:
                                check_required = True
                    elif rtype == "pull_request":
                        cnt = params.get("required_approving_review_count")
                        if isinstance(cnt, int) and not isinstance(cnt, bool):
                            required_approvals = max(required_approvals, cnt)
                        if params.get("required_review_thread_resolution") is True:
                            require_conversation_resolution = True
        elif code == 404:
            rules_checked = True
        elif code in (401, 403):
            errors.append(
                f"branch rulesets inspection forbidden (HTTP {code}); cannot verify ruleset enforcement"
            )
        else:
            errors.append(f"branch rulesets inspection failed (HTTP {code})")
    except Exception as exc:
        errors.append(f"branch rulesets request error ({type(exc).__name__})")

    checked = prot_checked or rules_checked
    inspection_complete = bool(prot_checked and rules_checked)
    classic_protection_status = (
        "unknown" if not prot_checked else ("enabled" if branch_protection_enabled else "disabled")
    )
    rulesets_status = (
        "unknown" if not rules_checked else ("enforced" if ruleset_enforced else "none")
    )
    enforcement_active = bool(
        checked and (branch_protection_enabled or ruleset_enforced) and check_required
    )

    missing_requirements: list[str] = []
    recommended_actions: list[str] = []

    if not checked:
        missing_requirements.append("unable_to_inspect_branch_protection")
        recommended_actions.append(
            "Grant repository administration:read permissions so Helios can audit branch protection and rulesets."
        )
    else:
        if not prot_checked:
            missing_requirements.append("classic_branch_protection_unknown")
            recommended_actions.append(
                "Grant repository administration:read permissions to inspect classic branch protection."
            )
        if not rules_checked:
            missing_requirements.append("branch_rulesets_unknown")
            recommended_actions.append(
                "Grant repository permissions to inspect branch rulesets."
            )
        if inspection_complete and not (branch_protection_enabled or ruleset_enforced):
            missing_requirements.append("branch_protection_disabled")
            recommended_actions.append(
                f"Enable branch protection or a repository ruleset targeting '{branch}'."
            )
        if inspection_complete and not check_required:
            missing_requirements.append(f"required_check_missing:{check_name}")
            recommended_actions.append(
                f"Require status check '{check_name}' before merging into '{branch}'."
            )
        if prot_checked and allows_admin_bypass:
            missing_requirements.append("admin_bypass_allowed")
            recommended_actions.append(
                "Enable 'Do not allow bypassing the above settings' (enforce_admins) to block admin bypass."
            )
        if inspection_complete and required_approvals < 1:
            missing_requirements.append("required_approvals_missing")
            recommended_actions.append(
                "Require at least 1 approving pull request review on the target branch."
            )
        if inspection_complete and not require_conversation_resolution:
            missing_requirements.append("conversation_resolution_not_required")
            recommended_actions.append(
                "Enable 'Require conversation resolution before merging'."
            )

    return BranchProtectionAudit(
        repo=repo,
        branch=branch,
        required_check_name=check_name,
        checked=checked,
        inspection_complete=inspection_complete,
        classic_protection_status=classic_protection_status,
        rulesets_status=rulesets_status,
        branch_protection_enabled=branch_protection_enabled,
        ruleset_enforced=ruleset_enforced,
        check_required=check_required,
        allows_admin_bypass=allows_admin_bypass,
        required_approvals=required_approvals,
        require_conversation_resolution=require_conversation_resolution,
        enforcement_active=enforcement_active,
        missing_requirements=missing_requirements,
        recommended_actions=recommended_actions,
        error="; ".join(errors) if errors else None,
    )


def _extract_existing_checks(data: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Extract existing required checks preserving each check's ``app_id``.

    Returns ``None`` if the payload schema is unusable. Checks whose GET
    ``app_id`` is ``null`` (any source) are mapped to ``app_id: -1`` so a
    subsequent PATCH preserves any-source policy instead of pinning to one app.
    """
    raw_checks = data.get("checks")
    raw_contexts = data.get("contexts")
    if raw_checks is not None and not isinstance(raw_checks, list):
        return None
    if raw_contexts is not None and not isinstance(raw_contexts, list):
        return None

    checks: list[dict[str, Any]] = []
    seen_contexts: set[str] = set()
    for item in raw_checks or []:
        if not isinstance(item, dict):
            return None
        ctx = str(item.get("context") or "").strip()
        if not ctx:
            continue
        raw_app_id = item.get("app_id")
        if isinstance(raw_app_id, int) and not isinstance(raw_app_id, bool):
            app_id = raw_app_id
        else:
            app_id = -1
        if ctx not in seen_contexts:
            checks.append({"context": ctx, "app_id": app_id})
            seen_contexts.add(ctx)

    for ctx_raw in raw_contexts or []:
        if not isinstance(ctx_raw, str):
            return None
        ctx = ctx_raw.strip()
        if ctx and ctx not in seen_contexts:
            checks.append({"context": ctx, "app_id": -1})
            seen_contexts.add(ctx)
    return checks


async def apply_branch_protection_requirement(
    http: Any,
    repo: str,
    branch: str,
    *,
    required_check_name: str | None = None,
    publication_type: str = "app",
    required_check_app_id: int | None = None,
    token: str,
    admin_authorized: bool = False,
) -> dict[str, Any]:
    """Add ``required_check_name`` to classic branch protection required status checks.

    Fail-closed: refuses with ``PermissionError`` unless ``admin_authorized is True``
    (strict boolean check). Aborts without PATCH on any unsuccessful or unusable
    GET response, and sends a ``checks`` list preserving every existing ``app_id``
    (using ``-1`` for any-source checks whose ``app_id`` was ``null``).
    """
    if admin_authorized is not True:
        raise PermissionError(
            "Refusing to modify GitHub branch protection without explicit admin_authorized=True."
        )
    if not token or not str(token).strip():
        raise PermissionError(
            "Refusing to modify GitHub branch protection without a non-empty admin token."
        )

    check_name = (
        str(required_check_name).strip()
        if required_check_name is not None and str(required_check_name).strip()
        else default_required_check_name(publication_type)
    )
    headers = _gh_headers(token)
    branch_enc = quote(str(branch), safe="")
    rsc_url = f"{_GITHUB_API}/repos/{repo}/branches/{branch_enc}/protection/required_status_checks"

    existing_checks: list[dict[str, Any]] = []
    strict = True
    get_resp = await http.get(rsc_url, headers=headers)
    get_code = getattr(get_resp, "status_code", 0)
    if get_code == 200:
        try:
            data = get_resp.json()
        except Exception as exc:
            return {
                "applied": False,
                "repo": repo,
                "branch": branch,
                "required_check_name": check_name,
                "status_code": 200,
                "error": f"Failed to parse required status checks payload ({type(exc).__name__}); aborting update.",
            }
        if not isinstance(data, dict):
            return {
                "applied": False,
                "repo": repo,
                "branch": branch,
                "required_check_name": check_name,
                "status_code": 200,
                "error": "Unusable required status checks payload (expected JSON object); aborting update.",
            }
        extracted = _extract_existing_checks(data)
        if extracted is None:
            return {
                "applied": False,
                "repo": repo,
                "branch": branch,
                "required_check_name": check_name,
                "status_code": 200,
                "error": "Unusable required status checks schema; aborting update.",
            }
        strict = bool(data.get("strict", True))
        existing_checks = extracted
    elif get_code in (401, 403):
        return {
            "applied": False,
            "repo": repo,
            "branch": branch,
            "required_check_name": check_name,
            "status_code": get_code,
            "error": f"Insufficient permissions to read required status checks (HTTP {get_code}).",
        }
    elif get_code == 404:
        return {
            "applied": False,
            "repo": repo,
            "branch": branch,
            "required_check_name": check_name,
            "status_code": 404,
            "error": (
                f"Branch protection / required status checks not enabled on '{branch}'; "
                "enable base branch protection first."
            ),
        }
    else:
        return {
            "applied": False,
            "repo": repo,
            "branch": branch,
            "required_check_name": check_name,
            "status_code": get_code,
            "error": (
                f"Failed to read existing required status checks (HTTP {get_code}); "
                "aborting update to preserve existing settings."
            ),
        }

    checks = [dict(c) for c in existing_checks]
    if check_name not in {c["context"] for c in checks}:
        new_app_id = (
            required_check_app_id
            if isinstance(required_check_app_id, int) and not isinstance(required_check_app_id, bool)
            else -1
        )
        checks.append({"context": check_name, "app_id": new_app_id})
    contexts = [c["context"] for c in checks]

    patch_resp = await http.patch(
        rsc_url,
        headers=headers,
        json={"strict": strict, "checks": checks},
    )
    patch_code = getattr(patch_resp, "status_code", 0)
    if patch_code in (200, 201):
        return {
            "applied": True,
            "repo": repo,
            "branch": branch,
            "required_check_name": check_name,
            "checks": checks,
            "contexts": contexts,
            "strict": strict,
            "status_code": patch_code,
        }
    return {
        "applied": False,
        "repo": repo,
        "branch": branch,
        "required_check_name": check_name,
        "status_code": patch_code,
        "error": f"GitHub refused required status check update (HTTP {patch_code}).",
    }
