"""Comprehensive unit and integration tests for the Helios Visual Intelligence
& Automated UI Verification Engine (`backend/design/visual/*`) and its
integrations with the merge gate, sandbox router, repo config, and FastAPI API.
"""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import main
import store
from design.visual import (
    AccessibilityDiff,
    AccessibilityViolation,
    ArtifactReference,
    ArtifactValidationError,
    BaselineCache,
    BrowserRuntimeError,
    CheckpointEvidence,
    ComparisonStrategy,
    CoverageTarget,
    DualRevisionRunner,
    LocalFsArtifactBackend,
    MaskRegion,
    RevisionCheckpointCapture,
    RevisionIdentity,
    RevisionRunOutput,
    RevisionTargetResult,
    RuntimeSurface,
    ScenarioSpec,
    TestAssertionResult as AssertionResult,
    VISUAL_CHECK_RUN_NAME,
    VISUAL_TASK_TYPES,
    ViewportSpec,
    VisualArtifactStore,
    VisualCoverageSummary,
    VisualDiffClassification,
    VisualPolicyMode,
    VisualVerificationPlan,
    VisualVerificationReport,
    VisualVerificationStatus,
    WCAG_AUTOMATED_DISCLAIMER,
    baseline_cache_key,
    build_visual_task_graph,
    check_run_payload_for_report,
    compare_screenshots,
    decode_png_rgba,
    diff_accessibility,
    encode_png_rgba,
    invalidate_superseded_visual_reports,
    list_visual_history,
    load_visual_report,
    make_solid_png,
    merge_accessibility_diffs,
    parse_axe_violations,
    plan_visual_verification,
    publish_visual_report,
    record_visual_approval,
    render_visual_report_comment,
    run_visual_repair_and_reverify,
    run_visual_verification_pipeline,
    save_visual_report,
    validate_png_bytes,
    visual_comment_marker,
)
from review.config import RepoConfig, VisualAccessibilityConfig, VisualVerificationConfig, parse_pragent_yaml
from sandboxes.router import provider_supports_browser, select_execution_provider
from workflow.verification import TestOutcomeClass
from workflow.gate import GateStatus, evaluate_gate, gate_from_merge_signals
from workflow.taskmaster import InMemoryBackend
from workflow.verification import TestOutcomeClass as OutcomeClass

TOKEN = "test-visual-verification-api-token"
BASE_SHA = "1" * 40
HEAD_SHA = "2" * 40
HEAD_SHA_2 = "3" * 40
BASE_SHA_2 = "4" * 40


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_rect_png(
    width: int,
    height: int,
    bg: tuple[int, int, int, int] = (255, 255, 255, 255),
    rect: tuple[int, int, int, int] | None = None,
    fg: tuple[int, int, int, int] = (220, 20, 60, 255),
) -> bytes:
    """Create a deterministic PNG with an optional solid rectangle."""
    buf = bytearray(bytes(bg) * (width * height))
    if rect is not None:
        rx, ry, rw, rh = rect
        for y in range(max(0, ry), min(height, ry + rh)):
            for x in range(max(0, rx), min(width, rx + rw)):
                off = (y * width + x) * 4
                buf[off : off + 4] = bytes(fg)
    return encode_png_rgba(width, height, buf)


def _revision(
    repo: str = "acme/web-app",
    base_sha: str = BASE_SHA,
    head_sha: str = HEAD_SHA,
    strategy: ComparisonStrategy = ComparisonStrategy.TARGET_BRANCH,
) -> RevisionIdentity:
    return RevisionIdentity(
        repo=repo,
        target_branch="main",
        base_sha=base_sha,
        head_sha=head_sha,
        comparison_strategy=strategy,
    )


def _artifact_store(tmp_path: Path, kv: Any = None) -> VisualArtifactStore:
    return VisualArtifactStore(
        backend=LocalFsArtifactBackend(tmp_path / "visual-artifacts"),
        kv_store=kv if kv is not None else store,
    )


def _make_executor(
    *,
    before_png: bytes | None = None,
    after_png: bytes | None = None,
    before_by_vp: dict[str, bytes | None] | None = None,
    after_by_vp: dict[str, bytes | None] | None = None,
    candidate_outcome: OutcomeClass = OutcomeClass.PASSED,
    candidate_outcome_by_vp: dict[str, OutcomeClass] | None = None,
    candidate_assertions: list[AssertionResult] | None = None,
    candidate_errors: list[BrowserRuntimeError] | None = None,
    baseline_a11y: list[AccessibilityViolation] | None = None,
    candidate_a11y: list[AccessibilityViolation] | None = None,
    baseline_build_ok: bool = True,
    candidate_build_ok: bool = True,
    baseline_infra_error: str = "",
    candidate_infra_error: str = "",
    call_log: list[tuple[str, str, list[str]]] | None = None,
):
    """Build a deterministic async RevisionExecutor for pipeline tests."""

    async def _executor(
        role: str,
        sha: str,
        targets: list[CoverageTarget],
        scenarios_by_id: dict[str, ScenarioSpec],
        plan: VisualVerificationPlan,
    ) -> RevisionRunOutput:
        if call_log is not None:
            call_log.append((role, sha, [t.target_id for t in targets]))

        if role == "baseline":
            if baseline_infra_error:
                return RevisionRunOutput(
                    role=role,
                    sha=sha,
                    provider=plan.selected_provider or "local",
                    build_succeeded=False,
                    infra_error=baseline_infra_error,
                )
            if not baseline_build_ok:
                return RevisionRunOutput(
                    role=role,
                    sha=sha,
                    provider=plan.selected_provider or "local",
                    build_succeeded=False,
                    build_error="Baseline npm run build exited 1",
                )
        else:
            if candidate_infra_error:
                return RevisionRunOutput(
                    role=role,
                    sha=sha,
                    provider=plan.selected_provider or "local",
                    build_succeeded=False,
                    infra_error=candidate_infra_error,
                )
            if not candidate_build_ok:
                return RevisionRunOutput(
                    role=role,
                    sha=sha,
                    provider=plan.selected_provider or "local",
                    build_succeeded=False,
                    build_error="Candidate vite build failed with TS2322",
                )

        out_targets: dict[str, RevisionTargetResult] = {}
        for t in targets:
            vp = t.viewport.name
            if role == "baseline":
                png = before_by_vp[vp] if (before_by_vp and vp in before_by_vp) else before_png
                outcome = OutcomeClass.PASSED
                assertions: list[AssertionResult] = []
                errors: list[BrowserRuntimeError] = []
                a11y = list(baseline_a11y or [])
                fail_reason = ""
            else:
                png = after_by_vp[vp] if (after_by_vp and vp in after_by_vp) else after_png
                outcome = (
                    candidate_outcome_by_vp[vp]
                    if (candidate_outcome_by_vp and vp in candidate_outcome_by_vp)
                    else candidate_outcome
                )
                assertions = list(candidate_assertions or [])
                errors = list(candidate_errors or [])
                a11y = list(candidate_a11y or [])
                fail_reason = (
                    "Submit button click assertion failed"
                    if outcome is OutcomeClass.DETERMINISTIC_FAILURE
                    else ""
                )

            out_targets[t.target_id] = RevisionTargetResult(
                target_id=t.target_id,
                scenario_id=t.scenario_id,
                route=t.route,
                viewport=vp,
                width=t.viewport.width,
                height=t.viewport.height,
                theme=t.theme,
                browser=t.browser,
                outcome=outcome,
                attempts=1,
                duration_ms=45,
                failure_reason=fail_reason,
                checkpoints=[
                    RevisionCheckpointCapture(
                        target_id=t.target_id,
                        scenario_id=t.scenario_id,
                        checkpoint_id="initial",
                        route=t.route,
                        viewport=vp,
                        width=t.viewport.width,
                        height=t.viewport.height,
                        theme=t.theme,
                        browser=t.browser,
                        png_bytes=png,
                    )
                ],
                assertions=assertions,
                browser_errors=errors,
                accessibility_violations=a11y,
                accessibility_complete=True,
                accessibility_engine="axe-core",
            )

        return RevisionRunOutput(
            role=role,
            sha=sha,
            provider=plan.selected_provider or "local",
            build_succeeded=True,
            targets=out_targets,
        )

    return _executor


@pytest.fixture()
def api_client(monkeypatch, tmp_path):
    monkeypatch.setenv("BACKEND_API_TOKEN", TOKEN)
    monkeypatch.setattr(main, "BACKEND_API_TOKEN", "")
    monkeypatch.setenv("HELIOS_VISUAL_ARTIFACT_DIR", str(tmp_path / "api-visual-artifacts"))
    for var in (
        "HELIOS_R2_ENDPOINT",
        "HELIOS_R2_BUCKET",
        "HELIOS_R2_ACCESS_KEY_ID",
        "HELIOS_R2_SECRET_ACCESS_KEY",
        "S3_ENDPOINT_URL",
        "S3_BUCKET",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    return TestClient(main.app)


def _auth_headers(tenant: str | None = None, role: str = "admin", user: str = "u-admin") -> dict[str, str]:
    headers = {"Authorization": f"Bearer {TOKEN}"}
    if tenant is not None:
        headers["X-PR-Agent-Tenant"] = tenant
        headers["X-PR-Agent-Role"] = role
        headers["X-PR-Agent-User"] = user
    return headers


# ---------------------------------------------------------------------------
# 1. CSS/visual pixel change -> valid before/after/diff/heatmap + metadata
# ---------------------------------------------------------------------------


def test_css_pixel_change_produces_valid_artifacts_and_accurate_stats(tmp_path):
    before_png = _make_rect_png(40, 40, bg=(255, 255, 255, 255))
    after_png = _make_rect_png(40, 40, bg=(255, 255, 255, 255), rect=(10, 10, 10, 10), fg=(220, 20, 60, 255))

    diff = compare_screenshots(before_png, after_png, yiq_threshold=0.1, changed_ratio_threshold=0.001)
    assert diff.dimensions_match is True
    assert diff.before_dimensions == (40, 40)
    assert diff.after_dimensions == (40, 40)
    assert diff.total_pixels == 1600
    assert diff.changed_pixels == 100
    assert diff.changed_percent == pytest.approx(6.25, abs=1e-4)
    assert diff.classification is VisualDiffClassification.UNEXPECTED_VISUAL_CHANGE
    assert diff.diff_png is not None and diff.heatmap_png is not None
    assert validate_png_bytes(diff.diff_png) == (40, 40)
    assert validate_png_bytes(diff.heatmap_png) == (40, 40)
    # Decoded diff/heatmap buffers have valid RGBA dimensions
    dw, dh, dbuf = decode_png_rgba(diff.diff_png)
    hw, hh, hbuf = decode_png_rgba(diff.heatmap_png)
    assert (dw, dh, len(dbuf)) == (40, 40, 40 * 40 * 4)
    assert (hw, hh, len(hbuf)) == (40, 40, 40 * 40 * 4)

    # Dimension mismatch is explicitly INCOMPARABLE (never silently equal)
    bigger_png = make_solid_png(50, 40, (255, 255, 255, 255))
    mismatch = compare_screenshots(before_png, bigger_png)
    assert mismatch.dimensions_match is False
    assert mismatch.classification is VisualDiffClassification.INCOMPARABLE
    assert mismatch.before_dimensions == (40, 40)
    assert mismatch.after_dimensions == (50, 40)

    # End-to-end pipeline produces persisted before/after/diff/heatmap refs with hashes & metadata
    art_store = _artifact_store(tmp_path)
    cfg = VisualVerificationConfig(
        mode="enforce",
        routes=["/"],
        viewports=["desktop"],
        themes="light",
        browsers=["chromium"],
        vision={"enabled": False},
    )
    report, _graph = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=42,
            revision=_revision(),
            changed_files=[{"filename": "web/src/styles/button.css", "status": "modified"}],
            repo_files=["web/package.json", "web/src/App.tsx", "web/src/styles/button.css"],
            config=cfg,
            executor=_make_executor(before_png=before_png, after_png=after_png),
            artifact_store=art_store,
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )

    assert report.status is VisualVerificationStatus.APPROVAL_REQUIRED
    assert len(report.checkpoints) == 1
    cp = report.checkpoints[0]
    assert cp.changed_pixels == 100
    assert cp.changed_percent == pytest.approx(6.25, abs=1e-4)
    assert cp.before_dimensions == (40, 40)
    assert cp.after_dimensions == (40, 40)
    assert cp.baseline_sha == BASE_SHA
    assert cp.candidate_sha == HEAD_SHA

    for kind, ref in (
        ("before", cp.before_artifact),
        ("after", cp.after_artifact),
        ("diff", cp.diff_artifact),
        ("heatmap", cp.heatmap_artifact),
    ):
        assert ref is not None, f"missing {kind} artifact"
        assert ref.kind == kind
        assert ref.width == 40 and ref.height == 40
        assert ref.baseline_sha == BASE_SHA
        assert ref.head_sha == HEAD_SHA
        loaded_ref, raw_bytes = art_store.read_artifact(ref.artifact_id, tenant_id="default", repo="acme/web-app")
        assert loaded_ref.content_hash == hashlib.sha256(raw_bytes).hexdigest()
        assert validate_png_bytes(raw_bytes) == (40, 40)


# ---------------------------------------------------------------------------
# 2. Pure non-UI change skips browser execution cleanly
# ---------------------------------------------------------------------------


def test_pure_non_ui_change_skips_browser_execution(tmp_path):
    calls: list[tuple[str, str, list[str]]] = []
    report, graph = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=7,
            revision=_revision(),
            changed_files=[
                {"filename": "backend/tests/test_foo.py", "status": "modified"},
                {"filename": "docs/README.md", "status": "modified"},
            ],
            repo_files=["backend/tests/test_foo.py", "docs/README.md", "web/package.json", "web/src/App.tsx"],
            executor=_make_executor(before_png=make_solid_png(20, 20, (0, 0, 0, 255)), call_log=calls),
            artifact_store=_artifact_store(tmp_path),
            kv_store=store,
            allow_local_provider=True,
        )
    )

    assert report.plan is not None
    assert report.plan.skipped_non_ui is True
    assert report.plan.ui_impact_detected is False
    assert report.status is VisualVerificationStatus.NOT_APPLICABLE
    assert report.resource_usage.screenshots_captured == 0
    assert report.checkpoints == []
    assert calls == []
    assert graph.get("baseline_ui_execution").status.value == "CANCELLED"

    # Honesty invariant: truncated file list can NEVER skip as non-UI
    trunc_plan = plan_visual_verification(
        repo="acme/web-app",
        changed_files=[{"filename": "docs/README.md", "status": "modified"}],
        repo_files=["docs/README.md", "web/package.json", "web/src/App.tsx"],
        files_truncated=True,
        allow_local_provider=True,
    )
    assert trunc_plan.incomplete_file_list is True
    assert trunc_plan.ui_impact_detected is True
    assert trunc_plan.skipped_non_ui is False


# ---------------------------------------------------------------------------
# 3. Broken button / failed assertion -> DETERMINISTIC_FAILURE + blocking finding
# ---------------------------------------------------------------------------


def test_broken_button_functional_failure_never_masked_by_identical_screenshot(tmp_path):
    identical_png = make_solid_png(32, 32, (240, 240, 240, 255))
    failed_assert = AssertionResult(
        assertion_id="assert-submit",
        description="Clicking Submit button opens confirmation banner",
        passed=False,
        expected="visible",
        actual="hidden",
        locator="role=button[name='Submit']",
        error="Timeout 10000ms waiting for confirmation banner",
    )
    cfg = VisualVerificationConfig(
        mode="enforce",
        routes=["/checkout"],
        viewports=["desktop"],
        themes="light",
        vision={"enabled": False},
    )
    report, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=19,
            revision=_revision(),
            changed_files=[{"filename": "web/src/pages/checkout.tsx", "status": "modified"}],
            repo_files=["web/package.json", "web/src/pages/checkout.tsx"],
            config=cfg,
            executor=_make_executor(
                before_png=identical_png,
                after_png=identical_png,
                candidate_outcome=OutcomeClass.DETERMINISTIC_FAILURE,
                candidate_assertions=[failed_assert],
            ),
            artifact_store=_artifact_store(tmp_path),
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )

    assert report.status is VisualVerificationStatus.FAILED
    assert len(report.scenario_results) == 1
    assert report.scenario_results[0].outcome is OutcomeClass.DETERMINISTIC_FAILURE
    assert report.scenario_results[0].assertions[0].passed is False
    func_findings = [f for f in report.findings if f.kind == "functional_regression"]
    assert len(func_findings) == 1
    assert func_findings[0].blocking is True
    assert func_findings[0].confirmed_deterministic is True


# ---------------------------------------------------------------------------
# 4. Responsive layout regression + honest emulation & Tauri surface labels
# ---------------------------------------------------------------------------


def test_responsive_layout_regression_and_honest_surface_labeling(tmp_path):
    desktop_png = make_solid_png(30, 30, (255, 255, 255, 255))
    mobile_before = make_solid_png(30, 30, (255, 255, 255, 255))
    mobile_after = _make_rect_png(30, 30, bg=(255, 255, 255, 255), rect=(0, 0, 15, 15), fg=(200, 30, 30, 255))

    cfg = VisualVerificationConfig(
        mode="enforce",
        routes=["/"],
        viewports=["desktop", "mobile"],
        themes="light",
        browsers=["chromium"],
        vision={"enabled": False},
    )
    # Include src-tauri/ in repo_files to verify browser-rendered desktop frontend vs native Tauri distinction
    repo_files = [
        "package.json",
        "src/App.tsx",
        "src/components/PricingCard.tsx",
        "src-tauri/Cargo.toml",
        "src-tauri/src/main.rs",
    ]
    report, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/desktop-app",
            pr_number=21,
            revision=_revision(repo="acme/desktop-app"),
            changed_files=[{"filename": "src/components/PricingCard.tsx", "status": "modified"}],
            repo_files=repo_files,
            config=cfg,
            executor=_make_executor(
                before_png=desktop_png,
                after_png=desktop_png,
                before_by_vp={"desktop": desktop_png, "mobile": mobile_before},
                after_by_vp={"desktop": desktop_png, "mobile": mobile_after},
                candidate_outcome_by_vp={
                    "desktop": OutcomeClass.PASSED,
                    "mobile": OutcomeClass.DETERMINISTIC_FAILURE,
                },
            ),
            artifact_store=_artifact_store(tmp_path),
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )

    assert report.status is VisualVerificationStatus.FAILED
    by_vp = {cp.viewport: cp for cp in report.checkpoints}
    assert "desktop" in by_vp and "mobile" in by_vp
    assert by_vp["desktop"].classification is VisualDiffClassification.UNCHANGED
    assert by_vp["mobile"].classification is VisualDiffClassification.UNEXPECTED_VISUAL_CHANGE
    assert by_vp["mobile"].changed_pixels == 225

    sr_by_vp = {s.viewport: s for s in report.scenario_results}
    assert sr_by_vp["desktop"].outcome is OutcomeClass.PASSED
    assert sr_by_vp["mobile"].outcome is OutcomeClass.DETERMINISTIC_FAILURE

    # Honest Chromium mobile emulation labeling (never real Safari/iOS)
    mobile_spec = ViewportSpec.preset("mobile")
    assert "Chromium mobile" in mobile_spec.emulation_note
    assert "not real Safari" in mobile_spec.emulation_note
    assert report.plan is not None
    assert any("Chromium mobile emulation" in note for note in report.plan.runtime_surface_notes)

    # Desktop browser frontend is explicitly distinct from native Tauri runtime
    assert report.plan.affected_apps[0].runtime_surface is RuntimeSurface.DESKTOP_BROWSER_FRONTEND
    assert any("native Tauri" in note for note in report.plan.runtime_surface_notes)
    assert report.coverage.surface_coverage.get("desktop_browser_frontend") == "verified"
    assert report.coverage.surface_coverage.get("desktop_tauri_native") == "not_tested_by_browser_runner"


# ---------------------------------------------------------------------------
# 5. Intentional redesign -> EXPECTED_VISUAL_CHANGE + PASSED_WITH_CHANGES
# ---------------------------------------------------------------------------


def test_intentional_redesign_classified_expected_and_passes_without_defect(tmp_path):
    before_png = make_solid_png(30, 30, (245, 245, 245, 255))
    after_png = make_solid_png(30, 30, (18, 24, 38, 255))  # full dark redesign

    cfg = VisualVerificationConfig(
        mode="enforce",
        routes=["/"],
        viewports=["desktop"],
        themes="light",
        human_approval_required=False,
        vision={"enabled": False},
    )
    report, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=30,
            revision=_revision(),
            changed_files=[{"filename": "web/src/styles/theme.css", "status": "modified"}],
            repo_files=["web/package.json", "web/src/App.tsx", "web/src/styles/theme.css"],
            config=cfg,
            intentional_redesign=True,
            executor=_make_executor(before_png=before_png, after_png=after_png),
            artifact_store=_artifact_store(tmp_path),
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )

    assert report.status is VisualVerificationStatus.PASSED_WITH_CHANGES
    assert report.blocking_findings == []
    assert all(cp.classification is VisualDiffClassification.EXPECTED_VISUAL_CHANGE for cp in report.checkpoints)


# ---------------------------------------------------------------------------
# 6. Newly introduced route -> NEWLY_INTRODUCED_UI; removed route -> REMOVED_UI
# ---------------------------------------------------------------------------


def test_new_and_removed_routes_never_fabricate_counterpart_screenshots(tmp_path):
    sample_png = make_solid_png(24, 24, (30, 120, 210, 255))
    cfg = VisualVerificationConfig(
        mode="enforce",
        viewports=["desktop"],
        themes="light",
        vision={"enabled": False},
    )

    # Newly introduced route
    new_report, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=31,
            revision=_revision(),
            changed_files=[{"filename": "web/src/pages/analytics.tsx", "status": "added"}],
            repo_files=["web/package.json", "web/src/pages/analytics.tsx"],
            config=cfg,
            executor=_make_executor(before_png=sample_png, after_png=sample_png),
            artifact_store=_artifact_store(tmp_path),
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )
    assert new_report.plan is not None
    assert "/analytics" in new_report.plan.new_routes
    assert len(new_report.checkpoints) == 1
    cp_new = new_report.checkpoints[0]
    assert cp_new.classification is VisualDiffClassification.NEWLY_INTRODUCED_UI
    assert cp_new.before_artifact is None  # never fabricated
    assert cp_new.after_artifact is not None

    # Removed route
    rem_report, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=32,
            revision=_revision(),
            changed_files=[{"filename": "web/src/pages/legacy.tsx", "status": "removed"}],
            repo_files=["web/package.json", "web/src/pages/legacy.tsx"],
            config=cfg,
            executor=_make_executor(before_png=sample_png, after_png=sample_png),
            artifact_store=_artifact_store(tmp_path),
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )
    assert rem_report.plan is not None
    assert "/legacy" in rem_report.plan.removed_routes
    # Deleting a route triggers high-risk matrix expansion; every checkpoint must be REMOVED_UI without fabricating after
    assert len(rem_report.checkpoints) >= 1
    for cp_rem in rem_report.checkpoints:
        assert cp_rem.classification is VisualDiffClassification.REMOVED_UI
        assert cp_rem.before_artifact is not None
        assert cp_rem.after_artifact is None  # never fabricated


# ---------------------------------------------------------------------------
# 7 & 8. Missing baseline & failed candidate build cannot produce false success
# ---------------------------------------------------------------------------


def test_missing_baseline_produces_incomplete_and_blocks_enforce_gate(tmp_path):
    after_png = make_solid_png(24, 24, (100, 150, 200, 255))
    cfg = VisualVerificationConfig(
        mode="enforce",
        routes=["/"],
        viewports=["desktop"],
        themes="light",
        vision={"enabled": False},
    )
    report, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=40,
            revision=_revision(),
            changed_files=[{"filename": "web/src/App.tsx", "status": "modified"}],
            repo_files=["web/package.json", "web/src/App.tsx"],
            config=cfg,
            executor=_make_executor(before_png=None, after_png=after_png),
            artifact_store=_artifact_store(tmp_path),
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )

    assert report.checkpoints[0].classification is VisualDiffClassification.BASELINE_UNAVAILABLE
    assert report.status is VisualVerificationStatus.INCOMPLETE
    assert report.coverage.mandatory_complete is False

    gate = evaluate_gate(
        head_sha=HEAD_SHA,
        verification_level="full",
        visual_verification=report,
        visual_policy_mode="enforce",
    )
    assert gate.status is GateStatus.VERIFICATION_INCOMPLETE
    assert any(b.code == "visual_verification_incomplete" for b in gate.blockers)


def test_failed_candidate_build_produces_failed_and_blocks_enforce_gate(tmp_path):
    before_png = make_solid_png(24, 24, (100, 150, 200, 255))
    cfg = VisualVerificationConfig(
        mode="enforce",
        routes=["/"],
        viewports=["desktop"],
        themes="light",
        vision={"enabled": False},
    )
    report, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=41,
            revision=_revision(),
            changed_files=[{"filename": "web/src/App.tsx", "status": "modified"}],
            repo_files=["web/package.json", "web/src/App.tsx"],
            config=cfg,
            executor=_make_executor(before_png=before_png, candidate_build_ok=False),
            artifact_store=_artifact_store(tmp_path),
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )

    assert report.status is VisualVerificationStatus.FAILED
    gate = evaluate_gate(
        head_sha=HEAD_SHA,
        verification_level="full",
        visual_verification=report,
        visual_policy_mode="enforce",
    )
    assert gate.status is GateStatus.BLOCKED
    assert any(b.code == "visual_regression" for b in gate.blockers)


# ---------------------------------------------------------------------------
# 9 & 10. New commit & changed base revision invalidate evidence & approvals
# ---------------------------------------------------------------------------


def test_new_commit_and_base_change_invalidate_evidence_and_approvals(tmp_path):
    before_png = make_solid_png(24, 24, (255, 255, 255, 255))
    after_png = make_solid_png(24, 24, (10, 20, 30, 255))
    g_backend = InMemoryBackend()
    cfg = VisualVerificationConfig(
        mode="enforce",
        routes=["/"],
        viewports=["desktop"],
        themes="light",
        vision={"enabled": False},
    )
    report1, graph1 = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=50,
            revision=_revision(base_sha=BASE_SHA, head_sha=HEAD_SHA),
            changed_files=[{"filename": "web/src/App.tsx", "status": "modified"}],
            repo_files=["web/package.json", "web/src/App.tsx"],
            config=cfg,
            executor=_make_executor(before_png=before_png, after_png=after_png),
            artifact_store=_artifact_store(tmp_path),
            kv_store=store,
            graph_backend=g_backend,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )
    assert report1.status is VisualVerificationStatus.APPROVAL_REQUIRED

    # Approve report1 bound to (BASE_SHA, HEAD_SHA, digest)
    approved = record_visual_approval(
        store,
        repo="acme/web-app",
        pr_number=50,
        head_sha=HEAD_SHA,
        approved_by="alice",
        reason="Looks intentional",
        expected_baseline_sha=BASE_SHA,
        expected_evidence_digest=report1.evidence_digest,
    )
    assert approved.has_valid_approval() is True
    assert approved.approvals[-1].matches(
        baseline_sha=BASE_SHA,
        head_sha=HEAD_SHA,
        evidence_digest=approved.evidence_digest,
        policy_version=approved.policy_version,
    ) is True

    # Base SHA drift invalidates approval match and gate rejects with STALE
    assert approved.approvals[-1].matches(
        baseline_sha=BASE_SHA_2,
        head_sha=HEAD_SHA,
        evidence_digest=approved.evidence_digest,
        policy_version=approved.policy_version,
    ) is False
    gate_base_drift = evaluate_gate(
        head_sha=HEAD_SHA,
        current_base_sha=BASE_SHA_2,
        verification_level="full",
        visual_verification=approved,
        visual_policy_mode="enforce",
    )
    assert gate_base_drift.status is GateStatus.STALE
    assert any(b.code == "visual_evidence_stale" for b in gate_base_drift.blockers)

    # Stale baseline SHA rejected by record_visual_approval
    with pytest.raises(ValueError, match="baseline SHA"):
        record_visual_approval(
            store,
            repo="acme/web-app",
            pr_number=50,
            head_sha=HEAD_SHA,
            approved_by="bob",
            expected_baseline_sha=BASE_SHA_2,
        )

    # New commit supersedes old head SHA and marks both report & TaskGraph STALE
    inv_count = invalidate_superseded_visual_reports(
        store,
        repo="acme/web-app",
        pr_number=50,
        new_head_sha=HEAD_SHA_2,
        new_base_sha=BASE_SHA,
        graph_backend=g_backend,
    )
    assert inv_count == 1
    reloaded = load_visual_report(store, "acme/web-app", 50, head_sha=HEAD_SHA)
    assert reloaded is not None and reloaded.status is VisualVerificationStatus.STALE

    gate_stale_head = evaluate_gate(
        head_sha=HEAD_SHA_2,
        verification_level="full",
        visual_verification=reloaded,
        visual_policy_mode="enforce",
    )
    assert gate_stale_head.status is GateStatus.STALE
    assert any(b.code == "visual_evidence_stale" for b in gate_stale_head.blockers)

    # Base revision change on same head SHA also invalidates via invalidate_superseded_visual_reports
    report_same_head, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=51,
            revision=_revision(base_sha=BASE_SHA, head_sha=HEAD_SHA),
            changed_files=[{"filename": "web/src/App.tsx", "status": "modified"}],
            repo_files=["web/package.json", "web/src/App.tsx"],
            config=cfg,
            executor=_make_executor(before_png=before_png, after_png=before_png),
            artifact_store=_artifact_store(tmp_path),
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )
    assert report_same_head.status is VisualVerificationStatus.PASSED
    inv_base = invalidate_superseded_visual_reports(
        store,
        repo="acme/web-app",
        pr_number=51,
        new_head_sha=HEAD_SHA,
        new_base_sha=BASE_SHA_2,
    )
    assert inv_base == 1
    reloaded_51 = load_visual_report(store, "acme/web-app", 51, head_sha=HEAD_SHA)
    assert reloaded_51 is not None and reloaded_51.status is VisualVerificationStatus.STALE


# ---------------------------------------------------------------------------
# 11. Provider failure -> honest INCOMPLETE; browser-capable provider selection
# ---------------------------------------------------------------------------


def test_provider_failure_and_browser_capability_selection(tmp_path, monkeypatch):
    # Clear all sandbox credentials so no cloud provider is available
    for var in (
        "VERCEL_TOKEN",
        "VERCEL_API_TOKEN",
        "UPSTASH_BOX_API_KEY",
        "CODESANDBOX_API_TOKEN",
        "CODESANDBOX_TOKEN",
        "CSB_API_KEY",
        "HELIOS_CODESANDBOX_EXEC",
        "HELIOS_CODESANDBOX_BROWSER_VERIFIED",
    ):
        monkeypatch.delenv(var, raising=False)

    sel = select_execution_provider(runtime="node", allow_local=False, requires_browser=True)
    assert sel["provider"] is None
    assert sel["provider"] != "review_only"
    assert sel["execution_capable"] is False

    # CodeSandbox is rejected for browser execution unless HELIOS_CODESANDBOX_BROWSER_VERIFIED=1
    assert provider_supports_browser("codesandbox") is False
    monkeypatch.setenv("CODESANDBOX_API_TOKEN", "csb-test-token")
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")
    sel_no_flag = select_execution_provider(runtime="node", allow_local=False, requires_browser=True)
    csb_entry = next(c for c in sel_no_flag["candidates"] if c["provider"] == "codesandbox")
    assert csb_entry["eligible"] is False
    assert "browser_execution_unsupported" in csb_entry["reasons"]

    monkeypatch.setenv("HELIOS_CODESANDBOX_BROWSER_VERIFIED", "1")
    assert provider_supports_browser("codesandbox") is True
    monkeypatch.delenv("HELIOS_CODESANDBOX_BROWSER_VERIFIED", raising=False)

    # Pipeline with provider infra failure -> honest INCOMPLETE with provider_unavailable=True
    cfg = VisualVerificationConfig(
        mode="enforce",
        routes=["/"],
        viewports=["desktop"],
        themes="light",
        vision={"enabled": False},
    )
    report, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=60,
            revision=_revision(),
            changed_files=[{"filename": "web/src/App.tsx", "status": "modified"}],
            repo_files=["web/package.json", "web/src/App.tsx"],
            config=cfg,
            executor=_make_executor(
                baseline_infra_error="Sandbox quota exhausted",
                candidate_infra_error="Sandbox quota exhausted",
            ),
            artifact_store=_artifact_store(tmp_path),
            kv_store=store,
            allow_local_provider=False,
        )
    )
    assert report.status is VisualVerificationStatus.INCOMPLETE
    assert report.coverage.provider_unavailable is True
    assert report.coverage.mandatory_complete is False


# ---------------------------------------------------------------------------
# 12. Valid immutable baseline caching skips redundant baseline execution
# ---------------------------------------------------------------------------


def test_immutable_baseline_cache_reduces_redundant_execution(tmp_path):
    png = make_solid_png(24, 24, (120, 180, 240, 255))
    cache = BaselineCache()

    # Key changes whenever any provenance dimension changes
    k1 = baseline_cache_key(
        repo="acme/web-app",
        baseline_sha=BASE_SHA,
        app_dir="web",
        scenario_digest="abc123",
        viewport="desktop",
        theme="light",
        browser="chromium",
    )
    k2 = baseline_cache_key(
        repo="acme/web-app",
        baseline_sha=BASE_SHA_2,
        app_dir="web",
        scenario_digest="abc123",
        viewport="desktop",
        theme="light",
        browser="chromium",
    )
    assert k1 != k2

    # Infra failures are NEVER cached
    cache.put(
        k1,
        RevisionTargetResult(
            target_id="t1",
            scenario_id="s1",
            route="/",
            viewport="desktop",
            width=1440,
            height=900,
            theme="light",
            browser="chromium",
            outcome=OutcomeClass.INFRA_FAILURE,
        ),
    )
    assert cache.get(k1) is None

    # Pipeline run 1 populates cache; run 2 with same baseline hits cache and skips baseline executor
    cfg = VisualVerificationConfig(
        mode="enforce",
        routes=["/"],
        viewports=["desktop"],
        themes="light",
        vision={"enabled": False},
    )
    art_store = _artifact_store(tmp_path)
    calls_1: list[tuple[str, str, list[str]]] = []
    rep1, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=70,
            revision=_revision(base_sha=BASE_SHA, head_sha=HEAD_SHA),
            changed_files=[{"filename": "web/src/components/Card.tsx", "status": "modified"}],
            repo_files=["web/package.json", "web/src/components/Card.tsx"],
            config=cfg,
            executor=_make_executor(before_png=png, after_png=png, call_log=calls_1),
            artifact_store=art_store,
            baseline_cache=cache,
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )
    assert rep1.coverage.baseline_cache_hits == 0
    assert any(role == "baseline" for role, _, _ in calls_1)

    calls_2: list[tuple[str, str, list[str]]] = []
    rep2, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=70,
            revision=_revision(base_sha=BASE_SHA, head_sha=HEAD_SHA_2),
            changed_files=[{"filename": "web/src/components/Card.tsx", "status": "modified"}],
            repo_files=["web/package.json", "web/src/components/Card.tsx"],
            config=cfg,
            executor=_make_executor(before_png=png, after_png=png, call_log=calls_2),
            artifact_store=art_store,
            baseline_cache=cache,
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )
    assert rep2.coverage.baseline_cache_hits == rep2.coverage.required_planned == 1
    assert rep2.checkpoints[0].baseline_cache_hit is True
    assert not any(role == "baseline" for role, _, _ in calls_2)
    assert any(role == "candidate" for role, _, _ in calls_2)


# ---------------------------------------------------------------------------
# 15. Accessibility regressions vs pre-existing debt + WCAG disclaimer
# ---------------------------------------------------------------------------


def test_accessibility_regressions_distinguished_from_preexisting_debt(tmp_path):
    preexisting = AccessibilityViolation(
        rule_id="color-contrast",
        impact="serious",
        help="Elements must meet minimum color contrast ratio thresholds",
        targets=["#legacy-footer"],
        route="/",
        viewport="desktop",
        theme="light",
    )
    resolved = AccessibilityViolation(
        rule_id="image-alt",
        impact="critical",
        help="Images must have alternate text",
        targets=["img.hero"],
        route="/",
        viewport="desktop",
        theme="light",
    )
    new_critical = AccessibilityViolation(
        rule_id="button-name",
        impact="critical",
        help="Buttons must have discernible text",
        targets=["button#icon-only"],
        route="/",
        viewport="desktop",
        theme="light",
    )
    new_minor = AccessibilityViolation(
        rule_id="region",
        impact="minor",
        help="All page content should be contained by landmarks",
        targets=["div.banner"],
        route="/",
        viewport="desktop",
        theme="light",
    )

    # Pre-existing serious debt alone does NOT block by default
    debt_only = diff_accessibility([preexisting, resolved], [preexisting])
    assert debt_only.scan_complete is True
    assert len(debt_only.new_violations) == 0
    assert len(debt_only.preexisting_violations) == 1
    assert len(debt_only.resolved_violations) == 1
    assert debt_only.blocking_new_violations == 0
    assert debt_only.wcag_disclaimer == WCAG_AUTOMATED_DISCLAIMER

    # Enabling block_preexisting=True blocks on pre-existing serious debt
    debt_blocked = diff_accessibility([preexisting], [preexisting], block_preexisting=True)
    assert debt_blocked.blocking_new_violations == 1

    # New critical violation blocks while minor does not (with default critical/serious policy)
    with_new = diff_accessibility([preexisting], [preexisting, new_critical, new_minor])
    assert len(with_new.new_violations) == 2
    assert with_new.blocking_new_violations == 1
    assert with_new.wcag_disclaimer == WCAG_AUTOMATED_DISCLAIMER

    # Ignored rules are excluded
    ignored_diff = diff_accessibility([], [new_critical], ignored_rules=["button-name"])
    assert ignored_diff.new_violations == []
    assert ignored_diff.blocking_new_violations == 0

    # End-to-end pipeline: new critical a11y violation fails report; pre-existing debt passes
    png = make_solid_png(24, 24, (255, 255, 255, 255))
    cfg = VisualVerificationConfig(
        mode="enforce",
        routes=["/"],
        viewports=["desktop"],
        themes="light",
        accessibility=VisualAccessibilityConfig(
            enabled=True,
            fail_on_new_impacts=["critical", "serious"],
            block_existing=False,
        ),
        vision={"enabled": False},
    )
    rep_debt, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=80,
            revision=_revision(),
            changed_files=[{"filename": "web/src/components/Card.tsx", "status": "modified"}],
            repo_files=["web/package.json", "web/src/components/Card.tsx"],
            config=cfg,
            executor=_make_executor(before_png=png, after_png=png, baseline_a11y=[preexisting], candidate_a11y=[preexisting]),
            artifact_store=_artifact_store(tmp_path),
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )
    assert rep_debt.status is VisualVerificationStatus.PASSED
    assert rep_debt.accessibility.blocking_new_violations == 0
    assert len(rep_debt.accessibility.preexisting_violations) == 1
    assert rep_debt.accessibility.wcag_disclaimer == WCAG_AUTOMATED_DISCLAIMER

    rep_reg, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=81,
            revision=_revision(),
            changed_files=[{"filename": "web/src/components/Card.tsx", "status": "modified"}],
            repo_files=["web/package.json", "web/src/components/Card.tsx"],
            config=cfg,
            executor=_make_executor(
                before_png=png,
                after_png=png,
                baseline_a11y=[preexisting],
                candidate_a11y=[preexisting, new_critical],
            ),
            artifact_store=_artifact_store(tmp_path),
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )
    assert rep_reg.status is VisualVerificationStatus.FAILED
    assert rep_reg.accessibility.blocking_new_violations == 1
    assert any(f.kind == "accessibility_regression" and f.blocking for f in rep_reg.findings)

    # parse_axe_violations + merge_accessibility_diffs sanity
    parsed = parse_axe_violations({"violations": [{"id": "aria-label", "impact": "serious", "nodes": [{"target": ["#x"]}]}]})
    assert len(parsed) == 1 and parsed[0].rule_id == "aria-label"
    merged = merge_accessibility_diffs([debt_only, with_new])
    assert merged.wcag_disclaimer == WCAG_AUTOMATED_DISCLAIMER
    assert len(merged.new_violations) == 2


# ---------------------------------------------------------------------------
# 16. GitHub PR sticky comment & Helios / Visual Verification Check Run
# ---------------------------------------------------------------------------


def test_github_sticky_comment_and_check_run_rendering_and_idempotency():
    priv_ref = ArtifactReference(
        artifact_id="va-priv-1",
        kind="after",
        content_hash="a" * 64,
        repo="acme/private-app",
        pr_number=9,
        private_repo=True,
        public_url="https://raw.githubusercontent.com/should-never-render.png",
    )
    pub_ref = ArtifactReference(
        artifact_id="va-pub-1",
        kind="after",
        content_hash="b" * 64,
        repo="acme/public-app",
        pr_number=9,
        private_repo=False,
        public_url="https://cdn.example.com/after.png",
    )

    priv_report = VisualVerificationReport(
        report_id="visrep-priv",
        repo="acme/private-app",
        pr_number=9,
        revision=_revision(repo="acme/private-app"),
        policy_mode=VisualPolicyMode.ENFORCE,
        status=VisualVerificationStatus.PASSED_WITH_CHANGES,
        checkpoints=[
            CheckpointEvidence(
                evidence_id="evcp-1",
                scenario_id="root:home",
                checkpoint_id="home-initial",
                route="/",
                after_artifact=priv_ref,
                classification=VisualDiffClassification.EXPECTED_VISUAL_CHANGE,
                changed_pixels=50,
                changed_percent=2.5,
            )
        ],
    )
    priv_report.evidence_digest = priv_report.compute_evidence_digest()
    priv_md = render_visual_report_comment(priv_report, dashboard_base_url="https://helios.example.com")
    assert priv_md.startswith(visual_comment_marker() + "\n")
    assert "should-never-render.png" not in priv_md
    assert "View private After in Helios" in priv_md
    assert WCAG_AUTOMATED_DISCLAIMER in priv_md

    pub_report = priv_report.model_copy(
        deep=True,
        update={
            "repo": "acme/public-app",
            "checkpoints": [
                priv_report.checkpoints[0].model_copy(update={"after_artifact": pub_ref})
            ],
        },
    )
    pub_md = render_visual_report_comment(pub_report, dashboard_base_url="https://helios.example.com")
    assert '<img src="https://cdn.example.com/after.png"' in pub_md

    # Honest Check Run conclusions across all statuses & modes
    expected_conclusions = [
        (VisualVerificationStatus.PENDING, VisualPolicyMode.ENFORCE, "in_progress", None),
        (VisualVerificationStatus.NOT_APPLICABLE, VisualPolicyMode.ENFORCE, "completed", "skipped"),
        (VisualVerificationStatus.PASSED, VisualPolicyMode.ENFORCE, "completed", "success"),
        (VisualVerificationStatus.PASSED_WITH_CHANGES, VisualPolicyMode.ENFORCE, "completed", "success"),
        (VisualVerificationStatus.APPROVAL_REQUIRED, VisualPolicyMode.ENFORCE, "completed", "action_required"),
        (VisualVerificationStatus.APPROVAL_REQUIRED, VisualPolicyMode.ADVISORY, "completed", "neutral"),
        (VisualVerificationStatus.FAILED, VisualPolicyMode.ENFORCE, "completed", "failure"),
        (VisualVerificationStatus.FAILED, VisualPolicyMode.ADVISORY, "completed", "neutral"),
        (VisualVerificationStatus.INCOMPLETE, VisualPolicyMode.ENFORCE, "completed", "failure"),
        (VisualVerificationStatus.INCOMPLETE, VisualPolicyMode.ADVISORY, "completed", "neutral"),
        (VisualVerificationStatus.STALE, VisualPolicyMode.ENFORCE, "completed", "neutral"),
    ]
    for status, mode, exp_status, exp_conclusion in expected_conclusions:
        rep = priv_report.model_copy(update={"status": status, "policy_mode": mode})
        payload = check_run_payload_for_report(rep)
        assert payload["name"] == VISUAL_CHECK_RUN_NAME
        assert payload["head_sha"] == HEAD_SHA
        assert payload["status"] == exp_status
        assert payload.get("conclusion") == exp_conclusion

    # Idempotent sticky comment upsert (POST once, PATCH on retry) + Check Run creation
    comments: list[dict[str, Any]] = []
    check_runs: list[dict[str, Any]] = []
    methods_seen: list[tuple[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        methods_seen.append((request.method, path))
        if path == "/user":
            return httpx.Response(200, json={"login": "helios-bot"})
        if path == "/repos/acme/private-app/pulls/9":
            return httpx.Response(200, json={"head": {"sha": HEAD_SHA}})
        if path == "/repos/acme/private-app/issues/9/comments" and request.method == "GET":
            return httpx.Response(200, json=comments)
        if path == "/repos/acme/private-app/issues/9/comments" and request.method == "POST":
            body_json = request.read().decode("utf-8")
            import json as _json

            c = {
                "id": 9001,
                "body": _json.loads(body_json)["body"],
                "user": {"login": "helios-bot"},
                "html_url": "https://github.com/acme/private-app/pull/9#issuecomment-9001",
            }
            comments.append(c)
            return httpx.Response(201, json=c)
        if path == "/repos/acme/private-app/issues/comments/9001" and request.method == "PATCH":
            import json as _json

            comments[0]["body"] = _json.loads(request.read().decode("utf-8"))["body"]
            return httpx.Response(200, json=comments[0])
        if path == "/repos/acme/private-app/check-runs" and request.method == "POST":
            import json as _json

            check_runs.append(_json.loads(request.read().decode("utf-8")))
            return httpx.Response(201, json={"id": 7000 + len(check_runs)})
        return httpx.Response(404, json={"message": f"unexpected {request.method} {path}"})

    async def _run_publish():
        transport = httpx.MockTransport(_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            r1 = await publish_visual_report(
                client,
                report=priv_report,
                headers={"Authorization": "Bearer test"},
                auth_kind="pat",
                dashboard_base_url="https://helios.example.com",
            )
            r2 = await publish_visual_report(
                client,
                report=priv_report,
                headers={"Authorization": "Bearer test"},
                auth_kind="pat",
                dashboard_base_url="https://helios.example.com",
            )
            return r1, r2

    (url1, cid1, conc1), (url2, cid2, conc2) = asyncio.run(_run_publish())
    assert url1 == "https://github.com/acme/private-app/pull/9#issuecomment-9001"
    assert url2 == url1
    assert cid1 == 7001 and cid2 == 7002
    assert conc1 == "success" and conc2 == "success"
    assert len(comments) == 1
    assert ("POST", "/repos/acme/private-app/issues/9/comments") in methods_seen
    assert ("PATCH", "/repos/acme/private-app/issues/comments/9001") in methods_seen


# ---------------------------------------------------------------------------
# 17. Autonomous visual repair triggers genuine re-verification on new head SHA
# ---------------------------------------------------------------------------


def test_autonomous_visual_repair_and_reverify(tmp_path):
    png = make_solid_png(24, 24, (240, 240, 240, 255))
    cfg = VisualVerificationConfig(
        mode="enforce",
        routes=["/"],
        viewports=["desktop"],
        themes="light",
        vision={"enabled": False},
    )
    art_store = _artifact_store(tmp_path)

    failing_report, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=90,
            revision=_revision(head_sha=HEAD_SHA),
            changed_files=[{"filename": "web/src/components/Card.tsx", "status": "modified"}],
            repo_files=["web/package.json", "web/src/components/Card.tsx"],
            config=cfg,
            executor=_make_executor(
                before_png=png,
                after_png=png,
                candidate_outcome=OutcomeClass.DETERMINISTIC_FAILURE,
            ),
            artifact_store=art_store,
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
    )
    assert failing_report.status is VisualVerificationStatus.FAILED

    reverify_heads: list[str] = []

    async def _apply_fix(_rep: VisualVerificationReport) -> dict[str, Any]:
        return {"applied": True, "new_head_sha": HEAD_SHA_2, "modified_files": ["web/src/components/Card.tsx"]}

    async def _reverify_fixed(new_head: str) -> VisualVerificationReport:
        reverify_heads.append(new_head)
        rep, _ = await run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=90,
            revision=_revision(head_sha=new_head),
            changed_files=[{"filename": "web/src/components/Card.tsx", "status": "modified"}],
            repo_files=["web/package.json", "web/src/components/Card.tsx"],
            config=cfg,
            executor=_make_executor(before_png=png, after_png=png, candidate_outcome=OutcomeClass.PASSED),
            artifact_store=art_store,
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
        return rep

    fixed_res = asyncio.run(
        run_visual_repair_and_reverify(
            original_report=failing_report,
            apply_fix_fn=_apply_fix,
            reverify_fn=_reverify_fixed,
            max_iterations=2,
        )
    )
    assert fixed_res["repaired"] is True
    assert fixed_res["escalate_human"] is False
    assert reverify_heads == [HEAD_SHA_2]
    assert fixed_res["latest_report"].status is VisualVerificationStatus.PASSED
    assert len(fixed_res["latest_report"].repair_history) == 1
    assert fixed_res["latest_report"].repair_history[0]["verified"] is True

    # Unfixed repair stops and never claims repaired=True
    async def _reverify_still_broken(new_head: str) -> VisualVerificationReport:
        rep, _ = await run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=90,
            revision=_revision(head_sha=new_head),
            changed_files=[{"filename": "web/src/components/Card.tsx", "status": "modified"}],
            repo_files=["web/package.json", "web/src/components/Card.tsx"],
            config=cfg,
            executor=_make_executor(
                before_png=png,
                after_png=png,
                candidate_outcome=OutcomeClass.DETERMINISTIC_FAILURE,
            ),
            artifact_store=art_store,
            kv_store=store,
            allow_local_provider=True,
            preferred_provider="local",
        )
        return rep

    unfixed_res = asyncio.run(
        run_visual_repair_and_reverify(
            original_report=failing_report,
            apply_fix_fn=_apply_fix,
            reverify_fn=_reverify_still_broken,
            max_iterations=2,
        )
    )
    assert unfixed_res["repaired"] is False
    assert len(unfixed_res["iterations"]) >= 1


# ---------------------------------------------------------------------------
# 18. Merge gate (evaluate_gate & gate_from_merge_signals)
# ---------------------------------------------------------------------------


def test_merge_gate_enforce_and_advisory_modes():
    def _rep(status: VisualVerificationStatus, *, mandatory_complete: bool = True, approved: bool = False):
        rep = VisualVerificationReport(
            report_id="visrep-gate",
            repo="acme/web-app",
            pr_number=100,
            revision=_revision(),
            policy_mode=VisualPolicyMode.ENFORCE,
            status=status,
        )
        rep.coverage.required_planned = 0 if status is VisualVerificationStatus.NOT_APPLICABLE else 1
        rep.coverage.required_completed = 0 if status is VisualVerificationStatus.NOT_APPLICABLE else (1 if mandatory_complete else 0)
        if status is VisualVerificationStatus.NOT_APPLICABLE:
            rep.coverage.surface_coverage = {"status": "skipped_non_ui"}
        if not mandatory_complete:
            rep.coverage.missing_reasons = ["missing mobile checkpoint"]
        rep.evidence_digest = rep.compute_evidence_digest()
        if approved:
            save_visual_report(store, rep)
            rep = record_visual_approval(
                store,
                repo="acme/web-app",
                pr_number=100,
                head_sha=HEAD_SHA,
                approved_by="lead-designer",
                expected_baseline_sha=BASE_SHA,
                expected_evidence_digest=rep.evidence_digest,
            )
            # Re-test explicit APPROVAL_REQUIRED status with valid approval attached
            rep.status = VisualVerificationStatus.APPROVAL_REQUIRED
        return rep

    # Enforce mode fails closed when visual evidence is missing, incomplete, stale, failed, pending, or unapproved
    assert evaluate_gate(head_sha=HEAD_SHA, verification_level="full", visual_verification=None, visual_policy_mode="enforce").status is GateStatus.VERIFICATION_INCOMPLETE
    assert evaluate_gate(head_sha=HEAD_SHA, verification_level="full", visual_verification=_rep(VisualVerificationStatus.INCOMPLETE, mandatory_complete=False), visual_policy_mode="enforce").status is GateStatus.VERIFICATION_INCOMPLETE
    assert evaluate_gate(head_sha=HEAD_SHA, verification_level="full", visual_verification=_rep(VisualVerificationStatus.STALE), visual_policy_mode="enforce").status is GateStatus.STALE
    assert evaluate_gate(head_sha=HEAD_SHA, verification_level="full", visual_verification=_rep(VisualVerificationStatus.FAILED), visual_policy_mode="enforce").status is GateStatus.BLOCKED
    assert evaluate_gate(head_sha=HEAD_SHA, verification_level="full", visual_verification=_rep(VisualVerificationStatus.PENDING), visual_policy_mode="enforce").status is GateStatus.WAITING_FOR_CI
    assert evaluate_gate(head_sha=HEAD_SHA, verification_level="full", visual_verification=_rep(VisualVerificationStatus.APPROVAL_REQUIRED, approved=False), visual_policy_mode="enforce").status is GateStatus.HUMAN_APPROVAL_REQUIRED

    # Enforce mode passes when PASSED, PASSED_WITH_CHANGES, NOT_APPLICABLE, or validly approved
    assert evaluate_gate(head_sha=HEAD_SHA, verification_level="full", visual_verification=_rep(VisualVerificationStatus.PASSED), visual_policy_mode="enforce").status is GateStatus.MERGE_READY
    assert evaluate_gate(head_sha=HEAD_SHA, verification_level="full", visual_verification=_rep(VisualVerificationStatus.PASSED_WITH_CHANGES), visual_policy_mode="enforce").status is GateStatus.MERGE_READY
    assert evaluate_gate(head_sha=HEAD_SHA, verification_level="full", visual_verification=_rep(VisualVerificationStatus.NOT_APPLICABLE), visual_policy_mode="enforce").status is GateStatus.MERGE_READY
    assert evaluate_gate(head_sha=HEAD_SHA, verification_level="full", visual_verification=_rep(VisualVerificationStatus.APPROVAL_REQUIRED, approved=True), visual_policy_mode="enforce").status is GateStatus.MERGE_READY

    # Advisory mode preserves existing non-blocking behavior (warnings only -> MERGE_READY)
    for st in (
        VisualVerificationStatus.FAILED,
        VisualVerificationStatus.INCOMPLETE,
        VisualVerificationStatus.APPROVAL_REQUIRED,
        VisualVerificationStatus.STALE,
    ):
        adv = evaluate_gate(
            head_sha=HEAD_SHA,
            verification_level="full",
            visual_verification=_rep(st, mandatory_complete=(st is not VisualVerificationStatus.INCOMPLETE)),
            visual_policy_mode="advisory",
        )
        assert adv.status is GateStatus.MERGE_READY
        assert len(adv.warnings) >= 1

    # gate_from_merge_signals forwards visual_verification, visual_policy_mode, and current_base_sha
    signals = {
        "passed_checks": 2,
        "failing_checks": [],
        "pending_checks": [],
        "verification_level": "full",
        "base_sha": BASE_SHA,
    }
    g_pass = gate_from_merge_signals(
        signals,
        head_sha=HEAD_SHA,
        manifest_complete=True,
        review_complete=True,
        sandbox_verification_passed=True,
        visual_verification=_rep(VisualVerificationStatus.PASSED_WITH_CHANGES),
        visual_policy_mode="enforce",
    )
    assert g_pass.status is GateStatus.MERGE_READY

    g_block = gate_from_merge_signals(
        signals,
        head_sha=HEAD_SHA,
        manifest_complete=True,
        review_complete=True,
        sandbox_verification_passed=True,
        visual_verification=_rep(VisualVerificationStatus.FAILED),
        visual_policy_mode="enforce",
    )
    assert g_block.status is GateStatus.BLOCKED


# ---------------------------------------------------------------------------
# 19. Config schema validation (docs/examples/pragent.visual.yaml + invalid inputs)
# ---------------------------------------------------------------------------


def test_repo_config_parses_example_visual_yaml_cleanly_and_rejects_invalid():
    repo_root = Path(__file__).resolve().parents[2]
    example_yaml = (repo_root / "docs" / "examples" / "pragent.visual.yaml").read_text(encoding="utf-8")
    cfg = parse_pragent_yaml(example_yaml)

    assert isinstance(cfg, RepoConfig)
    assert cfg.warnings == []
    vv = cfg.visual_verification
    assert vv.enabled is True
    assert vv.mode == "advisory"
    assert vv.policy_version == "helios-visual-v1"
    assert vv.comparison_strategy == "target_branch"
    assert vv.project_dirs == ["web"]
    assert vv.routes == ["/", "/inbox", "/memory", "/settings", "/pulls/demo/helios/1"]
    assert vv.viewports == ["desktop", "mobile"]
    assert vv.themes == "both"
    assert vv.browsers == ["chromium"]
    assert vv.diff_threshold == pytest.approx(0.1)
    assert len(vv.masks) == 1 and vv.masks[0].selector == "[data-visual-mask='timestamp']"
    assert vv.accessibility.enabled is True
    assert vv.accessibility.fail_on_new_impacts == ["critical", "serious"]
    assert vv.accessibility.block_existing is False
    assert vv.vision.allow_private_images is False
    assert vv.allow_candidate_tests is False

    # Rejects path-traversal project_dirs
    with pytest.raises(ValueError, match="invalid visual project_dir"):
        VisualVerificationConfig(project_dirs=["../secrets"])
    with pytest.raises(ValueError, match="invalid visual project_dir"):
        VisualVerificationConfig(project_dirs=["web/../../etc"])

    # Rejects invalid routes
    with pytest.raises(ValueError, match="invalid visual route"):
        VisualVerificationConfig(routes=["//evil.example/phish"])
    with pytest.raises(ValueError, match="invalid visual route"):
        VisualVerificationConfig(routes=["/bad route with spaces"])


# ---------------------------------------------------------------------------
# 20. FastAPI endpoints (TestClient against main.app)
# ---------------------------------------------------------------------------


def test_fastapi_visual_endpoints_happy_path(api_client):
    admin_hdrs = _auth_headers("org_alpha", "admin", "user_alpha")
    # Grant tenant org_alpha access to acme/web-app via an agent
    created = api_client.post(
        "/agents",
        headers=admin_hdrs,
        json={"name": "Alpha Visual Agent", "target_repos": ["acme/web-app"]},
    )
    assert created.status_code == 200, created.text

    # Seed report + artifact in the same store
    art_store = main._visual_artifact_store()
    png_bytes = make_solid_png(16, 16, (40, 120, 220, 255))
    ref, _ = art_store.store_artifact(
        data=png_bytes,
        kind="after",
        tenant_id="org_alpha",
        repo="acme/web-app",
        pr_number=12,
        baseline_sha=BASE_SHA,
        head_sha=HEAD_SHA,
        scenario_id="web:home",
        checkpoint_id="home-initial",
        private_repo=True,
    )
    report = VisualVerificationReport(
        report_id="visrep-api-1",
        tenant_id="org_alpha",
        repo="acme/web-app",
        pr_number=12,
        revision=_revision(repo="acme/web-app"),
        policy_mode=VisualPolicyMode.ENFORCE,
        status=VisualVerificationStatus.APPROVAL_REQUIRED,
        checkpoints=[
            CheckpointEvidence(
                evidence_id="evcp-api-1",
                scenario_id="web:home",
                checkpoint_id="home-initial",
                route="/",
                after_artifact=ref,
                classification=VisualDiffClassification.UNEXPECTED_VISUAL_CHANGE,
                changed_pixels=16,
                changed_percent=6.25,
            )
        ],
    )
    report.evidence_digest = report.compute_evidence_digest()
    save_visual_report(store, report)

    # GET /pulls/{pr}/visual
    r_vis = api_client.get("/repos/acme/web-app/pulls/12/visual", headers=admin_hdrs)
    assert r_vis.status_code == 200, r_vis.text
    body = r_vis.json()
    assert body["report"]["report_id"] == "visrep-api-1"
    assert body["report"]["status"] == "APPROVAL_REQUIRED"
    assert len(body["history"]) == 1

    # GET /pulls/{pr}/visual/history
    r_hist = api_client.get("/repos/acme/web-app/pulls/12/visual/history", headers=admin_hdrs)
    assert r_hist.status_code == 200
    assert r_hist.json()["items"][0]["head_sha"] == HEAD_SHA

    # GET /pulls/{pr}/visual/artifacts/{id} -> 200 PNG with security headers
    r_art = api_client.get(
        f"/repos/acme/web-app/pulls/12/visual/artifacts/{ref.artifact_id}",
        headers=admin_hdrs,
    )
    assert r_art.status_code == 200
    assert r_art.headers["content-type"] == "image/png"
    assert r_art.headers["x-helios-artifact-hash"] == ref.content_hash
    assert r_art.content == png_bytes

    # POST /pulls/{pr}/visual/approve -> transitions APPROVAL_REQUIRED to PASSED_WITH_CHANGES
    r_appr = api_client.post(
        "/repos/acme/web-app/pulls/12/visual/approve",
        headers=admin_hdrs,
        json={
            "head_sha": HEAD_SHA,
            "baseline_sha": BASE_SHA,
            "evidence_digest": report.evidence_digest,
            "reason": "Design sign-off",
        },
    )
    assert r_appr.status_code == 200, r_appr.text
    assert r_appr.json()["ok"] is True
    assert r_appr.json()["report"]["status"] == "PASSED_WITH_CHANGES"
    assert len(r_appr.json()["report"]["approvals"]) == 1

    # GET & PUT /visual/config
    r_cfg_get = api_client.get("/repos/acme/web-app/visual/config", headers=admin_hdrs)
    assert r_cfg_get.status_code == 200
    assert r_cfg_get.json()["config"]["mode"] == "advisory"

    r_cfg_put = api_client.put(
        "/repos/acme/web-app/visual/config",
        headers=admin_hdrs,
        json={"mode": "enforce", "routes": ["/", "/pricing"], "viewports": ["desktop", "mobile"]},
    )
    assert r_cfg_put.status_code == 200, r_cfg_put.text
    assert r_cfg_put.json()["config"]["mode"] == "enforce"
    assert r_cfg_put.json()["config"]["routes"] == ["/", "/pricing"]


# ---------------------------------------------------------------------------
# 21. TaskGraph DAG validation
# ---------------------------------------------------------------------------


def test_visual_task_graph_has_all_10_types_acyclic_and_parallel_branches():
    graph = build_visual_task_graph(
        task_id="wf-visual:acme/web-app:1:abc",
        repo="acme/web-app",
        pr_number=1,
        head_sha=HEAD_SHA,
        base_sha=BASE_SHA,
    )

    assert len(VISUAL_TASK_TYPES) == 10
    assert set(graph.nodes.keys()) == set(VISUAL_TASK_TYPES)

    order = graph.topological_order()
    assert len(order) == 10
    assert set(order) == set(VISUAL_TASK_TYPES)

    # Parallel baseline & candidate execution depend only on visual_verification_plan
    assert graph.nodes["baseline_ui_execution"].dependencies == ["visual_verification_plan"]
    assert graph.nodes["candidate_ui_execution"].dependencies == ["visual_verification_plan"]
    assert "baseline_ui_execution" not in graph.nodes["candidate_ui_execution"].dependencies
    assert "candidate_ui_execution" not in graph.nodes["baseline_ui_execution"].dependencies

    # Comparison & accessibility join both baseline and candidate branches
    assert set(graph.nodes["visual_comparison"].dependencies) == {
        "baseline_ui_execution",
        "candidate_ui_execution",
    }
    assert set(graph.nodes["accessibility_scan"].dependencies) == {
        "baseline_ui_execution",
        "candidate_ui_execution",
    }

    # Strict topological ordering guarantees
    idx = {name: i for i, name in enumerate(order)}
    assert idx["visual_impact_analysis"] < idx["visual_verification_plan"]
    assert idx["visual_verification_plan"] < idx["baseline_ui_execution"]
    assert idx["visual_verification_plan"] < idx["candidate_ui_execution"]
    assert idx["candidate_ui_execution"] < idx["ui_functional_tests"]
    assert idx["visual_comparison"] < idx["visual_review"]
    assert idx["ui_functional_tests"] < idx["visual_review"]
    assert idx["accessibility_scan"] < idx["visual_review"]
    assert idx["visual_review"] < idx["visual_finding_validation"]
    assert idx["visual_finding_validation"] < idx["visual_evidence_publication"]


# ---------------------------------------------------------------------------
# Regression tests for PR #60 review fixes
# ---------------------------------------------------------------------------


def test_review_fixes_accessibility_node_diff_incomplete_kb_and_dedup_blocking():
    base_v = AccessibilityViolation(
        rule_id="color-contrast",
        impact="serious",
        help="Insufficient contrast",
        targets=["#a", "#b"],
        route="/",
        viewport="desktop",
        theme="light",
    )
    cand_v = AccessibilityViolation(
        rule_id="color-contrast",
        impact="serious",
        help="Insufficient contrast",
        targets=["#a"],
        route="/",
        viewport="desktop",
        theme="light",
    )
    diff = diff_accessibility([base_v], [cand_v], baseline_available=True, candidate_scanned=True)
    assert diff.new_violations == []
    assert len(diff.preexisting_violations) == 1
    assert diff.preexisting_violations[0].targets == ["#a"]
    assert len(diff.resolved_violations) == 1
    assert diff.resolved_violations[0].targets == ["#b"]
    assert diff.blocking_new_violations == 0

    # Incomplete scan still blocks when keyboard checks failed
    inc = diff_accessibility([], [], candidate_scanned=False, keyboard_checks_failed=2)
    assert inc.scan_complete is False
    assert inc.blocking_new_violations == 2

    # Merging identical new violations across browsers counts unique blocking fingerprints (1:1 unit)
    new_v = AccessibilityViolation(
        rule_id="button-name",
        impact="critical",
        help="Buttons must have discernible text",
        targets=["#save"],
        route="/",
        viewport="desktop",
        theme="light",
    )
    d1 = diff_accessibility([], [new_v], baseline_available=True, candidate_scanned=True)
    d2 = diff_accessibility([], [new_v], baseline_available=True, candidate_scanned=True)
    merged = merge_accessibility_diffs([d1, d2])
    assert len(merged.new_violations) == 1
    assert merged.blocking_new_violations == 1


def test_review_fixes_incomparable_and_corrupt_one_sided_png():
    a = make_solid_png(24, 48, (10, 20, 30, 255))
    b = make_solid_png(48, 24, (10, 20, 30, 255))
    res = compare_screenshots(a, b)
    assert res.classification is VisualDiffClassification.INCOMPARABLE
    assert res.changed_pixels is None
    assert res.changed_ratio is None
    assert res.changed_percent is None

    # Valid IHDR header with no IDAT/image data must be rejected on one-sided routes
    import struct, zlib
    ihdr = struct.pack(">IIBBBBB", 16, 16, 8, 6, 0, 0, 0)
    crc = zlib.crc32(b"IHDR" + ihdr) & 0xFFFFFFFF
    header_only_png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + struct.pack(">I", crc)
    with pytest.raises(ArtifactValidationError):
        compare_screenshots(None, header_only_png, is_new_route=True)
    with pytest.raises(ArtifactValidationError):
        compare_screenshots(header_only_png, None, is_removed_route=True)


def test_review_fixes_planner_nextjs_layout_rename_caps_matrix_and_provider(monkeypatch):
    # Next.js layout file must NOT generate a /settings/layout route
    plan_next = plan_visual_verification(
        repo="acme/next-app",
        changed_files=[{"filename": "app/settings/layout.tsx", "status": "modified"}],
        repo_files=["package.json", "app/settings/layout.tsx", "app/settings/page.tsx"],
        package_jsons={"package.json": {"dependencies": {"next": "15.0.0", "react": "19.0.0"}}},
    )
    assert "/settings/layout" not in plan_next.affected_routes

    # Renamed page schedules baseline coverage for old route too
    plan_rename = plan_visual_verification(
        repo="acme/web-app",
        changed_files=[{"filename": "web/src/pages/new.tsx", "previous_filename": "web/src/pages/old.tsx", "status": "renamed"}],
        repo_files=["web/package.json", "web/src/pages/new.tsx"],
        package_jsons={"web/package.json": {"dependencies": {"react": "19.0.0"}}},
    )
    assert "/old" in plan_rename.removed_routes
    assert "/old" in plan_rename.affected_routes
    assert any(s.route == "/old" for s in plan_rename.scenarios)
    assert any(s.route == "/new" for s in plan_rename.scenarios)

    # max_scenarios omitting a required scenario marks plan out-of-budget / incomplete
    cfg_cap = VisualVerificationConfig(max_scenarios=1, viewports=["desktop"], themes="light")
    plan_cap = plan_visual_verification(
        repo="acme/web-app",
        changed_files=[
            {"filename": "web/src/pages/alpha.tsx", "status": "added"},
            {"filename": "web/src/pages/beta.tsx", "status": "added"},
        ],
        repo_files=["web/package.json", "web/src/pages/alpha.tsx", "web/src/pages/beta.tsx"],
        package_jsons={"web/package.json": {"dependencies": {"react": "19.0.0"}}},
        config=cfg_cap,
    )
    assert plan_cap.expected_resources.within_budget is False
    assert len(plan_cap.omitted_required_scenarios) == 1

    # Firefox-only and tablet-only policies retain required coverage
    cfg_ff = VisualVerificationConfig(browsers=["firefox"], viewports=["tablet"], themes="light")
    plan_ff = plan_visual_verification(
        repo="acme/web-app",
        changed_files=[{"filename": "web/src/pages/alpha.tsx", "status": "modified"}],
        repo_files=["web/package.json", "web/src/pages/alpha.tsx"],
        package_jsons={"web/package.json": {"dependencies": {"react": "19.0.0"}}},
        config=cfg_ff,
    )
    assert len(plan_ff.required_coverage) >= 1
    assert plan_ff.required_coverage[0].browser == "firefox"
    assert plan_ff.required_coverage[0].viewport.name == "tablet"

    # Preferred provider uses router eligibility checks (missing Vercel credentials -> not capable)
    for var in ("VERCEL_TOKEN", "VERCEL_API_TOKEN", "VERCEL_OIDC_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    plan_prov = plan_visual_verification(
        repo="acme/web-app",
        changed_files=[{"filename": "web/src/pages/alpha.tsx", "status": "modified"}],
        repo_files=["web/package.json"],
        preferred_provider="vercel_sandbox",
    )
    assert plan_prov.selected_provider == "vercel_sandbox"
    assert plan_prov.provider_execution_capable is False


def test_review_fixes_config_conflict_and_gate_edge_cases():
    # enabled=False + mode='enforce' must be rejected
    with pytest.raises(ValueError, match="Conflicting"):
        VisualVerificationConfig(enabled=False, mode="enforce")

    # NOT_APPLICABLE from mode=off must NOT exempt enforce gate
    off_rep = VisualVerificationReport(
        report_id="visrep-off",
        repo="acme/web-app",
        pr_number=1,
        revision=_revision(),
        policy_mode=VisualPolicyMode.OFF,
        status=VisualVerificationStatus.NOT_APPLICABLE,
        coverage=VisualCoverageSummary(surface_coverage={"status": "disabled_policy_off"}),
    )
    d_off = evaluate_gate(head_sha=HEAD_SHA, verification_level="full", visual_verification=off_rep, visual_policy_mode="enforce")
    assert d_off.status is GateStatus.VERIFICATION_INCOMPLETE

    # Stale NOT_APPLICABLE must NOT exempt enforce gate
    stale_na = VisualVerificationReport(
        report_id="visrep-stale-na",
        repo="acme/web-app",
        pr_number=1,
        revision=_revision(head_sha=HEAD_SHA_2),
        policy_mode=VisualPolicyMode.ENFORCE,
        status=VisualVerificationStatus.NOT_APPLICABLE,
        coverage=VisualCoverageSummary(surface_coverage={"status": "skipped_non_ui"}),
    )
    d_stale = evaluate_gate(head_sha=HEAD_SHA, verification_level="full", visual_verification=stale_na, visual_policy_mode="enforce")
    assert d_stale.status is GateStatus.STALE

    # MERGE_BASE strategy freshness checks target base_sha (not merge_base_sha)
    mb_rev = RevisionIdentity(
        repo="acme/web-app",
        base_sha=BASE_SHA,
        merge_base_sha="9" * 40,
        head_sha=HEAD_SHA,
        comparison_strategy=ComparisonStrategy.MERGE_BASE,
    )
    mb_rep = VisualVerificationReport(
        report_id="visrep-mb",
        repo="acme/web-app",
        pr_number=1,
        revision=mb_rev,
        policy_mode=VisualPolicyMode.ENFORCE,
        status=VisualVerificationStatus.PASSED,
        coverage=VisualCoverageSummary(required_planned=1, required_completed=1),
    )
    d_mb = evaluate_gate(
        head_sha=HEAD_SHA,
        verification_level="full",
        visual_verification=mb_rep,
        visual_policy_mode="enforce",
        current_base_sha=BASE_SHA,
    )
    assert d_mb.status is GateStatus.MERGE_READY

    # Approval matches PR head_sha even when comparison_strategy is merge_candidate
    mc_rev = RevisionIdentity(
        repo="acme/web-app",
        base_sha=BASE_SHA,
        head_sha=HEAD_SHA,
        merge_candidate_sha="8" * 40,
        comparison_strategy=ComparisonStrategy.MERGE_CANDIDATE,
    )
    mc_rep = VisualVerificationReport(
        report_id="visrep-mc",
        repo="acme/web-app",
        pr_number=77,
        revision=mc_rev,
        policy_mode=VisualPolicyMode.ENFORCE,
        status=VisualVerificationStatus.APPROVAL_REQUIRED,
        coverage=VisualCoverageSummary(required_planned=1, required_completed=1),
    )
    mc_rep.evidence_digest = mc_rep.compute_evidence_digest()
    save_visual_report(store, mc_rep)
    approved_mc = record_visual_approval(
        store,
        repo="acme/web-app",
        pr_number=77,
        head_sha=HEAD_SHA,
        approved_by="reviewer",
        expected_baseline_sha=BASE_SHA,
        expected_evidence_digest=mc_rep.evidence_digest,
    )
    assert approved_mc.has_valid_approval() is True


def test_review_fixes_analyzer_malformed_scores_and_reporting_check_patch():
    from design.visual.analyzer import run_visual_intelligence_analysis

    async def _bad_llm(*_args, **_kwargs):
        return '{"summary": "ok", "scores": {"consistency": "n/a"}}'

    res, findings = asyncio.run(
        run_visual_intelligence_analysis(
            pr_context={"repo": "acme/web-app", "pr_number": 1, "sha": HEAD_SHA, "base_sha": BASE_SHA},
            checkpoints=[],
            scenario_results=[],
            accessibility=AccessibilityDiff(scan_complete=True),
            browser_errors=[],
            ui_files=[],
            vision_enabled=True,
            llm_call=_bad_llm,
        )
    )
    assert res.available is False
    assert findings == []

    # Check Run publication HTTP 500 returns empty conclusion (never false 'success')
    rep = VisualVerificationReport(
        report_id="visrep-500",
        repo="acme/web-app",
        pr_number=2,
        revision=_revision(),
        policy_mode=VisualPolicyMode.ENFORCE,
        status=VisualVerificationStatus.PASSED,
        coverage=VisualCoverageSummary(required_planned=1, required_completed=1),
    )
    rep.evidence_digest = rep.compute_evidence_digest()

    class _FakeResp:
        def __init__(self, code: int, payload: Any = None):
            self.status_code = code
            self._payload = payload
            self.content = b"{}" if payload is not None else b""
            self.headers = {}

        def json(self):
            return self._payload

    class _FailClient:
        async def get(self, url, **_kw):
            if "comments" in url:
                return _FakeResp(200, [])
            return _FakeResp(200, {"check_runs": []})

        async def post(self, url, **_kw):
            if "comments" in url:
                return _FakeResp(201, {"html_url": "https://github.com/acme/web-app/pull/2#issuecomment-1"})
            return _FakeResp(500, {"message": "internal error"})

        async def patch(self, url, **_kw):
            return _FakeResp(500, {})

    _, cid, conc = asyncio.run(
        publish_visual_report(
            _FailClient(),  # type: ignore[arg-type]
            report=rep,
            headers={"Authorization": "Bearer test"},
        )
    )
    assert cid is None
    assert conc == ""


def test_review_fixes_runner_cache_corruption_and_retry_timeout():
    cache = BaselineCache()
    cache._mem["corrupt-key"] = '{"checkpoints": [null]}'
    assert cache.get("corrupt-key") is None

    # Retry TimeoutError retains first attempt evidence instead of raising
    calls = {"n": 0}
    plan = plan_visual_verification(
        repo="acme/web-app",
        changed_files=[{"filename": "web/src/pages/home.tsx", "status": "modified"}],
        repo_files=["web/package.json"],
        config=VisualVerificationConfig(viewports=["desktop"], themes="light"),
    )

    async def _flaky_timeout_exec(role, sha, targets, _sc, _pl):
        calls["n"] += 1
        if role == "candidate" and calls["n"] > 2:
            raise TimeoutError("sandbox hung on retry")
        out = {}
        for t in targets:
            out[t.target_id] = RevisionTargetResult(
                target_id=t.target_id,
                scenario_id=t.scenario_id,
                route=t.route,
                viewport=t.viewport.name,
                width=t.viewport.width,
                height=t.viewport.height,
                theme=t.theme,
                browser=t.browser,
                outcome=TestOutcomeClass.DETERMINISTIC_FAILURE if role == "candidate" else TestOutcomeClass.PASSED,
                failure_reason="button broken" if role == "candidate" else "",
                accessibility_complete=True,
            )
        return RevisionRunOutput(role=role, sha=sha, provider="local", build_succeeded=True, targets=out)

    runner = DualRevisionRunner(executor=_flaky_timeout_exec, max_retries=1)
    _, cand = asyncio.run(runner.execute(plan=plan, revision=_revision(), allow_parallel=False))
    first_res = next(iter(cand.targets.values()))
    assert first_res.attempts == 2
    assert "retry timed out" in first_res.failure_reason.lower()


# ---------------------------------------------------------------------------
# 23. Automatic visual trigger (webhook hook, UI pre-filter, per-head dedupe)
# ---------------------------------------------------------------------------


def test_ui_path_pre_filter_matches_only_ui_affecting_paths():
    # Planner-based pre-filter (design.visual.planner._is_ui_impacting_file ->
    # design.config.is_ui_file with cfg ui_globs): root-relative layouts are
    # not required — suffix/glob matching covers nested app trees.
    ui_paths = [
        "web/src/App.tsx",
        "web/package.json",
        "src/components/button.tsx",
        "app/page.tsx",
        "pages/index.tsx",
        "components/Button.tsx",
        "frontend/src/App.tsx",
        "apps/web/src/App.tsx",
        "packages/ui/src/x.tsx",
        "public/index.html",
        "styles/globals.css",
        "index.html",
        "vite.config.ts",
        "playwright.config.ts",
        "tailwind.config.ts",
        "package-lock.json",
        "components.json",
    ]
    non_ui_paths = [
        "backend/main.py",
        "backend/design/config.py",
        "docs/visual-intelligence.md",
        "docs/guide.md",
        "cloudflare-worker/worker.js",
        "README.md",
        ".github/workflows/ci.yml",
        "deploy/docker-compose.yml",
        "e2e/helios-dogfood.spec.ts",
    ]
    assert not hasattr(main, "_UI_PATH_RE")
    for p in ui_paths:
        assert main._is_ui_change([p]), p
    for p in non_ui_paths:
        assert not main._is_ui_change([p]), p
    # previous_filename is honoured exactly like the planner (renames from UI).
    renamed_from_ui = [{"filename": "docs/moved.md", "previous_filename": "app/page.tsx"}]
    assert main._is_ui_change(renamed_from_ui)


def test_bg_trigger_visual_verify_dedupes_per_head_and_skips_non_ui(monkeypatch):
    runs: list[tuple[str, int, str]] = []

    async def _fake_run(repo, pr_num, **kwargs):
        runs.append((repo, pr_num, kwargs.get("trigger", "")))

    async def _fake_token(repo, *, tenant_id=None):
        return ("ghs_test", "app")

    async def _fake_non_ui_paths(repo, pr_num, *, token):
        return ["backend/main.py", "docs/visual-intelligence.md"]

    monkeypatch.setattr(main, "_run_visual_verification", _fake_run)
    monkeypatch.setattr(main.github_app, "token_for_repo", _fake_token)
    monkeypatch.setattr(main, "_fetch_pr_changed_paths", _fake_non_ui_paths)

    # Non-UI PR: pre-filter stops before any verification run.
    asyncio.run(main._bg_trigger_visual_verify("acme/web-app", 7, "a" * 40))
    assert runs == []

    # UI-touching PR runs exactly once per head SHA (redeliveries deduped).
    async def _fake_ui_paths(repo, pr_num, *, token):
        return ["web/src/App.tsx", "backend/main.py"]

    monkeypatch.setattr(main, "_fetch_pr_changed_paths", _fake_ui_paths)
    asyncio.run(main._bg_trigger_visual_verify("acme/web-app", 7, "b" * 40))
    asyncio.run(main._bg_trigger_visual_verify("acme/web-app", 7, "b" * 40))
    assert runs == [("acme/web-app", 7, "auto")]

    # A new head SHA verifies again.
    asyncio.run(main._bg_trigger_visual_verify("acme/web-app", 7, "c" * 40))
    assert runs == [("acme/web-app", 7, "auto"), ("acme/web-app", 7, "auto")]


def test_bg_trigger_visual_verify_respects_disabled_policy_and_missing_auth(monkeypatch):
    runs: list[int] = []

    async def _fake_run(repo, pr_num, **kwargs):
        runs.append(pr_num)

    async def _fake_token(repo, *, tenant_id=None):
        return ("ghs_test", "app")

    def _fake_cfg_disabled(repo, *, base_ref=None):
        return ({"enabled": False, "mode": "off"}, None)

    async def _fake_paths(repo, pr_num, *, token):
        return ["web/src/App.tsx"]

    monkeypatch.setattr(main, "_run_visual_verification", _fake_run)
    monkeypatch.setattr(main, "_fetch_pr_changed_paths", _fake_paths)
    monkeypatch.setattr(main.github_app, "token_for_repo", _fake_token)

    # Policy off/disabled: nothing runs.
    monkeypatch.setattr(main, "_load_repo_visual_config_with_error", _fake_cfg_disabled)
    asyncio.run(main._bg_trigger_visual_verify("acme/web-app", 8, "d" * 40))
    assert runs == []

    # No GitHub auth: nothing runs (no fetch, no publish is possible).
    monkeypatch.setattr(
        main, "_load_repo_visual_config_with_error", lambda repo, *, base_ref=None: ({}, None)
    )

    async def _no_token(repo, *, tenant_id=None):
        return ("", "none")

    monkeypatch.setattr(main.github_app, "token_for_repo", _no_token)
    asyncio.run(main._bg_trigger_visual_verify("acme/web-app", 8, "e" * 40))
    assert runs == []

    # S1: the skipped (token-missing) attempt must not burn the dedupe window —
    # the same SHA proceeds once a token is available.
    monkeypatch.setattr(main.github_app, "token_for_repo", _fake_token)
    asyncio.run(main._bg_trigger_visual_verify("acme/web-app", 8, "e" * 40))
    assert runs == [8]

    # Likewise a policy-disabled skip does not consume the same-SHA claim.
    runs.clear()
    monkeypatch.setattr(main, "_load_repo_visual_config_with_error", _fake_cfg_disabled)
    asyncio.run(main._bg_trigger_visual_verify("acme/web-app", 8, "d" * 40))
    assert runs == []
    monkeypatch.setattr(
        main, "_load_repo_visual_config_with_error", lambda repo, *, base_ref=None: ({}, None)
    )
    asyncio.run(main._bg_trigger_visual_verify("acme/web-app", 8, "d" * 40))
    assert runs == [8]


def test_webhook_schedules_visual_trigger_for_code_changing_pr_actions(api_client, monkeypatch):
    # Unsigned deliveries are accepted only when no API token is configured.
    monkeypatch.delenv("BACKEND_API_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("GITHUB_APP_WEBHOOK_SECRET", raising=False)
    scheduled: list[tuple[Any, ...]] = []

    def _fake_schedule(repo, pr_number, head_sha, tenant_id=None, *, base_ref=None, head_repo=None):
        scheduled.append((repo, pr_number, head_sha, tenant_id, base_ref, head_repo))

    monkeypatch.setattr(main, "_schedule_bg_visual_verify", _fake_schedule)
    payload = {
        "action": "opened",
        "pull_request": {
            "number": 9,
            "title": "t",
            "head": {"sha": HEAD_SHA, "ref": "feat", "repo": {"full_name": "acme/web-app"}},
            "base": {"ref": "main"},
        },
        "repository": {"full_name": "acme/web-app"},
        "sender": {"type": "User"},
    }
    for action in ("opened", "reopened", "synchronize", "ready_for_review"):
        scheduled.clear()
        resp = api_client.post("/webhooks/github", json=dict(payload, action=action))
        assert resp.status_code == 202, (action, resp.text)
        assert scheduled == [("acme/web-app", 9, HEAD_SHA, None, "main", "acme/web-app")], action

    # Closed PRs and non-code-changing actions never schedule a visual run.
    for action, extra in (("closed", {}), ("labeled", {"label": {"name": "bug"}})):
        scheduled.clear()
        resp = api_client.post("/webhooks/github", json=dict(payload, action=action, **extra))
        assert resp.status_code == 202, (action, resp.text)
        assert scheduled == [], action

    # Bot-authored PRs are intentionally excluded from the AUTO trigger
    # (S5 document-branch pin; manual endpoint remains available).
    scheduled.clear()
    resp = api_client.post(
        "/webhooks/github", json=dict(payload, sender={"type": "Bot", "login": "pr-agent[bot]"})
    )
    assert resp.status_code == 202, resp.text
    assert scheduled == []

    # B3: installation-bound webhook with no resolved tenant must skip.
    scheduled.clear()
    monkeypatch.setattr(
        main.tenancy, "resolve_tenant_for_repo",
        lambda repo, repo_id=None, installation_id=None: None,
    )
    monkeypatch.setattr(main.tenancy, "resolve_tenant_for_installation", lambda inst_id: None)
    resp = api_client.post("/webhooks/github", json=dict(payload, installation={"id": 4242}))
    assert resp.status_code == 202, resp.text
    assert scheduled == []

    # N1: an invalid head SHA never schedules.
    rest = dict(
        payload,
        pull_request=dict(payload["pull_request"], head={"sha": "not-a-sha", "ref": "feat"}),
    )
    resp = api_client.post("/webhooks/github", json=rest)
    assert resp.status_code == 202, resp.text
    assert scheduled == []


def test_bg_trigger_visual_verify_skips_fork_none_paths_and_run_failures(monkeypatch):
    runs: list[int] = []

    async def _fake_run(repo, pr_num, **kwargs):
        runs.append(pr_num)

    async def _fake_token(repo, *, tenant_id=None):
        return ("ghs_test", "app")

    async def _fake_ui_paths(repo, pr_num, *, token):
        return [{"filename": "app/page.tsx", "previous_filename": ""}]

    monkeypatch.setattr(main.github_app, "token_for_repo", _fake_token)
    monkeypatch.setattr(main, "_fetch_pr_changed_paths", _fake_ui_paths)
    monkeypatch.setattr(
        main, "_load_repo_visual_config_with_error", lambda repo, *, base_ref=None: ({}, None)
    )

    # S6: fork head_repo skips the auto trigger.
    monkeypatch.setattr(main, "_run_visual_verification", _fake_run)
    asyncio.run(
        main._bg_trigger_visual_verify("acme/web-app", 10, "7" * 40, head_repo="someone/web-app")
    )
    assert runs == []

    # S3: paths=None (unreachable/truncated) fails open and still runs.
    async def _none_paths(repo, pr_num, *, token):
        return None

    monkeypatch.setattr(main, "_fetch_pr_changed_paths", _none_paths)
    asyncio.run(main._bg_trigger_visual_verify("acme/web-app", 10, "8" * 40))
    assert runs == [10]

    # S1: _run raising releases the dedupe claim; a retry of the same SHA runs.
    runs.clear()
    monkeypatch.setattr(main, "_fetch_pr_changed_paths", _fake_ui_paths)

    async def _flaky_run(repo, pr_num, **kwargs):
        runs.append(pr_num)
        if len(runs) == 1:
            raise RuntimeError("transient")

    monkeypatch.setattr(main, "_run_visual_verification", _flaky_run)
    asyncio.run(main._bg_trigger_visual_verify("acme/web-app", 10, "9" * 40))
    asyncio.run(main._bg_trigger_visual_verify("acme/web-app", 10, "9" * 40))
    assert runs == [10, 10]


def test_fetch_pr_changed_paths_truncated_and_error_fail_open(monkeypatch):
    class _Resp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class _Client:
        def __init__(self, resp):
            self._resp = resp
            self.pages: list[int] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers=None, params=None):
            self.pages.append(int((params or {}).get("page", 0)))
            return self._resp

    # 3 full pages of 100 -> truncated -> None (fail-open), not a partial list.
    full = _Resp(200, [{"filename": f"backend/f{i}.py"} for i in range(100)])
    fake_client = _Client(full)
    monkeypatch.setattr(main.gh_http, "client", lambda timeout=None: fake_client)
    assert asyncio.run(main._fetch_pr_changed_paths("acme/web-app", 7, token="t")) is None
    assert fake_client.pages == [1, 2, 3]

    # Non-200 -> None (fail-open sentinel).
    monkeypatch.setattr(main.gh_http, "client", lambda timeout=None: _Client(_Resp(500, {})))
    assert asyncio.run(main._fetch_pr_changed_paths("acme/web-app", 7, token="t")) is None

    # Malformed (non-list) 200 body -> None, never a partial/empty list.
    monkeypatch.setattr(main.gh_http, "client", lambda timeout=None: _Client(_Resp(200, {"message": "nope"})))
    assert asyncio.run(main._fetch_pr_changed_paths("acme/web-app", 7, token="t")) is None

    # Short first page -> planner-shaped entries incl. previous_filename.
    short = _Resp(200, [{"filename": "app/page.tsx", "previous_filename": "pages/index.tsx"}])
    monkeypatch.setattr(main.gh_http, "client", lambda timeout=None: _Client(short))
    out = asyncio.run(main._fetch_pr_changed_paths("acme/web-app", 7, token="t"))
    assert out == [{"filename": "app/page.tsx", "previous_filename": "pages/index.tsx"}]


def test_schedule_bg_visual_verify_creates_tracked_task(monkeypatch):
    runs: list[int] = []

    async def _fake_run(repo, pr_num, **kwargs):
        runs.append(pr_num)

    async def _fake_token(repo, *, tenant_id=None):
        return ("ghs_test", "app")

    async def _fake_paths(repo, pr_num, *, token):
        return ["web/src/App.tsx"]

    monkeypatch.setattr(main, "_run_visual_verification", _fake_run)
    monkeypatch.setattr(main.github_app, "token_for_repo", _fake_token)
    monkeypatch.setattr(main, "_fetch_pr_changed_paths", _fake_paths)
    monkeypatch.setattr(
        main, "_load_repo_visual_config_with_error", lambda repo, *, base_ref=None: ({}, None)
    )

    async def _scenario():
        task = main._schedule_bg_visual_verify("acme/web-app", 11, "a" * 40, base_ref="main")
        assert task is not None
        assert task in main._bg_visual_tasks
        await task
        assert task not in main._bg_visual_tasks

    asyncio.run(_scenario())
    assert runs == [11]


def test_manual_visual_verify_still_404s_when_unavailable(api_client, monkeypatch):
    admin_hdrs = _auth_headers("org_alpha", "admin", "user_alpha")
    created = api_client.post(
        "/agents",
        headers=admin_hdrs,
        json={"name": "Alpha Visual Agent Manual", "target_repos": ["acme/web-app"]},
    )
    assert created.status_code == 200, created.text

    async def _unavailable(repo, pr_num, **kwargs):
        raise main._VisualTriggerUnavailable("Could not resolve PR head SHA for visual verification.")

    monkeypatch.setattr(main, "_run_visual_verification", _unavailable)
    resp = api_client.post("/repos/acme/web-app/pulls/9/visual/verify", headers=admin_hdrs, json={})
    assert resp.status_code == 404, resp.text


def test_remaining_pr60_review_fixes(tmp_path, monkeypatch):
    # 1. Distinct routes with identical slugs get distinct scenario IDs
    p_slug = plan_visual_verification(
        repo="acme/web-app",
        changed_files=[{"filename": "web/src/components/Header.tsx", "status": "modified"}],
        repo_files=["web/package.json"],
        config=VisualVerificationConfig(routes=["/a-b", "/a_b"], viewports=["desktop"], themes="light"),
    )
    assert len(p_slug.scenarios) == 2
    assert len({s.scenario_id for s in p_slug.scenarios}) == 2

    # 2. Invalid visual_verification preserves valid non-visual repo policy (e.g. workflow_gate: enforce)
    rc = parse_pragent_yaml("workflow_gate: enforce\nvisual_verification:\n  max_screenshots: 0\n")
    assert rc.workflow_gate == "enforce"
    assert rc._invalid_visual is True
    assert rc._visual_error

    # 3. BaselineCache never caches or returns DETERMINISTIC_FAILURE / screenshotless captures
    bcache = BaselineCache()
    fail_res = RevisionTargetResult(
        target_id="t1",
        scenario_id="s1",
        route="/",
        viewport="desktop",
        width=1440,
        height=900,
        theme="light",
        browser="chromium",
        outcome=TestOutcomeClass.DETERMINISTIC_FAILURE,
        failure_reason="HTTP 503",
        checkpoints=[],
    )
    bcache.put("k-fail", fail_res)
    assert bcache.get("k-fail") is None

    # 4. decode_png_rgba raises ArtifactValidationError on corrupt zlib payload in stdlib path
    from design.visual.comparison import decode_png_rgba, _png_chunk, PNG_SIGNATURE
    import builtins
    import struct
    bad_ihdr = struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 0)
    bad_png = PNG_SIGNATURE + _png_chunk(b"IHDR", bad_ihdr) + _png_chunk(b"IDAT", b"not-zlib") + _png_chunk(b"IEND", b"")
    real_import = builtins.__import__

    def _no_pil(name, *args, **kwargs):
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("no PIL")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_pil)
    with pytest.raises(ArtifactValidationError):
        decode_png_rgba(bad_png)
    monkeypatch.undo()

    # 5. Missing accessibility scan does NOT credit required_completed
    png = _make_rect_png(32, 32, bg=(255, 255, 255, 255))

    async def _no_a11y_exec(role, sha, targets, _sc, _pl):
        out = {}
        for t in targets:
            out[t.target_id] = RevisionTargetResult(
                target_id=t.target_id,
                scenario_id=t.scenario_id,
                route=t.route,
                viewport=t.viewport.name,
                width=t.viewport.width,
                height=t.viewport.height,
                theme=t.theme,
                browser=t.browser,
                outcome=TestOutcomeClass.PASSED,
                checkpoints=[
                    RevisionCheckpointCapture(
                        target_id=t.target_id,
                        scenario_id=t.scenario_id,
                        checkpoint_id="home-initial",
                        route=t.route,
                        viewport=t.viewport.name,
                        width=t.viewport.width,
                        height=t.viewport.height,
                        theme=t.theme,
                        browser=t.browser,
                        png_bytes=png,
                    )
                ],
                accessibility_complete=False,
            )
        return RevisionRunOutput(role=role, sha=sha, provider="local", build_succeeded=True, targets=out)

    rep_a11y, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=91,
            revision=_revision(),
            changed_files=[{"filename": "web/src/pages/home.tsx", "status": "modified"}],
            repo_files=["web/package.json"],
            config=VisualVerificationConfig(mode="enforce", viewports=["desktop"], themes="light"),
            executor=_no_a11y_exec,
            artifact_store=VisualArtifactStore(backend=LocalFsArtifactBackend(tmp_path / "a11y-art")),
        )
    )
    assert rep_a11y.coverage.required_completed == 0
    assert rep_a11y.status is VisualVerificationStatus.INCOMPLETE

    # 6. ArtifactQuotaExceeded mid-run preserves saved report as INCOMPLETE instead of raising
    big_png = _make_rect_png(128, 128, bg=(10, 20, 30, 255))
    big_png_2 = _make_rect_png(128, 128, bg=(40, 50, 60, 255))
    quota_store = VisualArtifactStore(
        backend=LocalFsArtifactBackend(tmp_path / "quota-pipe"),
        tenant_quota_bytes=1024 * 1024,
    )
    # Pre-consume most of the 1 MiB quota so second artifact exceeds quota
    quota_store._add_tenant_bytes("default", 1024 * 1024 - 10)

    async def _ok_exec(role, sha, targets, _sc, _pl):
        out = {}
        for t in targets:
            out[t.target_id] = RevisionTargetResult(
                target_id=t.target_id,
                scenario_id=t.scenario_id,
                route=t.route,
                viewport=t.viewport.name,
                width=t.viewport.width,
                height=t.viewport.height,
                theme=t.theme,
                browser=t.browser,
                outcome=TestOutcomeClass.PASSED,
                checkpoints=[
                    RevisionCheckpointCapture(
                        target_id=t.target_id,
                        scenario_id=t.scenario_id,
                        checkpoint_id="home-initial",
                        route=t.route,
                        viewport=t.viewport.name,
                        width=t.viewport.width,
                        height=t.viewport.height,
                        theme=t.theme,
                        browser=t.browser,
                        png_bytes=big_png if role == "baseline" else big_png_2,
                    )
                ],
                accessibility_complete=True,
            )
        return RevisionRunOutput(role=role, sha=sha, provider="local", build_succeeded=True, targets=out)

    rep_quota, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=92,
            revision=_revision(),
            changed_files=[{"filename": "web/src/pages/home.tsx", "status": "modified"}],
            repo_files=["web/package.json"],
            config=VisualVerificationConfig(mode="enforce", viewports=["desktop"], themes="light"),
            executor=_ok_exec,
            artifact_store=quota_store,
        )
    )
    assert rep_quota.status is VisualVerificationStatus.INCOMPLETE
    assert rep_quota.coverage.required_completed == 0
    assert any("quota exceeded" in r.lower() for r in rep_quota.coverage.missing_reasons)

    # 7. merge_base strategy without merge_base_sha fails closed directly in pipeline
    rep_mb, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=93,
            revision=RevisionIdentity(repo="acme/web-app", base_sha=BASE_SHA, head_sha=HEAD_SHA, comparison_strategy=ComparisonStrategy.MERGE_BASE),
            changed_files=[{"filename": "web/src/pages/home.tsx", "status": "modified"}],
            repo_files=["web/package.json"],
            config=VisualVerificationConfig(mode="enforce", comparison_strategy="merge_base", viewports=["desktop"], themes="light"),
            executor=_ok_exec,
            artifact_store=VisualArtifactStore(backend=LocalFsArtifactBackend(tmp_path / "mb-art")),
        )
    )
    assert rep_mb.status is VisualVerificationStatus.INCOMPLETE
    assert any("merge-base" in r.lower() for r in rep_mb.coverage.missing_reasons)

    # 8. Configured trusted_scenarios loaded from base file_texts (and fails closed if missing)
    sc_yaml = "scenario_id: checkout-flow\nname: Checkout Flow\nroute: /checkout\nsteps:\n  - action: navigate\n    route: /checkout\n  - action: screenshot\n    checkpoint_id: checkout-done\n"
    rep_sc_ok, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=94,
            revision=_revision(),
            changed_files=[{"filename": "web/src/pages/home.tsx", "status": "modified"}],
            repo_files=["web/package.json"],
            file_texts={"e2e/checkout.yaml": sc_yaml},
            config=VisualVerificationConfig(
                mode="enforce",
                trusted_scenarios=["e2e/checkout.yaml"],
                viewports=["desktop"],
                themes="light",
            ),
            executor=_ok_exec,
            artifact_store=VisualArtifactStore(backend=LocalFsArtifactBackend(tmp_path / "sc-ok")),
        )
    )
    assert rep_sc_ok.plan is not None
    assert any(s.scenario_id == "checkout-flow" for s in rep_sc_ok.plan.scenarios)

    rep_sc_miss, _ = asyncio.run(
        run_visual_verification_pipeline(
            repo="acme/web-app",
            pr_number=95,
            revision=_revision(),
            changed_files=[{"filename": "web/src/pages/home.tsx", "status": "modified"}],
            repo_files=["web/package.json"],
            config=VisualVerificationConfig(
                mode="enforce",
                trusted_scenarios=["e2e/missing.yaml"],
                viewports=["desktop"],
                themes="light",
            ),
            executor=_ok_exec,
            artifact_store=VisualArtifactStore(backend=LocalFsArtifactBackend(tmp_path / "sc-miss")),
        )
    )
    assert rep_sc_miss.status is VisualVerificationStatus.INCOMPLETE
    assert any("missing.yaml" in r for r in rep_sc_miss.coverage.missing_reasons)

    # 9. Configured artifact_storage policy applies retention_days/max_bytes and rejects unavailable provider
    from review.config import VisualArtifactStorageConfig
    store_cfg = VisualArtifactStorageConfig(provider="local", retention_days=3, max_bytes=2 * 1024 * 1024)
    built_store = main._visual_artifact_store(store_cfg)
    assert built_store.retention_days == 3
    assert built_store.tenant_quota_bytes == 2 * 1024 * 1024
    with pytest.raises(main.VisualStorageUnavailableError):
        main._visual_artifact_store(VisualArtifactStorageConfig(provider="r2"))
