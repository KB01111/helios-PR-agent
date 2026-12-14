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

try:
    from design.capture import CaptureUnavailable, fetch_archive, preview_origin
    from sandboxes.safety import shell_quote
    from workflow.verification import TestOutcomeClass, classify_test_outcome
except ImportError:  # pragma: no cover - repo-root layout
    from backend.design.capture import CaptureUnavailable, fetch_archive, preview_origin  # type: ignore[no-redef]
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


def baseline_cache_key(
    *,
    repo: str,
    baseline_sha: str,
    app_dir: str,
    scenario_digest: str,
    viewport: str,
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
        viewport.strip().lower(),
        theme.strip().lower(),
        browser.strip().lower(),
        fixture_version.strip(),
        runner_version.strip(),
    ])
    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
    return f"visbasecache:{digest}"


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
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        checkpoints: list[RevisionCheckpointCapture] = []
        for cp in data.get("checkpoints") or []:
            png_b64 = cp.get("png_b64")
            png_bytes = base64.b64decode(png_b64) if isinstance(png_b64, str) and png_b64 else None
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
        return RevisionTargetResult(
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
            cache_hit=True,
        )

    def put(self, key: str, result: RevisionTargetResult, *, ttl_s: int = 7 * 24 * 3600) -> None:
        # Never cache infra failures, timeouts, or non-executed targets as valid baselines.
        if result.outcome in (
            TestOutcomeClass.INFRA_FAILURE,
            TestOutcomeClass.TIMED_OUT,
            TestOutcomeClass.NOT_EXECUTED,
            TestOutcomeClass.UNKNOWN,
        ):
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
    project = f"work/{project_dir}" if (project_dir and project_dir != ".") else "work"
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


def parse_engine_results(
    raw_json: dict[str, Any],
    read_png: Callable[[str], bytes | None],
) -> dict[str, RevisionTargetResult]:
    """Parse ``visual-results.json`` emitted by ``playwright_engine.cjs``."""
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
                    width=int(entry.get("width") or 1440),
                    height=int(entry.get("height") or 900),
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
            width=int(entry.get("width") or 1440),
            height=int(entry.get("height") or 900),
            theme=theme,
            browser=str(entry.get("browser") or "chromium"),
            outcome=outcome,
            duration_ms=int(entry.get("duration_ms") or 0),
            failure_reason=str(entry.get("failure_reason") or ""),
            checkpoints=checkpoints,
            assertions=assertions,
            browser_errors=errors,
            accessibility_violations=a11y_violations,
            accessibility_complete=bool(a11y_raw.get("scan_complete")),
            accessibility_engine=a11y_engine,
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
    ) -> None:
        self.baseline_cache = baseline_cache or BaselineCache()
        self.executor = executor
        self.max_retries = max(0, min(3, int(max_retries)))
        self.fixture_version = fixture_version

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

        # 1. Check immutable baseline cache per target
        cached_baseline_targets: dict[str, RevisionTargetResult] = {}
        uncached_baseline_targets: list[CoverageTarget] = []
        cache_keys_by_target: dict[str, str] = {}

        for target in all_targets:
            # Newly introduced routes have no baseline counterpart — never waste sandbox time or fabricate before.png.
            if target.route in plan.new_routes:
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
                viewport=target.viewport.name,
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

        candidate_targets = [t for t in all_targets if t.route not in plan.removed_routes]
        removed_candidate_targets: dict[str, RevisionTargetResult] = {}
        for target in all_targets:
            if target.route in plan.removed_routes:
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

        async def _run_role(role: str, sha: str, targets_to_run: list[CoverageTarget]) -> RevisionRunOutput:
            if not targets_to_run:
                return RevisionRunOutput(role=role, sha=sha, provider=provider, build_succeeded=True)
            started = time.monotonic()
            try:
                if self.executor is not None:
                    res = await self.executor(role, sha, targets_to_run, scenarios_by_id, plan)
                else:
                    res = await self._default_unavailable_executor(role, sha, provider)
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
            if role == "candidate" and self.max_retries > 0 and res.build_succeeded and not res.infra_error and self.executor is not None:
                failed_targets = [
                    t for t in targets_to_run
                    if t.target_id in res.targets
                    and res.targets[t.target_id].outcome in (
                        TestOutcomeClass.DETERMINISTIC_FAILURE,
                        TestOutcomeClass.TIMED_OUT,
                    )
                ]
                if failed_targets:
                    retry_res = await self.executor(role, sha, failed_targets, scenarios_by_id, plan)
                    for t in failed_targets:
                        first = res.targets[t.target_id]
                        second = retry_res.targets.get(t.target_id)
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


async def run_local_playwright_origin(
    *,
    role: str,
    sha: str,
    origin: str,
    targets: list[CoverageTarget],
    scenarios_by_id: dict[str, ScenarioSpec],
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
        plan_payload = {
            "origin": safe_origin,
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
                        for m in (scenarios_by_id[t.scenario_id].masks if t.scenario_id in scenarios_by_id else [])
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
        plan_file = tmp_path / "visual-plan.json"
        plan_file.write_text(json.dumps(plan_payload), encoding="utf-8")

        proc = await asyncio.create_subprocess_exec(
            "node",
            str(engine_path),
            str(plan_file),
            str(tmp_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            proc.kill()
            return RevisionRunOutput(
                role=role,
                sha=sha,
                provider="local",
                build_succeeded=False,
                infra_error=f"Local Playwright runner timed out after {timeout_s}s.",
                duration_s=round(time.monotonic() - started, 3),
            )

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

        raw = json.loads(results_file.read_text(encoding="utf-8"))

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
