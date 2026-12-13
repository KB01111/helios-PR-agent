"""LLM & execution budget accounting ledger (standalone, stdlib + pydantic).

Implements Helios spec Section 12:
- Explicit token, call, API, sandbox, wall-clock, retry, and USD cost tracking.
- Unknown-cost honesty: calls whose model pricing is unknown increment
  ``unknown_cost_calls`` rather than being coerced to ``0.0`` USD, and
  ``cost_complete`` is ``True`` only when ``unknown_cost_calls == 0``.
- Multi-dimensional aggregation per ``tenant_id``, ``repo``, ``pr_key``,
  ``workflow_id``, ``provider``, and ``specialist``.
- Concurrency-safe budget reservation / release before expensive work starts.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

try:
    from .taskmaster import BudgetMode, InMemoryBackend, TaskBackend, budget_for
except ImportError:  # pragma: no cover - standalone import fallback
    from workflow.taskmaster import (  # type: ignore[no-redef]
        BudgetMode,
        InMemoryBackend,
        TaskBackend,
        budget_for,
    )

__all__ = [
    "UsageEvent",
    "BudgetSnapshot",
    "BudgetLedger",
    "DIMENSIONS",
]

DIMENSIONS: tuple[str, ...] = (
    "tenant",
    "repo",
    "pr",
    "workflow",
    "provider",
    "specialist",
)

_DIM_FIELD_MAP: dict[str, str] = {
    "tenant": "tenant_id",
    "tenant_id": "tenant_id",
    "repo": "repo",
    "pr": "pr_key",
    "pr_key": "pr_key",
    "workflow": "workflow_id",
    "workflow_id": "workflow_id",
    "provider": "provider",
    "specialist": "specialist",
}

_DIM_PREFIX_MAP: dict[str, str] = {
    "tenant": "tenant",
    "tenant_id": "tenant",
    "repo": "repo",
    "pr": "pr",
    "pr_key": "pr",
    "workflow": "workflow",
    "workflow_id": "workflow",
    "provider": "provider",
    "specialist": "specialist",
}

# Default call and token caps per BudgetMode; scaled upward for high/critical risk.
_MODE_CALL_TOKEN_CAPS: dict[BudgetMode, tuple[int, int]] = {
    BudgetMode.BUDGET: (6, 60_000),
    BudgetMode.BALANCED: (18, 200_000),
    BudgetMode.PRECISE: (40, 500_000),
    BudgetMode.ULTRA: (80, 1_200_000),
}

_RISK_MULT: dict[str, float] = {
    "low": 1.0,
    "normal": 1.0,
    "high": 1.5,
    "critical": 2.0,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_scope_key(scope_key: str) -> str:
    raw = str(scope_key or "").strip()
    if not raw:
        raise ValueError("scope_key must be non-empty")
    prefix, sep, rest = raw.partition(":")
    if sep and prefix in _DIM_PREFIX_MAP:
        norm_prefix = _DIM_PREFIX_MAP[prefix]
        norm_rest = rest.strip()
        if norm_prefix in ("repo", "pr", "provider", "specialist"):
            norm_rest = norm_rest.lower()
        return f"{norm_prefix}:{norm_rest}"
    return f"workflow:{raw}"


def _snapshot_storage_key(scope: str) -> str:
    return f"wf-budget:{scope}"


def _reservations_storage_key(scope: str) -> str:
    return f"wf-budget-res:{scope}"


@contextlib.contextmanager
def _optional_lock(backend: Any, key: str):
    lock_fn = getattr(backend, "lock", None)
    if callable(lock_fn):
        with lock_fn(key) as token:
            yield token
        return
    yield None


class UsageEvent(BaseModel):
    """One metered usage event across LLM, GitHub API, and sandbox execution."""

    event_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    recorded_at: str = Field(default_factory=_now_iso)
    tenant_id: str = "default"
    repo: str = ""
    pr_key: str = ""
    workflow_id: str = ""
    provider: str = ""
    model: str = ""
    specialist: str = ""

    llm_calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    #: Explicit USD cost for this event; ``None`` means cost is unknown and MUST
    #: NOT be treated as ``0.0`` when ``llm_calls > 0``.
    cost_usd: float | None = Field(default=None, ge=0.0)
    github_api_requests: int = Field(default=0, ge=0)
    sandbox_seconds: float = Field(default=0.0, ge=0.0)
    wall_clock_seconds: float = Field(default=0.0, ge=0.0)
    retry_count: int = Field(default=0, ge=0)
    agent_tasks: int = Field(default=0, ge=0)
    diff_chars: int = Field(default=0, ge=0)


class BudgetSnapshot(BaseModel):
    """Aggregated resource and cost counters for a single attribution scope."""

    scope: str = ""
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    known_cost_usd: float = 0.0
    unknown_cost_calls: int = 0
    github_api_requests: int = 0
    sandbox_seconds: float = 0.0
    wall_clock_seconds: float = 0.0
    retry_count: int = 0
    agent_tasks: int = 0
    diff_chars: int = 0
    reserved_calls: int = 0
    reserved_tokens: int = 0
    updated_at: str = Field(default_factory=_now_iso)

    @property
    def total_tokens(self) -> int:
        return int(self.input_tokens) + int(self.output_tokens)

    @property
    def cost_complete(self) -> bool:
        return int(self.unknown_cost_calls) == 0


class BudgetLedger:
    """Persistent multi-dimensional usage ledger with atomic reservations."""

    def __init__(self, backend: TaskBackend | Any | None = None) -> None:
        self.backend: Any = backend if backend is not None else InMemoryBackend()

    def _load_snapshot(self, scope: str) -> BudgetSnapshot:
        raw = self.backend.get(_snapshot_storage_key(scope))
        if raw is None:
            return BudgetSnapshot(scope=scope)
        try:
            snap = BudgetSnapshot.model_validate_json(raw)
            if not snap.scope:
                snap.scope = scope
            return snap
        except Exception:
            return BudgetSnapshot(scope=scope)

    def _save_snapshot(self, scope: str, snap: BudgetSnapshot) -> bool:
        snap.scope = scope
        snap.updated_at = _now_iso()
        res = self.backend.set(_snapshot_storage_key(scope), snap.model_dump_json())
        return res is not False

    def _load_reservations(self, scope: str) -> dict[str, dict[str, int]]:
        raw = self.backend.get(_reservations_storage_key(scope))
        if raw is None:
            return {}
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return {
                    str(k): {
                        "calls": max(0, int(v.get("calls", 0))),
                        "tokens": max(0, int(v.get("tokens", 0))),
                    }
                    for k, v in data.items()
                    if isinstance(v, dict)
                }
        except Exception:
            return {}
        return {}

    def _save_reservations(self, scope: str, reservations: dict[str, dict[str, int]]) -> bool:
        res = self.backend.set(_reservations_storage_key(scope), json.dumps(reservations))
        return res is not False

    def _event_marker_key(self, scope: str, event_id: str) -> str:
        return f"wf-budget-ev:{scope}:{event_id}"

    def _apply_event_to_scope(self, scope: str, event: UsageEvent) -> BudgetSnapshot:
        with _optional_lock(self.backend, f"lock:budget:{scope}"):
            marker_key = self._event_marker_key(scope, event.event_id) if event.event_id else ""
            if marker_key and self.backend.get(marker_key) is not None:
                return self._load_snapshot(scope)
            snap = self._load_snapshot(scope)
            snap.llm_calls += int(event.llm_calls)
            snap.input_tokens += int(event.input_tokens)
            snap.output_tokens += int(event.output_tokens)
            if event.cost_usd is not None:
                snap.known_cost_usd = round(snap.known_cost_usd + float(event.cost_usd), 8)
            elif event.llm_calls > 0:
                # Unknown pricing must be counted explicitly, never defaulted to $0.00.
                snap.unknown_cost_calls += int(event.llm_calls)
            snap.github_api_requests += int(event.github_api_requests)
            snap.sandbox_seconds = round(snap.sandbox_seconds + float(event.sandbox_seconds), 6)
            snap.wall_clock_seconds = round(snap.wall_clock_seconds + float(event.wall_clock_seconds), 6)
            snap.retry_count += int(event.retry_count)
            snap.agent_tasks += int(event.agent_tasks)
            snap.diff_chars += int(event.diff_chars)
            if not self._save_snapshot(scope, snap):
                raise RuntimeError(f"budget snapshot write refused for scope {scope}")
            if marker_key:
                self.backend.set(marker_key, "1")
            return snap

    def _scopes_for_event(self, event: UsageEvent) -> list[str]:
        scopes: list[str] = []
        pairs = (
            ("tenant", event.tenant_id),
            ("repo", event.repo),
            ("pr", event.pr_key),
            ("workflow", event.workflow_id),
            ("provider", event.provider),
            ("specialist", event.specialist),
        )
        for dim, value in pairs:
            cleaned = str(value or "").strip()
            if not cleaned:
                continue
            if dim in ("repo", "pr", "provider", "specialist"):
                cleaned = cleaned.lower()
            scopes.append(f"{dim}:{cleaned}")
        return scopes

    def record(self, event: UsageEvent | dict[str, Any]) -> UsageEvent:
        """Persist and aggregate one usage event across all populated scopes."""
        ev = event if isinstance(event, UsageEvent) else UsageEvent.model_validate(event)
        for scope in self._scopes_for_event(ev):
            self._apply_event_to_scope(scope, ev)
        return ev

    def snapshot(self, dimension: str, key: str) -> BudgetSnapshot:
        """Read the aggregated snapshot for ``(dimension, key)``."""
        norm_dim = _DIM_PREFIX_MAP.get(str(dimension or "").strip().lower())
        if norm_dim is None:
            raise ValueError(f"unknown budget dimension: {dimension!r}")
        cleaned = str(key or "").strip()
        if norm_dim in ("repo", "pr", "provider", "specialist"):
            cleaned = cleaned.lower()
        return self._load_snapshot(f"{norm_dim}:{cleaned}")

    def snapshot_for_scope(self, scope_key: str) -> BudgetSnapshot:
        """Read the aggregated snapshot for a normalized or workflow scope key."""
        return self._load_snapshot(_normalize_scope_key(scope_key))

    def reserve(
        self,
        scope_key: str,
        *,
        estimated_calls: int = 1,
        estimated_tokens: int = 0,
        max_calls: int | None = None,
        max_tokens: int | None = None,
    ) -> tuple[bool, str | None]:
        """Atomically reserve call/token capacity for ``scope_key``.

        Returns ``(True, reservation_id)`` if within budget or ``(False, None)``
        when the reservation would exceed ``max_calls`` or ``max_tokens``.
        """
        calls = max(0, int(estimated_calls))
        tokens = max(0, int(estimated_tokens))
        scope = _normalize_scope_key(scope_key)
        with _optional_lock(self.backend, f"lock:budget:{scope}"):
            snap = self._load_snapshot(scope)
            reservations = self._load_reservations(scope)
            active_calls = sum(r["calls"] for r in reservations.values())
            active_tokens = sum(r["tokens"] for r in reservations.values())
            projected_calls = snap.llm_calls + active_calls + calls
            projected_tokens = snap.total_tokens + active_tokens + tokens
            if max_calls is not None and projected_calls > int(max_calls):
                return False, None
            if max_tokens is not None and projected_tokens > int(max_tokens):
                return False, None
            reservation_id = f"res-{uuid.uuid4().hex[:12]}"
            reservations[reservation_id] = {"calls": calls, "tokens": tokens}
            snap.reserved_calls = active_calls + calls
            snap.reserved_tokens = active_tokens + tokens
            if not self._save_reservations(scope, reservations):
                return False, None
            if not self._save_snapshot(scope, snap):
                reservations.pop(reservation_id, None)
                self._save_reservations(scope, reservations)
                return False, None
            return True, reservation_id

    def release_reservation(self, scope_key: str, reservation_id: str) -> bool:
        """Release a previously acquired budget reservation."""
        if not reservation_id:
            return False
        scope = _normalize_scope_key(scope_key)
        with _optional_lock(self.backend, f"lock:budget:{scope}"):
            reservations = self._load_reservations(scope)
            if reservation_id not in reservations:
                return False
            removed = reservations.pop(reservation_id)
            snap = self._load_snapshot(scope)
            snap.reserved_calls = sum(r["calls"] for r in reservations.values())
            snap.reserved_tokens = sum(r["tokens"] for r in reservations.values())
            if not self._save_reservations(scope, reservations):
                return False
            if not self._save_snapshot(scope, snap):
                reservations[reservation_id] = removed
                self._save_reservations(scope, reservations)
                return False
            return True

    def workflow_budget_summary(
        self,
        workflow_id: str,
        *,
        budget_mode: str = "BALANCED",
        risk_band: str = "normal",
        max_calls: int | None = None,
        max_tokens: int | None = None,
        max_cost_usd: float | None = None,
    ) -> dict[str, Any]:
        """Compute honest remaining tasks, calls, tokens, and cost for a workflow."""
        cfg = budget_for(budget_mode, risk_band)
        base_calls, base_tokens = _MODE_CALL_TOKEN_CAPS[cfg.mode]
        mult = _RISK_MULT.get(cfg.risk_band, 1.0)
        eff_max_calls = int(max_calls) if max_calls is not None else int(round(base_calls * mult))
        eff_max_tokens = int(max_tokens) if max_tokens is not None else int(round(base_tokens * mult))

        snap = self.snapshot("workflow", workflow_id)
        remaining_tasks = cfg.max_agent_tasks - snap.agent_tasks
        remaining_calls = eff_max_calls - (snap.llm_calls + snap.reserved_calls)
        remaining_tokens = eff_max_tokens - (snap.total_tokens + snap.reserved_tokens)
        cost_complete = snap.unknown_cost_calls == 0

        remaining_cost_usd: float | None = None
        known_cost_remaining_usd: float | None = None
        if max_cost_usd is not None:
            known_cost_remaining_usd = round(float(max_cost_usd) - snap.known_cost_usd, 8)
            if cost_complete:
                remaining_cost_usd = known_cost_remaining_usd

        exhausted = (
            remaining_calls <= 0
            or remaining_tokens <= 0
            or remaining_tasks <= 0
            or (max_cost_usd is not None and snap.known_cost_usd >= float(max_cost_usd))
        )
        return {
            "workflow_id": workflow_id,
            "mode": cfg.mode.value,
            "risk_band": cfg.risk_band,
            "mandatory_gates_enforced": cfg.mandatory_gates_enforced,
            "max_agent_tasks": cfg.max_agent_tasks,
            "spent_agent_tasks": snap.agent_tasks,
            "remaining_agent_tasks": remaining_tasks,
            "diff_char_budget": cfg.diff_char_budget,
            "spent_diff_chars": snap.diff_chars,
            "remaining_diff_chars": cfg.diff_char_budget - snap.diff_chars,
            "max_calls": eff_max_calls,
            "spent_calls": snap.llm_calls,
            "reserved_calls": snap.reserved_calls,
            "remaining_calls": remaining_calls,
            "max_tokens": eff_max_tokens,
            "input_tokens": snap.input_tokens,
            "output_tokens": snap.output_tokens,
            "spent_tokens": snap.total_tokens,
            "reserved_tokens": snap.reserved_tokens,
            "remaining_tokens": remaining_tokens,
            "known_cost_usd": snap.known_cost_usd,
            "unknown_cost_calls": snap.unknown_cost_calls,
            "cost_complete": cost_complete,
            "max_cost_usd": float(max_cost_usd) if max_cost_usd is not None else None,
            "remaining_cost_usd": remaining_cost_usd,
            "known_cost_remaining_usd": known_cost_remaining_usd,
            "github_api_requests": snap.github_api_requests,
            "sandbox_seconds": snap.sandbox_seconds,
            "wall_clock_seconds": snap.wall_clock_seconds,
            "retry_count": snap.retry_count,
            "exhausted": exhausted,
        }
