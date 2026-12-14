"""Typed data models for the Helios Visual Intelligence & UI Verification Engine.

All models are pure Pydantic v2 contracts (standalone-importable without Redis or FastAPI)
so they can be shared across the planner, dual-revision runner, pixel comparison engine,
accessibility scanner, artifact store, AI visual analyzer, TaskGraph orchestrator,
merge gate, and REST API.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

try:
    from workflow.verification import TestOutcomeClass
except ImportError:  # pragma: no cover - repo-root import layout
    from backend.workflow.verification import TestOutcomeClass  # type: ignore[no-redef]


RUNNER_VERSION = "helios-visual-1.0.0"
CAPTURE_PLAN_VERSION = "v1"
DEFAULT_POLICY_VERSION = "visual-policy-v1"
WCAG_AUTOMATED_DISCLAIMER = (
    "Automated accessibility scanning (axe-core + keyboard/focus checks) catches common "
    "regressions but does not establish comprehensive WCAG compliance."
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ComparisonStrategy(str, Enum):
    TARGET_BRANCH = "target_branch"
    MERGE_BASE = "merge_base"
    MERGE_CANDIDATE = "merge_candidate"


class VisualPolicyMode(str, Enum):
    OFF = "off"
    ADVISORY = "advisory"
    ENFORCE = "enforce"


class VisualDiffClassification(str, Enum):
    UNCHANGED = "UNCHANGED"
    EXPECTED_VISUAL_CHANGE = "EXPECTED_VISUAL_CHANGE"
    UNEXPECTED_VISUAL_CHANGE = "UNEXPECTED_VISUAL_CHANGE"
    NEWLY_INTRODUCED_UI = "NEWLY_INTRODUCED_UI"
    REMOVED_UI = "REMOVED_UI"
    BASELINE_UNAVAILABLE = "BASELINE_UNAVAILABLE"
    CANDIDATE_UNAVAILABLE = "CANDIDATE_UNAVAILABLE"
    INCOMPARABLE = "INCOMPARABLE"
    INCOMPLETE_VERIFICATION = "INCOMPLETE_VERIFICATION"


class VisualVerificationStatus(str, Enum):
    PENDING = "PENDING"
    PASSED = "PASSED"
    PASSED_WITH_CHANGES = "PASSED_WITH_CHANGES"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    FAILED = "FAILED"
    INCOMPLETE = "INCOMPLETE"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    STALE = "STALE"


class RuntimeSurface(str, Enum):
    BROWSER_WEB = "browser_web"
    DESKTOP_BROWSER_FRONTEND = "desktop_browser_frontend"
    DESKTOP_TAURI_NATIVE = "desktop_tauri_native"


class RevisionIdentity(BaseModel):
    """Exact immutable revision provenance for a dual-revision visual comparison."""

    repo: str
    head_repo: str = ""
    target_branch: str = "main"
    base_sha: str
    merge_base_sha: str | None = None
    head_sha: str
    merge_candidate_sha: str | None = None
    comparison_strategy: ComparisonStrategy = ComparisonStrategy.TARGET_BRANCH

    @property
    def effective_baseline_sha(self) -> str:
        if self.comparison_strategy is ComparisonStrategy.MERGE_BASE and self.merge_base_sha:
            return self.merge_base_sha
        return self.base_sha

    @property
    def effective_candidate_sha(self) -> str:
        if self.comparison_strategy is ComparisonStrategy.MERGE_CANDIDATE and self.merge_candidate_sha:
            return self.merge_candidate_sha
        return self.head_sha

    def has_required_strategy_shas(self) -> tuple[bool, str]:
        if self.comparison_strategy is ComparisonStrategy.MERGE_BASE and not (self.merge_base_sha or "").strip():
            return (
                False,
                "Could not resolve an immutable merge-base commit SHA for comparison_strategy='merge_base'.",
            )
        if self.comparison_strategy is ComparisonStrategy.MERGE_CANDIDATE and not (self.merge_candidate_sha or "").strip():
            return (
                False,
                "Could not resolve a clean merge-candidate commit SHA for comparison_strategy='merge_candidate'.",
            )
        return True, ""


class ViewportSpec(BaseModel):
    name: Literal["desktop", "mobile", "tablet"] = "desktop"
    width: int = Field(default=1440, ge=240, le=3840)
    height: int = Field(default=900, ge=240, le=3840)
    device_scale_factor: float = Field(default=1.0, ge=1.0, le=3.0)
    is_mobile: bool = False
    has_touch: bool = False
    emulation_note: str = ""

    @classmethod
    def preset(cls, name: str) -> "ViewportSpec":
        key = str(name or "desktop").strip().lower()
        if key == "mobile":
            return cls(
                name="mobile",
                width=390,
                height=844,
                device_scale_factor=2.0,
                is_mobile=True,
                has_touch=True,
                emulation_note="Chromium mobile viewport emulation (not real Safari or native iOS).",
            )
        if key == "tablet":
            return cls(
                name="tablet",
                width=834,
                height=1112,
                device_scale_factor=2.0,
                is_mobile=False,
                has_touch=True,
                emulation_note="Chromium tablet viewport emulation.",
            )
        return cls(name="desktop", width=1440, height=900, device_scale_factor=1.0)


class MaskRegion(BaseModel):
    """Reviewed mask region to exclude deterministic noise (timestamps, animated avatars)."""

    id: str = ""
    selector: str | None = Field(default=None, max_length=300)
    x: int | None = Field(default=None, ge=0)
    y: int | None = Field(default=None, ge=0)
    width: int | None = Field(default=None, ge=1)
    height: int | None = Field(default=None, ge=1)
    reason: str = Field(min_length=1, max_length=300)
    reviewed_in_base: bool = True

    @model_validator(mode="after")
    def _validate_target(self) -> "MaskRegion":
        has_rect = all(v is not None for v in (self.x, self.y, self.width, self.height))
        if not self.selector and not has_rect:
            raise ValueError("MaskRegion must define either a CSS selector or an (x, y, width, height) rect.")
        if not self.id:
            basis = f"{self.selector or ''}:{self.x}:{self.y}:{self.width}:{self.height}"
            self.id = "mask-" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:10]
        return self


ScenarioAction = Literal[
    "navigate",
    "click",
    "fill",
    "select",
    "press",
    "hover",
    "scroll",
    "open_dialog",
    "close_dialog",
    "wait_for",
    "assert_visible",
    "assert_text",
    "assert_state",
    "assert_url",
    "assert_focus",
    "screenshot",
    "axe_scan",
]


class ScenarioStep(BaseModel):
    """One declarative step in a trusted Helios UI scenario."""

    action: ScenarioAction
    target: str | None = Field(
        default=None,
        max_length=300,
        description="Locator expression: role=button[name='Save'], testid=repo-picker, label=..., text=..., or CSS selector.",
    )
    value: str | None = Field(default=None, max_length=1000)
    route: str | None = Field(default=None, max_length=300)
    checkpoint_id: str | None = Field(default=None, max_length=120)
    state: Literal["visible", "hidden", "enabled", "disabled", "checked", "unchecked", "focused"] | None = None
    expected_statuses: list[int] = Field(
        default_factory=list,
        description="HTTP status codes expected for intentional negative-test steps (not treated as runtime errors).",
    )
    timeout_ms: int = Field(default=10_000, ge=500, le=60_000)


class ScenarioSpec(BaseModel):
    """Declarative UI scenario executed identically against baseline and candidate."""

    scenario_id: str = Field(min_length=1, max_length=120)
    name: str = Field(min_length=1, max_length=200)
    route: str = "/"
    app_id: str = "default"
    trusted: bool = True
    required: bool = True
    version: str = "1"
    steps: list[ScenarioStep] = Field(default_factory=list)
    masks: list[MaskRegion] = Field(default_factory=list)
    ready_selector: str = ""
    expected_error_statuses: list[int] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)

    def digest(self) -> str:
        payload = self.model_dump(mode="json")
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]


class AppTarget(BaseModel):
    """Detected frontend application target within a single-app or monorepo repository."""

    app_id: str
    name: str
    project_dir: str = "."
    framework: str = "unknown"  # react, vue, svelte, angular, astro, next, nuxt, html, unknown
    runtime_surface: RuntimeSurface = RuntimeSurface.BROWSER_WEB
    package_manager: str = "npm"
    install_command: str = ""
    build_command: str = ""
    preview_command: str = ""
    preview_url: str = "http://localhost:5173"
    playwright_config: str | None = None
    affected_files: list[str] = Field(default_factory=list)
    affected_routes: list[str] = Field(default_factory=list)
    new_routes: list[str] = Field(default_factory=list)
    removed_routes: list[str] = Field(default_factory=list)
    affected_components: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


class CoverageTarget(BaseModel):
    """One concrete (app, scenario, route, viewport, theme, browser) verification unit."""

    target_id: str
    app_id: str
    scenario_id: str
    route: str
    viewport: ViewportSpec
    theme: Literal["light", "dark"] = "light"
    browser: Literal["chromium", "firefox", "webkit"] = "chromium"
    runtime_surface: RuntimeSurface = RuntimeSurface.BROWSER_WEB
    required: bool = True
    reason: str = ""


class ResourceEstimate(BaseModel):
    estimated_screenshots: int = 0
    estimated_scenarios: int = 0
    estimated_sandbox_seconds: float = 0.0
    estimated_llm_images: int = 0
    estimated_parallelism: int = 1
    within_budget: bool = True
    budget_notes: list[str] = Field(default_factory=list)


class VisualVerificationPlan(BaseModel):
    """Deterministic output of the UI impact planner."""

    plan_id: str
    repo: str
    pr_number: int | None = None
    ui_impact_detected: bool = False
    skipped_non_ui: bool = False
    incomplete_file_list: bool = False
    risk_level: Literal["low", "normal", "high", "critical"] = "normal"
    expanded_matrix: bool = False
    policy_mode: VisualPolicyMode = VisualPolicyMode.ADVISORY
    comparison_strategy: ComparisonStrategy = ComparisonStrategy.TARGET_BRANCH
    affected_apps: list[AppTarget] = Field(default_factory=list)
    affected_routes: list[str] = Field(default_factory=list)
    affected_components: list[str] = Field(default_factory=list)
    new_routes: list[str] = Field(default_factory=list)
    removed_routes: list[str] = Field(default_factory=list)
    scenarios: list[ScenarioSpec] = Field(default_factory=list)
    omitted_required_scenarios: list[str] = Field(default_factory=list)
    omitted_optional_scenarios: list[str] = Field(default_factory=list)
    required_coverage: list[CoverageTarget] = Field(default_factory=list)
    optional_coverage: list[CoverageTarget] = Field(default_factory=list)
    viewports: list[ViewportSpec] = Field(default_factory=list)
    themes: list[Literal["light", "dark"]] = Field(default_factory=lambda: ["light", "dark"])
    browsers: list[Literal["chromium", "firefox", "webkit"]] = Field(default_factory=lambda: ["chromium"])
    selected_provider: str | None = None
    provider_execution_capable: bool = False
    provider_reasons: list[str] = Field(default_factory=list)
    expected_resources: ResourceEstimate = Field(default_factory=ResourceEstimate)
    selection_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    runtime_surface_notes: list[str] = Field(default_factory=list)
    plan_version: str = CAPTURE_PLAN_VERSION
    created_at: str = Field(default_factory=now_iso)

    def digest(self) -> str:
        canonical = {
            "repo": self.repo.lower(),
            "ui_impact_detected": self.ui_impact_detected,
            "comparison_strategy": self.comparison_strategy.value,
            "required_coverage": [c.target_id for c in self.required_coverage],
            "optional_coverage": [c.target_id for c in self.optional_coverage],
            "scenarios": [s.digest() for s in self.scenarios],
            "plan_version": self.plan_version,
        }
        return hashlib.sha256(json.dumps(canonical, sort_keys=True).encode("utf-8")).hexdigest()[:20]


class ArtifactReference(BaseModel):
    """Immutable, content-addressed, tenant-scoped reference to a visual artifact."""

    artifact_id: str
    kind: Literal["before", "after", "diff", "heatmap", "trace", "report", "accessibility"]
    content_hash: str
    mime_type: str = "image/png"
    byte_size: int = 0
    width: int | None = None
    height: int | None = None
    tenant_id: str = "default"
    installation_id: int | None = None
    repo: str = ""
    pr_number: int = 0
    baseline_sha: str = ""
    head_sha: str = ""
    scenario_id: str = ""
    checkpoint_id: str = ""
    storage_backend: str = "local"
    storage_key: str = ""
    public_url: str = ""  # ALWAYS empty for private repositories
    authenticated_path: str = ""
    private_repo: bool = True
    created_at: str = Field(default_factory=now_iso)
    expires_at: str | None = None
    expired: bool = False
    cleaned_up: bool = False


class BrowserRuntimeError(BaseModel):
    kind: Literal["console_error", "page_error", "request_failed", "http_error"]
    message: str
    url: str = ""
    status_code: int | None = None
    route: str = ""
    intentional: bool = False
    timestamp: str = Field(default_factory=now_iso)


class TestAssertionResult(BaseModel):
    assertion_id: str
    description: str
    passed: bool
    expected: str = ""
    actual: str = ""
    locator: str = ""
    error: str = ""


class AccessibilityViolation(BaseModel):
    rule_id: str
    impact: Literal["critical", "serious", "moderate", "minor", "unknown"] = "moderate"
    help: str = ""
    description: str = ""
    help_url: str = ""
    targets: list[str] = Field(default_factory=list)
    route: str = "/"
    viewport: str = "desktop"
    theme: str = "light"
    source: Literal["axe-core", "keyboard-check", "dom-fallback"] = "axe-core"
    blocking: bool = False
    fingerprint: str = ""

    @model_validator(mode="after")
    def _ensure_fingerprint(self) -> "AccessibilityViolation":
        if not self.fingerprint:
            basis = "|".join([
                self.rule_id.strip().lower(),
                self.impact,
                ",".join(sorted(t.strip() for t in self.targets)),
                self.route,
                self.viewport,
                self.theme,
            ])
            self.fingerprint = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:24]
        return self


class AccessibilityDiff(BaseModel):
    scan_complete: bool = False
    scanner_engine: str = "axe-core"
    new_violations: list[AccessibilityViolation] = Field(default_factory=list)
    preexisting_violations: list[AccessibilityViolation] = Field(default_factory=list)
    resolved_violations: list[AccessibilityViolation] = Field(default_factory=list)
    keyboard_checks_passed: int = 0
    keyboard_checks_failed: int = 0
    blocking_new_violations: int = 0
    notes: list[str] = Field(default_factory=list)
    wcag_disclaimer: str = WCAG_AUTOMATED_DISCLAIMER


class ScenarioExecutionResult(BaseModel):
    scenario_id: str
    scenario_name: str
    app_id: str = "default"
    route: str = "/"
    viewport: str = "desktop"
    theme: str = "light"
    browser: str = "chromium"
    runtime_surface: RuntimeSurface = RuntimeSurface.BROWSER_WEB
    trusted: bool = True
    outcome: TestOutcomeClass = TestOutcomeClass.NOT_EXECUTED
    attempts: int = 0
    duration_ms: int = 0
    assertions: list[TestAssertionResult] = Field(default_factory=list)
    browser_errors: list[BrowserRuntimeError] = Field(default_factory=list)
    failure_reason: str = ""
    trace_artifact: ArtifactReference | None = None


class CheckpointEvidence(BaseModel):
    """Complete before/after/diff evidence bundle for one named scenario checkpoint."""

    evidence_id: str
    scenario_id: str
    checkpoint_id: str
    app_id: str = "default"
    route: str = "/"
    viewport: str = "desktop"
    width: int = 1440
    height: int = 900
    theme: Literal["light", "dark"] = "light"
    browser: Literal["chromium", "firefox", "webkit"] = "chromium"
    runtime_surface: RuntimeSurface = RuntimeSurface.BROWSER_WEB
    before_artifact: ArtifactReference | None = None
    after_artifact: ArtifactReference | None = None
    diff_artifact: ArtifactReference | None = None
    heatmap_artifact: ArtifactReference | None = None
    changed_pixels: int | None = 0
    total_pixels: int = 0
    changed_ratio: float | None = 0.0
    changed_percent: float | None = 0.0
    diff_threshold: float = 0.1
    before_dimensions: tuple[int, int] | None = None
    after_dimensions: tuple[int, int] | None = None
    dimensions_match: bool = True
    classification: VisualDiffClassification = VisualDiffClassification.INCOMPLETE_VERIFICATION
    classification_reason: str = ""
    masks_applied: list[MaskRegion] = Field(default_factory=list)
    assertions: list[TestAssertionResult] = Field(default_factory=list)
    browser_errors: list[BrowserRuntimeError] = Field(default_factory=list)
    accessibility: AccessibilityDiff | None = None
    baseline_sha: str = ""
    candidate_sha: str = ""
    comparison_strategy: ComparisonStrategy = ComparisonStrategy.TARGET_BRANCH
    fixture_version: str = "fixtures-v1"
    capture_plan_version: str = CAPTURE_PLAN_VERSION
    provider: str = ""
    runner_version: str = RUNNER_VERSION
    baseline_cache_hit: bool = False
    captured_at: str = Field(default_factory=now_iso)


class VisualFinding(BaseModel):
    """A structured visual/functional/accessibility finding with deterministic provenance."""

    finding_id: str
    fingerprint: str = ""
    kind: Literal["functional_regression", "accessibility_regression", "visual_regression", "design_advisory", "coverage_gap"]
    severity: Literal["critical", "high", "medium", "low"] = "medium"
    blocking: bool = False
    confirmed_deterministic: bool = False
    title: str
    message: str
    suggestion: str = ""
    file: str = ""
    route: str = ""
    viewport: str = ""
    theme: str = ""
    scenario_id: str = ""
    checkpoint_id: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    validation_state: str = "UNVERIFIED"
    source: Literal["playwright", "pixelmatch", "axe-core", "vision-llm", "planner"] = "playwright"

    @model_validator(mode="after")
    def _ensure_fp(self) -> "VisualFinding":
        if not self.fingerprint:
            basis = "|".join([self.kind, self.route, self.viewport, self.theme, self.checkpoint_id, self.title.lower()])
            self.fingerprint = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
        return self


class VisualAnalysisResult(BaseModel):
    """Structured output of the AI Visual Intelligence Agent."""

    available: bool = False
    vision_used: bool = False
    model_used: str = ""
    provider_used: str = ""
    fallback_reason: str = ""
    verdict: Literal["pass", "warn", "fail", "skip", "unavailable"] = "unavailable"
    summary: str = ""
    matches_pr_intent: bool | None = None
    intent_assessment: str = ""
    layout_coherence: str = ""
    responsive_assessment: str = ""
    clipping_or_overlap: list[str] = Field(default_factory=list)
    unexpected_changes: list[str] = Field(default_factory=list)
    deterministic_confirmed: list[str] = Field(default_factory=list)
    advisory_observations: list[dict[str, Any]] = Field(default_factory=list)
    wins: list[str] = Field(default_factory=list)
    images_analyzed: int = 0
    score: int = Field(default=0, ge=0, le=100)
    scores: dict[str, int] = Field(default_factory=dict)
    prompt_injection_detected: bool = False


class VisualApproval(BaseModel):
    """Authorized human approval for intentional visual changes, strictly SHA/digest-bound."""

    approval_id: str
    repo: str
    pr_number: int
    baseline_sha: str
    head_sha: str
    evidence_digest: str
    policy_version: str = DEFAULT_POLICY_VERSION
    approved_by: str
    reason: str = ""
    approved_at: str = Field(default_factory=now_iso)

    def matches(self, *, baseline_sha: str, head_sha: str, evidence_digest: str, policy_version: str) -> bool:
        return (
            self.baseline_sha.lower() == baseline_sha.lower()
            and self.head_sha.lower() == head_sha.lower()
            and self.evidence_digest == evidence_digest
            and self.policy_version == policy_version
        )


class VisualCoverageSummary(BaseModel):
    required_planned: int = 0
    required_completed: int = 0
    optional_planned: int = 0
    optional_completed: int = 0
    baseline_cache_hits: int = 0
    missing_reasons: list[str] = Field(default_factory=list)
    optional_missing_reasons: list[str] = Field(default_factory=list)
    incomplete_file_list: bool = False
    budget_exceeded: bool = False
    provider_unavailable: bool = False
    surface_coverage: dict[str, str] = Field(default_factory=dict)

    @property
    def mandatory_complete(self) -> bool:
        return (
            not self.incomplete_file_list
            and not self.budget_exceeded
            and not self.provider_unavailable
            and self.required_completed >= self.required_planned
            and not self.missing_reasons
        )


class VisualResourceUsage(BaseModel):
    wall_clock_seconds: float = 0.0
    sandbox_seconds: float = 0.0
    baseline_sandbox_seconds: float = 0.0
    candidate_sandbox_seconds: float = 0.0
    screenshots_captured: int = 0
    baseline_cache_hits: int = 0
    deduplicated_artifacts: int = 0
    llm_calls: int = 0
    llm_images_sent: int = 0
    retries: int = 0


class VisualVerificationReport(BaseModel):
    """Canonical persisted visual verification evidence manifest for one PR head."""

    model_config = ConfigDict(extra="ignore")

    report_id: str
    tenant_id: str = "default"
    installation_id: int | None = None
    repo: str
    pr_number: int
    revision: RevisionIdentity
    policy_mode: VisualPolicyMode = VisualPolicyMode.ADVISORY
    policy_version: str = DEFAULT_POLICY_VERSION
    status: VisualVerificationStatus = VisualVerificationStatus.PENDING
    plan_digest: str = ""
    evidence_digest: str = ""
    plan: VisualVerificationPlan | None = None
    coverage: VisualCoverageSummary = Field(default_factory=VisualCoverageSummary)
    checkpoints: list[CheckpointEvidence] = Field(default_factory=list)
    scenario_results: list[ScenarioExecutionResult] = Field(default_factory=list)
    accessibility: AccessibilityDiff = Field(default_factory=AccessibilityDiff)
    browser_errors: list[BrowserRuntimeError] = Field(default_factory=list)
    findings: list[VisualFinding] = Field(default_factory=list)
    ai_analysis: VisualAnalysisResult = Field(default_factory=VisualAnalysisResult)
    approvals: list[VisualApproval] = Field(default_factory=list)
    resource_usage: VisualResourceUsage = Field(default_factory=VisualResourceUsage)
    repair_history: list[dict[str, Any]] = Field(default_factory=list)
    comment_url: str = ""
    check_run_id: int | None = None
    check_run_conclusion: str = ""
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)

    def compute_evidence_digest(self) -> str:
        material = {
            "repo": self.repo.lower(),
            "pr_number": self.pr_number,
            "baseline_sha": self.revision.effective_baseline_sha.lower(),
            "head_sha": self.revision.effective_candidate_sha.lower(),
            "policy_version": self.policy_version,
            "checkpoints": [
                {
                    "id": f"{c.scenario_id}:{c.checkpoint_id}:{c.viewport}:{c.theme}:{c.browser}",
                    "before": c.before_artifact.content_hash if c.before_artifact else None,
                    "after": c.after_artifact.content_hash if c.after_artifact else None,
                    "diff": c.diff_artifact.content_hash if c.diff_artifact else None,
                    "classification": c.classification.value,
                    "changed_pixels": c.changed_pixels,
                }
                for c in sorted(
                    self.checkpoints,
                    key=lambda x: (x.scenario_id, x.checkpoint_id, x.viewport, x.theme, x.browser),
                )
            ],
            "outcomes": [
                {"id": s.scenario_id, "outcome": s.outcome.value}
                for s in sorted(self.scenario_results, key=lambda x: (x.scenario_id, x.viewport, x.theme, x.browser))
            ],
        }
        return hashlib.sha256(json.dumps(material, sort_keys=True).encode("utf-8")).hexdigest()[:32]

    def has_valid_approval(self) -> bool:
        digest = self.evidence_digest or self.compute_evidence_digest()
        return any(
            a.matches(
                baseline_sha=self.revision.effective_baseline_sha,
                head_sha=self.revision.head_sha,
                evidence_digest=digest,
                policy_version=self.policy_version,
            )
            for a in self.approvals
        )

    @property
    def blocking_findings(self) -> list[VisualFinding]:
        return [f for f in self.findings if f.blocking]

    @property
    def functional_failures(self) -> list[ScenarioExecutionResult]:
        return [
            s for s in self.scenario_results
            if s.outcome in (
                TestOutcomeClass.DETERMINISTIC_FAILURE,
                TestOutcomeClass.TIMED_OUT,
                TestOutcomeClass.INFRA_FAILURE,
            )
        ]

    @property
    def requires_human_approval(self) -> bool:
        return any(
            c.classification in (
                VisualDiffClassification.UNEXPECTED_VISUAL_CHANGE,
                VisualDiffClassification.EXPECTED_VISUAL_CHANGE,
            )
            for c in self.checkpoints
        ) and not self.has_valid_approval()
