"""Verification planning and outcome classification (standalone).

Three concerns, all deterministic:

1. ``classify_test_outcome`` — collapse a test's run history into one outcome
   class. A pass/fail mix is LIKELY_FLAKY; infra failures and timeouts are
   never silently reported as code failures (or passes).
2. ``plan_verification`` — map impact flags to required verification
   categories, escalating to full verification for high/critical risk.
3. ``compare_perf`` — median/p95 perf comparison that refuses to claim an
   improvement (or regression) without comparable, low-variance samples.
   Missing or tiny sample sets are ``not_measured``/``inconclusive``.
"""

from __future__ import annotations

import math
import shlex
import statistics
from collections.abc import Iterable
from enum import Enum
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, Field


class TestOutcomeClass(str, Enum):
    __test__ = False
    PASSED = "PASSED"
    DETERMINISTIC_FAILURE = "DETERMINISTIC_FAILURE"
    LIKELY_FLAKY = "LIKELY_FLAKY"
    INFRA_FAILURE = "INFRA_FAILURE"
    TIMED_OUT = "TIMED_OUT"
    NOT_EXECUTED = "NOT_EXECUTED"
    UNKNOWN = "UNKNOWN"


TestOutcome = TestOutcomeClass  # alias

_NOT_EXECUTED_WORDS = frozenset({"not_executed", "skipped", "skip", "not_run", "pending"})
_TIMEOUT_WORDS = frozenset({"timeout", "timed_out"})


def _run_kind(entry: Any) -> str:
    """Normalize one history entry to pass/fail/timeout/not_executed/unknown."""
    if not isinstance(entry, dict):
        return "unknown"
    outcome = entry.get("outcome")
    if outcome is None:
        outcome = entry.get("status") or entry.get("result")
    word = str(outcome or "").strip().lower()
    if word in ("passed", "pass", "ok", "success"):
        return "pass"
    if word in ("failed", "failure", "fail", "error", "deterministic_failure"):
        return "fail"
    if word in _TIMEOUT_WORDS:
        return "timeout"
    if word in _NOT_EXECUTED_WORDS:
        return "not_executed"
    code = entry.get("exit_code")
    if isinstance(code, int) and not isinstance(code, bool):
        if code == 0:
            return "pass"
        if code == 124:  # conventional timeout exit code
            return "timeout"
        return "fail"
    return "unknown"


def classify_test_outcome(history: list[dict[str, Any]]) -> TestOutcomeClass:
    """Classify one test's history ``[{"outcome", "exit_code", "infra"}, ...]``.

    Precedence: any infra flag -> INFRA_FAILURE; timeouts dominate unless
    mixed with a pass (then the pass/timeout-or-fail mix is LIKELY_FLAKY);
    pass+fail mix -> LIKELY_FLAKY (callers should retain the first failure
    as evidence — the class alone does not carry it); all fail ->
    DETERMINISTIC_FAILURE; all pass -> PASSED; empty/all-skipped ->
    NOT_EXECUTED; anything unrecognizable -> UNKNOWN.
    """
    entries = [h for h in (history or []) if isinstance(h, dict)]
    if any(h.get("infra") for h in entries):
        return TestOutcomeClass.INFRA_FAILURE
    kinds = {_run_kind(h) for h in entries}
    real = kinds - {"not_executed", "unknown"}
    if not real:
        return TestOutcomeClass.UNKNOWN if "unknown" in kinds else TestOutcomeClass.NOT_EXECUTED
    has_pass = "pass" in real
    has_fail = "fail" in real
    has_timeout = "timeout" in real
    if "unknown" in kinds and not (has_fail and not has_pass and not has_timeout):
        # Unknown outcomes are never discarded before a pass: pass+unknown
        # (and any unknown mix without a deterministic failure) is UNKNOWN.
        return TestOutcomeClass.UNKNOWN
    if has_timeout and has_pass:
        return TestOutcomeClass.LIKELY_FLAKY
    if has_timeout:
        return TestOutcomeClass.TIMED_OUT
    if has_pass and has_fail:
        return TestOutcomeClass.LIKELY_FLAKY
    if has_fail:
        return TestOutcomeClass.DETERMINISTIC_FAILURE
    if has_pass:
        return TestOutcomeClass.PASSED
    return TestOutcomeClass.UNKNOWN


# ---------------------------------------------------------------------------
# Verification planning
# ---------------------------------------------------------------------------

class VerificationPlan(BaseModel):
    required_categories: list[str] = Field(default_factory=list)
    commands: list[str] = Field(default_factory=list)
    level: str = "targeted"
    targeted_tests: list[str] = Field(default_factory=list)
    rationale: list[str] = Field(default_factory=list)


# (flag substrings, category, command, rationale)
_FLAG_TABLE: tuple[tuple[tuple[str, ...], str, str, str], ...] = (
    (("logic", "code_change", "core_logic"), "unit",
     "pytest -q (unit tests for changed logic)",
     "logic change requires unit tests"),
    (("logic", "type"), "types",
     "run type checker (mypy/pyright/tsc as configured)",
     "logic change requires type checking"),
    (("shared_util", "shared util", "util", "common_lib"), "dependent",
     "pytest -q (tests dependent on changed shared utilities)",
     "shared utility change requires dependent-test coverage"),
    (("public_api", "api", "contract"), "contract",
     "run contract/API compatibility tests",
     "public API change requires contract verification"),
    (("migration", "db", "database", "schema"), "migration",
     "run migration tests against a disposable database",
     "db/migration change requires migration verification"),
    (("auth", "permission", "authorization", "access_control"), "permissions",
     "run authorization/permission tests",
     "auth/permission change requires permission verification"),
    (("race", "concurrency", "threading", "async_shared"), "race",
     "run race/concurrency tests repeatedly (e.g. -count=20, --forked repeats)",
     "concurrency change requires repeated race verification"),
    (("cross_service", "integration", "service_boundary"), "integration",
     "run cross-service integration tests",
     "cross-service change requires integration verification"),
    (("ui", "visual", "frontend"), "visual",
     "capture UI and run visual-diff checks",
     "UI change requires visual verification"),
    (("perf_sensitive", "performance", "perf"), "benchmarks",
     "run benchmarks and compare against baseline (compare_perf)",
     "perf-sensitive change requires benchmark comparison"),
    (("dependency", "security", "vuln"), "security",
     "run dependency/security audit (e.g. pip-audit/osv)",
     "dependency/security change requires security audit"),
)


def plan_verification(
    impact_flags: Any,
    *,
    risk_band: str,
    budget_verification_level: str = "targeted",
) -> VerificationPlan:
    """Plan verification categories for a set of impact flags.

    Flags are matched by substring (case-insensitive) against the plan
    table. High/critical risk always escalates the level to ``"full"``;
    otherwise the budget level applies (invalid values fall back to
    ``"targeted"``). With no recognizable flags, baseline unit
    verification is planned.
    """
    flags = [str(f).strip().lower() for f in (impact_flags or ()) if str(f).strip()]
    band = str(getattr(risk_band, "value", risk_band) or "").strip().lower()
    if band in ("high", "critical"):
        level = "full"
    else:
        level = str(budget_verification_level or "targeted").strip().lower()
        if level not in ("full", "targeted", "none"):
            level = "targeted"

    categories: list[str] = []
    commands: list[str] = []
    targeted: list[str] = []
    rationale: list[str] = []
    for needles, category, command, why in _FLAG_TABLE:
        if any(needle in flag for flag in flags for needle in needles):
            if category in categories:
                continue
            categories.append(category)
            commands.append(command)
            targeted.append(f"{category} tests for impacted modules")
            rationale.append(why)
    if not categories:
        categories = ["unit"]
        commands = ["pytest -q (unit tests for changed logic)"]
        targeted = ["unit tests for impacted modules"]
        rationale.append("no specific impact flags; baseline unit verification")
    if level == "full" and band in ("high", "critical"):
        rationale.append(f"risk band '{band}' escalates verification to full")
    return VerificationPlan(
        required_categories=categories,
        commands=commands,
        level=level,
        targeted_tests=targeted,
        rationale=rationale,
    )


# ---------------------------------------------------------------------------
# Repository-specific verification plans (Section 9)
# ---------------------------------------------------------------------------

class VerificationCategory(str, Enum):
    BUILD = "build"
    UNIT_TESTS = "unit_tests"
    INTEGRATION_TESTS = "integration_tests"
    TYPECHECK = "typecheck"
    LINT = "lint"
    SECURITY_SCAN = "security_scan"
    DEPENDENCY_CHECK = "dependency_check"
    REGRESSION_TESTS = "regression_tests"
    UI_SMOKE = "ui_smoke"
    PERFORMANCE = "performance"


class VerificationCommand(BaseModel):
    category: VerificationCategory
    label: str
    command: str
    argv: list[str] = Field(default_factory=list)
    timeout_s: int = 300
    required: bool = True
    working_dir: str = "."


class RepoVerificationPlan(BaseModel):
    level: str = "targeted"
    categories: list[VerificationCategory] = Field(default_factory=list)
    commands: list[VerificationCommand] = Field(default_factory=list)
    matched_tests: list[str] = Field(default_factory=list)
    required_isolation: str = "standard"
    estimated_duration_s: int = 0
    notes: list[str] = Field(default_factory=list)


_LEGACY_CATEGORY_MAP: dict[str, tuple[VerificationCategory, ...]] = {
    "unit": (VerificationCategory.UNIT_TESTS,),
    "types": (VerificationCategory.TYPECHECK,),
    "dependent": (VerificationCategory.REGRESSION_TESTS,),
    "contract": (VerificationCategory.INTEGRATION_TESTS,),
    "migration": (VerificationCategory.INTEGRATION_TESTS,),
    "permissions": (VerificationCategory.SECURITY_SCAN,),
    "race": (VerificationCategory.REGRESSION_TESTS,),
    "integration": (VerificationCategory.INTEGRATION_TESTS,),
    "visual": (VerificationCategory.UI_SMOKE,),
    "benchmarks": (VerificationCategory.PERFORMANCE,),
    "security": (VerificationCategory.SECURITY_SCAN, VerificationCategory.DEPENDENCY_CHECK),
}

_COMMAND_KEY_ALIASES: dict[str, VerificationCategory] = {
    "build": VerificationCategory.BUILD,
    "compile": VerificationCategory.BUILD,
    "test": VerificationCategory.UNIT_TESTS,
    "tests": VerificationCategory.UNIT_TESTS,
    "unit": VerificationCategory.UNIT_TESTS,
    "unit_test": VerificationCategory.UNIT_TESTS,
    "unit_tests": VerificationCategory.UNIT_TESTS,
    "integration": VerificationCategory.INTEGRATION_TESTS,
    "integration_test": VerificationCategory.INTEGRATION_TESTS,
    "integration_tests": VerificationCategory.INTEGRATION_TESTS,
    "typecheck": VerificationCategory.TYPECHECK,
    "types": VerificationCategory.TYPECHECK,
    "typing": VerificationCategory.TYPECHECK,
    "lint": VerificationCategory.LINT,
    "linter": VerificationCategory.LINT,
    "security": VerificationCategory.SECURITY_SCAN,
    "security_scan": VerificationCategory.SECURITY_SCAN,
    "dependency": VerificationCategory.DEPENDENCY_CHECK,
    "dependencies": VerificationCategory.DEPENDENCY_CHECK,
    "dependency_check": VerificationCategory.DEPENDENCY_CHECK,
    "deps": VerificationCategory.DEPENDENCY_CHECK,
    "regression": VerificationCategory.REGRESSION_TESTS,
    "regression_tests": VerificationCategory.REGRESSION_TESTS,
    "ui": VerificationCategory.UI_SMOKE,
    "ui_smoke": VerificationCategory.UI_SMOKE,
    "e2e": VerificationCategory.UI_SMOKE,
    "perf": VerificationCategory.PERFORMANCE,
    "performance": VerificationCategory.PERFORMANCE,
    "benchmark": VerificationCategory.PERFORMANCE,
    "benchmarks": VerificationCategory.PERFORMANCE,
}

_CATEGORY_DURATION_S: dict[VerificationCategory, int] = {
    VerificationCategory.LINT: 15,
    VerificationCategory.TYPECHECK: 30,
    VerificationCategory.DEPENDENCY_CHECK: 30,
    VerificationCategory.BUILD: 45,
    VerificationCategory.SECURITY_SCAN: 45,
    VerificationCategory.UNIT_TESTS: 60,
    VerificationCategory.REGRESSION_TESTS: 90,
    VerificationCategory.UI_SMOKE: 90,
    VerificationCategory.INTEGRATION_TESTS: 120,
    VerificationCategory.PERFORMANCE: 120,
}


def _norm_posix(path: str) -> str:
    cleaned = str(path or "").replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _split_argv(command: str) -> list[str]:
    text = str(command or "").strip()
    if not text:
        return []
    return shlex.split(text)


def _manifest_dirs(paths: list[str], predicate: Any) -> list[str]:
    """Return all distinct parent directories for matching manifests (root first, shallowest first)."""
    dirs: set[str] = set()
    for p in paths:
        if predicate(p):
            parent = PurePosixPath(p).parent.as_posix()
            dirs.add("." if parent in ("", ".") else parent)
    return sorted(dirs, key=lambda d: (0 if d == "." else 1, d.count("/"), len(d), d))


def _manifest_dir(paths: list[str], predicate: Any) -> str | None:
    """Return '.' if a matching manifest is at root, else shallowest parent dir."""
    dirs = _manifest_dirs(paths, predicate)
    return dirs[0] if dirs else None


def _path_in_dir(path: str, workdir: str) -> bool:
    if workdir in ("", "."):
        return True
    prefix = workdir.rstrip("/") + "/"
    return path == workdir or path.startswith(prefix)


def _owning_project_dir(path: str, project_dirs: list[str]) -> str | None:
    """Return the deepest directory in ``project_dirs`` that owns ``path``."""
    best: str | None = None
    best_rank: tuple[int, int, int] = (-1, -1, -1)
    for d in project_dirs:
        if _path_in_dir(path, d):
            rank = (0, 0, 0) if d == "." else (1, d.count("/") + 1, len(d))
            if rank > best_rank:
                best_rank = rank
                best = d
    return best


def _files_in_project(files: list[str], workdir: str, all_project_dirs: list[str]) -> list[str]:
    """Return repo files belonging to ``workdir`` (excluding deeper nested projects)."""
    nested = [
        d for d in all_project_dirs
        if d != workdir and _path_in_dir(d, workdir)
    ]
    out: list[str] = []
    for f in files:
        if not _path_in_dir(f, workdir):
            continue
        if any(_path_in_dir(f, child) for child in nested):
            continue
        out.append(f)
    return out


def _detect_node_pm(files: list[str], workdir: str, proj_files: list[str]) -> str:
    """Detect package manager for ``workdir`` from project files, falling back to ancestor lockfiles."""
    for candidate_files in (proj_files,):
        if any(PurePosixPath(p).name.lower() == "pnpm-lock.yaml" for p in candidate_files):
            return "pnpm"
        if any(PurePosixPath(p).name.lower() == "yarn.lock" for p in candidate_files):
            return "yarn"
        if any(PurePosixPath(p).name.lower() == "package-lock.json" for p in candidate_files):
            return "npm"
    if workdir not in ("", "."):
        # Walk up ancestor directories for workspace root lockfiles (never sibling packages).
        ancestors: list[str] = []
        cur = PurePosixPath(workdir).parent
        while True:
            anc_str = "." if cur.as_posix() in ("", ".") else cur.as_posix()
            ancestors.append(anc_str)
            if anc_str == ".":
                break
            cur = cur.parent
        for anc in ancestors:
            anc_prefix = "" if anc == "." else anc.rstrip("/") + "/"
            if f"{anc_prefix}pnpm-lock.yaml" in files:
                return "pnpm"
            if f"{anc_prefix}yarn.lock" in files:
                return "yarn"
            if f"{anc_prefix}package-lock.json" in files:
                return "npm"
    return "npm"


def _select_ecosystem_dirs(
    eco_dirs: list[str],
    all_project_dirs: list[str],
    *,
    changed: list[str],
    tests: list[str],
    level: str,
) -> list[str]:
    """Choose which project dirs of an ecosystem should run given changed/matched paths."""
    if not eco_dirs:
        return []
    if not changed and not tests:
        return list(eco_dirs)
    if level == "full":
        return list(eco_dirs)
    selected: list[str] = []
    has_unowned_change = False
    for path in (*changed, *tests):
        owner = _owning_project_dir(path, all_project_dirs)
        if owner is None:
            has_unowned_change = True
        elif owner in eco_dirs and owner not in selected:
            selected.append(owner)
    if has_unowned_change:
        return list(eco_dirs)
    return selected


def _rel_to_workdir(path: str, workdir: str) -> str:
    if workdir in ("", "."):
        return path
    prefix = workdir.rstrip("/") + "/"
    if path.startswith(prefix):
        return path[len(prefix):]
    return path


def _append_unique_category(
    categories: list[VerificationCategory], category: VerificationCategory
) -> None:
    if category not in categories:
        categories.append(category)


def build_repo_verification_plan(
    repo_files: Iterable[str],
    *,
    changed_paths: Iterable[str] = (),
    impact_flags: Iterable[str] = (),
    risk_band: str = "normal",
    budget_verification_level: str = "targeted",
    matched_tests: Iterable[str] = (),
    repo_commands: dict[str, str] | None = None,
) -> RepoVerificationPlan:
    """Build a concrete, repository-aware verification plan from repo files & config.

    Detects real project commands across Python, JavaScript/TypeScript, Rust,
    .NET/C#, and Go ecosystems, incorporates ``.pragent.yaml``
    ``verification.commands`` overrides, scopes targeted ``matched_tests``,
    and preserves full risk-escalation semantics from ``plan_verification``.
    """
    files = [_norm_posix(f) for f in (repo_files or ()) if str(f or "").strip()]
    changed = [_norm_posix(p) for p in (changed_paths or ()) if str(p or "").strip()]
    tests = [_norm_posix(t) for t in (matched_tests or ()) if str(t or "").strip()]
    flags = [str(f) for f in (impact_flags or ()) if str(f or "").strip()]
    band = str(getattr(risk_band, "value", risk_band) or "normal").strip().lower()

    legacy = plan_verification(
        flags,
        risk_band=band,
        budget_verification_level=budget_verification_level,
    )
    level = legacy.level
    notes: list[str] = list(legacy.rationale)

    if level == "none":
        notes.append("verification level is 'none'; no automated commands scheduled")
        return RepoVerificationPlan(
            level="none",
            categories=[],
            commands=[],
            matched_tests=tests,
            required_isolation="none",
            estimated_duration_s=0,
            notes=notes,
        )

    categories: list[VerificationCategory] = []
    for raw_cat in legacy.required_categories:
        for mapped in _LEGACY_CATEGORY_MAP.get(raw_cat, ()):
            _append_unique_category(categories, mapped)

    # Infer additional categories from changed paths.
    dep_manifests = {
        "pyproject.toml", "requirements.txt", "requirements-dev.txt", "poetry.lock",
        "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
        "cargo.toml", "cargo.lock", "go.mod", "go.sum",
    }
    for path in changed:
        lower = path.lower()
        name = PurePosixPath(lower).name
        if name in dep_manifests or name.endswith((".csproj", ".props", "packages.lock.json")):
            _append_unique_category(categories, VerificationCategory.DEPENDENCY_CHECK)
        if any(tok in lower for tok in ("auth", "security", "oauth", "rbac", "crypto", "token", "secret")):
            _append_unique_category(categories, VerificationCategory.SECURITY_SCAN)
        if lower.endswith((".tsx", ".jsx", ".css", ".scss", ".html", ".vue", ".svelte")):
            _append_unique_category(categories, VerificationCategory.UI_SMOKE)
        if any(tok in lower for tok in ("migration", "alembic", "schema", "prisma")):
            _append_unique_category(categories, VerificationCategory.INTEGRATION_TESTS)
        if any(tok in lower for tok in ("bench", "perf")):
            _append_unique_category(categories, VerificationCategory.PERFORMANCE)

    if level == "full":
        _append_unique_category(categories, VerificationCategory.BUILD)
        _append_unique_category(categories, VerificationCategory.UNIT_TESTS)
        _append_unique_category(categories, VerificationCategory.LINT)

    # Ecosystem project discovery from repository files.
    py_dirs = _manifest_dirs(
        files,
        lambda p: PurePosixPath(p).name.lower() in (
            "pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "pytest.ini", "pipfile"
        ),
    )
    if not py_dirs and any(p.lower().endswith(".py") for p in files):
        py_dirs = ["."]

    node_dirs = _manifest_dirs(
        files, lambda p: PurePosixPath(p).name.lower() == "package.json"
    )
    ts_dirs = _manifest_dirs(
        files, lambda p: PurePosixPath(p).name.lower() == "tsconfig.json"
    )
    rust_dirs = _manifest_dirs(
        files, lambda p: PurePosixPath(p).name.lower() == "cargo.toml"
    )
    dotnet_dirs = _manifest_dirs(
        files, lambda p: p.lower().endswith((".csproj", ".sln"))
    )
    go_dirs = _manifest_dirs(
        files, lambda p: PurePosixPath(p).name.lower() == "go.mod"
    )

    standalone_ts_dirs = [
        td for td in ts_dirs if _owning_project_dir(td, node_dirs) is None
    ]
    all_project_dirs: list[str] = []
    for d in (*py_dirs, *node_dirs, *standalone_ts_dirs, *rust_dirs, *dotnet_dirs, *go_dirs):
        if d not in all_project_dirs:
            all_project_dirs.append(d)

    selected_py_dirs = _select_ecosystem_dirs(
        py_dirs, all_project_dirs, changed=changed, tests=tests, level=level
    )
    selected_node_dirs = _select_ecosystem_dirs(
        node_dirs, all_project_dirs, changed=changed, tests=tests, level=level
    )
    selected_standalone_ts_dirs = _select_ecosystem_dirs(
        standalone_ts_dirs, all_project_dirs, changed=changed, tests=tests, level=level
    )
    selected_rust_dirs = _select_ecosystem_dirs(
        rust_dirs, all_project_dirs, changed=changed, tests=tests, level=level
    )
    selected_dotnet_dirs = _select_ecosystem_dirs(
        dotnet_dirs, all_project_dirs, changed=changed, tests=tests, level=level
    )
    selected_go_dirs = _select_ecosystem_dirs(
        go_dirs, all_project_dirs, changed=changed, tests=tests, level=level
    )

    commands: list[VerificationCommand] = []

    def _add_cmd(
        category: VerificationCategory,
        label: str,
        argv: list[str],
        *,
        timeout_s: int = 300,
        required: bool = True,
        working_dir: str = ".",
    ) -> None:
        _append_unique_category(categories, category)
        commands.append(
            VerificationCommand(
                category=category,
                label=label,
                command=" ".join(argv),
                argv=list(argv),
                timeout_s=timeout_s,
                required=required,
                working_dir=working_dir,
            )
        )

    # -- Python commands -----------------------------------------------------
    all_py_tests = [t for t in tests if t.lower().endswith(".py")]
    for py_dir in selected_py_dirs:
        proj_files = _files_in_project(files, py_dir, all_project_dirs)
        has_pyright = any(PurePosixPath(p).name.lower() == "pyrightconfig.json" for p in proj_files)
        has_mypy_cfg = any(PurePosixPath(p).name.lower() in ("mypy.ini", ".mypy.ini") for p in proj_files)
        py_tests = [t for t in all_py_tests if _owning_project_dir(t, py_dirs) == py_dir]
        if level == "targeted" and py_tests:
            rel_tests = [_rel_to_workdir(t, py_dir) for t in py_tests]
            _add_cmd(
                VerificationCategory.UNIT_TESTS,
                "Python targeted unit tests",
                ["pytest", "-q", *rel_tests],
                timeout_s=180,
                working_dir=py_dir,
            )
        else:
            _add_cmd(
                VerificationCategory.UNIT_TESTS,
                "Python unit tests",
                ["pytest", "-q"],
                timeout_s=300,
                working_dir=py_dir,
            )

        if VerificationCategory.TYPECHECK in categories or has_pyright or has_mypy_cfg:
            if has_pyright:
                _add_cmd(
                    VerificationCategory.TYPECHECK,
                    "Python typecheck (pyright)",
                    ["pyright"],
                    timeout_s=180,
                    required=VerificationCategory.TYPECHECK in categories or level == "full",
                    working_dir=py_dir,
                )
            else:
                _add_cmd(
                    VerificationCategory.TYPECHECK,
                    "Python typecheck (mypy)",
                    ["mypy", "."],
                    timeout_s=180,
                    required=VerificationCategory.TYPECHECK in categories or level == "full",
                    working_dir=py_dir,
                )

        if VerificationCategory.LINT in categories or level == "full":
            _add_cmd(
                VerificationCategory.LINT,
                "Python lint (ruff)",
                ["ruff", "check", "."],
                timeout_s=120,
                required=(level == "full"),
                working_dir=py_dir,
            )

        if VerificationCategory.SECURITY_SCAN in categories:
            _add_cmd(
                VerificationCategory.SECURITY_SCAN,
                "Python security scan (bandit)",
                ["bandit", "-q", "-r", "."],
                timeout_s=180,
                working_dir=py_dir,
            )

        if VerificationCategory.DEPENDENCY_CHECK in categories:
            _add_cmd(
                VerificationCategory.DEPENDENCY_CHECK,
                "Python dependency audit (pip-audit)",
                ["pip-audit"],
                timeout_s=180,
                working_dir=py_dir,
            )

    # -- JavaScript / TypeScript commands ------------------------------------
    all_js_tests = [
        t for t in tests
        if t.lower().endswith((".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"))
    ]
    for node_dir in selected_node_dirs:
        proj_files = _files_in_project(files, node_dir, all_project_dirs)
        pm = _detect_node_pm(files, node_dir, proj_files)
        has_vitest = any("vitest.config" in PurePosixPath(p).name.lower() for p in proj_files)
        has_playwright = any("playwright.config" in PurePosixPath(p).name.lower() for p in proj_files)
        proj_ts_dirs = [td for td in ts_dirs if _owning_project_dir(td, node_dirs) == node_dir]
        if proj_ts_dirs:
            ts_workdir = node_dir if node_dir in proj_ts_dirs else proj_ts_dirs[0]
            _add_cmd(
                VerificationCategory.TYPECHECK,
                "TypeScript typecheck",
                ["npx", "tsc", "--noEmit"],
                timeout_s=180,
                working_dir=ts_workdir,
            )

        _add_cmd(
            VerificationCategory.BUILD,
            f"Node build ({pm})",
            [pm, "run", "build"] if pm != "yarn" else ["yarn", "build"],
            timeout_s=300,
            working_dir=node_dir,
        )
        js_tests = [t for t in all_js_tests if _owning_project_dir(t, node_dirs) == node_dir]
        if level == "targeted" and js_tests:
            rel_js = [_rel_to_workdir(t, node_dir) for t in js_tests]
            if has_vitest:
                argv = ["npx", "vitest", "run", *rel_js]
            elif pm == "npm":
                argv = ["npm", "test", "--", *rel_js]
            else:
                argv = [pm, "test", *rel_js]
            _add_cmd(
                VerificationCategory.UNIT_TESTS,
                f"Node targeted tests ({pm})",
                argv,
                timeout_s=240,
                working_dir=node_dir,
            )
        else:
            _add_cmd(
                VerificationCategory.UNIT_TESTS,
                f"Node unit tests ({pm})",
                [pm, "test"],
                timeout_s=300,
                working_dir=node_dir,
            )

        if VerificationCategory.LINT in categories or level == "full":
            _add_cmd(
                VerificationCategory.LINT,
                f"Node lint ({pm})",
                [pm, "run", "lint"] if pm != "yarn" else ["yarn", "lint"],
                timeout_s=120,
                required=(level == "full"),
                working_dir=node_dir,
            )

        if VerificationCategory.UI_SMOKE in categories and has_playwright:
            _add_cmd(
                VerificationCategory.UI_SMOKE,
                "UI smoke tests (playwright)",
                ["npx", "playwright", "test"],
                timeout_s=300,
                working_dir=node_dir,
            )

        if VerificationCategory.SECURITY_SCAN in categories:
            audit_argv = (
                ["yarn", "audit", "--level", "moderate"]
                if pm == "yarn"
                else [pm, "audit", "--audit-level=moderate"]
            )
            _add_cmd(
                VerificationCategory.SECURITY_SCAN,
                f"Node security audit ({pm})",
                audit_argv,
                timeout_s=180,
                working_dir=node_dir,
            )

        if VerificationCategory.DEPENDENCY_CHECK in categories:
            _add_cmd(
                VerificationCategory.DEPENDENCY_CHECK,
                f"Node dependency audit ({pm})",
                [pm, "audit", "--audit-level=high"],
                timeout_s=180,
                working_dir=node_dir,
            )

    for ts_dir in selected_standalone_ts_dirs:
        _add_cmd(
            VerificationCategory.TYPECHECK,
            "TypeScript typecheck",
            ["npx", "tsc", "--noEmit"],
            timeout_s=180,
            working_dir=ts_dir,
        )

    # -- Rust commands -------------------------------------------------------
    for rust_dir in selected_rust_dirs:
        _add_cmd(
            VerificationCategory.BUILD,
            "Rust check",
            ["cargo", "check", "--all-targets"],
            timeout_s=300,
            working_dir=rust_dir,
        )
        _add_cmd(
            VerificationCategory.UNIT_TESTS,
            "Rust unit tests",
            ["cargo", "test"],
            timeout_s=300,
            working_dir=rust_dir,
        )
        if VerificationCategory.LINT in categories or level == "full":
            _add_cmd(
                VerificationCategory.LINT,
                "Rust lint (clippy)",
                ["cargo", "clippy", "--all-targets", "--", "-D", "warnings"],
                timeout_s=240,
                required=(level == "full"),
                working_dir=rust_dir,
            )
        if VerificationCategory.DEPENDENCY_CHECK in categories:
            _add_cmd(
                VerificationCategory.DEPENDENCY_CHECK,
                "Rust dependency audit (cargo audit)",
                ["cargo", "audit"],
                timeout_s=180,
                working_dir=rust_dir,
            )

    # -- .NET / C# commands --------------------------------------------------
    for dotnet_dir in selected_dotnet_dirs:
        _add_cmd(
            VerificationCategory.BUILD,
            ".NET build",
            ["dotnet", "build"],
            timeout_s=300,
            working_dir=dotnet_dir,
        )
        _add_cmd(
            VerificationCategory.UNIT_TESTS,
            ".NET tests",
            ["dotnet", "test"],
            timeout_s=300,
            working_dir=dotnet_dir,
        )
        if VerificationCategory.LINT in categories or level == "full":
            _add_cmd(
                VerificationCategory.LINT,
                ".NET format verify",
                ["dotnet", "format", "--verify-no-changes"],
                timeout_s=180,
                required=(level == "full"),
                working_dir=dotnet_dir,
            )

    # -- Go commands ---------------------------------------------------------
    for go_dir in selected_go_dirs:
        _add_cmd(
            VerificationCategory.BUILD,
            "Go build",
            ["go", "build", "./..."],
            timeout_s=240,
            working_dir=go_dir,
        )
        _add_cmd(
            VerificationCategory.UNIT_TESTS,
            "Go tests",
            ["go", "test", "./..."],
            timeout_s=300,
            working_dir=go_dir,
        )
        if VerificationCategory.LINT in categories or level == "full":
            _add_cmd(
                VerificationCategory.LINT,
                "Go vet",
                ["go", "vet", "./..."],
                timeout_s=120,
                required=(level == "full"),
                working_dir=go_dir,
            )

    # -- Incorporate .pragent.yaml verification.commands overrides -----------
    if repo_commands:
        overridden_categories: set[VerificationCategory] = set()
        for raw_key, raw_cmd in repo_commands.items():
            cmd_str = str(raw_cmd or "").strip()
            if not cmd_str or "\n" in cmd_str or "\r" in cmd_str:
                continue
            key_norm = str(raw_key or "").strip().lower().replace("-", "_")
            cat = _COMMAND_KEY_ALIASES.get(key_norm)
            if cat is None:
                try:
                    cat = VerificationCategory(key_norm)
                except ValueError:
                    if "security" in key_norm or "sec" in key_norm or "audit" in key_norm:
                        cat = VerificationCategory.SECURITY_SCAN
                    elif "dep" in key_norm:
                        cat = VerificationCategory.DEPENDENCY_CHECK
                    elif "lint" in key_norm or "format" in key_norm:
                        cat = VerificationCategory.LINT
                    elif "type" in key_norm:
                        cat = VerificationCategory.TYPECHECK
                    elif "build" in key_norm or "compile" in key_norm:
                        cat = VerificationCategory.BUILD
                    elif "integrat" in key_norm:
                        cat = VerificationCategory.INTEGRATION_TESTS
                    elif "regress" in key_norm:
                        cat = VerificationCategory.REGRESSION_TESTS
                    elif "ui" in key_norm or "e2e" in key_norm or "smoke" in key_norm:
                        cat = VerificationCategory.UI_SMOKE
                    elif "perf" in key_norm or "bench" in key_norm:
                        cat = VerificationCategory.PERFORMANCE
                    else:
                        cat = VerificationCategory.UNIT_TESTS
            try:
                override_argv = _split_argv(cmd_str)
            except ValueError as exc:
                notes.append(
                    f"ignored malformed .pragent.yaml verification.commands override for '{key_norm}': {exc}"
                )
                continue
            if not override_argv:
                continue
            _append_unique_category(categories, cat)
            override_cmd = VerificationCommand(
                category=cat,
                label=f"Repo override ({key_norm})",
                command=cmd_str,
                argv=override_argv,
                timeout_s=300,
                required=True,
                working_dir=".",
            )
            # Replace auto-detected commands on first override for this category;
            # keep multiple explicit repo overrides intact.
            if cat not in overridden_categories:
                commands = [c for c in commands if c.category is not cat]
                overridden_categories.add(cat)
            commands.append(override_cmd)
            notes.append(f"applied .pragent.yaml verification.commands override for '{cat.value}'")

    if not commands:
        notes.append("no ecosystem build/test manifests detected; configure verification.commands in .pragent.yaml")

    # Determine required isolation.
    strict_categories = {
        VerificationCategory.SECURITY_SCAN,
        VerificationCategory.INTEGRATION_TESTS,
        VerificationCategory.DEPENDENCY_CHECK,
    }
    flags_lower = {f.strip().lower() for f in flags}
    if (
        band in ("high", "critical")
        or any(c in strict_categories for c in categories)
        or any(tok in flag for flag in flags_lower for tok in ("untrusted", "auth", "migration", "security"))
    ):
        required_isolation = "strict"
    else:
        required_isolation = "standard"

    # Estimate duration from planned commands.
    estimated_duration_s = 0
    for cmd in commands:
        base_dur = _CATEGORY_DURATION_S.get(cmd.category, 60)
        if cmd.category is VerificationCategory.UNIT_TESTS and level == "targeted" and tests:
            base_dur = 30
        estimated_duration_s += base_dur

    return RepoVerificationPlan(
        level=level,
        categories=categories,
        commands=commands,
        matched_tests=tests,
        required_isolation=required_isolation,
        estimated_duration_s=estimated_duration_s,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# Performance comparison
# ---------------------------------------------------------------------------

class PerfSamples(BaseModel):
    baseline_ms: list[float] = Field(default_factory=list)
    candidate_ms: list[float] = Field(default_factory=list)
    name: str | None = None
    unit: str = "ms"


class PerfComparison(BaseModel):
    median_baseline: float | None = None
    median_candidate: float | None = None
    p95_baseline: float | None = None
    p95_candidate: float | None = None
    deltas: dict[str, float] = Field(default_factory=dict)
    variance: dict[str, float] = Field(default_factory=dict)
    sample_counts: dict[str, int] = Field(default_factory=dict)
    verdict: str = "not_measured"  # improved | regressed | inconclusive | not_measured
    rationale: str = ""


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = rank - lo
    return float(sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac)


def _float_list(vals: Any) -> list[float]:
    out: list[float] = []
    for v in vals or []:
        try:
            out.append(float(v))
        except OverflowError:
            out.append(math.inf)  # huge int: treat as non-finite, never crash
        except (TypeError, ValueError):
            continue
    return out


def _as_samples(value: Any) -> list[float]:
    if isinstance(value, PerfSamples):
        return _float_list(value.baseline_ms)  # replaced by caller for candidate side
    if isinstance(value, (list, tuple)):
        return _float_list(value)
    return []


def compare_perf(
    baseline: Any,
    candidate: Any,
    *,
    threshold_pct: float = 10.0,
    warmup_dropped: int = 0,
) -> PerfComparison:
    """Compare baseline vs candidate timings; never over-claim from weak data.

    Each side may be a ``PerfSamples`` (its respective field is used), a raw
    list of numbers, or a ``{"baseline_ms": ..., "candidate_ms": ...}`` dict
    when passed as the single ``baseline`` argument with ``candidate=None``.
    ``warmup_dropped`` leading samples are discarded from each side.
    Verdicts: <3 samples on either side -> ``not_measured`` (zero) or
    ``inconclusive`` (1-2); IQR/median > 0.5 on either side ->
    ``inconclusive``; otherwise median delta beyond ``threshold_pct``
    decides ``regressed``/``improved``, inside the band ``inconclusive``.
    """
    drop = max(0, int(warmup_dropped))
    if candidate is None and isinstance(baseline, dict):
        base_vals = _as_samples(baseline.get("baseline_ms") or [])
        cand_vals = _as_samples(baseline.get("candidate_ms") or [])
    elif isinstance(baseline, PerfSamples) and isinstance(candidate, PerfSamples):
        base_vals = _float_list(baseline.baseline_ms)
        cand_vals = _float_list(candidate.candidate_ms)
    elif isinstance(baseline, PerfSamples) and candidate is not None and not isinstance(candidate, PerfSamples):
        base_vals = _float_list(baseline.baseline_ms)
        cand_vals = _as_samples(candidate)
    elif isinstance(candidate, PerfSamples):
        base_vals = _as_samples(baseline)
        cand_vals = _float_list(candidate.candidate_ms)
    else:
        base_vals = _as_samples(baseline)
        cand_vals = _as_samples(candidate)
    base_vals = base_vals[drop:]
    cand_vals = cand_vals[drop:]
    counts = {"baseline": len(base_vals), "candidate": len(cand_vals)}
    if any(not math.isfinite(v) for v in base_vals + cand_vals):
        # Non-finite samples would poison median/IQR with NaN: refuse to claim.
        return PerfComparison(
            sample_counts=counts,
            verdict="inconclusive",
            rationale="non-finite samples present",
        )

    def _stats(vals: list[float]) -> dict[str, float]:
        if not vals:
            return {"median": 0.0, "p95": 0.0, "iqr_rel": 0.0}
        s = sorted(vals)
        med = float(statistics.median(s))
        iqr = _percentile(s, 75) - _percentile(s, 25)
        return {
            "median": med,
            "p95": _percentile(s, 95),
            "iqr_rel": (iqr / med) if med else 0.0,
        }

    bs, cs = _stats(base_vals), _stats(cand_vals)
    variance = {
        "baseline_iqr_rel": round(bs["iqr_rel"], 6),
        "candidate_iqr_rel": round(cs["iqr_rel"], 6),
    }
    base = PerfComparison(
        median_baseline=bs["median"] if base_vals else None,
        median_candidate=cs["median"] if cand_vals else None,
        p95_baseline=bs["p95"] if base_vals else None,
        p95_candidate=cs["p95"] if cand_vals else None,
        deltas={},
        variance=variance,
        sample_counts=counts,
        verdict="not_measured",
    )
    if not base_vals or not cand_vals:
        return base
    if len(base_vals) < 3 or len(cand_vals) < 3:
        base.verdict = "inconclusive"
        return base
    if bs["median"] == 0 or cs["median"] == 0:
        base.verdict = "inconclusive"
        return base
    median_delta = (cs["median"] - bs["median"]) / bs["median"] * 100.0
    p95_delta = (cs["p95"] - bs["p95"]) / bs["p95"] * 100.0 if bs["p95"] else 0.0
    base.deltas = {"median_pct": round(median_delta, 4), "p95_pct": round(p95_delta, 4)}
    if bs["iqr_rel"] > 0.5 or cs["iqr_rel"] > 0.5:
        base.verdict = "inconclusive"
    elif median_delta > threshold_pct:
        base.verdict = "regressed"
    elif median_delta < -threshold_pct:
        base.verdict = "improved"
    else:
        base.verdict = "inconclusive"
    return base
