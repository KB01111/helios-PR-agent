"""Focused specialist review passes (opt-in).

One specialist pass is the same strict-schema Pass B call as the general
review, carrying exactly one role's guidance (``pipeline.ROLE_FOCUS``) instead
of the whole paragraph set. Role selection and the pass budget are decided by
``workflow.specialists`` so the plan, the dashboard and the pipeline agree on a
single vocabulary.

Everything here is pure planning plus one thin async wrapper: no store or redis
imports, so it stays importable (and testable) on its own.
"""
from __future__ import annotations

import os
from typing import Any, Sequence

try:  # cwd=backend / PYTHONPATH=backend
    import datamodel as dm
    from .batches import stage_cache_key
    from .diff import ParsedDiff
    from .pipeline import ROLE_FOCUS_ORDER, generate_findings
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import datamodel as dm  # type: ignore[no-redef]
    from backend.review.batches import stage_cache_key  # type: ignore[no-redef]
    from backend.review.diff import ParsedDiff  # type: ignore[no-redef]
    from backend.review.pipeline import ROLE_FOCUS_ORDER, generate_findings  # type: ignore[no-redef]

__all__ = [
    "SPECIALIST_MARKER",
    "enabled_for",
    "max_passes_for",
    "plan_for_diff",
    "specialist_budget",
    "cache_key",
    "run_specialist_pass",
]

#: Marker every specialist prompt carries, so logs and test fakes can tell a
#: focused pass from the general one without inspecting the diff.
SPECIALIST_MARKER = "Specialist review:"


def _env_flag(name: str) -> str:
    return os.environ.get(name, "").strip().lower()


def enabled_for(merged_config: dict[str, Any] | None) -> bool:
    """Whether focused passes run for this review.

    Opt-in: the repo's ``.pragent.yaml`` enables them
    (``specialists.enabled: true``). ``REVIEW_SPECIALIST_PASSES`` overrides for
    an operator: ``1``/``true``/``on``/``auto`` forces them on for every repo,
    ``0``/``false``/``off`` disables them even where a repo asked for them.
    """
    override = _env_flag("REVIEW_SPECIALIST_PASSES")
    if override in ("0", "false", "off", "no"):
        return False
    if override in ("1", "true", "on", "yes", "auto"):
        return True
    cfg = (merged_config or {}).get("specialists")
    if isinstance(cfg, dict):
        return bool(cfg.get("enabled"))
    return False


def max_passes_for(merged_config: dict[str, Any] | None) -> int:
    """Configured ceiling for focused passes (0 disables; capped at 3)."""
    cfg = (merged_config or {}).get("specialists")
    raw = cfg.get("max_passes") if isinstance(cfg, dict) else None
    try:
        value = int(raw) if raw is not None else 2
    except (TypeError, ValueError):
        value = 2
    return max(0, min(3, value))


def _allowed_roles(merged_config: dict[str, Any] | None) -> list[str]:
    cfg = (merged_config or {}).get("specialists")
    raw = cfg.get("roles") if isinstance(cfg, dict) else None
    if not isinstance(raw, list):
        return []
    return [str(role).strip().lower() for role in raw if str(role).strip()]


def plan_for_diff(
    *,
    paths: Sequence[str],
    merged_config: dict[str, Any] | None,
    partial: bool = False,
) -> dict[str, Any]:
    """One classification per review: guidance roles, planned passes, band, flags.

    ``focus`` is always populated: it is prompt guidance for the single general
    review pass and costs nothing extra. ``roles`` is empty unless the repo opted
    in (see :func:`enabled_for`).

    The workflow import is local so this module still imports when the optional
    ``workflow`` package is unavailable, like the rest of that layer.
    """
    try:
        from workflow.specialists import (
            classify_paths,
            focus_roles,
            plan_specialist_passes,
        )
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow.specialists import (  # type: ignore[no-redef]
            classify_paths,
            focus_roles,
            plan_specialist_passes,
        )

    band, flags = classify_paths(paths or ())
    enabled = enabled_for(merged_config)
    plan: dict[str, Any] = {
        "enabled": enabled,
        "focus": focus_roles(risk_band=band, flags=flags),
        "roles": [],
        "risk_band": band,
        "flags": sorted(flags),
    }
    if not enabled:
        return plan
    plan["roles"] = plan_specialist_passes(
        risk_band=band,
        flags=flags,
        max_passes=max_passes_for(merged_config),
        partial=partial,
        roles=_allowed_roles(merged_config),
    )
    return plan


def specialist_budget(batches: Sequence[str]) -> tuple[str, list[str]]:
    """Prompt diff for a focused pass, plus coverage notes.

    A focused pass sees the highest-risk batch only: running every role over
    every batch would multiply the review's LLM calls by the batch count. When
    the diff had to be split, the pass reports that as a coverage note instead
    of pretending it reviewed everything.
    """
    if not batches:
        return "", ["specialist passes skipped: no reviewable diff"]
    if len(batches) == 1:
        return batches[0], []
    return batches[0], [
        f"specialist passes were scoped to 1 of {len(batches)} diff batches (highest risk first)"
    ]


def cache_key(
    *,
    role: str,
    repo: str,
    pr_number: int,
    agent_key: str,
    head_sha: str,
    base_ref: str,
    base_sha: str,
    provider: str,
    model: str,
    merged_config: dict[str, Any],
    title: str,
    description: str,
    run_id: str,
    diff: str,
) -> str:
    """Checkpoint key for one focused pass (same shape as the batch checkpoints)."""
    return stage_cache_key(
        f"specialist:{role}",
        repo,
        pr_number,
        agent_key,
        head_sha,
        base_ref,
        base_sha,
        provider,
        model,
        merged_config,
        title,
        description,
        run_id,
        diff,
    )


async def run_specialist_pass(
    role: str,
    parsed_diff: ParsedDiff,
    pr_meta: dict[str, Any],
    *,
    budgeted_diff: str,
    cut_notes: Sequence[str] | None = None,
    config: dict[str, Any] | None = None,
    memories: dict[str, Any] | None = None,
    client: Any = None,
    llm_call: Any = None,
    logs: list[str] | None = None,
) -> list[dm.Finding]:
    """Run one focused pass. Unknown roles are refused rather than guessed."""
    if role not in ROLE_FOCUS_ORDER:
        raise ValueError(f"unknown specialist role: {role}")
    return await generate_findings(
        parsed_diff,
        pr_meta,
        budgeted_diff=budgeted_diff,
        cut_notes=list(cut_notes or []),
        config=config,
        memories=memories,
        focus=[role],
        focused=True,
        client=client,
        llm_call=llm_call,
        logs=logs,
    )
