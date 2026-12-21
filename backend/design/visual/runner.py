"""Dual-revision UI execution engine & immutable baseline cache (P0).

Executes identical scenarios against immutable baseline (target branch or merge-base)
and candidate (head or merge-candidate) revisions in isolated environments:
- Parallel baseline and candidate execution when provider capacity and budget allow.
- Immutable baseline cache keyed by full provenance:
  ``(repo, baseline_sha, app_dir, scenario_digest, viewport, theme, browser,
     fixture_version, runner_version)``.
- Strict loopback origin validation, no arbitrary sleep-only readiness,
  consistent browser settings (fonts, timezone UTC, locale en-US, reducedMotion).
- Explicit handling of missing baseline routes (new UI), removed routes,
  build failures, provider failures, and timeouts — never fabricating a before
  screenshot or false success.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Awaitable, Callable

import httpx

try:
    from design.capture import CaptureUnavailable, fetch_archive, preview_origin, safe_project_dir
    from sandboxes.safety import shell_quote
    from workflow.verification import TestOutcomeClass, classify_test_outcome
except ImportError:  # pragma: no cover - repo-root layout
    from backend.design.capture import CaptureUnavailable, fetch_archive, preview_origin, safe_project_dir  # type: ignore[no-redef]
    from backend.sandboxes.safety import shell_quote  # type: ignore[no-redef]
    from backend.workflow.verification import TestOutcomeClass, classify_test_outcome  # type: ignore[no-redef]

from .accessibility import parse_axe_violations
from .models import (
    AccessibilityViolation,
    BrowserRuntimeError,
    CoverageTarget,
    MaskRegion,
    RUNNER_VERSION,
    RevisionIdentity,
    ScenarioSpec,
    TestAssertionResult,
    VisualVerificationPlan,
)

SANDBOX_TIMEOUT_S = 300
FIXTURE_VERSION = "fixtures-v1"
_SHA_RE = re.compile(r"^[a-fA-F0-9]{7,40}$")


@dataclass
class RevisionCheckpointCapture:
    target_id: str
    scenario_id: str
    checkpoint_id: str
    route: str
    viewport: str
    width: int
    height: int
    theme: str
    browser: str
    png_bytes: bytes | None = None
    masks: list[MaskRegion] = field(default_factory=list)
    http_status: int | None = None
    route_missing: bool = False
    error: str = ""


@dataclass
class RevisionTargetResult:
    target_id: str
    scenario_id: str
    route: str
    viewport: str
    width: int
    height: int
    theme: str
    browser: str
    outcome: TestOutcomeClass = TestOutcomeClass.NOT_EXECUTED
    attempts: int = 1
    duration_ms: int = 0
    failure_reason: str = ""
    checkpoints: list[RevisionCheckpointCapture] = field(default_factory=list)
    assertions: list[TestAssertionResult] = field(default_factory=list)
    browser_errors: list[BrowserRuntimeError] = field(default_factory=list)
    accessibility_violations: list[AccessibilityViolation] = field(default_factory=list)
    accessibility_complete: bool = False
    accessibility_engine: str = "axe-core"
    accessibility_scans: dict[str, list[AccessibilityViolation]] = field(default_factory=dict)
    accessibility_scans_complete: dict[str, bool] = field(default_factory=dict)
    cache_hit: bool = False


@dataclass
class RevisionRunOutput:
    role: str  # "baseline" | "candidate"
    sha: str
    provider: str
    build_succeeded: bool = True
    build_error: str = ""
    infra_error: str = ""
    duration_s: float = 0.0
    targets: dict[str, RevisionTargetResult] = field(default_factory=dict)
    cache_hits: int = 0


def _viewport_cache_token(viewport: Any) -> str:
    """Canonical cache token encoding full viewport dimensions, scale, and emulation flags."""
    if isinstance(viewport, str):
        return viewport.strip().lower()
    name = str(getattr(viewport, "name", "desktop")).strip().lower()
    w = int(getattr(viewport, "width", 1440))
    h = int(getattr(viewport, "height", 900))
    dpr = float(getattr(viewport, "device_scale_factor", 1.0))
    is_mobile = int(bool(getattr(viewport, "is_mobile", False)))
    has_touch = int(bool(getattr(viewport, "has_touch", False)))
    return f"{name}:{w}x{h}@{dpr:g}:m={is_mobile}:t={has_touch}"


def baseline_cache_key(
    *,
    repo: str,
    baseline_sha: str,
    app_dir: str,
    scenario_digest: str,
    viewport: Any,
    theme: str,
    browser: str,
    fixture_version: str = FIXTURE_VERSION,
    runner_version: str = RUNNER_VERSION,
) -> str:
    """Deterministic provenance key for immutable baseline caching."""
    basis = "|".join([
        repo.strip().lower(),
        baseline_sha.strip().lower(),
        (app_dir or ".").strip(),
        scenario_digest.strip(),
        _viewport_cache_token(viewport),
        theme.strip().lower(),
        browser.strip().lower(),
        fixture_version.strip(),
        runner_version.strip(),
    ])
    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
    return f"visbasecache:{digest}"


def _is_usable_baseline_result(result: RevisionTargetResult) -> bool:
    """Only complete, passing baseline captures (with screenshots or explicit route_missing) are cacheable."""
    if result.outcome is not TestOutcomeClass.PASSED:
        return False
    if not result.checkpoints:
        return False
    for cp in result.checkpoints:
        if cp.error:
            return False
        if not cp.route_missing and not cp.png_bytes:
            return False
    return True


class BaselineCache:
    """Immutable baseline evidence cache over KV + binary storage (or in-memory for tests)."""

    def __init__(self, kv_store: Any | None = None) -> None:
        self._kv = kv_store
        self._mem: dict[str, str] = {}

    def get(self, key: str) -> RevisionTargetResult | None:
        raw = self._kv.rget(key) if (self._kv is not None and hasattr(self._kv, "rget")) else self._mem.get(key)
        if not raw:
            return None
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                return None
            raw_cps = data.get("checkpoints")
            if raw_cps is not None and not isinstance(raw_cps, list):
                return None
            checkpoints: list[RevisionCheckpointCapture] = []
            for cp in raw_cps or []:
                if not isinstance(cp, dict):
                    return None
                png_b64 = cp.get("png_b64")
                png_bytes = base64.b64decode(png_b64, validate=True) if isinstance(png_b64, str) and png_b64 else None
                checkpoints.append(
                    RevisionCheckpointCapture(
                        target_id=str(cp.get("target_id") or data.get("target_id") or ""),
                        scenario_id=str(cp.get("scenario_id") or data.get("scenario_id") or ""),
                        checkpoint_id=str(cp.get("checkpoint_id") or "default"),
                        route=str(cp.get("route") or data.get("route") or "/"),
                        viewport=str(cp.get("viewport") or data.get("viewport") or "desktop"),
                        width=int(cp.get("width") or data.get("width") or 1440),
                        height=int(cp.get("height") or data.get("height") or 900),
                        theme=str(cp.get("theme") or data.get("theme") or "light"),
                        browser=str(cp.get("browser") or data.get("browser") or "chromium"),
                        png_bytes=png_bytes,
                        masks=[MaskRegion.model_validate(m) for m in (cp.get("masks") or [])],
                        route_missing=bool(cp.get("route_missing")),
                        error=str(cp.get("error") or ""),
                    )
                )
            raw_scans = data.get("accessibility_scans") or {}
            if not isinstance(raw_scans, dict):
                return None
            scans_parsed: dict[str, list[AccessibilityViolation]] = {
                str(k): [AccessibilityViolation.model_validate(v) for v in (vs or [])]
                for k, vs in raw_scans.items()
            }
            raw_scans_complete = data.get("accessibility_scans_complete") or {}
            if not isinstance(raw_scans_complete, dict):
                return None
            scans_complete_parsed = {str(k): bool(v) for k, v in raw_scans_complete.items()}
            parsed = RevisionTargetResult(
                target_id=str(data.get("target_id") or ""),
                scenario_id=str(data.get("scenario_id") or ""),
                route=str(data.get("route") or "/"),
                viewport=str(data.get("viewport") or "desktop"),
                width=int(data.get("width") or 1440),
                height=int(data.get("height") or 900),
                theme=str(data.get("theme") or "light"),
                browser=str(data.get("browser") or "chromium"),
                outcome=TestOutcomeClass(str(data.get("outcome") or "PASSED")),
                attempts=int(data.get("attempts") or 1),
                duration_ms=int(data.get("duration_ms") or 0),
                failure_reason=str(data.get("failure_reason") or ""),
                checkpoints=checkpoints,
                assertions=[TestAssertionResult.model_validate(a) for a in (data.get("assertions") or [])],
                browser_errors=[BrowserRuntimeError.model_validate(e) for e in (data.get("browser_errors") or [])],
                accessibility_violations=[
                    AccessibilityViolation.model_validate(v) for v in (data.get("accessibility_violations") or [])
                ],
                accessibility_complete=bool(data.get("accessibility_complete")),
                accessibility_engine=str(data.get("accessibility_engine") or "axe-core"),
                accessibility_scans=scans_parsed,
                accessibility_scans_complete=scans_complete_parsed,
                cache_hit=True,
            )
            if not _is_usable_baseline_result(parsed):
                return None
            return parsed
        except (TypeError, ValueError, KeyError, AttributeError, binascii.Error, Exception):
            return None

    def put(self, key: str, result: RevisionTargetResult, *, ttl_s: int = 7 * 24 * 3600) -> None:
        # Never cache failed, incomplete, or screenshotless captures as reusable baselines.
        if not _is_usable_baseline_result(result):
            return
        payload = {
            "target_id": result.target_id,
            "scenario_id": result.scenario_id,
            "route": result.route,
            "viewport": result.viewport,
            "width": result.width,
            "height": result.height,
            "theme": result.theme,
            "browser": result.browser,
            "outcome": result.outcome.value,
            "attempts": result.attempts,
            "duration_ms": result.duration_ms,
            "failure_reason": result.failure_reason,
            "checkpoints": [
                {
                    "target_id": cp.target_id,
                    "scenario_id": cp.scenario_id,
                    "checkpoint_id": cp.checkpoint_id,
                    "route": cp.route,
                    "viewport": cp.viewport,
                    "width": cp.width,
                    "height": cp.height,
                    "theme": cp.theme,
                    "browser": cp.browser,
                    "png_b64": base64.b64encode(cp.png_bytes).decode("ascii") if cp.png_bytes else None,
                    "masks": [m.model_dump(mode="json") for m in cp.masks],
                    "route_missing": cp.route_missing,
                    "error": cp.error,
                }
                for cp in result.checkpoints
            ],
            "assertions": [a.model_dump(mode="json") for a in result.assertions],
            "browser_errors": [e.model_dump(mode="json") for e in result.browser_errors],
            "accessibility_violations": [v.model_dump(mode="json") for v in result.accessibility_violations],
            "accessibility_complete": result.accessibility_complete,
            "accessibility_engine": result.accessibility_engine,
            "accessibility_scans": {
                k: [v.model_dump(mode="json") for v in vs]
                for k, vs in result.accessibility_scans.items()
            },
            "accessibility_scans_complete": dict(result.accessibility_scans_complete),
        }
        raw = json.dumps(payload, separators=(",", ":"))
        if self._kv is not None and hasattr(self._kv, "rset"):
            self._kv.rset(key, raw, ex=ttl_s)
        else:
            self._mem[key] = raw


def build_sandbox_visual_script(
    *,
    directory: str,
    project_dir: str,
    install_command: str,
    build_command: str,
    preview_command: str,
    preview_url: str,
    vercel: bool = False,
) -> str:
    """Build an isolated shell script for materializing, building, and running Playwright."""
    origin = preview_origin(preview_url)
    install = install_command or (
        "if [ -f pnpm-lock.yaml ]; then npx -y pnpm install --frozen-lockfile; "
        "elif [ -f yarn.lock ]; then npx -y yarn install --frozen-lockfile; "
        "elif [ -f package-lock.json ]; then npm ci --no-audit --no-fund; "
        "else npm install --no-audit --no-fund; fi"
    )
    rel_dir = safe_project_dir(project_dir)
    project = f"work/{rel_dir}" if rel_dir else "work"
    lines = [
        "set -eu",
        "export CI=1",
        "export TZ=UTC",
        "export LANG=en_US.UTF-8",
        f"cd {shell_quote(directory)}",
        "npm install --no-audit --no-fund --no-save playwright@1.65.2 @sparticuz/chromium@158.0.0 axe-core@4.10.3 >/tmp/visual-browser.log 2>&1 || exit 21",
        "mkdir -p work && tar -xzf source.tar.gz --strip-components=1 -C work || exit 22",
        f"(cd {shell_quote(project)} && {install}) >/tmp/visual-install.log 2>&1 || exit 23",
    ]
    if build_command:
        lines.append(f"(cd {shell_quote(project)} && {build_command}) >/tmp/visual-build.log 2>&1 || exit 26")
    preview = preview_command or "npm run dev -- --host localhost"
    lines.extend([
        f"(cd {shell_quote(project)} && exec bash -c {shell_quote(preview)}) >/tmp/visual-preview.log 2>&1 &",
        "preview_pid=$!",
        "trap 'kill \"$preview_pid\" 2>/dev/null || true' EXIT",
        f"for i in $(seq 1 45); do curl -sS -o /dev/null --max-time 1 {shell_quote(origin)} && break; sleep 1; done",
        f"curl -sS -o /dev/null --max-time 2 {shell_quote(origin)} || exit 24",
        ("VERCEL=1 " if vercel else "") + "node playwright_engine.cjs visual-plan.json . || exit 25",
    ])
    return "\n".join(lines)


_VISUAL_STAGE_ERRORS = {
    21: "Playwright/Chromium browser dependency installation failed.",
    22: "Source revision archive extraction failed.",
    23: "Revision dependency installation failed.",
    24: "Application preview server did not become ready at the loopback URL.",
    25: "Playwright UI execution engine returned an error.",
    26: "Application build failed for this revision.",
}


def _safe_int(value: Any, default: int, *, minimum: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value) if value not in (None, "") else default
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, parsed)


def parse_engine_results(
    raw_json: dict[str, Any],
    read_png: Callable[[str], bytes | None],
) -> dict[str, RevisionTargetResult]:
    """Parse ``visual-results.json`` emitted by ``playwright_engine.cjs``."""
    if not isinstance(raw_json, dict):
        return {}
    out: dict[str, RevisionTargetResult] = {}
    for entry in raw_json.get("results") or []:
        if not isinstance(entry, dict):
            continue
        target_id = str(entry.get("target_id") or "")
        if not target_id:
            continue
        route = str(entry.get("route") or "/")
        viewport = str(entry.get("viewport") or "desktop")
        theme = str(entry.get("theme") or "light")
        raw_outcome = str(entry.get("outcome") or "UNKNOWN")
        try:
            outcome = TestOutcomeClass(raw_outcome)
        except ValueError:
            outcome = TestOutcomeClass.UNKNOWN

        checkpoints: list[RevisionCheckpointCapture] = []
        for cp in entry.get("checkpoints") or []:
            if not isinstance(cp, dict):
                continue
            fname = str(cp.get("file") or "")
            png_bytes = read_png(fname) if fname else None
            masks = []
            for m in cp.get("masks") or []:
                if isinstance(m, dict):
                    try:
                        masks.append(MaskRegion.model_validate(m))
                    except Exception:
                        pass
            checkpoints.append(
                RevisionCheckpointCapture(
                    target_id=target_id,
                    scenario_id=str(entry.get("scenario_id") or ""),
                    checkpoint_id=str(cp.get("checkpoint_id") or "default"),
                    route=str(cp.get("route") or route),
                    viewport=viewport,
                    width=_safe_int(entry.get("width"), 1440, minimum=1),
                    height=_safe_int(entry.get("height"), 900, minimum=1),
                    theme=theme,
                    browser=str(entry.get("browser") or "chromium"),
                    png_bytes=png_bytes,
                    masks=masks,
                    route_missing="404" in str(entry.get("failure_reason") or ""),
                )
            )

        a11y_raw = entry.get("accessibility") if isinstance(entry.get("accessibility"), dict) else {}
        a11y_engine = str(a11y_raw.get("engine") or "axe-core")
        a11y_violations = parse_axe_violations(
            a11y_raw,
            route=route,
            viewport=viewport,
            theme=theme,
            source="dom-fallback" if a11y_engine == "dom-fallback" else "axe-core",
        )
        a11y_scans: dict[str, list[AccessibilityViolation]] = {}
        a11y_scans_complete: dict[str, bool] = {}
        raw_scans = entry.get("accessibility_scans")
        if isinstance(raw_scans, list):
            for s_idx, scan_item in enumerate(raw_scans):
                if not isinstance(scan_item, dict):
                    continue
                s_cp = str(scan_item.get("checkpoint_id") or f"a11y-{s_idx}")
                s_eng = str(scan_item.get("engine") or a11y_engine)
                s_viols = parse_axe_violations(
                    scan_item,
                    route=route,
                    viewport=viewport,
                    theme=theme,
                    source="dom-fallback" if s_eng == "dom-fallback" else "axe-core",
                )
                a11y_scans[s_cp] = s_viols
                a11y_scans_complete[s_cp] = bool(scan_item.get("scan_complete"))
        assertions = []
        for a in entry.get("assertions") or []:
            if isinstance(a, dict):
                try:
                    assertions.append(TestAssertionResult.model_validate(a))
                except Exception:
                    pass
        errors = []
        for e in entry.get("browser_errors") or []:
            if isinstance(e, dict):
                try:
                    errors.append(BrowserRuntimeError.model_validate(e))
                except Exception:
                    pass

        out[target_id] = RevisionTargetResult(
            target_id=target_id,
            scenario_id=str(entry.get("scenario_id") or ""),
            route=route,
            viewport=viewport,
            width=_safe_int(entry.get("width"), 1440, minimum=1),
            height=_safe_int(entry.get("height"), 900, minimum=1),
            theme=theme,
            browser=str(entry.get("browser") or "chromium"),
            outcome=outcome,
            duration_ms=_safe_int(entry.get("duration_ms"), 0, minimum=0),
            failure_reason=str(entry.get("failure_reason") or ""),
            checkpoints=checkpoints,
            assertions=assertions,
            browser_errors=errors,
            accessibility_violations=a11y_violations,
            accessibility_complete=bool(a11y_raw.get("scan_complete")),
            accessibility_engine=a11y_engine,
            accessibility_scans=a11y_scans,
            accessibility_scans_complete=a11y_scans_complete,
        )
    return out


RevisionExecutor = Callable[
    [str, str, list[CoverageTarget], dict[str, ScenarioSpec], VisualVerificationPlan],
    Awaitable[RevisionRunOutput],
]


class DualRevisionRunner:
    """Coordinates isolated baseline & candidate execution with immutable baseline caching.

    Supports pluggable revision executors (Vercel Sandbox, Upstash Box, local
    Playwright runner, or test harness executors) while guaranteeing:
    - Parallel execution when capacity & budget allow.
    - Immutable baseline cache reuse when full provenance matches.
    - Bounded flaky retry (re-runs failed targets up to ``max_retries`` and
      classifies via ``workflow.verification.classify_test_outcome``).
    - Honest infra/build failure reporting with zero fabricated baselines.
    """

    def __init__(
        self,
        *,
        baseline_cache: BaselineCache | None = None,
        executor: RevisionExecutor | None = None,
        max_retries: int = 1,
        fixture_version: str = FIXTURE_VERSION,
        github_headers: dict[str, str] | None = None,
        preview_url: str = "",
        install_command: str = "",
        build_command: str = "",
        preview_command: str = "",
        extra_masks: list[MaskRegion] | None = None,
    ) -> None:
        self.baseline_cache = baseline_cache or BaselineCache()
        self.executor = executor
        self.max_retries = max(0, min(3, int(max_retries)))
        self.fixture_version = fixture_version
        self.github_headers = dict(github_headers) if github_headers else None
        self.preview_url = preview_url
        self.install_command = install_command
        self.build_command = build_command
        self.preview_command = preview_command
        self.extra_masks = list(extra_masks or [])

    async def execute(
        self,
        *,
        plan: VisualVerificationPlan,
        revision: RevisionIdentity,
        allow_parallel: bool = True,
    ) -> tuple[RevisionRunOutput, RevisionRunOutput]:
        """Run baseline and candidate revisions for all planned coverage targets."""
        all_targets = list(plan.required_coverage) + list(plan.optional_coverage)
        scenarios_by_id = {s.scenario_id: s for s in plan.scenarios}
        apps_by_id = {a.app_id: a for a in plan.affected_apps}
        provider = plan.selected_provider or "unavailable"

        ok_strategy, strategy_err = revision.has_required_strategy_shas()
        if not ok_strategy:
            return (
                RevisionRunOutput(role="baseline", sha=revision.base_sha, provider=provider, build_succeeded=False, infra_error=strategy_err),
                RevisionRunOutput(role="candidate", sha=revision.head_sha, provider=provider, build_succeeded=False, infra_error=strategy_err),
            )

        baseline_sha = revision.effective_baseline_sha
        candidate_sha = revision.effective_candidate_sha

        if not _SHA_RE.fullmatch(baseline_sha) or not _SHA_RE.fullmatch(candidate_sha):
            err = "Invalid baseline or candidate revision SHA supplied."
            return (
                RevisionRunOutput(role="baseline", sha=baseline_sha, provider=provider, build_succeeded=False, infra_error=err),
                RevisionRunOutput(role="candidate", sha=candidate_sha, provider=provider, build_succeeded=False, infra_error=err),
            )

        if self.executor is None and not plan.provider_execution_capable:
            err = "; ".join(plan.provider_reasons) or "No browser-capable execution sandbox is configured."
            return (
                RevisionRunOutput(role="baseline", sha=baseline_sha, provider=provider, build_succeeded=False, infra_error=err),
                RevisionRunOutput(role="candidate", sha=candidate_sha, provider=provider, build_succeeded=False, infra_error=err),
            )

        # Scope added & removed routes per (app_id, route) so monorepo apps never cross-suppress each other.
        new_routes_by_app: set[tuple[str, str]] = {
            (app.app_id, r) for app in plan.affected_apps for r in app.new_routes
        }
        removed_routes_by_app: set[tuple[str, str]] = {
            (app.app_id, r) for app in plan.affected_apps for r in app.removed_routes
        }
        has_app_scoped_new = bool(new_routes_by_app)
        has_app_scoped_removed = bool(removed_routes_by_app)

        def _is_new_target(t: CoverageTarget) -> bool:
            if has_app_scoped_new:
                return (t.app_id, t.route) in new_routes_by_app
            return t.route in plan.new_routes

        def _is_removed_target(t: CoverageTarget) -> bool:
            if has_app_scoped_removed:
                return (t.app_id, t.route) in removed_routes_by_app
            return t.route in plan.removed_routes

        # 1. Check immutable baseline cache per target
        cached_baseline_targets: dict[str, RevisionTargetResult] = {}
        uncached_baseline_targets: list[CoverageTarget] = []
        cache_keys_by_target: dict[str, str] = {}

        for target in all_targets:
            # Newly introduced routes have no baseline counterpart — never waste sandbox time or fabricate before.png.
            if _is_new_target(target):
                cached_baseline_targets[target.target_id] = RevisionTargetResult(
                    target_id=target.target_id,
                    scenario_id=target.scenario_id,
                    route=target.route,
                    viewport=target.viewport.name,
                    width=target.viewport.width,
                    height=target.viewport.height,
                    theme=target.theme,
                    browser=target.browser,
                    outcome=TestOutcomeClass.NOT_EXECUTED,
                    failure_reason="Newly introduced route has no baseline counterpart.",
                    checkpoints=[
                        RevisionCheckpointCapture(
                            target_id=target.target_id,
                            scenario_id=target.scenario_id,
                            checkpoint_id="initial",
                            route=target.route,
                            viewport=target.viewport.name,
                            width=target.viewport.width,
                            height=target.viewport.height,
                            theme=target.theme,
                            browser=target.browser,
                            png_bytes=None,
                            route_missing=True,
                        )
                    ],
                )
                continue

            sc = scenarios_by_id.get(target.scenario_id)
            app = apps_by_id.get(target.app_id)
            ck = baseline_cache_key(
                repo=revision.repo,
                baseline_sha=baseline_sha,
                app_dir=app.project_dir if app else ".",
                scenario_digest=sc.digest() if sc else target.scenario_id,
                viewport=target.viewport,
                theme=target.theme,
                browser=target.browser,
                fixture_version=self.fixture_version,
                runner_version=RUNNER_VERSION,
            )
            cache_keys_by_target[target.target_id] = ck
            cached = self.baseline_cache.get(ck)
            if cached is not None:
                cached_baseline_targets[target.target_id] = cached
            else:
                uncached_baseline_targets.append(target)

        candidate_targets = [t for t in all_targets if not _is_removed_target(t)]
        removed_candidate_targets: dict[str, RevisionTargetResult] = {}
        for target in all_targets:
            if _is_removed_target(target):
                removed_candidate_targets[target.target_id] = RevisionTargetResult(
                    target_id=target.target_id,
                    scenario_id=target.scenario_id,
                    route=target.route,
                    viewport=target.viewport.name,
                    width=target.viewport.width,
                    height=target.viewport.height,
                    theme=target.theme,
                    browser=target.browser,
                    outcome=TestOutcomeClass.NOT_EXECUTED,
                    failure_reason="Route was removed in candidate revision.",
                    checkpoints=[
                        RevisionCheckpointCapture(
                            target_id=target.target_id,
                            scenario_id=target.scenario_id,
                            checkpoint_id="initial",
                            route=target.route,
                            viewport=target.viewport.name,
                            width=target.viewport.width,
                            height=target.viewport.height,
                            theme=target.theme,
                            browser=target.browser,
                            png_bytes=None,
                            route_missing=True,
                        )
                    ],
                )

        async def _invoke_executor(role: str, sha: str, targets_to_run: list[CoverageTarget]) -> RevisionRunOutput:
            if self.executor is not None:
                return await self.executor(role, sha, targets_to_run, scenarios_by_id, plan)
            return await self._dispatch_selected_provider(
                role=role,
                sha=sha,
                provider=provider,
                targets=targets_to_run,
                scenarios_by_id=scenarios_by_id,
                apps_by_id=apps_by_id,
                revision=revision,
            )

        async def _run_role(role: str, sha: str, targets_to_run: list[CoverageTarget]) -> RevisionRunOutput:
            if not targets_to_run:
                return RevisionRunOutput(role=role, sha=sha, provider=provider, build_succeeded=True)
            started = time.monotonic()
            try:
                res = await _invoke_executor(role, sha, targets_to_run)
                res.duration_s = round(time.monotonic() - started, 3)
            except TimeoutError:
                return RevisionRunOutput(
                    role=role,
                    sha=sha,
                    provider=provider,
                    build_succeeded=False,
                    infra_error=f"{role} execution timed out after {SANDBOX_TIMEOUT_S}s.",
                    duration_s=round(time.monotonic() - started, 3),
                )
            except Exception as exc:
                return RevisionRunOutput(
                    role=role,
                    sha=sha,
                    provider=provider,
                    build_succeeded=False,
                    infra_error=f"{role} execution failed ({type(exc).__name__}): {exc}",
                    duration_s=round(time.monotonic() - started, 3),
                )

            # Bounded retry for non-deterministic candidate failures to classify LIKELY_FLAKY vs DETERMINISTIC_FAILURE
            if role == "candidate" and self.max_retries > 0 and res.build_succeeded and not res.infra_error:
                failed_targets = [
                    t for t in targets_to_run
                    if t.target_id in res.targets
                    and res.targets[t.target_id].outcome in (
                        TestOutcomeClass.DETERMINISTIC_FAILURE,
                        TestOutcomeClass.TIMED_OUT,
                    )
                ]
                if failed_targets:
                    retry_res: RevisionRunOutput | None = None
                    retry_err_msg = ""
                    try:
                        retry_res = await _invoke_executor(role, sha, failed_targets)
                    except TimeoutError:
                        retry_err_msg = f"retry timed out after {SANDBOX_TIMEOUT_S}s"
                    except Exception as retry_exc:
                        retry_err_msg = f"retry failed ({type(retry_exc).__name__}): {retry_exc}"

                    if retry_res is not None and (not retry_res.build_succeeded or retry_res.infra_error):
                        retry_err_msg = retry_res.infra_error or retry_res.build_error or "retry infrastructure error"

                    for t in failed_targets:
                        first = res.targets[t.target_id]
                        second = retry_res.targets.get(t.target_id) if (retry_res is not None and not retry_err_msg) else None
                        if second is not None:
                            def _norm_outcome(oc: TestOutcomeClass) -> str:
                                if oc is TestOutcomeClass.PASSED:
                                    return "passed"
                                if oc is TestOutcomeClass.DETERMINISTIC_FAILURE:
                                    return "failed"
                                if oc is TestOutcomeClass.TIMED_OUT:
                                    return "timed_out"
                                if oc is TestOutcomeClass.NOT_EXECUTED:
                                    return "not_executed"
                                return "unknown"

                            classified = classify_test_outcome([
                                {"outcome": _norm_outcome(first.outcome), "infra": first.outcome is TestOutcomeClass.INFRA_FAILURE},
                                {"outcome": _norm_outcome(second.outcome), "infra": second.outcome is TestOutcomeClass.INFRA_FAILURE},
                            ])
                            first.outcome = classified
                            first.attempts += 1
                            if classified is TestOutcomeClass.LIKELY_FLAKY:
                                first.failure_reason = (
                                    f"Flaky UI test (failed then passed on retry): {first.failure_reason}"
                                )
                        else:
                            first.attempts += 1
                            detail = retry_err_msg or "retry returned no target result"
                            first.failure_reason = (
                                f"{first.failure_reason} (retry failed: {detail})"
                                if first.failure_reason
                                else f"Retry failed: {detail}"
                            )
            return res

        can_parallel = allow_parallel and plan.expected_resources.estimated_parallelism >= 2
        if can_parallel and uncached_baseline_targets and candidate_targets:
            baseline_run, candidate_run = await asyncio.gather(
                _run_role("baseline", baseline_sha, uncached_baseline_targets),
                _run_role("candidate", candidate_sha, candidate_targets),
            )
        else:
            baseline_run = await _run_role("baseline", baseline_sha, uncached_baseline_targets)
            candidate_run = await _run_role("candidate", candidate_sha, candidate_targets)

        # Populate immutable baseline cache with fresh successful baseline captures
        if baseline_run.build_succeeded and not baseline_run.infra_error:
            for tid, tres in baseline_run.targets.items():
                ck = cache_keys_by_target.get(tid)
                if ck:
                    self.baseline_cache.put(ck, tres)

        # Merge cached baseline results into baseline_run
        baseline_run.cache_hits = sum(1 for r in cached_baseline_targets.values() if r.cache_hit)
        merged_base_targets = {**cached_baseline_targets, **baseline_run.targets}
        baseline_run.targets = merged_base_targets

        merged_cand_targets = {**removed_candidate_targets, **candidate_run.targets}
        candidate_run.targets = merged_cand_targets

        return baseline_run, candidate_run

    async def _dispatch_selected_provider(
        self,
        *,
        role: str,
        sha: str,
        provider: str,
        targets: list[CoverageTarget],
        scenarios_by_id: dict[str, ScenarioSpec],
        apps_by_id: dict[str, Any],
        revision: RevisionIdentity,
    ) -> RevisionRunOutput:
        """Dispatch revision execution to the selected eligible provider."""
        if provider == "local":
            if self.preview_url:
                return await run_local_playwright_origin(
                    role=role,
                    sha=sha,
                    origin=self.preview_url,
                    targets=targets,
                    scenarios_by_id=scenarios_by_id,
                    extra_masks=self.extra_masks,
                )
            return RevisionRunOutput(
                role=role,
                sha=sha,
                provider=provider,
                build_succeeded=False,
                infra_error="Local Playwright provider requires a loopback preview_url origin.",
            )

        if provider not in ("vercel_sandbox", "upstash_box"):
            return await self._default_unavailable_executor(role, sha, provider)

        if not self.github_headers:
            return RevisionRunOutput(
                role=role,
                sha=sha,
                provider=provider,
                build_succeeded=False,
                infra_error=f"Provider '{provider}' requires GitHub authentication headers to fetch source archive.",
            )

        repo_for_role = (revision.head_repo or revision.repo) if role == "candidate" else revision.repo
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                archive = await fetch_archive(client, repo_for_role, sha, self.github_headers)
        except CaptureUnavailable as exc:
            return RevisionRunOutput(
                role=role,
                sha=sha,
                provider=provider,
                build_succeeded=False,
                infra_error=str(exc),
            )
        except Exception as exc:
            return RevisionRunOutput(
                role=role,
                sha=sha,
                provider=provider,
                build_succeeded=False,
                infra_error=f"Failed to fetch source archive ({type(exc).__name__}): {exc}",
            )

        # Group targets by app so each app builds & previews in its own isolated sandbox.
        targets_by_app: dict[str, list[CoverageTarget]] = {}
        for t in targets:
            targets_by_app.setdefault(t.app_id, []).append(t)

        combined_targets: dict[str, RevisionTargetResult] = {}
        engine_bytes = Path(__file__).with_name("playwright_engine.cjs").read_bytes()

        for app_id, app_targets in targets_by_app.items():
            app = apps_by_id.get(app_id)
            project_dir = getattr(app, "project_dir", ".") if app is not None else "."
            preview_url = self.preview_url or getattr(app, "preview_url", "http://localhost:5173")
            install_cmd = self.install_command or getattr(app, "install_command", "")
            build_cmd = self.build_command or getattr(app, "build_command", "")
            preview_cmd = self.preview_command or getattr(app, "preview_command", "")

            safe_origin = preview_origin(preview_url)
            plan_payload = _build_engine_plan_payload(
                origin=safe_origin,
                targets=app_targets,
                scenarios_by_id=scenarios_by_id,
                extra_masks=self.extra_masks,
            )
            payload = {
                "source.tar.gz": archive,
                "visual-plan.json": json.dumps(plan_payload).encode("utf-8"),
                "playwright_engine.cjs": engine_bytes,
            }
            if provider == "vercel_sandbox":
                app_res = await _exec_visual_vercel(
                    role=role,
                    sha=sha,
                    project_dir=project_dir,
                    install_command=install_cmd,
                    build_command=build_cmd,
                    preview_command=preview_cmd,
                    preview_url=safe_origin,
                    payload=payload,
                )
            else:
                app_res = await _exec_visual_upstash(
                    role=role,
                    sha=sha,
                    project_dir=project_dir,
                    install_command=install_cmd,
                    build_command=build_cmd,
                    preview_command=preview_cmd,
                    preview_url=safe_origin,
                    payload=payload,
                )
            if not app_res.build_succeeded or app_res.infra_error:
                return app_res
            combined_targets.update(app_res.targets)

        return RevisionRunOutput(
            role=role,
            sha=sha,
            provider=provider,
            build_succeeded=True,
            targets=combined_targets,
        )

    async def _default_unavailable_executor(self, role: str, sha: str, provider: str) -> RevisionRunOutput:
        return RevisionRunOutput(
            role=role,
            sha=sha,
            provider=provider,
            build_succeeded=False,
            infra_error=(
                f"Sandbox executor for provider '{provider}' requires live GitHub archive + "
                "sandbox credentials (VERCEL_TOKEN / UPSTASH_BOX_API_KEY) or a local Playwright runner."
            ),
        )


def _build_engine_plan_payload(
    *,
    origin: str,
    targets: list[CoverageTarget],
    scenarios_by_id: dict[str, ScenarioSpec],
    extra_masks: list[MaskRegion] | None = None,
) -> dict[str, Any]:
    shared_masks = list(extra_masks or [])
    return {
        "origin": origin,
        "locale": "en-US",
        "timezone": "UTC",
        "targets": [
            {
                "target_id": t.target_id,
                "scenario_id": t.scenario_id,
                "route": t.route,
                "viewport": t.viewport.model_dump(mode="json"),
                "theme": t.theme,
                "browser": t.browser,
                "ready_selector": scenarios_by_id[t.scenario_id].ready_selector
                if t.scenario_id in scenarios_by_id
                else "",
                "masks": [
                    m.model_dump(mode="json")
                    for m in (
                        list(scenarios_by_id[t.scenario_id].masks if t.scenario_id in scenarios_by_id else [])
                        + shared_masks
                    )
                ],
                "expected_error_statuses": (
                    scenarios_by_id[t.scenario_id].expected_error_statuses
                    if t.scenario_id in scenarios_by_id
                    else []
                ),
                "steps": [
                    st.model_dump(mode="json")
                    for st in (scenarios_by_id[t.scenario_id].steps if t.scenario_id in scenarios_by_id else [])
                ],
            }
            for t in targets
        ],
    }


async def _exec_visual_vercel(
    *,
    role: str,
    sha: str,
    project_dir: str,
    install_command: str,
    build_command: str,
    preview_command: str,
    preview_url: str,
    payload: dict[str, bytes],
) -> RevisionRunOutput:
    from vercel import sandbox
    from vercel.api import session

    token = os.environ.get("VERCEL_TOKEN") or os.environ.get("VERCEL_API_TOKEN")
    options = []
    if token:
        team = os.environ.get("VERCEL_TEAM_ID")
        project = os.environ.get("VERCEL_PROJECT_ID")
        if not team or not project:
            return RevisionRunOutput(
                role=role,
                sha=sha,
                provider="vercel_sandbox",
                build_succeeded=False,
                infra_error="Set VERCEL_TEAM_ID and VERCEL_PROJECT_ID for Vercel access-token authentication.",
            )

        async def credentials():
            return sandbox.SandboxCredentials(token=token, team_id=team, project_id=project)

        options.append(sandbox.SandboxServiceOptions(credentials_factory=credentials))
    elif not os.environ.get("VERCEL_OIDC_TOKEN"):
        return RevisionRunOutput(
            role=role,
            sha=sha,
            provider="vercel_sandbox",
            build_succeeded=False,
            infra_error="Vercel sandbox credentials are missing.",
        )

    async with asyncio.timeout(SANDBOX_TIMEOUT_S):
        async with session(service_options=options):
            async with sandbox.create_sandbox(persistent=False, execution_time_limit=SANDBOX_TIMEOUT_S) as box:
                for name, data in payload.items():
                    await box.fs.write_bytes(name, data)
                script = build_sandbox_visual_script(
                    directory=".",
                    project_dir=project_dir,
                    install_command=install_command,
                    build_command=build_command,
                    preview_command=preview_command,
                    preview_url=preview_url,
                    vercel=True,
                )
                cmd = await box.run_command(
                    "bash",
                    ["-c", script],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if cmd.returncode not in (0, 25):
                    err = _VISUAL_STAGE_ERRORS.get(cmd.returncode, f"Vercel sandbox exited with code {cmd.returncode}.")
                    return RevisionRunOutput(
                        role=role,
                        sha=sha,
                        provider="vercel_sandbox",
                        build_succeeded=cmd.returncode not in (23, 26),
                        build_error=err if cmd.returncode in (23, 26) else "",
                        infra_error="" if cmd.returncode in (23, 26) else err,
                    )

                async def _read_file(fname: str, limit: int) -> bytes:
                    safe = Path(fname).name
                    async with box.fs.open(safe, "rb") as f:
                        return await f.read(limit)

                try:
                    raw_results = json.loads((await _read_file("visual-results.json", 2 * 1024 * 1024)).decode("utf-8"))
                except (ValueError, UnicodeDecodeError, OSError):
                    return RevisionRunOutput(
                        role=role,
                        sha=sha,
                        provider="vercel_sandbox",
                        build_succeeded=False,
                        infra_error="Playwright engine produced malformed visual-results.json.",
                    )
                if not isinstance(raw_results, dict):
                    return RevisionRunOutput(
                        role=role,
                        sha=sha,
                        provider="vercel_sandbox",
                        build_succeeded=False,
                        infra_error="Playwright engine returned non-object visual-results.json.",
                    )
                png_cache: dict[str, bytes | None] = {}
                for entry in raw_results.get("results") or []:
                    for cp in (entry.get("checkpoints") or []) if isinstance(entry, dict) else []:
                        fn = str(cp.get("file") or "") if isinstance(cp, dict) else ""
                        if fn and fn not in png_cache:
                            try:
                                png_cache[fn] = await _read_file(fn, 5 * 1024 * 1024)
                            except Exception:
                                png_cache[fn] = None
                parsed = parse_engine_results(raw_results, lambda fn: png_cache.get(fn))
                return RevisionRunOutput(role=role, sha=sha, provider="vercel_sandbox", build_succeeded=True, targets=parsed)


async def _exec_visual_upstash(
    *,
    role: str,
    sha: str,
    project_dir: str,
    install_command: str,
    build_command: str,
    preview_command: str,
    preview_url: str,
    payload: dict[str, bytes],
) -> RevisionRunOutput:
    from upstash_box import AsyncEphemeralBox

    key = os.environ.get("UPSTASH_BOX_API_KEY")
    if not key:
        return RevisionRunOutput(
            role=role,
            sha=sha,
            provider="upstash_box",
            build_succeeded=False,
            infra_error="Upstash Box credentials are missing.",
        )

    async with asyncio.timeout(SANDBOX_TIMEOUT_S):
        box = await AsyncEphemeralBox.create(api_key=key, runtime="node", ttl=SANDBOX_TIMEOUT_S)
        async with box:
            try:
                directory = box.cwd
                with TemporaryDirectory() as temp:
                    files = []
                    for name, data in payload.items():
                        p = Path(temp, name)
                        p.write_bytes(data)
                        files.append({"path": str(p), "destination": f"{directory}/{name}"})
                    await box.files.upload(files)
                script = build_sandbox_visual_script(
                    directory=directory,
                    project_dir=project_dir,
                    install_command=install_command,
                    build_command=build_command,
                    preview_command=preview_command,
                    preview_url=preview_url,
                    vercel=False,
                )
                result = await box.exec.command("bash -c " + shell_quote(script) + '; printf "%s" "$?"')
                code_str = str(result.result or "").strip()
                code = int(code_str) if code_str.isdecimal() and len(code_str) < 4 else -1
                if result.status != "completed" or code not in (0, 25):
                    err = _VISUAL_STAGE_ERRORS.get(code, f"Upstash Box command failed (status={result.status}, code={code_str}).")
                    return RevisionRunOutput(
                        role=role,
                        sha=sha,
                        provider="upstash_box",
                        build_succeeded=code not in (23, 26),
                        build_error=err if code in (23, 26) else "",
                        infra_error="" if code in (23, 26) else err,
                    )

                try:
                    raw_b64 = await box.files.read(f"{directory}/visual-results.json", encoding="base64", length=2 * 1024 * 1024)
                    raw_results = json.loads(base64.b64decode(raw_b64, validate=True).decode("utf-8"))
                except (ValueError, UnicodeDecodeError, OSError, binascii.Error):
                    return RevisionRunOutput(
                        role=role,
                        sha=sha,
                        provider="upstash_box",
                        build_succeeded=False,
                        infra_error="Playwright engine produced malformed visual-results.json.",
                    )
                if not isinstance(raw_results, dict):
                    return RevisionRunOutput(
                        role=role,
                        sha=sha,
                        provider="upstash_box",
                        build_succeeded=False,
                        infra_error="Playwright engine returned non-object visual-results.json.",
                    )
                png_cache: dict[str, bytes | None] = {}
                for entry in raw_results.get("results") or []:
                    for cp in (entry.get("checkpoints") or []) if isinstance(entry, dict) else []:
                        fn = str(cp.get("file") or "") if isinstance(cp, dict) else ""
                        safe = Path(fn).name if fn else ""
                        if fn and fn not in png_cache:
                            try:
                                b64_img = await box.files.read(f"{directory}/{safe}", encoding="base64", length=5 * 1024 * 1024)
                                png_cache[fn] = base64.b64decode(b64_img, validate=True)
                            except Exception:
                                png_cache[fn] = None
                parsed = parse_engine_results(raw_results, lambda fn: png_cache.get(fn))
                return RevisionRunOutput(role=role, sha=sha, provider="upstash_box", build_succeeded=True, targets=parsed)
            finally:
                try:
                    async with asyncio.timeout(10):
                        await box.delete()
                except Exception:
                    pass


async def _terminate_and_reap(proc: asyncio.subprocess.Process) -> None:
    """Ensure a child subprocess is terminated and reaped before cleaning up its workspace."""
    if proc.returncode is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
            return
        except (TimeoutError, asyncio.CancelledError):
            pass
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                pass


async def run_local_playwright_origin(
    *,
    role: str,
    sha: str,
    origin: str,
    targets: list[CoverageTarget],
    scenarios_by_id: dict[str, ScenarioSpec],
    extra_masks: list[MaskRegion] | None = None,
    timeout_s: int = 120,
) -> RevisionRunOutput:
    """Execute ``playwright_engine.cjs`` locally against a running loopback origin.

    Used by CI dogfooding, local developer commands, and end-to-end acceptance tests.
    Validates loopback origin strictly so it can never be abused for SSRF.
    """
    safe_origin = preview_origin(origin)
    engine_path = Path(__file__).with_name("playwright_engine.cjs")
    started = time.monotonic()

    with TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        plan_payload = _build_engine_plan_payload(
            origin=safe_origin,
            targets=targets,
            scenarios_by_id=scenarios_by_id,
            extra_masks=extra_masks,
        )
        plan_file = tmp_path / "visual-plan.json"
        plan_file.write_text(json.dumps(plan_payload), encoding="utf-8")

        try:
            proc = await asyncio.create_subprocess_exec(
                "node",
                str(engine_path),
                str(plan_file),
                str(tmp_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except (FileNotFoundError, OSError) as exc:
            return RevisionRunOutput(
                role=role,
                sha=sha,
                provider="local",
                build_succeeded=False,
                infra_error=f"Local Playwright runner unavailable (node executable error: {type(exc).__name__}).",
                duration_s=round(time.monotonic() - started, 3),
            )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            await _terminate_and_reap(proc)
            return RevisionRunOutput(
                role=role,
                sha=sha,
                provider="local",
                build_succeeded=False,
                infra_error=f"Local Playwright runner timed out after {timeout_s}s.",
                duration_s=round(time.monotonic() - started, 3),
            )
        except asyncio.CancelledError:
            await _terminate_and_reap(proc)
            raise

        results_file = tmp_path / "visual-results.json"
        if not results_file.is_file():
            err_msg = stderr.decode("utf-8", errors="replace").strip()[:400]
            return RevisionRunOutput(
                role=role,
                sha=sha,
                provider="local",
                build_succeeded=False,
                infra_error=err_msg or f"Playwright engine exited with code {proc.returncode}.",
                duration_s=round(time.monotonic() - started, 3),
            )

        try:
            raw_bytes = results_file.read_bytes()
            if len(raw_bytes) > 4 * 1024 * 1024:
                raise ValueError("visual-results.json exceeds 4 MiB limit")
            raw = json.loads(raw_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, OSError) as exc:
            return RevisionRunOutput(
                role=role,
                sha=sha,
                provider="local",
                build_succeeded=False,
                infra_error=f"Playwright engine produced malformed visual-results.json ({type(exc).__name__}).",
                duration_s=round(time.monotonic() - started, 3),
            )
        if not isinstance(raw, dict):
            return RevisionRunOutput(
                role=role,
                sha=sha,
                provider="local",
                build_succeeded=False,
                infra_error="Playwright engine returned non-object visual-results.json.",
                duration_s=round(time.monotonic() - started, 3),
            )

        def _read_png(fname: str) -> bytes | None:
            p = (tmp_path / Path(fname).name).resolve()
            if p.parent == tmp_path.resolve() and p.is_file():
                return p.read_bytes()
            return None

        parsed_targets = parse_engine_results(raw, _read_png)
        return RevisionRunOutput(
            role=role,
            sha=sha,
            provider="local",
            build_succeeded=True,
            duration_s=round(time.monotonic() - started, 3),
            targets=parsed_targets,
        )
