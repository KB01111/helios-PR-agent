"""Taskmaster / TaskGraph integrated Visual Verification Engine pipeline (P0/P1).

Orchestrates the full end-to-end visual verification flow inside the existing
Helios ``TaskGraph`` DAG without introducing a competing orchestration system:

Task types (wired into ``workflow.orchestrator.TaskGraph``):
  1. ``visual_impact_analysis``
  2. ``visual_verification_plan``
  3. ``baseline_ui_execution``       (concurrent with candidate when permitted)
  4. ``candidate_ui_execution``
  5. ``ui_functional_tests``
  6. ``visual_comparison``
  7. ``accessibility_scan``
  8. ``visual_review``               (AI Visual Intelligence Agent, optional)
  9. ``visual_finding_validation``   (independent validation + provenance)
 10. ``visual_evidence_publication`` (artifact manifest, sticky PR comment, Check Run)

Also provides:
- Redis/KV persistence for latest + historical PR head visual reports
- Authorized human approval binding ``(baseline_sha, head_sha, evidence_digest, policy_version)``
- Head/base SHA invalidation & superseding
- Autonomous visual repair loop integration (Section 17)
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any, Awaitable, Callable, Iterable

try:
    from workflow.budgets import BudgetLedger
    from workflow.findings import ValidationState
    from workflow.orchestrator import SubTaskSpec, SubTaskStatus, TaskGraph
    from workflow.repair import LoopAction, LoopDecision, RepairLoop, RepairOutcome
    from workflow.taskmaster import InMemoryBackend, Stage, TaskBackend
    from workflow.verification import TestOutcomeClass
except ImportError:  # pragma: no cover - repo-root layout
    from backend.workflow.budgets import BudgetLedger  # type: ignore[no-redef]
    from backend.workflow.findings import ValidationState  # type: ignore[no-redef]
    from backend.workflow.orchestrator import SubTaskSpec, SubTaskStatus, TaskGraph  # type: ignore[no-redef]
    from backend.workflow.repair import LoopAction, LoopDecision, RepairLoop, RepairOutcome  # type: ignore[no-redef]
    from backend.workflow.taskmaster import InMemoryBackend, Stage, TaskBackend  # type: ignore[no-redef]
    from backend.workflow.verification import TestOutcomeClass  # type: ignore[no-redef]

from .accessibility import DEFAULT_BLOCKING_IMPACTS, diff_accessibility, merge_accessibility_diffs
from .analyzer import run_visual_intelligence_analysis
from .comparison import (
    DEFAULT_CHANGED_RATIO_THRESHOLD,
    DEFAULT_YIQ_THRESHOLD,
    compare_screenshots,
    enforce_trusted_masks,
)
from .models import (
    AccessibilityDiff,
    BrowserRuntimeError,
    CAPTURE_PLAN_VERSION,
    CheckpointEvidence,
    ComparisonStrategy,
    DEFAULT_POLICY_VERSION,
    MaskRegion,
    RUNNER_VERSION,
    RevisionIdentity,
    ScenarioExecutionResult,
    ScenarioSpec,
    VisualApproval,
    VisualCoverageSummary,
    VisualDiffClassification,
    VisualFinding,
    VisualPolicyMode,
    VisualResourceUsage,
    VisualVerificationPlan,
    VisualVerificationReport,
    VisualVerificationStatus,
    now_iso,
)
from .planner import plan_visual_verification
from .runner import BaselineCache, DualRevisionRunner, RevisionExecutor
from .storage import VisualArtifactStore

VISUAL_TASK_TYPES: tuple[str, ...] = (
    "visual_impact_analysis",
    "visual_verification_plan",
    "baseline_ui_execution",
    "candidate_ui_execution",
    "ui_functional_tests",
    "visual_comparison",
    "accessibility_scan",
    "visual_review",
    "visual_finding_validation",
    "visual_evidence_publication",
)

VISUAL_REPORT_TTL_S = 30 * 24 * 3600


def visual_report_key(repo: str, pr_number: int, head_sha: str) -> str:
    return f"visrep:{repo.lower()}:{int(pr_number)}:{head_sha.lower()}"


def visual_latest_key(repo: str, pr_number: int) -> str:
    return f"vislatest:{repo.lower()}:{int(pr_number)}"


def visual_history_key(repo: str, pr_number: int) -> str:
    return f"vishist:{repo.lower()}:{int(pr_number)}"


def visual_approval_key(repo: str, pr_number: int, head_sha: str) -> str:
    return f"visappr:{repo.lower()}:{int(pr_number)}:{head_sha.lower()}"


def build_visual_task_graph(
    *,
    task_id: str,
    repo: str,
    pr_number: int,
    head_sha: str,
    base_sha: str,
    tenant_id: str = "default",
    installation_id: int | None = None,
    generation: int = 1,
) -> TaskGraph:
    """Create the validated acyclic DAG of visual verification SubTaskSpecs."""
    common = {
        "task_id": task_id,
        "tenant_id": tenant_id,
        "installation_id": installation_id,
        "repo": repo,
        "pr_number": int(pr_number),
        "head_sha": head_sha,
        "base_sha": base_sha,
        "generation": generation,
    }
    specs = [
        SubTaskSpec(
            subtask_id="visual_impact_analysis",
            stage=Stage.ANALYZING_IMPACT.value,
            assigned_agent="visual_impact_planner",
            mission="Classify UI impact, monorepo apps, routes, components, and risk matrix",
            allowed_tools=["git_diff", "code_graph", "config_read"],
            dependencies=[],
            **common,
        ),
        SubTaskSpec(
            subtask_id="visual_verification_plan",
            stage=Stage.ANALYZING_IMPACT.value,
            assigned_agent="visual_impact_planner",
            mission="Build VisualVerificationPlan with coverage, provider, and budget",
            allowed_tools=["sandbox_router", "budget_ledger"],
            dependencies=["visual_impact_analysis"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="baseline_ui_execution",
            stage=Stage.VERIFYING_FIX.value,
            assigned_agent="dual_revision_runner",
            mission="Materialize baseline revision (or reuse immutable cache) and capture evidence",
            allowed_tools=["sandbox_exec", "playwright", "baseline_cache"],
            dependencies=["visual_verification_plan"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="candidate_ui_execution",
            stage=Stage.VERIFYING_FIX.value,
            assigned_agent="dual_revision_runner",
            mission="Materialize candidate revision and capture UI screenshots and runtime telemetry",
            allowed_tools=["sandbox_exec", "playwright"],
            dependencies=["visual_verification_plan"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="ui_functional_tests",
            stage=Stage.VERIFYING_FIX.value,
            assigned_agent="playwright_test_runner",
            mission="Evaluate trusted functional UI test scenarios and assertions",
            allowed_tools=["playwright", "test_classifier"],
            dependencies=["candidate_ui_execution"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="visual_comparison",
            stage=Stage.VERIFYING_FIX.value,
            assigned_agent="pixelmatch_engine",
            mission="Compute deterministic before/after/diff/heatmap comparisons with trusted masks",
            allowed_tools=["pixelmatch", "artifact_store"],
            dependencies=["baseline_ui_execution", "candidate_ui_execution"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="accessibility_scan",
            stage=Stage.VERIFYING_FIX.value,
            assigned_agent="axe_scanner",
            mission="Diff baseline and candidate accessibility violations and keyboard checks",
            allowed_tools=["axe_core", "a11y_diff"],
            dependencies=["baseline_ui_execution", "candidate_ui_execution"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="visual_review",
            stage=Stage.REVIEWING.value,
            assigned_agent="visual_intelligence_agent",
            mission="Run optional multimodal AI visual analysis over prioritized evidence",
            allowed_tools=["llm_router", "budget_ledger"],
            dependencies=["visual_comparison", "ui_functional_tests", "accessibility_scan"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="visual_finding_validation",
            stage=Stage.VALIDATING_FINDINGS.value,
            assigned_agent="finding_validator",
            mission="Validate deterministic vs advisory visual findings and enforce policy rules",
            allowed_tools=["finding_validator"],
            dependencies=["visual_review"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="visual_evidence_publication",
            stage=Stage.RECONCILING.value,
            assigned_agent="visual_publisher",
            mission="Persist evidence manifest and publish sticky PR comment and Visual Verification check",
            allowed_tools=["artifact_store", "github_comment", "github_check_run"],
            dependencies=["visual_finding_validation"],
            **common,
        ),
    ]
    return TaskGraph(task_id=task_id, nodes=specs)


def _kv_get_json(kv: Any, key: str) -> Any:
    raw = kv.rget(key) if hasattr(kv, "rget") else kv.get(key)
    if not raw:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _kv_set_json(kv: Any, key: str, value: Any, *, ex: int = VISUAL_REPORT_TTL_S) -> None:
    raw = json.dumps(value, separators=(",", ":"))
    if hasattr(kv, "rset"):
        kv.rset(key, raw, ex=ex)
    else:
        kv.set(key, raw)


def save_visual_report(kv: Any, report: VisualVerificationReport) -> None:
    """Persist visual report by head SHA, update latest pointer, and append to PR head history."""
    report.updated_at = now_iso()
    if not report.evidence_digest:
        report.evidence_digest = report.compute_evidence_digest()
    _kv_set_json(kv, visual_report_key(report.repo, report.pr_number, report.revision.head_sha), report.model_dump(mode="json"))
    _kv_set_json(
        kv,
        visual_latest_key(report.repo, report.pr_number),
        {
            "head_sha": report.revision.head_sha,
            "baseline_sha": report.revision.effective_baseline_sha,
            "report_id": report.report_id,
            "tenant_id": report.tenant_id,
            "status": report.status.value,
            "updated_at": report.updated_at,
        },
    )
    hist_key = visual_history_key(report.repo, report.pr_number)
    hist = _kv_get_json(kv, hist_key)
    entries = list(hist) if isinstance(hist, list) else []
    entry = {
        "head_sha": report.revision.head_sha,
        "baseline_sha": report.revision.effective_baseline_sha,
        "report_id": report.report_id,
        "tenant_id": report.tenant_id,
        "status": report.status.value,
        "policy_mode": report.policy_mode.value,
        "evidence_digest": report.evidence_digest,
        "checkpoints_count": len(report.checkpoints),
        "blocking_count": len(report.blocking_findings),
        "updated_at": report.updated_at,
    }
    entries = [e for e in entries if isinstance(e, dict) and e.get("head_sha") != report.revision.head_sha]
    entries.insert(0, entry)
    _kv_set_json(kv, hist_key, entries[:25])


def load_visual_report(
    kv: Any,
    repo: str,
    pr_number: int,
    *,
    head_sha: str | None = None,
    tenant_id: str | None = None,
) -> VisualVerificationReport | None:
    """Load a persisted visual verification report with optional tenant check."""
    sha = head_sha
    if not sha:
        latest = _kv_get_json(kv, visual_latest_key(repo, pr_number))
        if isinstance(latest, dict):
            sha = str(latest.get("head_sha") or "")
    if not sha:
        return None
    raw = _kv_get_json(kv, visual_report_key(repo, pr_number, sha))
    if not isinstance(raw, dict):
        return None
    report = VisualVerificationReport.model_validate(raw)
    if tenant_id and tenant_id != "default" and report.tenant_id.lower() != tenant_id.lower():
        return None
    return report


def list_visual_history(
    kv: Any,
    repo: str,
    pr_number: int,
    *,
    tenant_id: str | None = None,
) -> list[dict[str, Any]]:
    raw = _kv_get_json(kv, visual_history_key(repo, pr_number))
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        if tenant_id and tenant_id != "default" and str(item.get("tenant_id") or "default").lower() != tenant_id.lower():
            continue
        out.append(item)
    return out


def record_visual_approval(
    kv: Any,
    *,
    repo: str,
    pr_number: int,
    head_sha: str,
    approved_by: str,
    reason: str = "",
    tenant_id: str = "default",
    expected_baseline_sha: str | None = None,
    expected_evidence_digest: str | None = None,
) -> VisualVerificationReport:
    """Bind an authorized human approval to ``(baseline_sha, head_sha, evidence_digest, policy_version)``.

    Refuses if the report is missing, belongs to another tenant, has blocking
    functional/accessibility regressions, or if the caller's digest/baseline SHA
    is stale.
    """
    report = load_visual_report(kv, repo, pr_number, head_sha=head_sha, tenant_id=tenant_id)
    if report is None:
        raise KeyError("No visual verification report exists for this PR head.")
    if expected_baseline_sha and expected_baseline_sha.lower() != report.revision.effective_baseline_sha.lower():
        raise ValueError("Approval baseline SHA does not match current baseline revision (stale approval).")
    digest = report.evidence_digest or report.compute_evidence_digest()
    if expected_evidence_digest and expected_evidence_digest != digest:
        raise ValueError("Approval evidence digest does not match current evidence (stale approval).")
    if report.functional_failures or report.accessibility.blocking_new_violations > 0:
        raise ValueError("Cannot approve visual changes while functional or blocking accessibility regressions remain.")

    approval = VisualApproval(
        approval_id="vappr-" + uuid.uuid4().hex[:12],
        repo=repo,
        pr_number=int(pr_number),
        baseline_sha=report.revision.effective_baseline_sha,
        head_sha=report.revision.head_sha,
        evidence_digest=digest,
        policy_version=report.policy_version,
        approved_by=approved_by,
        reason=reason.strip(),
    )
    report.approvals.append(approval)
    if report.status is VisualVerificationStatus.APPROVAL_REQUIRED:
        report.status = VisualVerificationStatus.PASSED_WITH_CHANGES
    save_visual_report(kv, report)
    _kv_set_json(kv, visual_approval_key(repo, pr_number, head_sha), approval.model_dump(mode="json"))
    return report


def invalidate_superseded_visual_reports(
    kv: Any,
    *,
    repo: str,
    pr_number: int,
    new_head_sha: str,
    new_base_sha: str | None = None,
    graph_backend: TaskBackend | None = None,
) -> int:
    """Mark earlier PR head visual reports (and TaskGraph nodes) STALE on new commit or base change."""
    hist = list_visual_history(kv, repo, pr_number)
    invalidated = 0
    for item in hist:
        old_head = str(item.get("head_sha") or "")
        old_base = str(item.get("baseline_sha") or "")
        head_changed = old_head and old_head.lower() != new_head_sha.lower()
        base_changed = bool(new_base_sha and old_base and old_base.lower() != new_base_sha.lower())
        if not (head_changed or base_changed):
            continue
        rep = load_visual_report(kv, repo, pr_number, head_sha=old_head)
        if rep is None or rep.status is VisualVerificationStatus.STALE:
            continue
        rep.status = VisualVerificationStatus.STALE
        # Base or head change invalidates prior approvals automatically because approvals are SHA-bound.
        save_visual_report(kv, rep)
        if graph_backend is not None:
            tid = f"wf-visual:{repo.lower()}:{pr_number}:{old_head.lower()}"
            g = TaskGraph.load(graph_backend, tid)
            if g is not None:
                g.mark_stale("base_sha_changed" if base_changed and not head_changed else "superseded_by_new_head")
                g.save(graph_backend)
        invalidated += 1
    return invalidated


async def run_visual_verification_pipeline(
    *,
    repo: str,
    pr_number: int,
    revision: RevisionIdentity,
    changed_files: list[dict[str, Any]],
    repo_files: Iterable[str] = (),
    file_texts: dict[str, str] | None = None,
    package_jsons: dict[str, dict[str, Any]] | None = None,
    pr_context: dict[str, Any] | None = None,
    config: Any = None,
    trusted_scenarios: list[ScenarioSpec] | None = None,
    candidate_masks: list[MaskRegion] | None = None,
    candidate_diff_threshold: float | None = None,
    tenant_id: str = "default",
    installation_id: int | None = None,
    private_repo: bool = True,
    files_truncated: bool = False,
    total_changed_files: int | None = None,
    intentional_redesign: bool = False,
    executor: RevisionExecutor | None = None,
    artifact_store: VisualArtifactStore | None = None,
    baseline_cache: BaselineCache | None = None,
    kv_store: Any | None = None,
    graph_backend: TaskBackend | None = None,
    budget_ledger: BudgetLedger | None = None,
    llm_client: Any = None,
    llm_call: Any = None,
    allow_local_provider: bool = False,
    preferred_provider: str | None = None,
    is_head_current: Callable[[], Awaitable[bool]] | None = None,
    publish_fn: Callable[[VisualVerificationReport], Awaitable[tuple[str, int | None, str]]] | None = None,
) -> tuple[VisualVerificationReport, TaskGraph]:
    """Run the full Visual Verification DAG end-to-end and persist typed evidence."""
    started = time.monotonic()
    kv = kv_store if kv_store is not None else (artifact_store.kv if artifact_store else None)
    art_store = artifact_store or VisualArtifactStore(kv_store=kv)
    g_backend = graph_backend or InMemoryBackend()
    task_id = f"wf-visual:{repo.lower()}:{int(pr_number)}:{revision.head_sha.lower()}"

    # Supersede older head/base work before running
    if kv is not None:
        invalidate_superseded_visual_reports(
            kv,
            repo=repo,
            pr_number=pr_number,
            new_head_sha=revision.head_sha,
            new_base_sha=revision.effective_baseline_sha,
            graph_backend=g_backend,
        )

    graph = build_visual_task_graph(
        task_id=task_id,
        repo=repo,
        pr_number=pr_number,
        head_sha=revision.head_sha,
        base_sha=revision.effective_baseline_sha,
        tenant_id=tenant_id,
        installation_id=installation_id,
    )

    def _finish_node(nid: str, status: SubTaskStatus = SubTaskStatus.COMPLETED, *, error: str | None = None, output: dict[str, Any] | None = None) -> None:
        node = graph.get(nid)
        if node is None:
            return
        now = now_iso()
        if not node.started_at:
            node.started_at = now
        node.status = status
        node.error = error
        node.output = output
        node.completed_at = now
        graph.save(g_backend)

    # 1 & 2. Impact analysis & planning
    plan = plan_visual_verification(
        repo=repo,
        changed_files=changed_files,
        repo_files=repo_files,
        file_texts=file_texts,
        package_jsons=package_jsons,
        pr_number=pr_number,
        files_truncated=files_truncated,
        total_changed_files=total_changed_files,
        config=config,
        trusted_scenarios=trusted_scenarios,
        allow_local_provider=allow_local_provider,
        preferred_provider=preferred_provider,
    )
    _finish_node("visual_impact_analysis", output={"ui_impact": plan.ui_impact_detected, "apps": len(plan.affected_apps)})
    _finish_node("visual_verification_plan", output={"plan_id": plan.plan_id, "required": len(plan.required_coverage)})

    policy_version = str(getattr(config, "policy_version", DEFAULT_POLICY_VERSION) or DEFAULT_POLICY_VERSION)
    require_human_approval = bool(getattr(config, "human_approval_required", False))
    base_masks: list[MaskRegion] = list(getattr(config, "masks", None) or [])
    base_threshold = float(getattr(config, "diff_threshold", DEFAULT_YIQ_THRESHOLD) or DEFAULT_YIQ_THRESHOLD)
    effective_masks, effective_threshold, mask_warnings = enforce_trusted_masks(
        base_masks,
        candidate_masks,
        base_threshold=base_threshold,
        candidate_threshold=candidate_diff_threshold,
    )

    report_id = "visrep-" + hashlib.sha256(
        f"{repo.lower()}:{pr_number}:{revision.effective_baseline_sha}:{revision.head_sha}:{plan.digest()}".encode()
    ).hexdigest()[:16]

    # Fast-path non-UI PR or mode == off: skip browser execution cleanly!
    if plan.policy_mode is VisualPolicyMode.OFF or plan.skipped_non_ui:
        for nid in VISUAL_TASK_TYPES[2:]:
            _finish_node(nid, SubTaskStatus.CANCELLED, error="non_ui_or_disabled")
        report = VisualVerificationReport(
            report_id=report_id,
            tenant_id=tenant_id,
            installation_id=installation_id,
            repo=repo,
            pr_number=pr_number,
            revision=revision,
            policy_mode=plan.policy_mode,
            policy_version=policy_version,
            status=VisualVerificationStatus.NOT_APPLICABLE,
            plan_digest=plan.digest(),
            plan=plan,
            coverage=VisualCoverageSummary(
                required_planned=0,
                required_completed=0,
                surface_coverage={"status": "skipped_non_ui"},
            ),
            resource_usage=VisualResourceUsage(wall_clock_seconds=round(time.monotonic() - started, 3)),
        )
        report.evidence_digest = report.compute_evidence_digest()
        if kv is not None:
            save_visual_report(kv, report)
        return report, graph

    # Check if budget prevents required coverage before launching browsers
    budget_blocked = not plan.expected_resources.within_budget
    if budget_blocked:
        for nid in VISUAL_TASK_TYPES[2:-1]:
            _finish_node(nid, SubTaskStatus.FAILED, error="budget_exceeded")
        cov = VisualCoverageSummary(
            required_planned=len(plan.required_coverage),
            required_completed=0,
            optional_planned=len(plan.optional_coverage),
            budget_exceeded=True,
            missing_reasons=list(plan.expected_resources.budget_notes) or ["Execution/screenshot budget exceeded."],
        )
        report = VisualVerificationReport(
            report_id=report_id,
            tenant_id=tenant_id,
            installation_id=installation_id,
            repo=repo,
            pr_number=pr_number,
            revision=revision,
            policy_mode=plan.policy_mode,
            policy_version=policy_version,
            status=VisualVerificationStatus.INCOMPLETE,
            plan_digest=plan.digest(),
            plan=plan,
            coverage=cov,
            findings=[
                VisualFinding(
                    finding_id="vis-budget-incomplete",
                    kind="coverage_gap",
                    severity="high",
                    blocking=plan.policy_mode is VisualPolicyMode.ENFORCE,
                    confirmed_deterministic=True,
                    title="Visual verification incomplete due to budget limit",
                    message="; ".join(cov.missing_reasons),
                    validation_state=ValidationState.CONFIRMED.value,
                    source="planner",
                )
            ],
            resource_usage=VisualResourceUsage(wall_clock_seconds=round(time.monotonic() - started, 3)),
        )
        report.evidence_digest = report.compute_evidence_digest()
        _finish_node("visual_evidence_publication")
        if kv is not None:
            save_visual_report(kv, report)
        return report, graph

    # 3 & 4. Dual-revision execution (parallel when permitted)
    runner = DualRevisionRunner(
        baseline_cache=baseline_cache or BaselineCache(kv),
        executor=executor,
    )
    baseline_run, candidate_run = await runner.execute(plan=plan, revision=revision, allow_parallel=True)

    _finish_node(
        "baseline_ui_execution",
        SubTaskStatus.COMPLETED if (baseline_run.build_succeeded and not baseline_run.infra_error) else SubTaskStatus.FAILED,
        error=baseline_run.infra_error or baseline_run.build_error or None,
        output={"cache_hits": baseline_run.cache_hits, "targets": len(baseline_run.targets)},
    )
    _finish_node(
        "candidate_ui_execution",
        SubTaskStatus.COMPLETED if (candidate_run.build_succeeded and not candidate_run.infra_error) else SubTaskStatus.FAILED,
        error=candidate_run.infra_error or candidate_run.build_error or None,
        output={"targets": len(candidate_run.targets)},
    )

    # 5, 6, 7. Functional UI tests + Visual comparison + Accessibility diff
    all_targets = list(plan.required_coverage) + list(plan.optional_coverage)
    scenario_results: list[ScenarioExecutionResult] = []
    checkpoints: list[CheckpointEvidence] = []
    all_a11y_diffs: list[AccessibilityDiff] = []
    all_browser_errors: list[BrowserRuntimeError] = []
    findings: list[VisualFinding] = []
    dedup_count = 0
    shots_captured = 0
    req_completed = 0
    opt_completed = 0
    missing_reasons: list[str] = list(mask_warnings)

    if plan.incomplete_file_list:
        missing_reasons.append("Changed-file list from GitHub was incomplete/truncated.")
    if baseline_run.infra_error:
        missing_reasons.append(f"Baseline execution unavailable: {baseline_run.infra_error}")
    elif not baseline_run.build_succeeded:
        missing_reasons.append(f"Baseline build failed: {baseline_run.build_error or 'build error'}")
    if candidate_run.infra_error:
        missing_reasons.append(f"Candidate execution unavailable: {candidate_run.infra_error}")
    elif not candidate_run.build_succeeded:
        missing_reasons.append(f"Candidate build failed: {candidate_run.build_error or 'build error'}")

    a11y_cfg = getattr(config, "accessibility", None)
    blocking_impacts = getattr(a11y_cfg, "fail_on_new_impacts", None) or DEFAULT_BLOCKING_IMPACTS
    block_preexisting = bool(getattr(a11y_cfg, "block_existing", False))
    ignored_a11y_rules = list(getattr(a11y_cfg, "ignore_rules", None) or [])

    sc_by_id = {s.scenario_id: s for s in plan.scenarios}

    for target in all_targets:
        sc = sc_by_id.get(target.scenario_id)
        base_res = baseline_run.targets.get(target.target_id)
        cand_res = candidate_run.targets.get(target.target_id)
        is_new_route = target.route in plan.new_routes
        is_removed_route = target.route in plan.removed_routes

        # Functional test outcome
        if cand_res is not None:
            outcome = cand_res.outcome
            assertions = cand_res.assertions
            b_errors = cand_res.browser_errors
            fail_reason = cand_res.failure_reason
            duration_ms = cand_res.duration_ms
            attempts = cand_res.attempts
        elif is_removed_route:
            outcome = TestOutcomeClass.NOT_EXECUTED
            assertions = []
            b_errors = []
            fail_reason = "Route removed in candidate."
            duration_ms = 0
            attempts = 0
        else:
            outcome = (
                TestOutcomeClass.INFRA_FAILURE
                if candidate_run.infra_error
                else (TestOutcomeClass.DETERMINISTIC_FAILURE if not candidate_run.build_succeeded else TestOutcomeClass.NOT_EXECUTED)
            )
            assertions = []
            b_errors = []
            fail_reason = candidate_run.infra_error or candidate_run.build_error or "Candidate target did not execute."
            duration_ms = 0
            attempts = 0

        all_browser_errors.extend(b_errors)
        sr = ScenarioExecutionResult(
            scenario_id=target.scenario_id,
            scenario_name=sc.name if sc else target.scenario_id,
            app_id=target.app_id,
            route=target.route,
            viewport=target.viewport.name,
            theme=target.theme,
            browser=target.browser,
            runtime_surface=target.runtime_surface,
            trusted=sc.trusted if sc else True,
            outcome=outcome,
            attempts=attempts,
            duration_ms=duration_ms,
            assertions=assertions,
            browser_errors=b_errors,
            failure_reason=fail_reason,
        )
        scenario_results.append(sr)

        has_func_reg = outcome in (
            TestOutcomeClass.DETERMINISTIC_FAILURE,
            TestOutcomeClass.TIMED_OUT,
        )
        if has_func_reg:
            findings.append(
                VisualFinding(
                    finding_id=f"vis-func-{target.target_id}",
                    kind="functional_regression",
                    severity="critical",
                    blocking=True,
                    confirmed_deterministic=True,
                    title=f"Functional UI failure on {target.route} ({target.viewport.name}/{target.theme})",
                    message=fail_reason or f"Scenario {target.scenario_id} failed ({outcome.value}).",
                    route=target.route,
                    viewport=target.viewport.name,
                    theme=target.theme,
                    scenario_id=target.scenario_id,
                    validation_state=ValidationState.CONFIRMED.value,
                    source="playwright",
                )
            )

        # Accessibility diff for this target
        a11y_diff = diff_accessibility(
            base_res.accessibility_violations if (base_res and base_res.accessibility_complete) else None,
            cand_res.accessibility_violations if cand_res else [],
            baseline_available=bool(base_res and base_res.accessibility_complete and not is_new_route),
            candidate_scanned=bool(cand_res and cand_res.accessibility_complete),
            blocking_impacts=blocking_impacts,
            block_preexisting=block_preexisting,
            ignored_rules=ignored_a11y_rules,
            scanner_engine=cand_res.accessibility_engine if cand_res else "axe-core",
        )
        all_a11y_diffs.append(a11y_diff)
        has_a11y_reg = a11y_diff.blocking_new_violations > 0
        for v in a11y_diff.new_violations:
            is_blocking = v.impact in {i.lower() for i in blocking_impacts}
            findings.append(
                VisualFinding(
                    finding_id=f"vis-a11y-{v.fingerprint[:12]}",
                    kind="accessibility_regression",
                    severity="critical" if v.impact == "critical" else ("high" if v.impact == "serious" else "medium"),
                    blocking=is_blocking,
                    confirmed_deterministic=True,
                    title=f"New accessibility violation: {v.rule_id} ({v.impact})",
                    message=f"{v.help or v.description} on {target.route} ({target.viewport.name}/{target.theme}).",
                    route=target.route,
                    viewport=target.viewport.name,
                    theme=target.theme,
                    scenario_id=target.scenario_id,
                    validation_state=ValidationState.CONFIRMED.value,
                    source="axe-core",
                )
            )

        # Checkpoint pairing by stable checkpoint_id (never positional filenames!)
        base_cps = {cp.checkpoint_id: cp for cp in (base_res.checkpoints if base_res else [])}
        cand_cps = {cp.checkpoint_id: cp for cp in (cand_res.checkpoints if cand_res else [])}
        cp_ids = list(dict.fromkeys([*base_cps.keys(), *cand_cps.keys()])) or ["initial"]

        target_verified = False
        for cp_id in cp_ids:
            b_cp = base_cps.get(cp_id)
            c_cp = cand_cps.get(cp_id)
            before_bytes = b_cp.png_bytes if b_cp else None
            after_bytes = c_cp.png_bytes if c_cp else None
            # Combine base-policy masks with scenario-trusted resolved bounding boxes
            cp_masks = list(effective_masks)
            for m in (c_cp.masks if c_cp else []) + (b_cp.masks if b_cp else []):
                if m.reviewed_in_base and m.id not in {x.id for x in cp_masks}:
                    cp_masks.append(m)

            diff_res = compare_screenshots(
                before_bytes,
                after_bytes,
                yiq_threshold=effective_threshold,
                changed_ratio_threshold=DEFAULT_CHANGED_RATIO_THRESHOLD,
                masks=cp_masks,
                is_new_route=is_new_route or bool(b_cp and b_cp.route_missing),
                is_removed_route=is_removed_route or bool(c_cp and c_cp.route_missing),
                intentional_change=intentional_redesign,
                has_functional_regression=has_func_reg,
                has_a11y_regression=has_a11y_reg,
            )

            before_ref = None
            after_ref = None
            diff_ref = None
            heat_ref = None
            if before_bytes is not None:
                before_ref, dedup = art_store.store_artifact(
                    data=before_bytes,
                    kind="before",
                    tenant_id=tenant_id,
                    installation_id=installation_id,
                    repo=repo,
                    pr_number=pr_number,
                    baseline_sha=revision.effective_baseline_sha,
                    head_sha=revision.head_sha,
                    scenario_id=target.scenario_id,
                    checkpoint_id=cp_id,
                    private_repo=private_repo,
                )
                shots_captured += 1
                dedup_count += int(dedup)
            if after_bytes is not None:
                after_ref, dedup = art_store.store_artifact(
                    data=after_bytes,
                    kind="after",
                    tenant_id=tenant_id,
                    installation_id=installation_id,
                    repo=repo,
                    pr_number=pr_number,
                    baseline_sha=revision.effective_baseline_sha,
                    head_sha=revision.head_sha,
                    scenario_id=target.scenario_id,
                    checkpoint_id=cp_id,
                    private_repo=private_repo,
                )
                shots_captured += 1
                dedup_count += int(dedup)
            if diff_res.diff_png is not None:
                diff_ref, dedup = art_store.store_artifact(
                    data=diff_res.diff_png,
                    kind="diff",
                    tenant_id=tenant_id,
                    installation_id=installation_id,
                    repo=repo,
                    pr_number=pr_number,
                    baseline_sha=revision.effective_baseline_sha,
                    head_sha=revision.head_sha,
                    scenario_id=target.scenario_id,
                    checkpoint_id=cp_id,
                    private_repo=private_repo,
                )
                dedup_count += int(dedup)
            if diff_res.heatmap_png is not None:
                heat_ref, dedup = art_store.store_artifact(
                    data=diff_res.heatmap_png,
                    kind="heatmap",
                    tenant_id=tenant_id,
                    installation_id=installation_id,
                    repo=repo,
                    pr_number=pr_number,
                    baseline_sha=revision.effective_baseline_sha,
                    head_sha=revision.head_sha,
                    scenario_id=target.scenario_id,
                    checkpoint_id=cp_id,
                    private_repo=private_repo,
                )
                dedup_count += int(dedup)

            ev_id = "evcp-" + hashlib.sha256(
                f"{target.target_id}:{cp_id}:{revision.head_sha}".encode()
            ).hexdigest()[:16]
            cp_evidence = CheckpointEvidence(
                evidence_id=ev_id,
                scenario_id=target.scenario_id,
                checkpoint_id=cp_id,
                app_id=target.app_id,
                route=target.route,
                viewport=target.viewport.name,
                width=target.viewport.width,
                height=target.viewport.height,
                theme=target.theme,
                browser=target.browser,
                runtime_surface=target.runtime_surface,
                before_artifact=before_ref,
                after_artifact=after_ref,
                diff_artifact=diff_ref,
                heatmap_artifact=heat_ref,
                changed_pixels=diff_res.changed_pixels,
                total_pixels=diff_res.total_pixels,
                changed_ratio=diff_res.changed_ratio,
                changed_percent=diff_res.changed_percent,
                diff_threshold=effective_threshold,
                before_dimensions=diff_res.before_dimensions,
                after_dimensions=diff_res.after_dimensions,
                dimensions_match=diff_res.dimensions_match,
                classification=diff_res.classification,
                classification_reason=diff_res.classification_reason,
                masks_applied=diff_res.masks_applied,
                assertions=assertions,
                browser_errors=b_errors,
                accessibility=a11y_diff,
                baseline_sha=revision.effective_baseline_sha,
                candidate_sha=revision.effective_candidate_sha,
                comparison_strategy=revision.comparison_strategy,
                fixture_version=runner.fixture_version,
                capture_plan_version=CAPTURE_PLAN_VERSION,
                provider=candidate_run.provider,
                runner_version=RUNNER_VERSION,
                baseline_cache_hit=bool(base_res and base_res.cache_hit),
            )
            checkpoints.append(cp_evidence)

            if diff_res.classification in (
                VisualDiffClassification.UNCHANGED,
                VisualDiffClassification.EXPECTED_VISUAL_CHANGE,
                VisualDiffClassification.UNEXPECTED_VISUAL_CHANGE,
                VisualDiffClassification.NEWLY_INTRODUCED_UI,
                VisualDiffClassification.REMOVED_UI,
            ):
                target_verified = True
            elif diff_res.classification in (
                VisualDiffClassification.BASELINE_UNAVAILABLE,
                VisualDiffClassification.CANDIDATE_UNAVAILABLE,
                VisualDiffClassification.INCOMPARABLE,
                VisualDiffClassification.INCOMPLETE_VERIFICATION,
            ):
                missing_reasons.append(f"{target.route} ({target.viewport.name}/{target.theme}): {diff_res.classification_reason}")

        if target_verified:
            if target.required:
                req_completed += 1
            else:
                opt_completed += 1

    merged_a11y = merge_accessibility_diffs(all_a11y_diffs)
    _finish_node("ui_functional_tests", output={"total": len(scenario_results)})
    _finish_node("visual_comparison", output={"checkpoints": len(checkpoints)})
    _finish_node("accessibility_scan", output={"new_violations": len(merged_a11y.new_violations)})

    # 8. Optional AI Visual Intelligence review
    vision_cfg = getattr(config, "vision", None)
    vision_enabled = bool(getattr(vision_cfg, "enabled", True)) if vision_cfg is not None else (llm_call is not None)
    allow_private_images = bool(getattr(vision_cfg, "allow_private_images", False)) if vision_cfg is not None else False
    max_vision_images = int(getattr(vision_cfg, "max_images", 4) or 4) if vision_cfg is not None else 4

    def _load_art_bytes(aid: str) -> bytes | None:
        try:
            _, data = art_store.read_artifact(aid, tenant_id=tenant_id, repo=repo)
            return data
        except Exception:
            return None

    ai_result, ai_findings = await run_visual_intelligence_analysis(
        pr_context={
            **(pr_context or {}),
            "repo": repo,
            "pr_number": pr_number,
            "sha": revision.head_sha,
            "base_sha": revision.effective_baseline_sha,
        },
        checkpoints=checkpoints,
        scenario_results=scenario_results,
        accessibility=merged_a11y,
        browser_errors=all_browser_errors,
        ui_files=changed_files,
        load_artifact_bytes=_load_art_bytes,
        vision_enabled=vision_enabled,
        allow_private_images=allow_private_images,
        private_repo=private_repo,
        max_images=max_vision_images,
        llm_client=llm_client,
        llm_call=llm_call,
        budget_ledger=budget_ledger,
        tenant_id=tenant_id,
        workflow_id=task_id,
    )
    findings.extend(ai_findings)
    _finish_node("visual_review", output={"available": ai_result.available, "verdict": ai_result.verdict})

    # 9. Finding validation & overall status determination
    surface_coverage: dict[str, str] = {}
    for app in plan.affected_apps:
        surface_coverage[app.runtime_surface.value] = "verified" if req_completed > 0 else "incomplete"
        if app.runtime_surface.value == "desktop_browser_frontend":
            surface_coverage["desktop_tauri_native"] = "not_tested_by_browser_runner"

    coverage = VisualCoverageSummary(
        required_planned=len(plan.required_coverage),
        required_completed=req_completed,
        optional_planned=len(plan.optional_coverage),
        optional_completed=opt_completed,
        baseline_cache_hits=baseline_run.cache_hits,
        missing_reasons=list(dict.fromkeys(missing_reasons)),
        incomplete_file_list=plan.incomplete_file_list,
        budget_exceeded=False,
        provider_unavailable=bool(baseline_run.infra_error or candidate_run.infra_error),
        surface_coverage=surface_coverage,
    )

    has_build_failure = (not candidate_run.build_succeeded) and not candidate_run.infra_error
    has_blocking_func = any(
        s.outcome in (TestOutcomeClass.DETERMINISTIC_FAILURE, TestOutcomeClass.TIMED_OUT)
        for s in scenario_results
    )
    has_blocking_a11y = merged_a11y.blocking_new_violations > 0
    has_unexpected_visual = any(
        c.classification is VisualDiffClassification.UNEXPECTED_VISUAL_CHANGE for c in checkpoints
    )
    has_expected_visual = any(
        c.classification in (
            VisualDiffClassification.EXPECTED_VISUAL_CHANGE,
            VisualDiffClassification.NEWLY_INTRODUCED_UI,
            VisualDiffClassification.REMOVED_UI,
        )
        for c in checkpoints
    )

    # Check stale head before finalizing status / publishing
    if is_head_current is not None and not await is_head_current():
        overall_status = VisualVerificationStatus.STALE
        graph.mark_stale("superseded_during_execution")
    elif has_build_failure or has_blocking_func or has_blocking_a11y:
        overall_status = VisualVerificationStatus.FAILED
    elif not coverage.mandatory_complete:
        overall_status = VisualVerificationStatus.INCOMPLETE
    elif has_unexpected_visual and (require_human_approval or plan.policy_mode is VisualPolicyMode.ENFORCE):
        overall_status = VisualVerificationStatus.APPROVAL_REQUIRED
    elif has_expected_visual and require_human_approval:
        overall_status = VisualVerificationStatus.APPROVAL_REQUIRED
    elif has_expected_visual or has_unexpected_visual:
        overall_status = VisualVerificationStatus.PASSED_WITH_CHANGES
    else:
        overall_status = VisualVerificationStatus.PASSED

    _finish_node("visual_finding_validation", output={"status": overall_status.value, "findings": len(findings)})

    report = VisualVerificationReport(
        report_id=report_id,
        tenant_id=tenant_id,
        installation_id=installation_id,
        repo=repo,
        pr_number=pr_number,
        revision=revision,
        policy_mode=plan.policy_mode,
        policy_version=policy_version,
        status=overall_status,
        plan_digest=plan.digest(),
        plan=plan,
        coverage=coverage,
        checkpoints=checkpoints,
        scenario_results=scenario_results,
        accessibility=merged_a11y,
        browser_errors=all_browser_errors,
        findings=findings,
        ai_analysis=ai_result,
        resource_usage=VisualResourceUsage(
            wall_clock_seconds=round(time.monotonic() - started, 3),
            sandbox_seconds=round(baseline_run.duration_s + candidate_run.duration_s, 3),
            baseline_sandbox_seconds=baseline_run.duration_s,
            candidate_sandbox_seconds=candidate_run.duration_s,
            screenshots_captured=shots_captured,
            baseline_cache_hits=baseline_run.cache_hits,
            deduplicated_artifacts=dedup_count,
            llm_calls=1 if ai_result.available else 0,
            llm_images_sent=ai_result.images_analyzed,
        ),
    )
    report.evidence_digest = report.compute_evidence_digest()

    # 10. Persist & optionally publish (never publish stale results)
    if overall_status is not VisualVerificationStatus.STALE and publish_fn is not None:
        comment_url, check_id, conclusion = await publish_fn(report)
        report.comment_url = comment_url
        report.check_run_id = check_id
        report.check_run_conclusion = conclusion

    if kv is not None:
        save_visual_report(kv, report)
    _finish_node("visual_evidence_publication", output={"report_id": report.report_id, "digest": report.evidence_digest})
    return report, graph


async def run_visual_repair_and_reverify(
    *,
    original_report: VisualVerificationReport,
    apply_fix_fn: Callable[[VisualVerificationReport], Awaitable[dict[str, Any]]],
    reverify_fn: Callable[[str], Awaitable[VisualVerificationReport]],
    max_iterations: int = 2,
) -> dict[str, Any]:
    """Connect confirmed visual regressions to Helios's bounded RepairLoop (Section 17).

    Invariants:
    - Records original evidence before applying any fix.
    - Never marks a visual regression resolved on the fixer's own claim.
    - Never silently updates baselines or weakens tests to manufacture a pass.
    - Executes genuine targeted UI re-verification on the new commit head and
      returns independent outcome + loop decision.
    """
    confirmed_blocking = [f for f in original_report.findings if f.confirmed_deterministic and f.blocking]
    if not confirmed_blocking:
        return {
            "repaired": False,
            "reason": "no_confirmed_blocking_visual_regressions",
            "original_report_id": original_report.report_id,
            "latest_report": original_report,
        }

    loop = RepairLoop(max_iterations=max(1, min(3, max_iterations)))
    loop.start(original_report.revision.head_sha)
    current_report = original_report
    iterations: list[dict[str, Any]] = []
    decision: LoopDecision | None = None

    for iteration in range(1, loop.max_iterations + 1):
        fix_res = await apply_fix_fn(current_report)
        new_head = str(fix_res.get("new_head_sha") or "")
        # Guard: refuse fixes that attempted to alter visual baselines or weaken tests
        touched = [str(p).lower() for p in (fix_res.get("modified_files") or [])]
        if any("baseline" in p or "snapshot" in p or ".spec." in p or ".test." in p for p in touched):
            outcome = RepairOutcome(
                iteration=iteration,
                head_sha=current_report.revision.head_sha,
                verified=False,
                failure_signature="forbidden_test_or_baseline_mutation",
                progress=False,
                ci_state="failed",
                independent_verification=False,
                human_required=True,
                human_reason="Proposed repair attempted to modify tests or visual baselines; escalated to human.",
                remaining_open=len(confirmed_blocking),
            )
            decision = loop.record(outcome)
            iterations.append({"iteration": iteration, "outcome": outcome.model_dump(), "decision": decision.model_dump()})
            break

        if not new_head or not fix_res.get("applied"):
            outcome = RepairOutcome(
                iteration=iteration,
                head_sha=current_report.revision.head_sha,
                verified=False,
                failure_signature="fix_not_applied",
                progress=False,
                ci_state="failed",
                independent_verification=False,
                remaining_open=len(confirmed_blocking),
            )
            decision = loop.record(outcome)
            iterations.append({"iteration": iteration, "outcome": outcome.model_dump(), "decision": decision.model_dump()})
            break

        loop.set_current_head(new_head)
        # Independently re-verify on the new head SHA
        new_report = await reverify_fn(new_head)
        new_blocking = [f for f in new_report.findings if f.confirmed_deterministic and f.blocking]
        prev_blocking_n = len([f for f in current_report.findings if f.confirmed_deterministic and f.blocking])
        verified_clean = (
            new_report.status in (VisualVerificationStatus.PASSED, VisualVerificationStatus.PASSED_WITH_CHANGES)
            and len(new_blocking) == 0
            and new_report.coverage.mandatory_complete
        )
        made_progress = len(new_blocking) < prev_blocking_n or verified_clean
        fail_sig = None if verified_clean else (new_blocking[0].fingerprint if new_blocking else new_report.status.value)

        outcome = RepairOutcome(
            iteration=iteration,
            head_sha=new_head,
            verified=verified_clean,
            failure_signature=fail_sig,
            progress=made_progress,
            ci_state="passed" if verified_clean else "failed",
            independent_verification=verified_clean,
            remaining_open=len(new_blocking),
        )
        decision = loop.record(outcome)
        new_report.repair_history.append({
            "iteration": iteration,
            "from_report_id": current_report.report_id,
            "from_head_sha": current_report.revision.head_sha,
            "to_head_sha": new_head,
            "verified": verified_clean,
            "remaining_blocking": len(new_blocking),
            "decision": decision.action.value,
        })
        iterations.append({
            "iteration": iteration,
            "new_head_sha": new_head,
            "new_report_id": new_report.report_id,
            "verified": verified_clean,
            "decision": decision.model_dump(),
        })
        current_report = new_report
        if decision.action in (LoopAction.STOP, LoopAction.ESCALATE_HUMAN):
            break

    return {
        "repaired": bool(
            current_report.status in (VisualVerificationStatus.PASSED, VisualVerificationStatus.PASSED_WITH_CHANGES)
            and current_report.coverage.mandatory_complete
            and not [f for f in current_report.findings if f.confirmed_deterministic and f.blocking]
        ),
        "escalate_human": bool(decision and decision.action is LoopAction.ESCALATE_HUMAN),
        "original_report_id": original_report.report_id,
        "latest_report": current_report,
        "iterations": iterations,
        "final_decision": decision.model_dump() if decision else None,
    }
