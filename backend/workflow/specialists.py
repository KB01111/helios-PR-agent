"""Mission role activation (standalone, stdlib only).

Deterministic complement to ``context.select_specialists``: this module
decides which *mission roles* run for a review, from the risk band, impact
flags and which kinds of findings/history are already present. Pure and
side-effect free -- no store/redis/LLM calls, no mutation of inputs.

Returned roles are always in the canonical table order below, deduplicated.
"""

from __future__ import annotations

import posixpath
from typing import Iterable

__all__ = [
    "ROLES",
    "ALL_ROLES",
    "EXTENDED_ROLES",
    "DEPENDENCY_ROLE",
    "ROLE_TABLE",
    "ROLE_ORDER",
    "ROLE_DESCRIPTIONS",
    "ALL_ROLE_DESCRIPTIONS",
    "EXTENDED_ROLE_DESCRIPTIONS",
    "REVIEW_PASS_ROLES",
    "select_roles",
    "classify_paths",
    "focus_roles",
    "plan_specialist_passes",
]

#: Canonical mission-role table, in activation/reporting order.
ROLES: tuple[str, ...] = (
    "review_aggregator",
    "finding_validator",
    "risk_and_task_planner",
    "correctness_reviewer",
    "architecture_reviewer",
    "security_reviewer",
    "performance_reviewer",
    "test_and_regression_agent",
    "coding_agent",
    "independent_fix_verifier",
    "learning_agent",
)

ROLE_TABLE = ROLES
ROLE_ORDER = ROLES

ROLE_DESCRIPTIONS: dict[str, str] = {
    "review_aggregator": "Aggregate and deduplicate external reviewer findings into one pending set.",
    "finding_validator": "Validate disputed or high-risk findings against the diff and evidence.",
    "risk_and_task_planner": "Assess risk band and plan the review tasks that must run.",
    "correctness_reviewer": "Primary reviewer for logic/correctness defects in the change.",
    "architecture_reviewer": "Review API/contract/dependency/cross-service architecture impact.",
    "security_reviewer": "Review auth, secrets, permissions and security-sensitive surface.",
    "performance_reviewer": "Review performance-sensitive paths, queries and hot paths.",
    "test_and_regression_agent": "Check test coverage and regression risk for confirmed findings and risky areas.",
    "coding_agent": "Implement a fix for confirmed findings when a fix is requested.",
    "independent_fix_verifier": "Independently verify a requested fix (or confirmed high/critical findings).",
    "learning_agent": "Learn from recorded reviewer outcomes to inform future routing.",
}

DEPENDENCY_ROLE = "dependency_agent"

#: Full mission-role table including additive P2 specialist roles (preserving
#: ``ROLES`` and ``ROLE_DESCRIPTIONS`` for core mission-table compatibility).
ALL_ROLES: tuple[str, ...] = (
    "review_aggregator",
    "finding_validator",
    "risk_and_task_planner",
    "correctness_reviewer",
    "architecture_reviewer",
    "security_reviewer",
    "dependency_agent",
    "performance_reviewer",
    "test_and_regression_agent",
    "coding_agent",
    "independent_fix_verifier",
    "learning_agent",
)

EXTENDED_ROLES = ALL_ROLES

ALL_ROLE_DESCRIPTIONS: dict[str, str] = {
    **ROLE_DESCRIPTIONS,
    "dependency_agent": (
        "Analyze dependency manifests, lockfiles, advisories, license policy, "
        "supply-chain risks, and breaking major upgrades."
    ),
}

EXTENDED_ROLE_DESCRIPTIONS = ALL_ROLE_DESCRIPTIONS

_HIGH_RISK = frozenset({"high", "critical"})

_ARCHITECTURE_FLAGS = frozenset({"api_change", "contract", "dependency", "cross_service"})
_SECURITY_FLAGS = frozenset({"auth", "secret", "permission", "workflow", "security_sensitive"})
_DEPENDENCY_FLAGS = frozenset({"dependencies", "lockfile"})
_PERFORMANCE_FLAGS = frozenset({"perf_sensitive", "query", "hot_path"})
_TEST_FLAGS = frozenset({"db_migration", "concurrency", "public_api"})

_MANIFEST_BASENAMES = frozenset({
    "requirements.txt",
    "pyproject.toml",
    "package.json",
    "cargo.toml",
})
_LOCKFILE_BASENAMES = frozenset({
    "poetry.lock",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "cargo.lock",
    "packages.lock.json",
})


def _norm_flags(flags: Iterable[str] | str) -> set[str]:
    if flags is None:
        return set()
    if isinstance(flags, str):
        flags = [flags]
    return {str(f).strip().lower() for f in flags if str(f).strip()}


def select_roles(
    *,
    risk_band: str,
    flags: set[str] | list[str] = (),
    has_external_findings: bool = False,
    has_conflicts: bool = False,
    has_confirmed_findings: bool = False,
    fix_requested: bool = False,
    perf_relevant: bool = False,
    has_outcome_history: bool = False,
) -> list[str]:
    """Select mission roles deterministically, in canonical table order.

    Rules:
        - ``risk_and_task_planner`` and ``correctness_reviewer`` always run.
        - ``review_aggregator`` iff ``has_external_findings``.
        - ``finding_validator`` iff ``has_conflicts`` or risk is high/critical.
        - ``architecture_reviewer`` iff flags intersect
          ``{api_change, contract, dependency, cross_service}``.
        - ``security_reviewer`` iff flags intersect
          ``{auth, secret, permission, workflow, security_sensitive}``.
        - ``performance_reviewer`` iff ``perf_relevant`` or flags intersect
          ``{perf_sensitive, query, hot_path}``.
        - ``test_and_regression_agent`` iff ``has_confirmed_findings`` or flags
          intersect ``{db_migration, concurrency, public_api}``.
        - ``coding_agent`` iff ``fix_requested and has_confirmed_findings``.
        - ``independent_fix_verifier`` iff ``fix_requested`` or
          (high/critical risk with confirmed findings).
        - ``learning_agent`` iff ``has_outcome_history``.
    """
    band = str(getattr(risk_band, "value", risk_band) or "").strip().lower()
    flag_set = _norm_flags(flags)
    high_risk = band in _HIGH_RISK

    selected: set[str] = {"risk_and_task_planner", "correctness_reviewer"}
    if has_external_findings:
        selected.add("review_aggregator")
    if has_conflicts or high_risk:
        selected.add("finding_validator")
    if flag_set & _ARCHITECTURE_FLAGS:
        selected.add("architecture_reviewer")
    if flag_set & _SECURITY_FLAGS:
        selected.add("security_reviewer")
    if flag_set & _DEPENDENCY_FLAGS:
        selected.add(DEPENDENCY_ROLE)
    if perf_relevant or (flag_set & _PERFORMANCE_FLAGS):
        selected.add("performance_reviewer")
    if has_confirmed_findings or (flag_set & _TEST_FLAGS):
        selected.add("test_and_regression_agent")
    if fix_requested and has_confirmed_findings:
        selected.add("coding_agent")
    if fix_requested or (high_risk and has_confirmed_findings):
        selected.add("independent_fix_verifier")
    if has_outcome_history:
        selected.add("learning_agent")

    return [role for role in ALL_ROLES if role in selected]


#: Roles that own a *separate* focused review pass (their own prompt and LLM
#: call). Listed in dispatch priority order -- security first, because a missed
#: security defect costs more than a missed style suggestion. The remaining
#: mission roles are served by stages that already exist: ``correctness_reviewer``
#: is the general Pass B, ``finding_validator`` and ``review_aggregator`` are
#: Pass C plus ``findings.unify``, ``coding_agent`` is the autofix engine,
#: ``independent_fix_verifier`` is ``autofix.verify``, ``learning_agent`` is repo
#: memory, and ``risk_and_task_planner`` is the caller of this module.
REVIEW_PASS_ROLES: tuple[str, ...] = (
    "security_reviewer",
    "performance_reviewer",
    "test_and_regression_agent",
    "architecture_reviewer",
    "dependency_agent",
)

# Path-classifier flags (``impact.classify_path``) translated into the flag
# vocabulary ``select_roles`` understands. Kept explicit so the two never drift.
# ``public_api`` stays descriptive on purpose: every non-test change carries it,
# so it must not by itself trigger the architecture and regression roles.
_PATH_FLAG_TO_ROLE_FLAGS: dict[str, tuple[str, ...]] = {
    "auth": ("auth", "security_sensitive"),
    "security_sensitive": ("auth", "security_sensitive"),
    "workflow": ("workflow",),
    "db": ("db_migration",),
    "perf": ("perf_sensitive",),
    "broad_change": ("api_change",),
    "dependencies": ("dependencies",),
    "lockfile": ("lockfile",),
}

#: Security contributions are scored per *family*, not per flag: one file sets
#: both ``auth`` and ``security_sensitive`` and must not count twice. Named
#: apart from ``_SECURITY_FLAGS`` (above), which drives role selection and also
#: covers workflow/permission paths.
_PATH_SECURITY_FLAGS = frozenset({"auth", "security_sensitive"})
_FAMILY_SCORES: tuple[tuple[frozenset[str], int], ...] = (
    (_PATH_SECURITY_FLAGS, 25),
    (frozenset({"workflow"}), 30),
    (frozenset({"db"}), 25),
    (frozenset({"perf"}), 15),
    (frozenset({"public_api"}), 10),
)

#: A change touching this many non-test/doc files counts as a broad surface,
#: which is when the architecture role has something to say from paths alone.
_BROAD_CHANGE_FILES = 5

_BAND_BOUNDS: tuple[tuple[int, str], ...] = ((45, "critical"), (30, "high"), (15, "normal"))


def classify_paths(paths: Iterable[str]) -> tuple[str, set[str]]:
    """Deterministic ``(risk_band, flags)`` for a set of changed paths.

    Path-only classification: it answers "which kinds of file does this change
    touch", never "how risky is this code". Importers, coverage and symbol
    churn require file texts and stay with ``impact.analyze_impact`` -- an
    incomplete index must never masquerade as a confident risk number here.

    Flags are ``impact.classify_path``'s flags (``auth``, ``security_sensitive``,
    ``workflow``, ``db``, ``ui``, ``perf``, ``test``, ``docs``) plus
    ``public_api`` for any non-test, non-doc file and ``broad_change`` when at
    least :data:`_BROAD_CHANGE_FILES` such files changed. A PR that only touches
    docs or tests is always ``low``.
    """
    from .impact import classify_path  # local import: impact imports context

    flags: set[str] = set()
    scoring_flags: set[str] = set()
    changed_code_files = 0
    for raw in paths or ():
        path = str(raw or "").strip()
        if not path:
            continue
        kind, path_flags = classify_path(path)
        flags |= path_flags
        base = posixpath.basename(path.replace("\\", "/")).lower()
        if base in _LOCKFILE_BASENAMES:
            flags.add("dependencies")
            flags.add("lockfile")
        elif (
            base in _MANIFEST_BASENAMES
            or base.endswith(".csproj")
            or (base.startswith("requirements") and base.endswith(".txt"))
        ):
            flags.add("dependencies")
        if kind not in ("test", "docs"):
            changed_code_files += 1
            scoring_flags.update(path_flags | {"public_api"})
            flags.add("public_api")
    if changed_code_files >= _BROAD_CHANGE_FILES:
        flags.add("broad_change")

    if changed_code_files == 0:
        return "low", flags

    score = sum(points for family, points in _FAMILY_SCORES if scoring_flags & family)
    score = max(0, min(100, score))
    band = "low"
    for threshold, name in _BAND_BOUNDS:
        if score >= threshold:
            band = name
            break
    return band, flags


def _role_flags(flags: Iterable[str] | str) -> set[str]:
    """Translate path-classifier flags into ``select_roles``' vocabulary."""
    role_flags: set[str] = set()
    for flag in _norm_flags(flags):
        role_flags.update(_PATH_FLAG_TO_ROLE_FLAGS.get(flag, ()))
    return role_flags


def focus_roles(*, risk_band: str, flags: Iterable[str] | str = ()) -> list[str]:
    """Roles whose guidance belongs in the (free) single review prompt.

    Unbounded by the pass budget: this is guidance text, not extra LLM calls.
    Returned in :data:`REVIEW_PASS_ROLES` priority order.
    """
    band = str(getattr(risk_band, "value", risk_band) or "").strip().lower()
    selected = select_roles(risk_band=band, flags=_role_flags(flags))
    return [role for role in REVIEW_PASS_ROLES if role in selected]


def plan_specialist_passes(
    *,
    risk_band: str,
    flags: Iterable[str] | str = (),
    max_passes: int = 2,
    partial: bool = False,
    roles: Iterable[str] | None = None,
    has_confirmed_findings: bool = False,
    fix_requested: bool = False,
) -> list[str]:
    """Which focused passes to run for this diff, bounded and deterministic.

    Selection is :func:`select_roles`' decision -- this function only keeps the
    roles that own a real pass, honours an explicit ``roles`` allow-list, and
    applies the budget cap. It never invents a role and never reorders beyond
    :data:`REVIEW_PASS_ROLES` priority.

    ``max_passes`` is the repo's ceiling. A ``critical`` band raises it by one
    (never above 3) because that is where a missed defect costs most; a
    ``partial`` run (coverage already incomplete) is capped at one pass.
    """
    try:
        cap = int(max_passes)
    except (TypeError, ValueError):
        cap = 0
    cap = max(0, cap)
    if not cap:
        return []

    band = str(getattr(risk_band, "value", risk_band) or "").strip().lower()
    cap = min(cap, 3)
    if partial:
        cap = min(cap, 1)

    allowed = {str(r).strip().lower() for r in (roles or ()) if str(r).strip()}
    planned = select_roles(
        risk_band=band,
        flags=_role_flags(flags),
        has_confirmed_findings=has_confirmed_findings,
        fix_requested=fix_requested,
    )
    planned = [role for role in REVIEW_PASS_ROLES if role in planned]
    if allowed:
        planned = [role for role in planned if role in allowed]
    return planned[:cap]

