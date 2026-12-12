"""Mission role activation (standalone, stdlib only).

Deterministic complement to ``context.select_specialists``: this module
decides which *mission roles* run for a review, from the risk band, impact
flags and which kinds of findings/history are already present. Pure and
side-effect free -- no store/redis/LLM calls, no mutation of inputs.

Returned roles are always in the canonical table order below, deduplicated.
"""

from __future__ import annotations

from typing import Iterable

__all__ = [
    "ROLES",
    "ROLE_TABLE",
    "ROLE_ORDER",
    "ROLE_DESCRIPTIONS",
    "select_roles",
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

_HIGH_RISK = frozenset({"high", "critical"})

_ARCHITECTURE_FLAGS = frozenset({"api_change", "contract", "dependency", "cross_service"})
_SECURITY_FLAGS = frozenset({"auth", "secret", "permission", "workflow", "security_sensitive"})
_PERFORMANCE_FLAGS = frozenset({"perf_sensitive", "query", "hot_path"})
_TEST_FLAGS = frozenset({"db_migration", "concurrency", "public_api"})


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

    return [role for role in ROLES if role in selected]
