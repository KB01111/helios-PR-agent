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

import base64
import hashlib
import json
import re
import threading
import time
import uuid
from typing import Any, Awaitable, Callable, Iterable
from urllib.parse import quote

import httpx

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
    ArtifactReference,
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
    ScenarioStep,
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
from .storage import ArtifactQuotaExceeded, VisualArtifactStore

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
_APPROVAL_LOCK_GUARD = threading.Lock()
_APPROVAL_LOCKS: dict[tuple[str, str, int, str], threading.Lock] = {}


class VisualApprovalConflictError(ValueError):
    """Raised when the persisted visual evidence changed concurrently during approval."""


def _approval_lock(tenant_id: str, repo: str, pr_number: int, head_sha: str) -> threading.Lock:
    key = ((tenant_id or "default").strip().lower(), repo.lower(), int(pr_number), head_sha.lower())
    with _APPROVAL_LOCK_GUARD:
        lock = _APPROVAL_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _APPROVAL_LOCKS[key] = lock
        return lock


def _norm_tenant(tenant_id: str | None) -> str:
    return (tenant_id or "default").strip().lower() or "default"


def visual_report_key(repo: str, pr_number: int, head_sha: str, tenant_id: str = "default") -> str:
    return f"visrep:{_norm_tenant(tenant_id)}:{repo.lower()}:{int(pr_number)}:{head_sha.lower()}"


def visual_latest_key(repo: str, pr_number: int, tenant_id: str = "default") -> str:
    return f"vislatest:{_norm_tenant(tenant_id)}:{repo.lower()}:{int(pr_number)}"


def visual_history_key(repo: str, pr_number: int, tenant_id: str = "default") -> str:
    return f"vishist:{_norm_tenant(tenant_id)}:{repo.lower()}:{int(pr_number)}"


def visual_approval_key(repo: str, pr_number: int, head_sha: str, tenant_id: str = "default") -> str:
    return f"visappr:{_norm_tenant(tenant_id)}:{repo.lower()}:{int(pr_number)}:{head_sha.lower()}"


def visual_generation_key(repo: str, pr_number: int, tenant_id: str = "default") -> str:
    return f"visgen:{_norm_tenant(tenant_id)}:{repo.lower()}:{int(pr_number)}"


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


def _kv_set_json(kv: Any, key: str, value: Any, *, ex: int = VISUAL_REPORT_TTL_S) -> bool:
    raw = json.dumps(value, separators=(",", ":"))
    if hasattr(kv, "rset"):
        res = kv.rset(key, raw, ex=ex)
    else:
        res = kv.set(key, raw)
    return res is not False


def _next_visual_generation(kv: Any, repo: str, pr_number: int, tenant_id: str = "default") -> int:
    """Allocate a monotonically increasing run generation counter for latest-pointer fencing."""
    if kv is None:
        return int(time.time() * 1000)
    gkey = visual_generation_key(repo, pr_number, tenant_id)
    cur = _kv_get_json(kv, gkey)
    nxt = (int(cur.get("gen", 0)) if isinstance(cur, dict) else 0) + 1
    _kv_set_json(kv, gkey, {"gen": nxt, "updated_at": now_iso()})
    return nxt


def save_visual_report(
    kv: Any,
    report: VisualVerificationReport,
    *,
    update_latest: bool = True,
    run_generation: int | None = None,
    expected_current_head: str | None = None,
) -> bool:
    """Persist visual report by head SHA, append to PR history, and conditionally update latest pointer.

    Stops immediately if the primary report write is rejected by the KV adapter so
    latest/history indexes never point to an unreadable report.
    """
    report.updated_at = now_iso()
    if not report.evidence_digest:
        report.evidence_digest = report.compute_evidence_digest()
    tenant = _norm_tenant(report.tenant_id)

    lock = _approval_lock(tenant, report.repo, report.pr_number, report.revision.head_sha)
    with lock:
        wrote = _kv_set_json(
            kv,
            visual_report_key(report.repo, report.pr_number, report.revision.head_sha, tenant_id=tenant),
            report.model_dump(mode="json"),
        )
        if not wrote:
            return False

        # Separate latest-pointer fencing: never let stale/superseded runs overwrite a newer head/generation.
        should_update_latest = update_latest and report.status is not VisualVerificationStatus.STALE
        if should_update_latest and expected_current_head:
            if report.revision.head_sha.lower() != expected_current_head.lower():
                should_update_latest = False

        if should_update_latest:
            latest_key = visual_latest_key(report.repo, report.pr_number, tenant_id=tenant)
            existing_latest = _kv_get_json(kv, latest_key)
            existing_gen = int(existing_latest.get("run_generation", 0)) if isinstance(existing_latest, dict) else 0
            eff_gen = run_generation if run_generation is not None else max(existing_gen, 0)
            if run_generation is None or eff_gen >= existing_gen:
                _kv_set_json(
                    kv,
                    latest_key,
                    {
                        "head_sha": report.revision.head_sha,
                        "baseline_sha": report.revision.effective_baseline_sha,
                        "target_base_sha": report.revision.base_sha,
                        "report_id": report.report_id,
                        "tenant_id": tenant,
                        "status": report.status.value,
                        "run_generation": eff_gen,
                        "updated_at": report.updated_at,
                    },
                )

        hist_key = visual_history_key(report.repo, report.pr_number, tenant_id=tenant)
        hist = _kv_get_json(kv, hist_key)
        entries = list(hist) if isinstance(hist, list) else []
        entry = {
            "head_sha": report.revision.head_sha,
            "baseline_sha": report.revision.effective_baseline_sha,
            "target_base_sha": report.revision.base_sha,
            "report_id": report.report_id,
            "tenant_id": tenant,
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
    return True


def load_visual_report(
    kv: Any,
    repo: str,
    pr_number: int,
    *,
    head_sha: str | None = None,
    tenant_id: str | None = None,
) -> VisualVerificationReport | None:
    """Load a persisted visual verification report with explicit tenant scoping."""
    tenant = _norm_tenant(tenant_id)
    sha = head_sha
    if not sha:
        latest = _kv_get_json(kv, visual_latest_key(repo, pr_number, tenant_id=tenant))
        if isinstance(latest, dict):
            sha = str(latest.get("head_sha") or "")
    if not sha:
        return None
    raw = _kv_get_json(kv, visual_report_key(repo, pr_number, sha, tenant_id=tenant))
    if not isinstance(raw, dict):
        return None
    report = VisualVerificationReport.model_validate(raw)
    if tenant_id is not None and _norm_tenant(report.tenant_id) != tenant:
        return None
    return report


def list_visual_history(
    kv: Any,
    repo: str,
    pr_number: int,
    *,
    tenant_id: str | None = None,
) -> list[dict[str, Any]]:
    tenant = _norm_tenant(tenant_id)
    raw = _kv_get_json(kv, visual_history_key(repo, pr_number, tenant_id=tenant))
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        if tenant_id is not None and _norm_tenant(str(item.get("tenant_id") or "default")) != tenant:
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
    require_evidence_binding: bool = True,
) -> VisualVerificationReport:
    """Bind an authorized human approval to ``(baseline_sha, head_sha, evidence_digest, policy_version)``.

    Refuses if the report is missing, belongs to another tenant, has blocking
    functional/accessibility regressions, or if the caller's digest/baseline SHA
    is missing or stale. Holds a per-PR-head lock across validation and write so
    concurrent replacement reports raise :class:`VisualApprovalConflictError`.
    """
    tenant = _norm_tenant(tenant_id)
    lock = _approval_lock(tenant, repo, pr_number, head_sha)
    with lock:
        report = load_visual_report(kv, repo, pr_number, head_sha=head_sha, tenant_id=tenant)
        if report is None:
            raise KeyError("No visual verification report exists for this PR head.")

        exp_base = (expected_baseline_sha or "").strip()
        exp_digest = (expected_evidence_digest or "").strip()
        if require_evidence_binding and not exp_base:
            raise ValueError("baseline_sha is required to approve visual evidence; reload the latest evidence and retry.")
        if exp_base and exp_base.lower() != report.revision.effective_baseline_sha.lower():
            raise VisualApprovalConflictError(
                "Approval baseline SHA does not match current baseline revision (stale approval; reload evidence)."
            )
        digest = report.evidence_digest or report.compute_evidence_digest()
        if require_evidence_binding and not exp_digest:
            raise ValueError("evidence_digest is required to approve visual evidence; reload the latest evidence and retry.")
        if exp_digest and exp_digest != digest:
            raise VisualApprovalConflictError(
                "Approval evidence digest does not match current evidence (stale approval; reload evidence)."
            )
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
        # Re-read right before committing to detect out-of-process writers changing the digest.
        fresh = load_visual_report(kv, repo, pr_number, head_sha=head_sha, tenant_id=tenant)
        if fresh is None:
            raise KeyError("No visual verification report exists for this PR head.")
        fresh_digest = fresh.evidence_digest or fresh.compute_evidence_digest()
        if fresh_digest != digest or fresh.revision.effective_baseline_sha.lower() != report.revision.effective_baseline_sha.lower():
            raise VisualApprovalConflictError(
                "Visual evidence changed while recording approval; reload the latest evidence and retry."
            )

        fresh.approvals.append(approval)
        if fresh.status is VisualVerificationStatus.APPROVAL_REQUIRED:
            fresh.status = VisualVerificationStatus.PASSED_WITH_CHANGES
        fresh.updated_at = now_iso()
        wrote = _kv_set_json(
            kv,
            visual_report_key(fresh.repo, fresh.pr_number, fresh.revision.head_sha, tenant_id=tenant),
            fresh.model_dump(mode="json"),
        )
        if not wrote:
            raise RuntimeError("Failed to persist visual approval.")
        _kv_set_json(
            kv,
            visual_approval_key(repo, pr_number, head_sha, tenant_id=tenant),
            approval.model_dump(mode="json"),
        )
        # Update history status entry without clobbering a newer head's latest pointer.
        latest = _kv_get_json(kv, visual_latest_key(repo, pr_number, tenant_id=tenant))
        if isinstance(latest, dict) and str(latest.get("head_sha") or "").lower() == head_sha.lower():
            latest["status"] = fresh.status.value
            latest["updated_at"] = fresh.updated_at
            _kv_set_json(kv, visual_latest_key(repo, pr_number, tenant_id=tenant), latest)
        hist_key = visual_history_key(repo, pr_number, tenant_id=tenant)
        hist = _kv_get_json(kv, hist_key)
        if isinstance(hist, list):
            for entry in hist:
                if isinstance(entry, dict) and str(entry.get("head_sha") or "").lower() == head_sha.lower():
                    entry["status"] = fresh.status.value
                    entry["updated_at"] = fresh.updated_at
            _kv_set_json(kv, hist_key, hist[:25])
        return fresh


def update_visual_publication_metadata(kv: Any, report: VisualVerificationReport) -> bool:
    """Update GitHub comment/check metadata only if stored evidence digest still matches."""
    if kv is None:
        return False
    tenant = _norm_tenant(report.tenant_id)
    expected_digest = report.evidence_digest or report.compute_evidence_digest()
    lock = _approval_lock(tenant, report.repo, report.pr_number, report.revision.head_sha)
    with lock:
        fresh = load_visual_report(
            kv,
            report.repo,
            report.pr_number,
            head_sha=report.revision.head_sha,
            tenant_id=tenant,
        )
        if fresh is None:
            return False
        fresh_digest = fresh.evidence_digest or fresh.compute_evidence_digest()
        if fresh_digest != expected_digest:
            return False
        if report.comment_url:
            fresh.comment_url = report.comment_url
        if report.check_run_id is not None:
            fresh.check_run_id = report.check_run_id
        if report.check_run_conclusion:
            fresh.check_run_conclusion = report.check_run_conclusion
        fresh.updated_at = now_iso()
        return _kv_set_json(
            kv,
            visual_report_key(fresh.repo, fresh.pr_number, fresh.revision.head_sha, tenant_id=tenant),
            fresh.model_dump(mode="json"),
        )


def invalidate_superseded_visual_reports(
    kv: Any,
    *,
    repo: str,
    pr_number: int,
    new_head_sha: str,
    new_base_sha: str | None = None,
    tenant_id: str = "default",
    graph_backend: TaskBackend | None = None,
) -> int:
    """Mark earlier PR head visual reports (and TaskGraph nodes) STALE on new commit or base change."""
    tenant = _norm_tenant(tenant_id)
    hist = list_visual_history(kv, repo, pr_number, tenant_id=tenant)
    invalidated = 0
    for item in hist:
        old_head = str(item.get("head_sha") or "")
        old_base = str(item.get("target_base_sha") or item.get("baseline_sha") or "")
        head_changed = old_head and old_head.lower() != new_head_sha.lower()
        base_changed = bool(new_base_sha and old_base and old_base.lower() != new_base_sha.lower())
        if not (head_changed or base_changed):
            continue
        rep = load_visual_report(kv, repo, pr_number, head_sha=old_head, tenant_id=tenant)
        if rep is None or rep.status is VisualVerificationStatus.STALE:
            continue
        rep.status = VisualVerificationStatus.STALE
        # Never overwrite the latest pointer with an invalidated historical report.
        save_visual_report(kv, rep, update_latest=False)
        if graph_backend is not None:
            tid = f"wf-visual:{repo.lower()}:{pr_number}:{old_head.lower()}"
            g = TaskGraph.load(graph_backend, tid)
            if g is not None:
                g.mark_stale("base_sha_changed" if base_changed and not head_changed else "superseded_by_new_head")
                g.save(graph_backend)
        invalidated += 1
    return invalidated


def _coerce_base_masks(raw_masks: Iterable[Any] | None) -> list[MaskRegion]:
    """Convert configured ``VisualMaskConfig`` / dicts / ``MaskRegion`` entries into runtime ``MaskRegion`` objects."""
    out: list[MaskRegion] = []
    for item in raw_masks or []:
        if isinstance(item, MaskRegion):
            out.append(item.model_copy(update={"reviewed_in_base": True}))
            continue
        if isinstance(item, dict):
            data = dict(item)
        elif hasattr(item, "model_dump"):
            data = item.model_dump()
        else:
            continue
        data["reviewed_in_base"] = True
        try:
            out.append(MaskRegion.model_validate(data))
        except Exception:
            continue
    return out


_MAX_TRUSTED_SCENARIO_BYTES = 256 * 1024


def _parse_trusted_scenario_text(raw_text: str, path: str) -> list[ScenarioSpec]:
    text = raw_text.strip()
    if not text:
        raise ValueError(f"Trusted scenario file '{path}' is empty.")
    data: Any = None
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(text)
    except ImportError:
        try:
            data = json.loads(text)
        except ValueError:
            try:
                from review.config import parse_yaml_subset
            except ImportError:  # pragma: no cover
                from backend.review.config import parse_yaml_subset  # type: ignore[no-redef]
            data = parse_yaml_subset(text)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict) and isinstance(data.get("scenarios"), list):
        items = data["scenarios"]
    elif isinstance(data, dict):
        items = [data]
    else:
        raise ValueError(f"Trusted scenario file '{path}' must decode to an object or list.")
    if not items:
        raise ValueError(f"Trusted scenario file '{path}' contains no scenarios.")
    specs: list[ScenarioSpec] = []
    for entry in items:
        if not isinstance(entry, dict):
            raise ValueError(f"Trusted scenario entry in '{path}' must be an object.")
        payload = dict(entry)
        payload["trusted"] = True
        specs.append(ScenarioSpec.model_validate(payload))
    return specs


async def _load_trusted_scenarios_from_revision(
    *,
    repo: str,
    revision: RevisionIdentity,
    scenario_paths: list[str],
    file_texts: dict[str, str] | None = None,
    github_headers: dict[str, str] | None = None,
) -> tuple[list[ScenarioSpec], list[str]]:
    """Load & validate configured trusted scenarios from the trusted base revision only."""
    loaded: list[ScenarioSpec] = []
    errors: list[str] = []
    base_ref = revision.effective_baseline_sha
    if not base_ref or base_ref == "0" * 40:
        base_ref = revision.base_sha if (revision.base_sha and revision.base_sha != "0" * 40) else revision.target_branch
    texts = file_texts or {}

    async def _fetch_remote(path: str) -> str:
        if not github_headers or not base_ref:
            raise RuntimeError("GitHub credentials or base revision unavailable")
        url = f"https://api.github.com/repos/{repo}/contents/{quote(path, safe='/')}?ref={quote(base_ref, safe='')}"
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, headers=github_headers)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code} fetching '{path}' at {base_ref[:12]}")
        payload = resp.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("content"), str):
            raise RuntimeError(f"Unexpected GitHub contents payload for '{path}'")
        raw_bytes = base64.b64decode(payload["content"])
        if len(raw_bytes) > _MAX_TRUSTED_SCENARIO_BYTES:
            raise RuntimeError(f"Trusted scenario '{path}' exceeds {_MAX_TRUSTED_SCENARIO_BYTES} byte limit")
        return raw_bytes.decode("utf-8")

    for raw_path in scenario_paths:
        norm_p = str(raw_path or "").strip().replace("\\", "/")
        if not norm_p or norm_p.startswith("/") or ".." in norm_p.split("/"):
            errors.append(f"Invalid trusted scenario path: {raw_path!r}")
            continue
        try:
            raw_text = texts[norm_p] if norm_p in texts else await _fetch_remote(norm_p)
            loaded.extend(_parse_trusted_scenario_text(raw_text, norm_p))
        except Exception as exc:
            errors.append(f"Failed to load trusted scenario '{norm_p}': {exc}")
    return loaded, errors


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
    isolation: str = "strict",
    github_headers: dict[str, str] | None = None,
    is_head_current: Callable[[], Awaitable[bool]] | None = None,
    publish_fn: Callable[[VisualVerificationReport], Awaitable[tuple[str, int | None, str]]] | None = None,
) -> tuple[VisualVerificationReport, TaskGraph]:
    """Run the full Visual Verification DAG end-to-end and persist typed evidence."""
    started = time.monotonic()
    norm_tenant = _norm_tenant(tenant_id)
    kv = kv_store if kv_store is not None else (artifact_store.kv if artifact_store else None)
    art_store = artifact_store or VisualArtifactStore(kv_store=kv)
    g_backend = graph_backend or InMemoryBackend()
    task_id = f"wf-visual:{repo.lower()}:{int(pr_number)}:{revision.head_sha.lower()}"
    run_generation = _next_visual_generation(kv, repo, pr_number, tenant_id=norm_tenant)

    # Supersede older head/base work before running
    if kv is not None:
        invalidate_superseded_visual_reports(
            kv,
            repo=repo,
            pr_number=pr_number,
            new_head_sha=revision.head_sha,
            new_base_sha=revision.base_sha,
            tenant_id=norm_tenant,
            graph_backend=g_backend,
        )

    graph = build_visual_task_graph(
        task_id=task_id,
        repo=repo,
        pr_number=pr_number,
        head_sha=revision.head_sha,
        base_sha=revision.effective_baseline_sha,
        tenant_id=norm_tenant,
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
    configured_scenario_paths = [
        str(p).strip() for p in (getattr(config, "trusted_scenarios", None) or []) if str(p).strip()
    ]
    trusted_scenario_errors: list[str] = []
    effective_trusted_scenarios = trusted_scenarios
    if effective_trusted_scenarios is None and configured_scenario_paths:
        ok_strategy_for_scenarios, _ = revision.has_required_strategy_shas()
        if ok_strategy_for_scenarios:
            loaded_sc, trusted_scenario_errors = await _load_trusted_scenarios_from_revision(
                repo=repo,
                revision=revision,
                scenario_paths=configured_scenario_paths,
                file_texts=file_texts,
                github_headers=github_headers,
            )
            if loaded_sc and not trusted_scenario_errors:
                effective_trusted_scenarios = loaded_sc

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
        trusted_scenarios=effective_trusted_scenarios,
        allow_local_provider=allow_local_provider,
        preferred_provider=preferred_provider,
        isolation=isolation,
    )
    _finish_node("visual_impact_analysis", output={"ui_impact": plan.ui_impact_detected, "apps": len(plan.affected_apps)})
    _finish_node("visual_verification_plan", output={"plan_id": plan.plan_id, "required": len(plan.required_coverage)})

    policy_version = str(getattr(config, "policy_version", DEFAULT_POLICY_VERSION) or DEFAULT_POLICY_VERSION)
    require_human_approval = bool(getattr(config, "human_approval_required", False))
    base_masks = _coerce_base_masks(getattr(config, "masks", None))
    raw_threshold = getattr(config, "diff_threshold", None)
    base_threshold = DEFAULT_YIQ_THRESHOLD if raw_threshold is None else float(raw_threshold)
    effective_masks, effective_threshold, mask_warnings = enforce_trusted_masks(
        base_masks,
        candidate_masks,
        base_threshold=base_threshold,
        candidate_threshold=candidate_diff_threshold,
    )
    # Attach trusted base-policy masks (including selector masks) onto planned scenarios so the runner resolves them.
    if effective_masks and plan.scenarios:
        existing_by_sc: list[ScenarioSpec] = []
        for sc in plan.scenarios:
            known_ids = {m.id for m in sc.masks}
            extra = [m for m in effective_masks if m.id not in known_ids]
            existing_by_sc.append(sc.model_copy(update={"masks": list(sc.masks) + extra}) if extra else sc)
        plan = plan.model_copy(update={"scenarios": existing_by_sc})

    report_id = "visrep-" + hashlib.sha256(
        f"{norm_tenant}:{repo.lower()}:{pr_number}:{revision.effective_baseline_sha}:{revision.head_sha}:{plan.digest()}".encode()
    ).hexdigest()[:16]

    async def _persist_and_publish(report_obj: VisualVerificationReport, *, allow_publish: bool = True) -> None:
        head_still_current = True
        if is_head_current is not None and not await is_head_current():
            head_still_current = False
            report_obj.status = VisualVerificationStatus.STALE
            graph.mark_stale("superseded_before_publication")
        if allow_publish and head_still_current and report_obj.status is not VisualVerificationStatus.STALE and publish_fn is not None:
            comment_url, check_id, conclusion = await publish_fn(report_obj)
            report_obj.comment_url = comment_url
            report_obj.check_run_id = check_id
            report_obj.check_run_conclusion = conclusion
        if kv is not None:
            save_visual_report(
                kv,
                report_obj,
                update_latest=head_still_current,
                run_generation=run_generation,
            )

    # Fast-path non-UI PR or mode == off: skip browser execution cleanly!
    if plan.policy_mode is VisualPolicyMode.OFF or plan.skipped_non_ui:
        for nid in VISUAL_TASK_TYPES[2:-1]:
            _finish_node(nid, SubTaskStatus.CANCELLED, error="non_ui_or_disabled")
        surface_tag = "disabled_policy_off" if plan.policy_mode is VisualPolicyMode.OFF else "skipped_non_ui"
        report = VisualVerificationReport(
            report_id=report_id,
            tenant_id=norm_tenant,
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
                surface_coverage={"status": surface_tag},
            ),
            resource_usage=VisualResourceUsage(wall_clock_seconds=round(time.monotonic() - started, 3)),
        )
        report.evidence_digest = report.compute_evidence_digest()
        should_publish = plan.policy_mode is not VisualPolicyMode.OFF
        await _persist_and_publish(report, allow_publish=should_publish)
        _finish_node(
            "visual_evidence_publication",
            SubTaskStatus.COMPLETED if should_publish else SubTaskStatus.CANCELLED,
            error=None if should_publish else "policy_off",
            output={"report_id": report.report_id, "digest": report.evidence_digest},
        )
        return report, graph

    # Fail closed if the selected comparison strategy lacks its required SHA or trusted_scenarios failed to load.
    ok_strategy, strategy_err = revision.has_required_strategy_shas()
    precheck_errors: list[str] = []
    if not ok_strategy:
        precheck_errors.append(strategy_err)
    if trusted_scenario_errors:
        precheck_errors.extend(trusted_scenario_errors)
    if precheck_errors:
        for nid in VISUAL_TASK_TYPES[2:-1]:
            _finish_node(nid, SubTaskStatus.FAILED, error=precheck_errors[0])
        cov = VisualCoverageSummary(
            required_planned=max(1, len(plan.required_coverage) + len(plan.omitted_required_scenarios)),
            required_completed=0,
            optional_planned=len(plan.optional_coverage),
            missing_reasons=precheck_errors,
            incomplete_file_list=plan.incomplete_file_list,
        )
        report = VisualVerificationReport(
            report_id=report_id,
            tenant_id=norm_tenant,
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
            resource_usage=VisualResourceUsage(wall_clock_seconds=round(time.monotonic() - started, 3)),
        )
        report.evidence_digest = report.compute_evidence_digest()
        await _persist_and_publish(report, allow_publish=True)
        _finish_node("visual_evidence_publication", output={"report_id": report.report_id, "digest": report.evidence_digest})
        return report, graph

    # Check if budget prevents required coverage before launching browsers
    budget_blocked = not plan.expected_resources.within_budget
    if budget_blocked:
        for nid in VISUAL_TASK_TYPES[2:-1]:
            _finish_node(nid, SubTaskStatus.FAILED, error="budget_exceeded")
        cov = VisualCoverageSummary(
            required_planned=len(plan.required_coverage) + len(plan.omitted_required_scenarios),
            required_completed=0,
            optional_planned=len(plan.optional_coverage),
            budget_exceeded=True,
            missing_reasons=list(plan.expected_resources.budget_notes) or ["Execution/screenshot budget exceeded."],
        )
        report = VisualVerificationReport(
            report_id=report_id,
            tenant_id=norm_tenant,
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
        await _persist_and_publish(report, allow_publish=True)
        _finish_node("visual_evidence_publication", output={"report_id": report.report_id, "digest": report.evidence_digest})
        return report, graph

    # 3 & 4. Dual-revision execution (parallel when permitted)
    runner = DualRevisionRunner(
        baseline_cache=baseline_cache or BaselineCache(kv),
        executor=executor,
        github_headers=github_headers,
        preview_url=str(getattr(config, "preview_url", "") or ""),
        install_command=str(getattr(config, "install_command", "") or ""),
        build_command=str(getattr(config, "build_command", "") or ""),
        preview_command=str(getattr(config, "preview_command", "") or ""),
        extra_masks=effective_masks,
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
    req_planned_by_surface: dict[str, int] = {}
    req_completed_by_surface: dict[str, int] = {}
    for rt in plan.required_coverage:
        skey = rt.runtime_surface.value
        req_planned_by_surface[skey] = req_planned_by_surface.get(skey, 0) + 1

    missing_reasons: list[str] = list(mask_warnings)
    optional_missing_reasons: list[str] = []
    if plan.omitted_required_scenarios:
        missing_reasons.append(
            f"Required scenario(s) omitted by max_scenarios cap: {', '.join(plan.omitted_required_scenarios[:4])}"
        )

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
    a11y_enabled = bool(getattr(a11y_cfg, "enabled", True)) if a11y_cfg is not None else True
    raw_impacts = getattr(a11y_cfg, "fail_on_new_impacts", None) if a11y_cfg is not None else None
    blocking_impacts = DEFAULT_BLOCKING_IMPACTS if raw_impacts is None else tuple(raw_impacts)
    block_preexisting = bool(getattr(a11y_cfg, "block_existing", False))
    ignored_a11y_rules = list(getattr(a11y_cfg, "ignore_rules", None) or [])

    sc_by_id = {s.scenario_id: s for s in plan.scenarios}
    new_routes_by_app: set[tuple[str, str]] = {
        (app.app_id, r) for app in plan.affected_apps for r in app.new_routes
    }
    removed_routes_by_app: set[tuple[str, str]] = {
        (app.app_id, r) for app in plan.affected_apps for r in app.removed_routes
    }
    has_app_scoped_new = bool(new_routes_by_app)
    has_app_scoped_removed = bool(removed_routes_by_app)

    for target in all_targets:
        sc = sc_by_id.get(target.scenario_id)
        base_res = baseline_run.targets.get(target.target_id)
        cand_res = candidate_run.targets.get(target.target_id)
        is_new_route = ((target.app_id, target.route) in new_routes_by_app) if has_app_scoped_new else (target.route in plan.new_routes)
        is_removed_route = ((target.app_id, target.route) in removed_routes_by_app) if has_app_scoped_removed else (target.route in plan.removed_routes)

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

        # Accessibility diff for this target (respects a11y_enabled, multi-scan checkpoints, and baseline availability)
        if not a11y_enabled:
            a11y_diff = AccessibilityDiff(
                scan_complete=True,
                scanner_engine="disabled",
                notes=["Accessibility scanning disabled by repository policy."],
            )
            has_a11y_reg = False
        elif is_removed_route:
            a11y_diff = AccessibilityDiff(
                scan_complete=True,
                scanner_engine=base_res.accessibility_engine if base_res else "axe-core",
                notes=["Route removed in candidate revision; candidate accessibility scan not applicable."],
            )
            has_a11y_reg = False
        else:
            cand_scanned = bool(cand_res and cand_res.accessibility_complete)
            base_scanned = bool(base_res and base_res.accessibility_complete)
            if not is_new_route and not base_scanned:
                # Existing route without a usable baseline scan: report incomplete rather than blaming pre-existing debt as new.
                a11y_diff = AccessibilityDiff(
                    scan_complete=False,
                    scanner_engine=cand_res.accessibility_engine if cand_res else "axe-core",
                    notes=[
                        "Baseline accessibility scan was unavailable for this existing route; "
                        "cannot distinguish newly introduced violations from pre-existing debt."
                    ],
                )
            elif cand_res and cand_res.accessibility_scans:
                per_scan_diffs: list[AccessibilityDiff] = []
                base_scans = base_res.accessibility_scans if base_res else {}
                base_scans_ok = base_res.accessibility_scans_complete if base_res else {}
                scan_cp_ids = list(dict.fromkeys([*base_scans.keys(), *cand_res.accessibility_scans.keys()]))
                for scp in scan_cp_ids:
                    c_ok = bool(cand_res.accessibility_scans_complete.get(scp, cand_scanned))
                    b_ok = bool(base_scans_ok.get(scp, base_scanned)) if base_res else False
                    if not is_new_route and not b_ok:
                        per_scan_diffs.append(
                            AccessibilityDiff(
                                scan_complete=False,
                                scanner_engine=cand_res.accessibility_engine,
                                notes=[f"Baseline accessibility scan incomplete for checkpoint '{scp}'."],
                            )
                        )
                    else:
                        per_scan_diffs.append(
                            diff_accessibility(
                                base_scans.get(scp) if (b_ok and not is_new_route) else None,
                                cand_res.accessibility_scans.get(scp, []),
                                baseline_available=bool(b_ok and not is_new_route),
                                candidate_scanned=c_ok,
                                blocking_impacts=blocking_impacts,
                                block_preexisting=block_preexisting,
                                ignored_rules=ignored_a11y_rules,
                                scanner_engine=cand_res.accessibility_engine,
                            )
                        )
                a11y_diff = merge_accessibility_diffs(per_scan_diffs)
            else:
                a11y_diff = diff_accessibility(
                    base_res.accessibility_violations if (base_scanned and not is_new_route) else None,
                    cand_res.accessibility_violations if cand_res else [],
                    baseline_available=bool(base_scanned and not is_new_route),
                    candidate_scanned=cand_scanned,
                    blocking_impacts=blocking_impacts,
                    block_preexisting=block_preexisting,
                    ignored_rules=ignored_a11y_rules,
                    scanner_engine=cand_res.accessibility_engine if cand_res else "axe-core",
                )
            all_a11y_diffs.append(a11y_diff)
            has_a11y_reg = a11y_diff.blocking_new_violations > 0
            if not a11y_diff.scan_complete:
                gap_msg = f"{target.route} ({target.viewport.name}/{target.theme}): accessibility scan incomplete."
                if target.required:
                    missing_reasons.append(gap_msg)
                else:
                    optional_missing_reasons.append(gap_msg)
            block_impact_set = {str(i).lower() for i in blocking_impacts}
            for v in a11y_diff.new_violations:
                is_blocking = v.impact in block_impact_set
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

        def _safe_store_artifact(data: bytes, *, kind: str) -> tuple[ArtifactReference | None, str | None]:
            nonlocal shots_captured, dedup_count
            try:
                ref, dedup = art_store.store_artifact(
                    data=data,
                    kind=kind,
                    tenant_id=norm_tenant,
                    installation_id=installation_id,
                    repo=repo,
                    pr_number=pr_number,
                    baseline_sha=revision.effective_baseline_sha,
                    head_sha=revision.head_sha,
                    scenario_id=target.scenario_id,
                    checkpoint_id=cp_id,
                    private_repo=private_repo,
                )
                if kind in ("before", "after"):
                    shots_captured += 1
                dedup_count += int(dedup)
                return ref, None
            except ArtifactQuotaExceeded as exc:
                return None, str(exc)

        target_verified = False
        target_incomplete = False
        target_quota_rejected = False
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
            cp_quota_errs: list[str] = []
            if before_bytes is not None:
                before_ref, err = _safe_store_artifact(before_bytes, kind="before")
                if err:
                    cp_quota_errs.append(err)
            if after_bytes is not None:
                after_ref, err = _safe_store_artifact(after_bytes, kind="after")
                if err:
                    cp_quota_errs.append(err)
            if diff_res.diff_png is not None:
                diff_ref, err = _safe_store_artifact(diff_res.diff_png, kind="diff")
                if err:
                    cp_quota_errs.append(err)
            if diff_res.heatmap_png is not None:
                heat_ref, err = _safe_store_artifact(diff_res.heatmap_png, kind="heatmap")
                if err:
                    cp_quota_errs.append(err)

            if cp_quota_errs:
                target_quota_rejected = True
                quota_msg = f"{target.route} ({target.viewport.name}/{target.theme}/{target.browser}): {cp_quota_errs[0]}"
                if target.required:
                    missing_reasons.append(quota_msg)
                else:
                    optional_missing_reasons.append(quota_msg)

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

            a11y_ok_for_target = (not a11y_enabled) or is_removed_route or a11y_diff.scan_complete
            if (
                not cp_quota_errs
                and a11y_ok_for_target
                and diff_res.classification
                in (
                    VisualDiffClassification.UNCHANGED,
                    VisualDiffClassification.EXPECTED_VISUAL_CHANGE,
                    VisualDiffClassification.UNEXPECTED_VISUAL_CHANGE,
                    VisualDiffClassification.NEWLY_INTRODUCED_UI,
                    VisualDiffClassification.REMOVED_UI,
                )
            ):
                target_verified = True
            elif diff_res.classification in (
                VisualDiffClassification.BASELINE_UNAVAILABLE,
                VisualDiffClassification.CANDIDATE_UNAVAILABLE,
                VisualDiffClassification.INCOMPARABLE,
                VisualDiffClassification.INCOMPLETE_VERIFICATION,
            ):
                target_incomplete = True
                gap_msg = f"{target.route} ({target.viewport.name}/{target.theme}/{target.browser}): {diff_res.classification_reason}"
                if target.required:
                    missing_reasons.append(gap_msg)
                else:
                    optional_missing_reasons.append(gap_msg)

        if target_verified and not target_quota_rejected and not target_incomplete:
            if target.required:
                req_completed += 1
                skey = target.runtime_surface.value
                req_completed_by_surface[skey] = req_completed_by_surface.get(skey, 0) + 1
            else:
                opt_completed += 1

    if not a11y_enabled:
        merged_a11y = AccessibilityDiff(
            scan_complete=True,
            scanner_engine="disabled",
            notes=["Accessibility scanning disabled by repository policy."],
        )
    else:
        merged_a11y = merge_accessibility_diffs(all_a11y_diffs)
    _finish_node("ui_functional_tests", output={"total": len(scenario_results)})
    _finish_node("visual_comparison", output={"checkpoints": len(checkpoints)})
    _finish_node("accessibility_scan", output={"new_violations": len(merged_a11y.new_violations)})

    # 8. Optional AI Visual Intelligence review
    vision_cfg = getattr(config, "vision", None)
    vision_enabled = bool(getattr(vision_cfg, "enabled", True)) if vision_cfg is not None else (llm_call is not None)
    allow_private_images = bool(getattr(vision_cfg, "allow_private_images", False)) if vision_cfg is not None else False
    raw_max_imgs = getattr(vision_cfg, "max_images", None) if vision_cfg is not None else None
    max_vision_images = 4 if raw_max_imgs is None else int(raw_max_imgs)

    def _load_art_bytes(aid: str) -> bytes | None:
        try:
            _, data = art_store.read_artifact(aid, tenant_id=norm_tenant, repo=repo, pr_number=pr_number)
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
        tenant_id=norm_tenant,
        workflow_id=task_id,
    )
    findings.extend(ai_findings)
    _finish_node("visual_review", output={"available": ai_result.available, "verdict": ai_result.verdict})

    # 9. Finding validation & overall status determination
    surface_coverage: dict[str, str] = {}
    for app in plan.affected_apps:
        surf = app.runtime_surface.value
        planned_s = req_planned_by_surface.get(surf, 0)
        completed_s = req_completed_by_surface.get(surf, 0)
        surface_coverage[surf] = "verified" if (planned_s > 0 and completed_s >= planned_s) else "incomplete"
        if surf == "desktop_browser_frontend":
            surface_coverage["desktop_tauri_native"] = "not_tested_by_browser_runner"

    coverage = VisualCoverageSummary(
        required_planned=len(plan.required_coverage) + len(plan.omitted_required_scenarios),
        required_completed=req_completed,
        optional_planned=len(plan.optional_coverage),
        optional_completed=opt_completed,
        baseline_cache_hits=baseline_run.cache_hits,
        missing_reasons=list(dict.fromkeys(missing_reasons)),
        optional_missing_reasons=list(dict.fromkeys(optional_missing_reasons)),
        incomplete_file_list=plan.incomplete_file_list,
        budget_exceeded=bool(plan.omitted_required_scenarios),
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
        tenant_id=norm_tenant,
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
    await _persist_and_publish(report, allow_publish=True)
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
        head_matches = new_report.revision.head_sha.lower() == new_head.lower()
        new_blocking = [f for f in new_report.findings if f.confirmed_deterministic and f.blocking]
        prev_blocking_n = len([f for f in current_report.findings if f.confirmed_deterministic and f.blocking])
        verified_clean = (
            head_matches
            and new_report.status in (VisualVerificationStatus.PASSED, VisualVerificationStatus.PASSED_WITH_CHANGES)
            and len(new_blocking) == 0
            and new_report.coverage.mandatory_complete
        )
        made_progress = head_matches and (len(new_blocking) < prev_blocking_n or verified_clean)
        fail_sig = (
            "mismatched_reverify_head_sha"
            if not head_matches
            else (None if verified_clean else (new_blocking[0].fingerprint if new_blocking else new_report.status.value))
        )

        outcome = RepairOutcome(
            iteration=iteration,
            head_sha=new_head,
            verified=verified_clean,
            failure_signature=fail_sig,
            progress=made_progress,
            ci_state="passed" if verified_clean else "failed",
            independent_verification=verified_clean,
            remaining_open=len(new_blocking) if head_matches else prev_blocking_n,
        )
        decision = loop.record(outcome)
        if head_matches:
            new_report.repair_history.append({
                "iteration": iteration,
                "from_report_id": current_report.report_id,
                "from_head_sha": current_report.revision.head_sha,
                "to_head_sha": new_head,
                "verified": verified_clean,
                "remaining_blocking": len(new_blocking),
                "decision": decision.action.value,
            })
            current_report = new_report
        iterations.append({
            "iteration": iteration,
            "new_head_sha": new_head,
            "new_report_id": new_report.report_id if head_matches else "",
            "head_matches": head_matches,
            "verified": verified_clean,
            "decision": decision.model_dump(),
        })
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
