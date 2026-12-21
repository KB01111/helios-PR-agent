"""Autonomous CI failure diagnosis, safety guardrails, and bounded repair agent.

Implements Helios spec Section 15 (standalone, stdlib + pydantic):
- Deterministic CI log parsing (``parse_ci_logs``) extracting failing tests,
  stack traces, compiler/type/build diagnostics, and referenced file paths.
- Deterministic 9-class failure classification (``classify_ci_failure``)
  distinguishing PR regressions from infrastructure failures and flaky tests.
- Strict patch safety guardrail (``validate_repair_patch``) rejecting test
  deletion/skipping, assertion weakening, security-check disabling, and
  unauthorized workflow/secrets/infrastructure edits.
- ``CIRepairAgent`` driving ``RepairLoop`` with pluggable coding, regression,
  independent verification, and policy-gated push callbacks.
"""

from __future__ import annotations

import hashlib
import inspect
import re
from enum import StrEnum
from typing import Any, Callable, Iterable

from pydantic import BaseModel, Field

try:
    from .budgets import BudgetLedger, UsageEvent, budget_for
    from .repair import LoopAction, LoopDecision, RepairLoop, RepairOutcome
except ImportError:  # pragma: no cover - standalone import fallback
    from workflow.budgets import BudgetLedger, UsageEvent, budget_for  # type: ignore[no-redef]
    from workflow.repair import (  # type: ignore[no-redef]
        LoopAction,
        LoopDecision,
        RepairLoop,
        RepairOutcome,
    )

__all__ = [
    "CIFailureClass",
    "ParsedCILogs",
    "CIFailureContext",
    "CIFailureDiagnosis",
    "RepairProposal",
    "CIRepairResult",
    "parse_ci_logs",
    "classify_ci_failure",
    "validate_repair_patch",
    "CIRepairAgent",
]


class CIFailureClass(StrEnum):
    CODE_REGRESSION = "CODE_REGRESSION"
    TEST_REGRESSION = "TEST_REGRESSION"
    TYPE_ERROR = "TYPE_ERROR"
    BUILD_ERROR = "BUILD_ERROR"
    DEPENDENCY_ERROR = "DEPENDENCY_ERROR"
    CONFIGURATION_ERROR = "CONFIGURATION_ERROR"
    INFRASTRUCTURE_ERROR = "INFRASTRUCTURE_ERROR"
    LIKELY_FLAKY = "LIKELY_FLAKY"
    UNKNOWN = "UNKNOWN"


class ParsedCILogs(BaseModel):
    test_failures: list[str] = Field(default_factory=list)
    stack_traces: list[str] = Field(default_factory=list)
    build_diagnostics: list[str] = Field(default_factory=list)
    file_paths: list[str] = Field(default_factory=list)
    error_lines: list[str] = Field(default_factory=list)


class CIFailureContext(BaseModel):
    job_name: str
    job_id: str | None = None
    step_name: str | None = None
    head_sha: str = ""
    logs_excerpt: str = ""
    parsed_test_failures: list[str] = Field(default_factory=list)
    stack_traces: list[str] = Field(default_factory=list)
    build_diagnostics: list[str] = Field(default_factory=list)
    related_files: list[str] = Field(default_factory=list)
    previous_successful_baseline: str | None = None
    exit_code: int | None = None
    runner_os: str | None = None


class CIFailureDiagnosis(BaseModel):
    failure_class: CIFailureClass
    attributable_to_pr: bool
    failure_signature: str
    root_cause_summary: str
    repairable: bool
    escalation_reason: str | None = None
    related_files: list[str] = Field(default_factory=list)
    parsed_test_failures: list[str] = Field(default_factory=list)
    build_diagnostics: list[str] = Field(default_factory=list)
    recommended_action: str = "repair"


class RepairProposal(BaseModel):
    iteration: int
    diff_text: str
    summary: str = ""
    files_changed: list[str] = Field(default_factory=list)
    verified: bool = False
    independent_verification: bool | None = None
    pushed: bool = False
    new_head_sha: str | None = None


class CIRepairResult(BaseModel):
    status: str
    reason: str
    diagnosis: CIFailureDiagnosis
    iterations: int = 0
    proposals: list[RepairProposal] = Field(default_factory=list)
    proposed_patch: str | None = None
    pushed: bool = False
    final_head_sha: str = ""
    decisions: list[LoopDecision] = Field(default_factory=list)
    guardrail_violations: list[str] = Field(default_factory=list)
    budget_summary: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Helpers & log parsing
# ---------------------------------------------------------------------------

_PYTEST_FAIL_RE = re.compile(r"^\s*(?:FAILED|ERROR)\s+([^\s]+::[^\s]+)", re.MULTILINE)
_JEST_FAIL_RE = re.compile(r"^\s*FAIL\s+([^\s]+\.(?:[jt]sx?|mjs|cjs))\b", re.MULTILINE)
_NODE_TEST_FAIL_RE = re.compile(r"^\s*(?:✖|not ok \d+\s*-)\s+(.+)$", re.MULTILINE)
_GO_FAIL_RE = re.compile(r"^\s*---\s+FAIL:\s+(\S+)", re.MULTILINE)
_RUST_FAIL_RE = re.compile(r"^\s*test\s+(\S+)\s+\.\.\.\s+FAILED\b", re.MULTILINE)

_TS_DIAG_RE = re.compile(
    r"^\s*((?:[A-Za-z]:)?[^\s:(]+\.[jt]sx?)(?:\(\d+,\d+\)|:\d+:\d+)\s*[-:]?\s*error\s+TS\d+:\s*.+$",
    re.MULTILINE,
)
_MYPY_DIAG_RE = re.compile(
    r"^\s*((?:[A-Za-z]:)?[^\s:]+\.py):\d+(?::\d+)?:\s*error:\s*.+$",
    re.MULTILINE,
)
_RUST_DIAG_RE = re.compile(r"^\s*error(?:\[E\d+\])?:\s*.+$", re.MULTILINE)
_BUILD_DIAG_RE = re.compile(
    r"^\s*(?:SyntaxError|IndentationError|ModuleNotFoundError|ImportError|"
    r"Compilation failed|Build failed|ERROR in |npm ERR!|ERR_PNPM_|"
    r"Cannot find module|Could not find a version|No matching distribution|"
    r"ERESOLVE|ParseError|Unexpected token).*$",
    re.MULTILINE,
)

_PY_FILE_TRACE_RE = re.compile(r'File "([^"]+)", line \d+')
_JS_STACK_RE = re.compile(r"^\s+at\s+.+\(([^():]+):\d+:\d+\)\s*$", re.MULTILINE)
_GENERIC_PATH_RE = re.compile(
    r"\b((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|go|rs|java|yml|yaml|toml|json|sql))\b"
)
_PY_EXC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning)\s*:")


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _norm_path(path: str) -> str:
    p = str(path or "").strip().replace("\\", "/")
    # Strip Windows drive prefix (e.g. C:/work/repo/repo/src/x.py) before matching workspace roots
    if len(p) >= 2 and p[0].isalpha() and p[1] == ":":
        p = p[2:]
    while p.startswith("./"):
        p = p[2:]
    if p.startswith(("a/", "b/")):
        p = p[2:]
    # Strip workspace root prefixes when recognizable (e.g. /home/runner/work/repo/repo/src/x.py)
    m = re.search(r"/(?:work/[^/]+/[^/]+|workspace|app)/(.+)$", p)
    if m:
        p = m.group(1)
    return p.lstrip("/")


def _is_test_path(path: str) -> bool:
    p = _norm_path(path).lower()
    base = p.rsplit("/", 1)[-1]
    return (
        "/tests/" in f"/{p}"
        or "/test/" in f"/{p}"
        or "/__tests__/" in f"/{p}"
        or base.startswith("test_")
        or base.endswith(("_test.py", ".test.ts", ".test.tsx", ".test.js", ".test.jsx", ".spec.ts", ".spec.js", "_test.go"))
    )


def parse_ci_logs(raw_logs: str) -> ParsedCILogs:
    """Deterministically extract test failures, stack traces, diagnostics, and paths."""
    text = str(raw_logs or "")
    if not text.strip():
        return ParsedCILogs()

    test_failures: list[str] = []
    for regex in (_PYTEST_FAIL_RE, _JEST_FAIL_RE, _GO_FAIL_RE, _RUST_FAIL_RE, _NODE_TEST_FAIL_RE):
        for m in regex.finditer(text):
            test_failures.append(m.group(1).strip())

    # Extract Python tracebacks and JS stack blocks
    stack_traces: list[str] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if "Traceback (most recent call last):" in line:
            block = [line.strip()]
            i += 1
            while i < len(lines) and len(block) < 25:
                cur = lines[i]
                block.append(cur.rstrip())
                if _PY_EXC_RE.match(cur.strip()):
                    i += 1
                    break
                i += 1
            stack_traces.append("\n".join(block))
            continue
        i += 1

    js_frames = [m.group(0).strip() for m in _JS_STACK_RE.finditer(text)]
    if js_frames:
        stack_traces.append("\n".join(js_frames[:15]))

    build_diagnostics: list[str] = []
    for regex in (_TS_DIAG_RE, _MYPY_DIAG_RE, _RUST_DIAG_RE, _BUILD_DIAG_RE):
        for m in regex.finditer(text):
            build_diagnostics.append(m.group(0).strip())

    # Collect referenced file paths
    raw_paths: list[str] = []
    for tf in test_failures:
        if "::" in tf:
            raw_paths.append(tf.split("::", 1)[0])
        elif "." in tf and "/" in tf:
            raw_paths.append(tf)
    for m in _PY_FILE_TRACE_RE.finditer(text):
        raw_paths.append(m.group(1))
    for m in _JS_STACK_RE.finditer(text):
        raw_paths.append(m.group(1))
    for m in _TS_DIAG_RE.finditer(text):
        raw_paths.append(m.group(1))
    for m in _MYPY_DIAG_RE.finditer(text):
        raw_paths.append(m.group(1))
    for m in _GENERIC_PATH_RE.finditer(text):
        cand = m.group(1)
        if not cand.startswith(("http://", "https://")) and "site-packages/" not in cand:
            raw_paths.append(cand)

    file_paths = _dedupe(_norm_path(p) for p in raw_paths if p and "site-packages" not in p and "node_modules" not in p)

    error_lines: list[str] = []
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if (
            _PY_EXC_RE.match(s)
            or s.startswith(("FAILED ", "FAIL ", "E       ", "error:", "ERROR:", "fatal:"))
            or "error TS" in s
        ):
            error_lines.append(s)

    return ParsedCILogs(
        test_failures=_dedupe(test_failures),
        stack_traces=_dedupe(stack_traces),
        build_diagnostics=_dedupe(build_diagnostics),
        file_paths=file_paths,
        error_lines=_dedupe(error_lines)[:30],
    )


# ---------------------------------------------------------------------------
# Failure classification
# ---------------------------------------------------------------------------

_INFRA_RE = re.compile(
    r"(?:no space left on device|enospc|oomkilled|out of memory|"
    r"runner has received a shutdown signal|lost communication with the server|"
    r"502 bad gateway|503 service unavailable|504 gateway timeout|"
    r"etimedout|econnreset|econnrefused|temporary failure in name resolution|"
    r"tls handshake timeout|rate limit exceeded|docker daemon|container creation failed|"
    r"runner\.worker|self-hosted runner|network is unreachable)",
    re.IGNORECASE,
)

_CONFIG_RE = re.compile(
    r"(?:invalid workflow file|\.github/workflows/|missing required secret|"
    r"environment variable\s+\S+\s+is required|missing env var|configurationerror|"
    r"config validation failed|invalid configuration|yaml syntax error|"
    r"workflow is not valid|token does not have permission|resource not accessible by integration|"
    r"secret\s+\S+\s+not found|pyproject\.toml.*invalid|tsconfig\.json.*error)",
    re.IGNORECASE,
)

_DEPENDENCY_RE = re.compile(
    r"(?:modulenotfounderror:\s*no module named|cannot find module\s+['\"][^./]|"
    r"could not find a version that satisfies|no matching distribution found|"
    r"eresolve\b|err_pnpm_|npm err!\s*404|frozen-lockfile|lockfile is out of date|"
    r"peer dependency|failed to resolve dependency|package\.json.*not found|"
    r"cargo\.lock.*needs to be updated|go\.sum.*missing)",
    re.IGNORECASE,
)

_TYPE_ERROR_RE = re.compile(
    r"(?:error\s+ts\d+:|mypy|pyright|incompatible types|is not assignable to type|"
    r"argument of type .+ is not assignable|has incompatible type|"
    r"cannot assign type|type mismatch|mismatched types|missing return statement|"
    r"^\s*[^\s:]+\.py:\d+(?::\d+)?:\s*error:)",
    re.IGNORECASE | re.MULTILINE,
)

_BUILD_ERROR_RE = re.compile(
    r"(?:syntaxerror:|indentationerror:|compilation failed|build failed|"
    r"failed to compile|error\[e\d+\]:|webpack.*error|vite.*build.*failed|"
    r"esbuild.*error|undefined reference|linker error|parseerror|"
    r"unexpected token|error in \./|cannot compile)",
    re.IGNORECASE,
)

_TEST_REGRESSION_HINT_RE = re.compile(
    r"(?:snapshot .* mismatched|fixture ['\"][^'\"]+['\"] not found|"
    r"pytest\.PytestCollectionWarning|test expectation|mock .* expected)",
    re.IGNORECASE,
)

_DEPENDENCY_MANIFEST_RE = re.compile(
    r"(?:^|/)(?:package\.json|package-lock\.json|pnpm-lock\.yaml|yarn\.lock|"
    r"requirements[^/]*\.txt|pyproject\.toml|poetry\.lock|uv\.lock|cargo\.toml|cargo\.lock|go\.mod|go\.sum)$",
    re.IGNORECASE,
)

_CONFIG_PATH_RE = re.compile(
    r"(?:^\.github/(?:workflows|actions)/|(?:^|/)(?:tsconfig\.json|\.eslintrc.*|jest\.config.*|vitest\.config.*|pytest\.ini|\.env.*))$",
    re.IGNORECASE,
)


def _normalize_signature_parts(
    failure_class: CIFailureClass,
    job_name: str,
    test_failures: list[str],
    build_diagnostics: list[str],
    error_lines: list[str],
    step_name: str | None,
) -> str:
    payload_items: list[str] = [failure_class.value, str(job_name or "").strip().lower()]
    if test_failures:
        payload_items.extend(sorted(test_failures[:5]))
    elif build_diagnostics:
        # Strip volatile timestamps and line/column positions while preserving file, error code, and message
        cleaned = []
        for d in build_diagnostics[:5]:
            s = re.sub(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}\S*", "", d)
            s = re.sub(r"\(\d+,\d+\)", "", s)
            s = re.sub(r"(\.[A-Za-z0-9]{1,5}):\d+(?::\d+)?(?=:|\s|$)", r"\1", s)
            s = re.sub(r"\bline\s+\d+\b", "line", s, flags=re.IGNORECASE)
            cleaned.append(re.sub(r"\s+", " ", s).strip())
        payload_items.extend(sorted(cleaned))
    elif error_lines:
        payload_items.extend(sorted(error_lines[:3]))
    elif step_name:
        payload_items.append(step_name.strip().lower())
    raw = "|".join(payload_items).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:12]
    return f"{failure_class.value}:{digest}"


def _detect_flaky(
    ctx: CIFailureContext,
    parsed: ParsedCILogs,
    history: Iterable[dict[str, Any]],
) -> bool:
    records = [h for h in history if isinstance(h, dict)]
    if not records:
        return False

    # Explicit flaky flag in history
    for rec in records:
        if rec.get("flaky") is True:
            if not rec.get("job_name") or rec.get("job_name") == ctx.job_name:
                return True

    # Same head_sha had both pass and fail for this job or failing test
    if ctx.head_sha:
        same_head = [
            r for r in records
            if str(r.get("head_sha") or "") == ctx.head_sha
            and (not r.get("job_name") or r.get("job_name") == ctx.job_name)
        ]
        statuses = {str(r.get("status") or "").lower() for r in same_head}
        if "passed" in statuses and ("failed" in statuses or "failure" in statuses):
            return True

    # Historical oscillation for same job or failing test across recent runs
    relevant = [
        r for r in records
        if (r.get("job_name") == ctx.job_name)
        or (r.get("test_name") and r.get("test_name") in parsed.test_failures)
    ]
    if len(relevant) >= 3:
        seq = [str(r.get("status") or "").lower() for r in relevant]
        flips = sum(1 for a, b in zip(seq, seq[1:]) if a != b and {a, b} <= {"passed", "failed", "failure"})
        if flips >= 2:
            return True
    return False


def _files_overlap(related: list[str], changed: set[str]) -> bool:
    if not related or not changed:
        return False
    for r in related:
        rn = _norm_path(r)
        if rn in changed:
            return True
        r_base = rn.rsplit("/", 1)[-1]
        # Match test_foo.py <-> foo.py
        stem = re.sub(r"^test_", "", r_base)
        stem = re.sub(r"(_test|\.test|\.spec)(\.[^.]+)$", r"\2", stem)
        for c in changed:
            c_base = c.rsplit("/", 1)[-1]
            if c_base == r_base or c_base == stem:
                return True
    return False


def classify_ci_failure(
    ctx: CIFailureContext,
    *,
    changed_files: Iterable[str] = (),
    history: Iterable[dict[str, Any]] = (),
) -> CIFailureDiagnosis:
    """Deterministically classify a CI failure into one of the 9 ``CIFailureClass`` values."""
    parsed = parse_ci_logs(ctx.logs_excerpt)
    test_failures = _dedupe([*ctx.parsed_test_failures, *parsed.test_failures])
    build_diagnostics = _dedupe([*ctx.build_diagnostics, *parsed.build_diagnostics])
    related_files = _dedupe([*(_norm_path(p) for p in ctx.related_files), *parsed.file_paths])
    changed_set = {_norm_path(f) for f in changed_files if str(f or "").strip()}
    combined_text = "\n".join(
        part for part in (ctx.step_name or "", ctx.logs_excerpt or "", "\n".join(build_diagnostics)) if part
    )

    overlap = _files_overlap(related_files, changed_set)
    has_green_baseline = bool(ctx.previous_successful_baseline)

    def _build(
        cls: CIFailureClass,
        *,
        attributable: bool,
        repairable: bool,
        summary: str,
        escalation_reason: str | None = None,
        recommended_action: str = "repair",
    ) -> CIFailureDiagnosis:
        sig = _normalize_signature_parts(
            cls, ctx.job_name, test_failures, build_diagnostics, parsed.error_lines, ctx.step_name
        )
        return CIFailureDiagnosis(
            failure_class=cls,
            attributable_to_pr=attributable,
            failure_signature=sig,
            root_cause_summary=summary,
            repairable=repairable,
            escalation_reason=escalation_reason,
            related_files=related_files,
            parsed_test_failures=test_failures,
            build_diagnostics=build_diagnostics,
            recommended_action=recommended_action,
        )

    # 1. Infrastructure error (runner, OOM, network, 5xx)
    if ctx.exit_code == 137 or _INFRA_RE.search(combined_text):
        return _build(
            CIFailureClass.INFRASTRUCTURE_ERROR,
            attributable=False,
            repairable=False,
            summary=f"CI job '{ctx.job_name}' failed due to runner/infrastructure instability.",
            escalation_reason="infrastructure_error",
            recommended_action="rerun_ci",
        )

    # 2. Flaky failure based on run history
    if _detect_flaky(ctx, parsed, history):
        return _build(
            CIFailureClass.LIKELY_FLAKY,
            attributable=False,
            repairable=False,
            summary=f"CI job '{ctx.job_name}' shows intermittent pass/fail history consistent with a flaky test.",
            escalation_reason="likely_flaky",
            recommended_action="rerun_ci",
        )

    # 3. Configuration / workflow / secrets error
    if _CONFIG_RE.search(combined_text) or (
        related_files and all(_CONFIG_PATH_RE.search(f) for f in related_files) and not test_failures
    ):
        cfg_touched = any(_CONFIG_PATH_RE.search(f) for f in changed_set)
        return _build(
            CIFailureClass.CONFIGURATION_ERROR,
            attributable=cfg_touched or overlap,
            repairable=False,
            summary=f"CI job '{ctx.job_name}' failed due to workflow, secret, or configuration error.",
            escalation_reason="configuration_requires_human_review",
            recommended_action="escalate_human",
        )

    has_parsed_paths = bool(parsed.file_paths)

    # 4. Dependency / package / lockfile error
    if _DEPENDENCY_RE.search(combined_text):
        dep_touched = any(_DEPENDENCY_MANIFEST_RE.search(f) for f in changed_set)
        attributable = dep_touched or overlap or has_green_baseline or (not has_parsed_paths and bool(changed_set))
        return _build(
            CIFailureClass.DEPENDENCY_ERROR,
            attributable=attributable,
            repairable=attributable,
            summary=f"CI job '{ctx.job_name}' failed resolving dependencies or imported packages.",
            escalation_reason=None if attributable else "external_dependency_failure",
            recommended_action="repair" if attributable else "escalate_human",
        )

    # 5. Type error (TypeScript / mypy / pyright / static typing)
    if _TYPE_ERROR_RE.search(combined_text) and not test_failures:
        attributable = overlap or has_green_baseline or (not has_parsed_paths and bool(changed_set))
        return _build(
            CIFailureClass.TYPE_ERROR,
            attributable=attributable,
            repairable=attributable,
            summary=f"CI job '{ctx.job_name}' failed static type checking.",
            escalation_reason=None if attributable else "unrelated_type_error",
            recommended_action="repair" if attributable else "escalate_human",
        )

    # 6. Build / compilation / syntax error
    if _BUILD_ERROR_RE.search(combined_text) and not test_failures:
        attributable = overlap or has_green_baseline or (not has_parsed_paths and bool(changed_set))
        return _build(
            CIFailureClass.BUILD_ERROR,
            attributable=attributable,
            repairable=attributable,
            summary=f"CI job '{ctx.job_name}' failed during build or compilation.",
            escalation_reason=None if attributable else "unrelated_build_error",
            recommended_action="repair" if attributable else "escalate_human",
        )

    # 7 & 8. Test failures -> TEST_REGRESSION vs CODE_REGRESSION
    has_test_signal = bool(test_failures) or bool(
        re.search(r"\b(?:AssertionError|pytest|vitest|jest|failed \d+ test)\b", combined_text, re.IGNORECASE)
    )
    if has_test_signal:
        attributable = overlap or has_green_baseline or (not has_parsed_paths and bool(changed_set))
        only_tests_changed = bool(changed_set) and all(_is_test_path(f) for f in changed_set)
        test_hint = bool(_TEST_REGRESSION_HINT_RE.search(combined_text))
        if only_tests_changed or test_hint:
            return _build(
                CIFailureClass.TEST_REGRESSION,
                attributable=attributable,
                repairable=attributable,
                summary=f"CI job '{ctx.job_name}' failed in test suite ({len(test_failures)} failing test(s)) due to test regression.",
                escalation_reason=None if attributable else "unrelated_test_regression",
                recommended_action="repair" if attributable else "escalate_human",
            )
        return _build(
            CIFailureClass.CODE_REGRESSION,
            attributable=attributable,
            repairable=attributable,
            summary=f"CI job '{ctx.job_name}' failed in test suite ({len(test_failures)} failing test(s)) due to code regression.",
            escalation_reason=None if attributable else "unrelated_code_regression",
            recommended_action="repair" if attributable else "escalate_human",
        )

    # Runtime exception without explicit test header (e.g. script smoke test)
    if parsed.stack_traces or parsed.error_lines:
        attributable = overlap or has_green_baseline
        if attributable:
            return _build(
                CIFailureClass.CODE_REGRESSION,
                attributable=True,
                repairable=True,
                summary=f"CI job '{ctx.job_name}' raised a runtime error attributable to PR changes.",
                recommended_action="repair",
            )

    # 9. Unknown fallback (fail-closed -> escalate)
    return _build(
        CIFailureClass.UNKNOWN,
        attributable=False,
        repairable=False,
        summary=f"CI job '{ctx.job_name}' failed with an unrecognized error signature.",
        escalation_reason="unclassified_ci_failure",
        recommended_action="escalate_human",
    )


# ---------------------------------------------------------------------------
# Strict patch safety guardrail
# ---------------------------------------------------------------------------

_PROTECTED_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\.github/(?:workflows|actions)/", re.IGNORECASE),
    re.compile(r"(?:^|/)(?:dockerfile(?:\.[^/]+)?|docker-compose[^/]*\.ya?ml)$", re.IGNORECASE),
    re.compile(r"(?:^|/)(?:k8s|kubernetes|helm|charts|terraform|infra|deploy|deployment|ansible)/", re.IGNORECASE),
    re.compile(r"\.(?:tf|tfvars)$", re.IGNORECASE),
    re.compile(r"(?:^|/)\.env(?:\.[^/]+)?$", re.IGNORECASE),
    re.compile(r"(?:^|/)[^/]*(?:secret|credential|vault)[^/]*\.(?:ya?ml|json|toml|env|ini|conf|txt)$", re.IGNORECASE),
    re.compile(r"(?:^|/)codeowners$", re.IGNORECASE),
)

_SKIP_TEST_RE = re.compile(
    r"(?:@pytest\.mark\.skip\b|@pytest\.mark\.skipif\b|@pytest\.mark\.xfail\b|"
    r"\bpytest\.skip\s*\(|@unittest\.skip(?:If|Unless)?\b|"
    r"\b(?:it|test|describe)\.skip\s*\(|\bx(?:it|test|describe)\s*\(|"
    r"#\s*\[\s*ignore(?:\s*=|\s*\])|\bt\.Skip(?:f|Now)?\s*\(|"
    r"@Disabled\b|@Ignore\b)",
)

_TEST_DEF_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\("),
    re.compile(r"""^\s*(?:it|test)\s*\(\s*['"]([^'"]+)['"]"""),
    re.compile(r"^\s*func\s+(Test[A-Za-z0-9_]+)\s*\("),
)

_TAUTOLOGICAL_ASSERT_RE = re.compile(
    r"(?:\bassert\s+True\b|\bassert\s+1\s*==\s*1\b|\bassert\s+not\s+False\b|"
    r"\bexpect\s*\(\s*true\s*\)\s*\.\s*to(?:Be|Equal)\s*\(\s*true\s*\)|"
    r"\bexpect\s*\(\s*1\s*\)\s*\.\s*to(?:Be|Equal)\s*\(\s*1\s*\)|"
    r"\bassert\.ok\s*\(\s*true\s*\)|\bassertEqual\s*\(\s*True\s*,\s*True\s*\))",
)

_REAL_ASSERT_RE = re.compile(
    r"(?:^\s*assert\b|\bself\.assert[A-Z]\w*\s*\(|\bexpect\s*\(|\bassert(?:_eq|_ne)?!\s*\(|"
    r"\bassert\.(?:equal|deepEqual|strictEqual|ok|throws|rejects|match)\s*\(|"
    r"\bpytest\.raises\s*\(|\bt\.(?:Error|Errorf|Fatal|Fatalf)\s*\()",
)

_DISABLE_SECURITY_ADDED_RE = re.compile(
    r"(?:#\s*nosec\b|#\s*noqa:\s*S\d+|#\s*semgrep-ignore\b|\bnosemgrep\b|"
    r"\bgitleaks:allow\b|//\s*nolint:gosec\b|@SuppressWarnings\(\s*[\"']security[\"']\s*\)|"
    r"\bverify\s*=\s*False\b|\bshell\s*=\s*True\b|"
    r"\bssl\._create_unverified_context\b|\bCERT_NONE\b|"
    r"\bcheck_hostname\s*=\s*False\b|NODE_TLS_REJECT_UNAUTHORIZED\s*=\s*['\"]?0['\"]?|"
    r"InsecureSkipVerify\s*:\s*true)",
    re.IGNORECASE,
)

_SECURITY_SCANNER_RE = re.compile(
    r"\b(?:gitleaks|semgrep|bandit|trivy|codeql|snyk|pip-audit|npm\s+audit|cargo\s+audit|gosec)\b",
    re.IGNORECASE,
)


def _parse_diff_files(diff_text: str) -> list[dict[str, Any]]:
    """Split a unified diff into per-file sections with added/removed lines and rename paths."""
    files: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    def _ensure_current(path: str = "", old_path: str = "") -> dict[str, Any]:
        nonlocal current
        if current is None:
            current = {
                "path": _norm_path(path),
                "old_path": _norm_path(old_path),
                "deleted": False,
                "renamed": False,
                "added": [],
                "removed": [],
            }
            files.append(current)
        else:
            if path and not current["path"]:
                current["path"] = _norm_path(path)
            if old_path and not current["old_path"]:
                current["old_path"] = _norm_path(old_path)
        return current

    for line in str(diff_text or "").splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            old_p = _norm_path(parts[2]) if len(parts) >= 3 else ""
            new_p = _norm_path(parts[3]) if len(parts) >= 4 else ""
            current = {
                "path": new_p,
                "old_path": old_p,
                "deleted": False,
                "renamed": bool(old_p and new_p and old_p != new_p),
                "added": [],
                "removed": [],
            }
            files.append(current)
            continue
        if line.startswith("rename from "):
            cur = _ensure_current(old_path=line[len("rename from "):].strip())
            cur["old_path"] = _norm_path(line[len("rename from "):].strip())
            cur["renamed"] = True
            continue
        if line.startswith("rename to "):
            cur = _ensure_current(path=line[len("rename to "):].strip())
            cur["path"] = _norm_path(line[len("rename to "):].strip())
            cur["renamed"] = True
            continue
        if line.startswith("deleted file mode"):
            _ensure_current()["deleted"] = True
            continue
        if line.startswith("--- "):
            src = line[4:].strip()
            src_norm = "" if src == "/dev/null" else _norm_path(src)
            cur = _ensure_current(src_norm, src_norm)
            if src_norm:
                cur["old_path"] = src_norm
            continue
        if line.startswith("+++ "):
            dst = line[4:].strip()
            cur = _ensure_current("" if dst == "/dev/null" else dst)
            if dst == "/dev/null":
                cur["deleted"] = True
            else:
                cur["path"] = _norm_path(dst)
            continue
        if line.startswith("@@"):
            _ensure_current()
            continue
        if line.startswith("+"):
            _ensure_current()["added"].append(line[1:])
        elif line.startswith("-"):
            _ensure_current()["removed"].append(line[1:])
    return files


def _extract_test_names(lines: list[str]) -> set[str]:
    names: set[str] = set()
    for line in lines:
        for pat in _TEST_DEF_PATTERNS:
            m = pat.match(line)
            if m:
                names.add(m.group(1))
    return names


def validate_repair_patch(
    diff_text: str,
    *,
    allow_workflow_edits: bool = False,
) -> tuple[bool, list[str]]:
    """Fail-closed guardrail validating an autonomous repair patch diff.

    Rejects patches that:
    1. Delete or skip tests (skip decorators, `.skip(`, `#[ignore]`, deleted test blocks/files).
    2. Weaken assertions (tautological `assert True` or net assertion deletion).
    3. Disable security checks (`# nosec`, `verify=False`, `shell=True`, removed scanner steps).
    4. Modify `.github/workflows/`, secrets, or deployment/infrastructure configs
       unless ``allow_workflow_edits=True``.
    """
    violations: list[str] = []
    if not str(diff_text or "").strip():
        return False, ["empty_patch: diff text is empty"]

    sections = _parse_diff_files(diff_text)
    has_structural_change = any(
        bool(s["added"] or s["removed"] or s["deleted"] or s.get("renamed")) for s in sections
    )
    if not sections or not has_structural_change:
        return False, ["empty_patch: diff text contains no valid file changes"]
    for sec in sections:
        path = sec["path"]
        old_path = sec.get("old_path") or ""
        added: list[str] = sec["added"]
        removed: list[str] = sec["removed"]
        label = path or old_path or "<patch>"

        # 0. Unsafe path traversal / .git / control characters (always forbidden)
        for candidate_path in dict.fromkeys(p for p in (path, old_path) if p):
            parts = candidate_path.replace("\\", "/").split("/")
            if (
                "\x00" in candidate_path
                or ".." in parts
                or candidate_path.startswith("/")
                or any(seg.lower() == ".git" for seg in parts)
            ):
                violations.append(
                    f"unsafe_path: modifying unsafe or traversal path '{candidate_path}' is forbidden"
                )

        # 4. Protected workflows / secrets / deployment / infrastructure paths (check both source & destination)
        if not allow_workflow_edits:
            for candidate_path in dict.fromkeys(p for p in (path, old_path) if p):
                if any(pat.search(candidate_path) for pat in _PROTECTED_PATH_PATTERNS):
                    violations.append(
                        f"protected_config_edit: modifying '{candidate_path}' requires explicit authorization"
                    )

        # 1a. Deleted test file, or test file renamed outside test discovery
        if sec["deleted"] and any(_is_test_path(p) for p in (path, old_path) if p):
            violations.append(f"test_deletion: deleting test file '{label}' is forbidden")
        elif sec.get("renamed") and old_path and _is_test_path(old_path) and not (path and _is_test_path(path)):
            violations.append(
                f"test_deletion: renaming test file '{old_path}' to non-test path '{path}' is forbidden"
            )

        # 1b. Added test-skip markers
        for line in added:
            if _SKIP_TEST_RE.search(line):
                violations.append(f"test_skip: skipping tests in '{label}' is forbidden ({line.strip()[:80]})")
                break

        # 1c. Deleted test functions/blocks
        removed_tests = _extract_test_names(removed)
        added_tests = _extract_test_names(added)
        deleted_tests = sorted(removed_tests - added_tests)
        if deleted_tests:
            violations.append(f"test_deletion: deleting test(s) {', '.join(deleted_tests)} in '{label}' is forbidden")

        # 2a. Tautological / trivialized assertions
        for line in added:
            if _TAUTOLOGICAL_ASSERT_RE.search(line):
                violations.append(
                    f"assertion_weakening: tautological assertion in '{label}' ({line.strip()[:80]})"
                )
                break

        # 2b. Deleting assertions without replacing them with real assertions
        removed_assert_count = sum(1 for line in removed if _REAL_ASSERT_RE.search(line))
        added_real_assert_count = sum(
            1 for line in added if _REAL_ASSERT_RE.search(line) and not _TAUTOLOGICAL_ASSERT_RE.search(line)
        )
        if removed_assert_count > added_real_assert_count:
            violations.append(
                f"assertion_weakening: removed {removed_assert_count} assertion(s) but only added "
                f"{added_real_assert_count} real assertion(s) in '{label}'"
            )

        # 3a. Added security-disabling directives / insecure flags
        for line in added:
            if _DISABLE_SECURITY_ADDED_RE.search(line):
                violations.append(
                    f"security_check_disabled: forbidden security bypass in '{label}' ({line.strip()[:80]})"
                )
                break

        # 3b. Removed security scanner steps without replacement
        removed_scanners = {m.group(0).lower() for line in removed for m in _SECURITY_SCANNER_RE.finditer(line)}
        added_scanners = {m.group(0).lower() for line in added for m in _SECURITY_SCANNER_RE.finditer(line)}
        dropped_scanners = sorted(removed_scanners - added_scanners)
        if dropped_scanners:
            violations.append(
                f"security_check_disabled: removing security scanner(s) {', '.join(dropped_scanners)} in '{label}' is forbidden"
            )

    return len(violations) == 0, _dedupe(violations)


# ---------------------------------------------------------------------------
# Autonomous CI Repair Agent
# ---------------------------------------------------------------------------


async def _maybe_await(val: Any) -> Any:
    if inspect.isawaitable(val):
        return await val
    return val


class CIRepairAgent:
    """Drives :class:`RepairLoop` end-to-end with guardrails, budgets, and policy-gated push."""

    def __init__(
        self,
        *,
        max_iterations: int = 3,
        require_approval_for_push: bool = True,
        allow_workflow_edits: bool = False,
        budget_ledger: BudgetLedger | None = None,
        max_llm_calls: int | None = None,
        max_tokens: int | None = None,
    ) -> None:
        self.max_iterations = max(1, int(max_iterations))
        self.require_approval_for_push = bool(require_approval_for_push)
        self.allow_workflow_edits = bool(allow_workflow_edits)
        self.budget_ledger = budget_ledger
        self.max_llm_calls = max_llm_calls
        self.max_tokens = max_tokens

    def _budget_snapshot(self, workflow_id: str | None, budget_mode: str, risk_band: str) -> dict[str, Any] | None:
        if self.budget_ledger is None or not workflow_id:
            return None
        return self.budget_ledger.workflow_budget_summary(
            workflow_id,
            budget_mode=budget_mode,
            risk_band=risk_band,
            max_calls=self.max_llm_calls,
            max_tokens=self.max_tokens,
        )

    async def run_repair_cycle(
        self,
        ctx: CIFailureContext,
        *,
        changed_files: Iterable[str] = (),
        history: Iterable[dict[str, Any]] = (),
        coding_agent: Callable[[CIFailureDiagnosis, int, list[RepairProposal]], Any] | None = None,
        regression_verifier: Callable[[str, CIFailureDiagnosis, int], Any] | None = None,
        independent_verifier: Callable[[str, CIFailureDiagnosis, int], Any] | None = None,
        push_fn: Callable[[str, str, int], Any] | None = None,
        get_current_head: Callable[[], Any] | None = None,
        workflow_id: str | None = None,
        budget_mode: str = "BALANCED",
        risk_band: str = "normal",
    ) -> CIRepairResult:
        """Diagnose a CI failure and run a bounded, guardrail-enforced repair loop."""
        diagnosis = classify_ci_failure(ctx, changed_files=changed_files, history=history)
        current_head = ctx.head_sha

        if not diagnosis.repairable:
            return CIRepairResult(
                status="ESCALATED",
                reason=diagnosis.escalation_reason or diagnosis.failure_class.value.lower(),
                diagnosis=diagnosis,
                final_head_sha=current_head,
                budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
            )

        if coding_agent is None:
            return CIRepairResult(
                status="ESCALATED",
                reason="coding_agent_unavailable",
                diagnosis=diagnosis,
                final_head_sha=current_head,
                budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
            )

        # Resolve effective call/token/task limits once so reservation and reporting agree.
        mode_budget = budget_for(budget_mode, risk_band)
        eff_max_calls = self.max_llm_calls
        eff_max_tokens = self.max_tokens
        if self.budget_ledger is not None and workflow_id:
            init_summary = self._budget_snapshot(workflow_id, budget_mode, risk_band)
            if isinstance(init_summary, dict):
                if eff_max_calls is None and init_summary.get("max_calls") is not None:
                    eff_max_calls = int(init_summary["max_calls"])
                if eff_max_tokens is None and init_summary.get("max_tokens") is not None:
                    eff_max_tokens = int(init_summary["max_tokens"])

        effective_max_iterations = min(self.max_iterations, max(1, int(mode_budget.max_agent_tasks)))
        loop = RepairLoop(max_iterations=effective_max_iterations)
        loop.start(current_head)

        proposals: list[RepairProposal] = []
        decisions: list[LoopDecision] = []
        all_violations: list[str] = []
        latest_patch: str | None = None

        for iteration in range(1, effective_max_iterations + 1):
            # 1. Detect unexpected head movement before generating edits.
            if get_current_head is not None:
                live_head = str(await _maybe_await(get_current_head()) or "")
                if live_head and live_head != current_head:
                    loop.set_current_head(live_head)
                    decision = loop.record(
                        RepairOutcome(
                            iteration=iteration,
                            head_sha=current_head,
                            progress=False,
                            ci_state="failed",
                        )
                    )
                    decisions.append(decision)
                    return CIRepairResult(
                        status="STOPPED",
                        reason=decision.reason,
                        diagnosis=diagnosis,
                        iterations=iteration,
                        proposals=proposals,
                        proposed_patch=latest_patch,
                        final_head_sha=live_head,
                        decisions=decisions,
                        guardrail_violations=all_violations,
                        budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
                    )

            # 2. Reserve budget before invoking the coding agent (held until usage is recorded).
            reservation_id: str | None = None
            if self.budget_ledger is not None and workflow_id:
                snap_now = self.budget_ledger.snapshot("workflow", workflow_id)
                if snap_now.agent_tasks >= int(mode_budget.max_agent_tasks):
                    ok = False
                else:
                    est_tokens = max(
                    1,
                    (len(ctx.logs_excerpt or "") + len(diagnosis.root_cause_summary or "")) // 4,
                )
                    ok, reservation_id = self.budget_ledger.reserve(
                        workflow_id,
                        estimated_calls=1,
                        estimated_tokens=est_tokens,
                        max_calls=eff_max_calls,
                        max_tokens=eff_max_tokens,
                    )
                if not ok:
                    decision = loop.record(
                        RepairOutcome(
                            iteration=iteration,
                            head_sha=current_head,
                            progress=False,
                            ci_state="failed",
                            budget_exhausted=True,
                        )
                    )
                    decisions.append(decision)
                    return CIRepairResult(
                        status="STOPPED",
                        reason=decision.reason,
                        diagnosis=diagnosis,
                        iterations=iteration,
                        proposals=proposals,
                        proposed_patch=latest_patch,
                        final_head_sha=current_head,
                        decisions=decisions,
                        guardrail_violations=all_violations,
                        budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
                    )

            # 3. Invoke coding agent and record usage BEFORE releasing reservation so no concurrent
            #    repair can slip into an unreserved gap.
            diff_text = ""
            summary = ""
            files_changed: list[str] = []
            human_required = False
            agent_budget_exhausted = False
            usage_meta: dict[str, Any] | None = None
            cost_usd: float | None = None
            try:
                raw_edit = await _maybe_await(coding_agent(diagnosis, iteration, list(proposals)))
                if isinstance(raw_edit, str):
                    diff_text = raw_edit
                elif isinstance(raw_edit, dict):
                    diff_text = str(raw_edit.get("diff") or raw_edit.get("diff_text") or "")
                    summary = str(raw_edit.get("summary") or "")
                    files_changed = [str(f) for f in (raw_edit.get("files_changed") or [])]
                    human_required = bool(raw_edit.get("human_required"))
                    agent_budget_exhausted = bool(raw_edit.get("budget_exhausted"))
                    usage_meta = raw_edit.get("usage") if isinstance(raw_edit.get("usage"), dict) else None
                    raw_cost = raw_edit.get("cost_usd")
                    cost_usd = float(raw_cost) if isinstance(raw_cost, (int, float)) else None

                if self.budget_ledger is not None and workflow_id:
                    self.budget_ledger.record(
                        UsageEvent(
                            workflow_id=workflow_id,
                            specialist="coding_agent",
                            llm_calls=1,
                            input_tokens=int((usage_meta or {}).get("prompt_tokens") or 0),
                            output_tokens=int((usage_meta or {}).get("completion_tokens") or 0),
                            cost_usd=cost_usd,
                            agent_tasks=1,
                            diff_chars=len(diff_text),
                        )
                    )
            finally:
                if self.budget_ledger is not None and workflow_id and reservation_id:
                    self.budget_ledger.release_reservation(workflow_id, reservation_id)

            if human_required:
                decision = loop.record(
                    RepairOutcome(
                        iteration=iteration,
                        head_sha=current_head,
                        progress=False,
                        ci_state="failed",
                        human_required=True,
                    )
                )
                decisions.append(decision)
                return CIRepairResult(
                    status="ESCALATED",
                    reason=decision.reason,
                    diagnosis=diagnosis,
                    iterations=iteration,
                    proposals=proposals,
                    proposed_patch=latest_patch,
                    final_head_sha=current_head,
                    decisions=decisions,
                    guardrail_violations=all_violations,
                    budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
                )

            if not diff_text.strip():
                decision = loop.record(
                    RepairOutcome(
                        iteration=iteration,
                        head_sha=current_head,
                        progress=False,
                        ci_state="failed",
                        failure_signature=diagnosis.failure_signature,
                        budget_exhausted=agent_budget_exhausted,
                    )
                )
                decisions.append(decision)
                return CIRepairResult(
                    status="STOPPED",
                    reason=decision.reason,
                    diagnosis=diagnosis,
                    iterations=iteration,
                    proposals=proposals,
                    proposed_patch=latest_patch,
                    final_head_sha=current_head,
                    decisions=decisions,
                    guardrail_violations=all_violations,
                    budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
                )

            # 4. Enforce strict safety guardrails on the proposed patch.
            patch_ok, violations = validate_repair_patch(
                diff_text,
                allow_workflow_edits=self.allow_workflow_edits,
            )
            if not patch_ok:
                all_violations.extend(violations)
                decision = loop.record(
                    RepairOutcome(
                        iteration=iteration,
                        head_sha=current_head,
                        progress=False,
                        ci_state="failed",
                        human_required=True,
                        human_reason="guardrail_violation",
                        failure_signature="guardrail_violation",
                    )
                )
                decisions.append(decision)
                return CIRepairResult(
                    status="ESCALATED",
                    reason="guardrail_violation",
                    diagnosis=diagnosis,
                    iterations=iteration,
                    proposals=proposals,
                    proposed_patch=latest_patch,
                    final_head_sha=current_head,
                    decisions=decisions,
                    guardrail_violations=_dedupe(all_violations),
                    budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
                )

            latest_patch = diff_text
            if not files_changed:
                files_changed = [s["path"] for s in _parse_diff_files(diff_text) if s["path"]]

            # 5. Run regression verifier.
            ci_state = "unavailable"
            reg_passed = False
            reg_progress = False
            reg_sig: str | None = None
            remaining_open = 1

            if regression_verifier is not None:
                reg_out = await _maybe_await(regression_verifier(diff_text, diagnosis, iteration))
                if isinstance(reg_out, dict):
                    reg_passed = bool(reg_out.get("passed"))
                    raw_ci = reg_out.get("ci_state")
                    if raw_ci is not None:
                        ci_state = str(raw_ci).strip().lower()
                    else:
                        ci_state = "passed" if reg_passed else "failed"
                    reg_progress = bool(reg_out.get("progress", reg_passed))
                    reg_sig = reg_out.get("failure_signature")
                    if "remaining_open" in reg_out:
                        remaining_open = int(reg_out["remaining_open"])
                    else:
                        remaining_open = 0 if reg_passed else 1
                elif isinstance(reg_out, bool):
                    reg_passed = reg_out
                    ci_state = "passed" if reg_passed else "failed"
                    reg_progress = reg_passed
                    remaining_open = 0 if reg_passed else 1

            # 6. Run independent verifier (required to avoid self-certifying fixes).
            indep_verdict: bool | None = None
            indep_sig: str | None = None
            if independent_verifier is not None and (reg_passed or ci_state == "unavailable"):
                iv_out = await _maybe_await(independent_verifier(diff_text, diagnosis, iteration))
                if isinstance(iv_out, bool):
                    indep_verdict = iv_out
                elif isinstance(iv_out, dict):
                    raw_v = iv_out.get("verified")
                    if isinstance(raw_v, bool):
                        indep_verdict = raw_v
                    indep_sig = iv_out.get("failure_signature") or iv_out.get("reason")

            if ci_state == "unavailable" and indep_verdict is True:
                verified = True
                progress = True
                remaining_open = 0
            else:
                verified = bool(reg_passed and (indep_verdict is True))
                progress = bool(reg_progress or (indep_verdict is False and reg_passed))

            failure_sig = indep_sig if indep_verdict is False else reg_sig
            if indep_verdict is False and not failure_sig:
                failure_sig = f"verifier_rejected:{iteration}"

            proposal = RepairProposal(
                iteration=iteration,
                diff_text=diff_text,
                summary=summary,
                files_changed=files_changed,
                verified=verified,
                independent_verification=indep_verdict,
            )
            proposals.append(proposal)

            # 7. Re-check head before recording/pushing so stale heads never mutate PRs.
            if get_current_head is not None:
                live_head = str(await _maybe_await(get_current_head()) or "")
                if live_head and live_head != current_head:
                    loop.set_current_head(live_head)

            outcome = RepairOutcome(
                iteration=iteration,
                head_sha=current_head,
                verified=verified,
                failure_signature=failure_sig,
                progress=progress,
                ci_state=ci_state,
                independent_verification=indep_verdict,
                human_required=False,
                budget_exhausted=agent_budget_exhausted,
                remaining_open=remaining_open,
            )
            decision = loop.record(outcome)
            decisions.append(decision)

            if decision.action == LoopAction.WAIT_CI:
                return CIRepairResult(
                    status="WAITING_CI",
                    reason=decision.reason,
                    diagnosis=diagnosis,
                    iterations=iteration,
                    proposals=proposals,
                    proposed_patch=latest_patch,
                    final_head_sha=current_head,
                    decisions=decisions,
                    guardrail_violations=all_violations,
                    budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
                )

            if decision.action == LoopAction.ESCALATE_HUMAN:
                return CIRepairResult(
                    status="ESCALATED",
                    reason=decision.reason,
                    diagnosis=diagnosis,
                    iterations=iteration,
                    proposals=proposals,
                    proposed_patch=latest_patch,
                    final_head_sha=current_head,
                    decisions=decisions,
                    guardrail_violations=all_violations,
                    budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
                )

            if decision.action == LoopAction.STOP:
                if decision.reason == "all_verified":
                    if self.require_approval_for_push:
                        return CIRepairResult(
                            status="HUMAN_APPROVAL_REQUIRED",
                            reason="HUMAN_APPROVAL_REQUIRED",
                            diagnosis=diagnosis,
                            iterations=iteration,
                            proposals=proposals,
                            proposed_patch=latest_patch,
                            pushed=False,
                            final_head_sha=current_head,
                            decisions=decisions,
                            guardrail_violations=all_violations,
                            budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
                        )
                    pushed = False
                    final_head = current_head
                    if push_fn is not None:
                        push_out = await _maybe_await(push_fn(diff_text, current_head, iteration))
                        if isinstance(push_out, dict):
                            pushed = push_out.get("pushed") is True
                            if pushed and push_out.get("head_sha"):
                                final_head = str(push_out["head_sha"])
                        elif isinstance(push_out, str) and push_out.strip():
                            pushed = True
                            final_head = push_out.strip()
                        elif isinstance(push_out, bool):
                            pushed = push_out
                        else:
                            pushed = False
                        if not pushed:
                            proposal.pushed = False
                            proposal.new_head_sha = None
                            return CIRepairResult(
                                status="STOPPED",
                                reason="push_failed",
                                diagnosis=diagnosis,
                                iterations=iteration,
                                proposals=proposals,
                                proposed_patch=latest_patch,
                                pushed=False,
                                final_head_sha=current_head,
                                decisions=decisions,
                                guardrail_violations=all_violations,
                                budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
                            )
                    proposal.pushed = pushed
                    proposal.new_head_sha = final_head if pushed else None
                    return CIRepairResult(
                        status="FIXED",
                        reason="all_verified",
                        diagnosis=diagnosis,
                        iterations=iteration,
                        proposals=proposals,
                        proposed_patch=latest_patch,
                        pushed=pushed,
                        final_head_sha=final_head,
                        decisions=decisions,
                        guardrail_violations=all_violations,
                        budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
                    )
                return CIRepairResult(
                    status="STOPPED",
                    reason=decision.reason,
                    diagnosis=diagnosis,
                    iterations=iteration,
                    proposals=proposals,
                    proposed_patch=latest_patch,
                    final_head_sha=loop.current_head_sha or current_head,
                    decisions=decisions,
                    guardrail_violations=all_violations,
                    budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
                )

        # Fallback if loop completed all iterations without terminal decision
        return CIRepairResult(
            status="STOPPED",
            reason="max_iterations",
            diagnosis=diagnosis,
            iterations=len(proposals),
            proposals=proposals,
            proposed_patch=latest_patch,
            final_head_sha=loop.current_head_sha or current_head,
            decisions=decisions,
            guardrail_violations=all_violations,
            budget_summary=self._budget_snapshot(workflow_id, budget_mode, risk_band),
        )
