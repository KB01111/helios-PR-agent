"""Production workflow orchestrator: typed TaskGraph DAG, durable outbox, DLQ,
fenced concurrent execution, and checkpoint-based restart recovery.

Implements Helios spec Sections 4, 7, and 11 on top of ``workflow.taskmaster``
using only stdlib + Pydantic so it stays standalone-importable without Redis or
FastAPI.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Awaitable, Callable, Iterable

from pydantic import BaseModel, Field, field_validator, model_validator

try:  # package import (backend.workflow.orchestrator or workflow.orchestrator)
    from .taskmaster import (
        ALLOWED_TRANSITIONS,
        TERMINAL_STAGES,
        InMemoryBackend,
        Stage,
        TaskBackend,
        TaskMaster,
        TaskRecord,
    )
except ImportError:  # pragma: no cover - standalone import fallback
    from workflow.taskmaster import (  # type: ignore[no-redef]
        ALLOWED_TRANSITIONS,
        TERMINAL_STAGES,
        InMemoryBackend,
        Stage,
        TaskBackend,
        TaskMaster,
        TaskRecord,
    )

_log = logging.getLogger("pr-agent.workflow.orchestrator")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def graph_key(task_id: str) -> str:
    return f"wfgraph:{task_id}"


def outbox_key(idempotency_key: str) -> str:
    return f"wfoutbox:{idempotency_key}"


def dlq_key(task_id: str, subtask_id: str) -> str:
    return f"wfdlq:{task_id}:{subtask_id}"


@contextlib.contextmanager
def _optional_lock(backend: Any, key: str):
    lock_fn = getattr(backend, "lock", None)
    if callable(lock_fn):
        with lock_fn(key) as tok:
            yield tok
        return
    yield None


# ---------------------------------------------------------------------------
# Backoff
# ---------------------------------------------------------------------------


def backoff_delay_s(
    attempt: int,
    base_s: float = 0.5,
    max_s: float = 30.0,
    jitter_fn: Callable[[], float] | None = None,
) -> float:
    """Deterministic exponential backoff with bounded jitter.

    ``attempt`` is 1-based (1 -> ``base_s``, 2 -> ``2 * base_s``, ...), capped
    at ``max_s``. When ``jitter_fn`` is provided it should return a float in
    ``[0.0, 1.0]``; otherwise a deterministic hash-like spread derived from
    ``attempt`` is used so callers remain reproducible without non-crypto RNG.
    """
    n = max(1, int(attempt))
    base = max(0.0, float(base_s))
    cap = max(base, float(max_s))
    raw = min(cap, base * (2 ** (n - 1)))
    if jitter_fn is not None:
        jitter = max(0.0, min(1.0, float(jitter_fn())))
    else:
        jitter = ((n * 2654435761) % 1000) / 1000.0
    delay = raw * (1.0 + 0.25 * jitter)
    return min(cap, round(delay, 6))


# ---------------------------------------------------------------------------
# Typed SubTask contract & DAG TaskGraph
# ---------------------------------------------------------------------------


class SubTaskStatus(str, Enum):
    PLANNED = "PLANNED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    DEAD_LETTER = "DEAD_LETTER"
    STALE = "STALE"


_TERMINAL_SUBTASK_STATUSES = frozenset(
    {
        SubTaskStatus.COMPLETED,
        SubTaskStatus.VERIFIED,
        SubTaskStatus.FAILED,
        SubTaskStatus.CANCELLED,
        SubTaskStatus.DEAD_LETTER,
        SubTaskStatus.STALE,
    }
)

_SATISFIED_DEPENDENCY_STATUSES = frozenset(
    {SubTaskStatus.COMPLETED, SubTaskStatus.VERIFIED}
)

_FORBIDDEN_TOOL_WILDCARDS = frozenset({"*", "all", "unlimited", "any"})


class SubTaskSpec(BaseModel):
    """Typed Section 4 subtask contract executed inside a TaskGraph."""

    subtask_id: str
    task_id: str
    tenant_id: str = "default"
    installation_id: int | None = None
    repo_id: int | None = None
    repo: str
    pr_number: int
    head_sha: str
    base_sha: str | None = None
    generation: int = 1
    stage: str = Stage.NEW.value
    assigned_agent: str
    mission: str = ""
    allowed_tools: list[str] = Field(default_factory=list)
    input_refs: list[str] = Field(default_factory=list)
    output_schema: str = "json"
    dependencies: list[str] = Field(default_factory=list)
    budget_allocation: dict[str, Any] = Field(default_factory=dict)
    deadline_s: float = Field(default=300.0, gt=0)
    attempt_count: int = Field(default=0, ge=0)
    max_attempts: int = Field(default=3, ge=1)
    idempotency_key: str = ""
    evidence_refs: list[str] = Field(default_factory=list)
    status: SubTaskStatus = SubTaskStatus.PLANNED
    error: str | None = None
    output: dict[str, Any] | None = None
    started_at: str | None = None
    completed_at: str | None = None

    @field_validator("stage", mode="before")
    @classmethod
    def _coerce_stage(cls, value: Any) -> str:
        if isinstance(value, Stage):
            return value.value
        return str(getattr(value, "value", value))

    @field_validator("allowed_tools", mode="after")
    @classmethod
    def _reject_unlimited_tools(cls, tools: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for tool in tools:
            name = str(tool or "").strip()
            if not name:
                continue
            if name.lower() in _FORBIDDEN_TOOL_WILDCARDS:
                raise ValueError(
                    f"SubTaskSpec.allowed_tools must be explicitly scoped; wildcard {name!r} is forbidden"
                )
            if name not in seen:
                seen.add(name)
                cleaned.append(name)
        return cleaned

    @model_validator(mode="after")
    def _default_idempotency_key(self) -> "SubTaskSpec":
        if not self.idempotency_key:
            self.idempotency_key = f"{self.task_id}:{self.subtask_id}:gen{self.generation}"
        return self


class TaskGraph:
    """Validated acyclic DAG of :class:`SubTaskSpec` nodes.

    Supports dependency readiness queries, failure/cancellation propagation,
    persistence under ``wfgraph:{task_id}``, and dashboard rendering output.
    """

    def __init__(
        self,
        task_id: str,
        nodes: Iterable[SubTaskSpec] | dict[str, SubTaskSpec] | None = None,
    ) -> None:
        self.task_id = str(task_id)
        self.nodes: dict[str, SubTaskSpec] = {}
        self.updated_at: str = _now_iso()
        if isinstance(nodes, dict):
            for nid, spec in nodes.items():
                if not isinstance(spec, SubTaskSpec):
                    spec = SubTaskSpec.model_validate(spec)
                if spec.subtask_id != nid:
                    raise ValueError(f"Node key {nid!r} does not match subtask_id {spec.subtask_id!r}")
                self._insert_node(spec)
        elif nodes is not None:
            for spec in nodes:
                if not isinstance(spec, SubTaskSpec):
                    spec = SubTaskSpec.model_validate(spec)
                self._insert_node(spec)
        if self.nodes:
            self.validate()

    def _insert_node(self, spec: SubTaskSpec) -> None:
        if spec.subtask_id in self.nodes:
            raise ValueError(f"Duplicate subtask_id {spec.subtask_id!r} in TaskGraph")
        if spec.task_id != self.task_id:
            raise ValueError(
                f"SubTaskSpec {spec.subtask_id!r} belongs to task {spec.task_id!r}, expected {self.task_id!r}"
            )
        self.nodes[spec.subtask_id] = spec

    def add_node(self, spec: SubTaskSpec) -> None:
        self._insert_node(spec)
        self.updated_at = _now_iso()

    def get(self, subtask_id: str) -> SubTaskSpec | None:
        return self.nodes.get(subtask_id)

    def __len__(self) -> int:
        return len(self.nodes)

    def __contains__(self, subtask_id: object) -> bool:
        return subtask_id in self.nodes

    def validate(self) -> list[str]:
        """Validate DAG integrity; raises ``ValueError`` on missing dep or cycle.

        Returns the deterministic topological order of subtask IDs.
        """
        for nid, node in self.nodes.items():
            for dep in node.dependencies:
                if dep == nid:
                    raise ValueError(f"Self-dependency detected on subtask {nid!r}")
                if dep not in self.nodes:
                    raise ValueError(f"Subtask {nid!r} depends on missing subtask {dep!r}")
        return self.topological_order()

    def topological_order(self) -> list[str]:
        """Return deterministic topological order; raises ``ValueError`` on cycle."""
        in_degree: dict[str, int] = {nid: 0 for nid in self.nodes}
        dependents: dict[str, list[str]] = {nid: [] for nid in self.nodes}
        for nid, node in self.nodes.items():
            for dep in node.dependencies:
                if dep not in self.nodes:
                    raise ValueError(f"Subtask {nid!r} depends on missing subtask {dep!r}")
                in_degree[nid] += 1
                dependents[dep].append(nid)

        queue: deque[str] = deque(nid for nid, deg in in_degree.items() if deg == 0)
        order: list[str] = []
        while queue:
            cur = queue.popleft()
            order.append(cur)
            for child in dependents[cur]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    queue.append(child)

        if len(order) != len(self.nodes):
            cycle_nodes = sorted(nid for nid, deg in in_degree.items() if deg > 0)
            raise ValueError(f"Cycle detected in TaskGraph involving subtasks: {cycle_nodes}")
        return order

    def dependents_of(self, subtask_id: str) -> list[str]:
        """Return all transitive downstream subtask IDs depending on ``subtask_id``."""
        direct: dict[str, list[str]] = {nid: [] for nid in self.nodes}
        for nid, node in self.nodes.items():
            for dep in node.dependencies:
                if dep in direct:
                    direct[dep].append(nid)
        visited: list[str] = []
        seen: set[str] = set()
        q: deque[str] = deque(direct.get(subtask_id, []))
        while q:
            cur = q.popleft()
            if cur in seen:
                continue
            seen.add(cur)
            visited.append(cur)
            for nxt in direct.get(cur, []):
                if nxt not in seen:
                    q.append(nxt)
        return visited

    def ready_nodes(self) -> list[SubTaskSpec]:
        """Nodes currently PLANNED whose dependencies are all COMPLETED/VERIFIED."""
        ready: list[SubTaskSpec] = []
        for node in self.nodes.values():
            if node.status is not SubTaskStatus.PLANNED:
                continue
            if all(
                self.nodes[dep].status in _SATISFIED_DEPENDENCY_STATUSES
                for dep in node.dependencies
            ):
                ready.append(node)
        return ready

    def mark_failed(
        self,
        subtask_id: str,
        error: str | None = None,
        *,
        dead_letter: bool = False,
    ) -> list[str]:
        """Mark a node FAILED (or DEAD_LETTER) and cancel planned dependents."""
        node = self.nodes.get(subtask_id)
        if node is None:
            raise KeyError(f"Unknown subtask {subtask_id!r}")
        now = _now_iso()
        node.status = SubTaskStatus.DEAD_LETTER if dead_letter else SubTaskStatus.FAILED
        node.error = error or node.error or "failed"
        node.completed_at = now
        cancelled: list[str] = []
        for dep_id in self.dependents_of(subtask_id):
            dep_node = self.nodes[dep_id]
            if dep_node.status is SubTaskStatus.PLANNED:
                dep_node.status = SubTaskStatus.CANCELLED
                dep_node.error = f"dependency_failed:{subtask_id}"
                dep_node.completed_at = now
                cancelled.append(dep_id)
        self.updated_at = now
        return cancelled

    def mark_cancelled(self, subtask_id: str, reason: str = "cancelled") -> list[str]:
        """Mark a node CANCELLED and propagate CANCELLED to planned dependents."""
        node = self.nodes.get(subtask_id)
        if node is None:
            raise KeyError(f"Unknown subtask {subtask_id!r}")
        now = _now_iso()
        node.status = SubTaskStatus.CANCELLED
        node.error = reason
        node.completed_at = now
        cancelled: list[str] = []
        for dep_id in self.dependents_of(subtask_id):
            dep_node = self.nodes[dep_id]
            if dep_node.status is SubTaskStatus.PLANNED:
                dep_node.status = SubTaskStatus.CANCELLED
                dep_node.error = f"dependency_cancelled:{subtask_id}"
                dep_node.completed_at = now
                cancelled.append(dep_id)
        self.updated_at = now
        return cancelled

    def mark_stale(self, reason: str = "stale_head") -> list[str]:
        """Mark all non-terminal nodes STALE (e.g., on head/base superseding)."""
        now = _now_iso()
        affected: list[str] = []
        for nid, node in self.nodes.items():
            if node.status not in _TERMINAL_SUBTASK_STATUSES:
                node.status = SubTaskStatus.STALE
                node.error = reason
                node.completed_at = now
                affected.append(nid)
        self.updated_at = now
        return affected

    def is_complete(self) -> bool:
        return all(node.status in _TERMINAL_SUBTASK_STATUSES for node in self.nodes.values())

    def has_failures(self) -> bool:
        return any(
            node.status in (SubTaskStatus.FAILED, SubTaskStatus.DEAD_LETTER)
            for node in self.nodes.values()
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize graph for persistence (``wfgraph:{task_id}``) and dashboard rendering."""
        order = self.topological_order() if self.nodes else []
        edges: list[dict[str, str]] = []
        counts: dict[str, int] = {}
        for nid in order:
            node = self.nodes[nid]
            st = node.status.value
            counts[st] = counts.get(st, 0) + 1
            for dep in node.dependencies:
                edges.append({"from": dep, "to": nid})
        return {
            "task_id": self.task_id,
            "nodes": [self.nodes[nid].model_dump(mode="json") for nid in order],
            "edges": edges,
            "topological_order": order,
            "summary": {
                "total": len(self.nodes),
                "complete": self.is_complete(),
                "has_failures": self.has_failures(),
                "by_status": counts,
            },
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskGraph":
        task_id = str(data["task_id"])
        raw_nodes = data.get("nodes") or []
        specs: list[SubTaskSpec] = []
        if isinstance(raw_nodes, dict):
            for spec_data in raw_nodes.values():
                specs.append(SubTaskSpec.model_validate(spec_data))
        elif isinstance(raw_nodes, list):
            for spec_data in raw_nodes:
                specs.append(SubTaskSpec.model_validate(spec_data))
        graph = cls(task_id=task_id, nodes=specs)
        if data.get("updated_at"):
            graph.updated_at = str(data["updated_at"])
        return graph

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> "TaskGraph":
        return cls.from_dict(json.loads(raw))

    def save(self, backend: TaskBackend) -> bool:
        self.updated_at = _now_iso()
        with _optional_lock(backend, f"wflock:graph:{self.task_id}"):
            return backend.set(graph_key(self.task_id), self.to_json()) is not False

    @classmethod
    def load(cls, backend: TaskBackend, task_id: str) -> "TaskGraph | None":
        raw = backend.get(graph_key(task_id))
        if raw is None:
            return None
        return cls.from_json(raw)


# ---------------------------------------------------------------------------
# Dead-Letter Queue (wfdlq:{task_id}:{subtask_id})
# ---------------------------------------------------------------------------


class DeadLetterEntry(BaseModel):
    key: str
    task_id: str
    subtask_id: str
    reason: str
    payload: dict[str, Any] = Field(default_factory=dict)
    replayed: bool = False
    replay_count: int = 0
    created_at: str = Field(default_factory=_now_iso)
    replayed_at: str | None = None


class DeadLetterQueue:
    """Durable dead-letter queue for exhausted subtasks and outbox items."""

    def __init__(self, backend: TaskBackend | None = None) -> None:
        self.backend: TaskBackend = backend or InMemoryBackend()

    def record_dead_letter(
        self,
        task_id: str,
        subtask_id: str,
        reason: str,
        payload: dict[str, Any] | None = None,
    ) -> DeadLetterEntry:
        key = dlq_key(task_id, subtask_id)
        entry = DeadLetterEntry(
            key=key,
            task_id=task_id,
            subtask_id=subtask_id,
            reason=str(reason or "exhausted"),
            payload=dict(payload or {}),
        )
        self.backend.set(key, entry.model_dump_json())
        return entry

    def get(self, key: str) -> DeadLetterEntry | None:
        raw = self.backend.get(key)
        if raw is None:
            return None
        try:
            return DeadLetterEntry.model_validate_json(raw)
        except Exception:
            return None

    def list_dead_letters(self, limit: int = 50) -> list[DeadLetterEntry]:
        entries: list[DeadLetterEntry] = []
        for key in self.backend.keys("wfdlq:*"):
            raw = self.backend.get(key)
            if raw is None:
                continue
            try:
                entries.append(DeadLetterEntry.model_validate_json(raw))
            except Exception:  # nosec B112 - skip malformed stored entry
                continue
        entries.sort(key=lambda e: (e.created_at, e.key))
        return entries[: max(0, int(limit))]

    def replay_dead_letter(self, key: str) -> DeadLetterEntry | None:
        """Mark a dead-letter entry for replay and reset its subtask or outbox entry if present."""
        with _optional_lock(self.backend, f"wflock:dlq:{key}"):
            entry = self.get(key)
            if entry is None:
                return None

            # Outbox dead letters reset their DurableOutbox row under its claim lock
            # before marking the DLQ entry replayed so publish_pending selects it again.
            if entry.subtask_id.startswith("outbox:"):
                idem_key = entry.subtask_id[len("outbox:"):]
                ob_key = outbox_key(idem_key)
                with _optional_lock(self.backend, f"wflock:outbox:{idem_key}"):
                    raw_ob = self.backend.get(ob_key)
                    if raw_ob is not None:
                        try:
                            ob_entry = OutboxEntry.model_validate_json(raw_ob)
                            ob_entry.status = OutboxStatus.PENDING
                            ob_entry.attempts = 0
                            ob_entry.claim_token = None
                            ob_entry.claim_expires_at = None
                            ob_entry.last_error = None
                            if self.backend.set(ob_key, ob_entry.model_dump_json()) is False:
                                return None
                        except Exception:
                            return None
            else:
                # If a persisted TaskGraph exists for this task, reset the dead-lettered
                # node (and dependents cancelled solely because of it) back to PLANNED.
                graph = TaskGraph.load(self.backend, entry.task_id)
                if graph is not None and entry.subtask_id in graph:
                    node = graph.nodes[entry.subtask_id]
                    node.status = SubTaskStatus.PLANNED
                    node.attempt_count = 0
                    node.error = None
                    node.started_at = None
                    node.completed_at = None
                    cancel_marker = f"dependency_failed:{entry.subtask_id}"
                    for dep_id in graph.dependents_of(entry.subtask_id):
                        dep_node = graph.nodes[dep_id]
                        if (
                            dep_node.status is SubTaskStatus.CANCELLED
                            and dep_node.error == cancel_marker
                        ):
                            dep_node.status = SubTaskStatus.PLANNED
                            dep_node.error = None
                            dep_node.completed_at = None
                    graph.save(self.backend)

            entry.replayed = True
            entry.replay_count += 1
            entry.replayed_at = _now_iso()
            self.backend.set(key, entry.model_dump_json())
            return entry


# ---------------------------------------------------------------------------
# Durable Outbox (wfoutbox:{idempotency_key})
# ---------------------------------------------------------------------------


class OutboxStatus(str, Enum):
    PENDING = "pending"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    SUPERSEDED_SKIPPED = "superseded_skipped"
    FAILED = "failed"
    DEAD_LETTER = "dead_letter"


def _parse_iso_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        raw = str(ts).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def _is_claim_expired(entry: "OutboxEntry", *, now: datetime | None = None) -> bool:
    if not entry.claim_expires_at:
        return True
    exp = _parse_iso_utc(entry.claim_expires_at)
    if exp is None:
        return True
    cur = now if now is not None else datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    return exp <= cur


class OutboxEntry(BaseModel):
    idempotency_key: str
    task_id: str
    repo: str
    pr_number: int
    head_sha: str
    generation: int = 1
    kind: str = "publish"
    payload: dict[str, Any] = Field(default_factory=dict)
    status: OutboxStatus = OutboxStatus.PENDING
    attempts: int = 0
    max_attempts: int = Field(default=3, ge=1)
    last_error: str | None = None
    claim_token: str | None = None
    claim_expires_at: str | None = None
    created_at: str = Field(default_factory=_now_iso)
    published_at: str | None = None

    @field_validator("status", mode="before")
    @classmethod
    def _coerce_status(cls, value: Any) -> OutboxStatus:
        if isinstance(value, OutboxStatus):
            return value
        return OutboxStatus(str(getattr(value, "value", value)).strip().lower())


async def _invoke_maybe_async(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    res = fn(*args, **kwargs)
    if inspect.isawaitable(res):
        return await res
    return res


async def _check_live_head(
    live_head_checker: Callable[..., Any], entry: OutboxEntry
) -> tuple[str | None, int | None]:
    """Call ``live_head_checker`` accepting either ``(repo, pr_number)`` or ``(entry,)``."""
    try:
        sig = inspect.signature(live_head_checker)
        positional = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        if not has_varargs and len(positional) == 1:
            result = await _invoke_maybe_async(live_head_checker, entry)
        else:
            result = await _invoke_maybe_async(live_head_checker, entry.repo, entry.pr_number)
    except (TypeError, ValueError):
        result = await _invoke_maybe_async(live_head_checker, entry.repo, entry.pr_number)

    if isinstance(result, dict):
        live_head = result.get("head_sha")
        live_gen = result.get("generation")
        return (
            str(live_head) if live_head is not None else None,
            int(live_gen) if live_gen is not None else None,
        )
    if isinstance(result, tuple) and len(result) >= 2:
        return (
            str(result[0]) if result[0] is not None else None,
            int(result[1]) if result[1] is not None else None,
        )
    return (str(result) if result is not None else None, None)


class DurableOutbox:
    """Idempotent durable outbound publication queue (``wfoutbox:{idempotency_key}``).

    Guarantees at-most-once publication per idempotency key across retries and
    restarts, and verifies live head SHA + task generation before publishing.
    """

    def __init__(
        self,
        backend: TaskBackend | None = None,
        *,
        taskmaster: TaskMaster | None = None,
        dlq: DeadLetterQueue | None = None,
        claim_ttl_s: float = 60.0,
    ) -> None:
        self.backend: TaskBackend = backend or InMemoryBackend()
        self.taskmaster = taskmaster
        self.dlq = dlq
        self.claim_ttl_s = max(0.01, float(claim_ttl_s))

    def enqueue(self, entry: OutboxEntry | dict[str, Any]) -> tuple[OutboxEntry, bool]:
        """NX-enqueue an outbound entry; duplicate idempotency_key returns existing unchanged."""
        item = entry if isinstance(entry, OutboxEntry) else OutboxEntry.model_validate(entry)
        key = outbox_key(item.idempotency_key)
        with _optional_lock(self.backend, f"wflock:outbox:{item.idempotency_key}"):
            if self.backend.nx_set(key, item.model_dump_json()):
                return item, True
            existing = self.get(item.idempotency_key)
            return (existing, False) if existing is not None else (item, False)

    def get(self, idempotency_key: str) -> OutboxEntry | None:
        raw = self.backend.get(outbox_key(idempotency_key))
        if raw is None:
            return None
        try:
            return OutboxEntry.model_validate_json(raw)
        except Exception:
            return None

    def list_entries(self, *, status: str | OutboxStatus | None = None) -> list[OutboxEntry]:
        wanted = str(getattr(status, "value", status)).strip().lower() if status is not None else None
        out: list[OutboxEntry] = []
        for key in self.backend.keys("wfoutbox:*"):
            raw = self.backend.get(key)
            if raw is None:
                continue
            try:
                item = OutboxEntry.model_validate_json(raw)
            except Exception:  # nosec B112 - skip malformed stored entry
                continue
            if wanted is None or item.status.value == wanted:
                out.append(item)
        out.sort(key=lambda e: (e.created_at, e.idempotency_key))
        return out

    def _is_superseded_in_taskmaster(self, entry: OutboxEntry) -> str | None:
        if self.taskmaster is None:
            return None
        task = self.taskmaster.get_task(entry.task_id)
        if task is not None:
            if task.stage is Stage.SUPERSEDED:
                return "task_superseded"
            if task.cancelled:
                return "task_cancelled"
            if task.generation != entry.generation:
                return f"generation_mismatch:{task.generation}!={entry.generation}"
            if task.head_sha.lower() != entry.head_sha.lower():
                return f"head_mismatch:{task.head_sha}!={entry.head_sha}"
        current = self.taskmaster.current_task(entry.repo, entry.pr_number)
        if current is not None:
            if current.head_sha.lower() != entry.head_sha.lower():
                return f"pointer_head_advanced:{current.head_sha}"
            if current.generation != entry.generation:
                return f"pointer_generation_advanced:{current.generation}"
            if current.task_id != entry.task_id:
                return f"pointer_task_changed:{current.task_id}"
        return None

    async def publish_pending(
        self,
        publisher: Callable[[OutboxEntry], Any],
        *,
        live_head_checker: Callable[..., Any] | None = None,
        claim_ttl_s: float | None = None,
    ) -> list[OutboxEntry]:
        """Publish all pending (or stale-claimed) entries after verifying live head SHA and generation.

        Never holds backend locks across ``await``: uses a short locked CAS claim
        (``OutboxStatus.PUBLISHING`` + ``claim_token`` + ``claim_expires_at``),
        releases the lock for async checks/publishing, then re-acquires the lock
        to verify ``claim_token`` and finalize the entry.
        """
        ttl = self.claim_ttl_s if claim_ttl_s is None else max(0.01, float(claim_ttl_s))
        now_scan = datetime.now(timezone.utc)
        candidates = [
            item
            for item in self.list_entries()
            if item.status is OutboxStatus.PENDING
            or (item.status is OutboxStatus.PUBLISHING and _is_claim_expired(item, now=now_scan))
        ]

        processed: list[OutboxEntry] = []
        for candidate in candidates:
            key = outbox_key(candidate.idempotency_key)
            claim_token = uuid.uuid4().hex
            claimed_entry: OutboxEntry | None = None
            superseded_entry: OutboxEntry | None = None

            # Phase 1: short locked CAS claim (no await inside lock)
            with _optional_lock(self.backend, f"wflock:outbox:{candidate.idempotency_key}"):
                entry = self.get(candidate.idempotency_key)
                if entry is None:
                    continue
                now = datetime.now(timezone.utc)
                if entry.status is OutboxStatus.PENDING:
                    pass
                elif entry.status is OutboxStatus.PUBLISHING and _is_claim_expired(entry, now=now):
                    pass
                else:
                    continue

                stale_reason = self._is_superseded_in_taskmaster(entry)
                if stale_reason is not None:
                    entry.status = OutboxStatus.SUPERSEDED_SKIPPED
                    entry.last_error = stale_reason
                    entry.claim_token = None
                    entry.claim_expires_at = None
                    self.backend.set(key, entry.model_dump_json())
                    superseded_entry = entry
                else:
                    entry.status = OutboxStatus.PUBLISHING
                    entry.claim_token = claim_token
                    entry.claim_expires_at = (now + timedelta(seconds=ttl)).isoformat()
                    self.backend.set(key, entry.model_dump_json())
                    claimed_entry = entry.model_copy(deep=True)

            if superseded_entry is not None:
                processed.append(superseded_entry)
                continue
            if claimed_entry is None:
                continue

            # Phase 2: async live-head check & publish outside any backend lock
            stale_reason = None
            error_msg: str | None = None
            if live_head_checker is not None:
                try:
                    live_head, live_gen = await _check_live_head(live_head_checker, claimed_entry)
                except Exception as exc:
                    error_msg = f"live_head_check_failed:{type(exc).__name__}: {exc}"
                else:
                    if live_head is not None and live_head.lower() != claimed_entry.head_sha.lower():
                        stale_reason = f"stale_live_head:{live_head}"
                    elif live_gen is not None and live_gen != claimed_entry.generation:
                        stale_reason = f"stale_live_generation:{live_gen}"

            if stale_reason is None and error_msg is None:
                stale_reason = self._is_superseded_in_taskmaster(claimed_entry)

            if stale_reason is None and error_msg is None:
                # At-least-once delivery across worker restarts: publishers must propagate
                # ``claimed_entry.idempotency_key`` to the receiver for deduplication.
                try:
                    await _invoke_maybe_async(publisher, claimed_entry)
                except Exception as exc:
                    error_msg = f"{type(exc).__name__}: {exc}"

            # Phase 3: short locked CAS finalize comparing claim_token
            finalized: OutboxEntry | None = None
            with _optional_lock(self.backend, f"wflock:outbox:{candidate.idempotency_key}"):
                current = self.get(candidate.idempotency_key)
                if current is None or current.claim_token != claim_token:
                    continue
                current.claim_token = None
                current.claim_expires_at = None
                if stale_reason is not None:
                    current.status = OutboxStatus.SUPERSEDED_SKIPPED
                    current.last_error = stale_reason
                elif error_msg is not None:
                    current.attempts += 1
                    current.last_error = error_msg
                    if current.attempts >= current.max_attempts:
                        current.status = OutboxStatus.DEAD_LETTER
                        if self.dlq is not None:
                            self.dlq.record_dead_letter(
                                current.task_id,
                                f"outbox:{current.idempotency_key}",
                                current.last_error,
                                current.model_dump(mode="json"),
                            )
                    else:
                        current.status = OutboxStatus.PENDING
                else:
                    current.attempts += 1
                    current.status = OutboxStatus.PUBLISHED
                    current.published_at = _now_iso()
                    current.last_error = None
                self.backend.set(key, current.model_dump_json())
                finalized = current
            if finalized is not None:
                processed.append(finalized)
        return processed


# ---------------------------------------------------------------------------
# WorkflowOrchestrator
# ---------------------------------------------------------------------------


class OrchestrationResult(BaseModel):
    task_id: str
    head_sha: str
    generation: int
    final_stage: str
    completed_nodes: list[str] = Field(default_factory=list)
    failed_nodes: list[str] = Field(default_factory=list)
    dead_letter_nodes: list[str] = Field(default_factory=list)
    cancelled_nodes: list[str] = Field(default_factory=list)
    stale_nodes: list[str] = Field(default_factory=list)
    skipped_from_checkpoint: list[str] = Field(default_factory=list)
    fenced: bool = False
    fence_reason: str | None = None
    graph: dict[str, Any] = Field(default_factory=dict)


ExecutorFn = Callable[..., Any]
ExecutorMap = dict[str, ExecutorFn]


def _resolve_executor(executor: ExecutorFn | ExecutorMap, spec: SubTaskSpec) -> ExecutorFn:
    if callable(executor):
        return executor
    if isinstance(executor, dict):
        for key in (spec.subtask_id, spec.assigned_agent, "*"):
            fn = executor.get(key)
            if callable(fn):
                return fn
    raise KeyError(f"No executor registered for subtask={spec.subtask_id!r} agent={spec.assigned_agent!r}")


async def _call_scoped_executor(fn: ExecutorFn, spec: SubTaskSpec) -> Any:
    """Invoke ``fn`` with an explicitly scoped copy of ``spec`` (never unlimited tools)."""
    scoped_spec = spec.model_copy(deep=True)
    scoped_tools = list(scoped_spec.allowed_tools)
    scoped_mission = str(scoped_spec.mission)

    kwargs: dict[str, Any] = {}
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_varkw or "allowed_tools" in params:
            kwargs["allowed_tools"] = scoped_tools
        if has_varkw or "mission" in params:
            kwargs["mission"] = scoped_mission
    except (TypeError, ValueError):
        pass

    coro_or_val = fn(scoped_spec, **kwargs)
    if inspect.isawaitable(coro_or_val):
        return await asyncio.wait_for(coro_or_val, timeout=spec.deadline_s)
    return coro_or_val


class WorkflowOrchestrator:
    """Executes a :class:`TaskGraph` against :class:`TaskMaster` with:

    - Bounded concurrent execution of ready DAG nodes (``asyncio.gather``)
    - Explicit scoped mission and ``allowed_tools`` per subtask
    - Head-SHA and generation fencing before commits and stage transitions
    - Bounded retries with deterministic exponential backoff + jitter -> DLQ
    - Per-node checkpoint persistence under ``wfgraph:{task_id}`` for restart recovery
    """

    def __init__(
        self,
        taskmaster: TaskMaster,
        *,
        max_concurrency: int = 4,
        lease_owner: str | None = None,
        lease_ttl_s: int = 300,
        backoff_base_s: float = 0.05,
        backoff_max_s: float = 5.0,
        jitter_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        outbox: DurableOutbox | None = None,
        dlq: DeadLetterQueue | None = None,
    ) -> None:
        self.taskmaster = taskmaster
        self.backend = taskmaster.backend
        self.max_concurrency = max(1, int(max_concurrency))
        self.lease_owner = lease_owner or f"orchestrator-{uuid.uuid4().hex[:8]}"
        self.lease_ttl_s = max(1, int(lease_ttl_s))
        self.backoff_base_s = float(backoff_base_s)
        self.backoff_max_s = float(backoff_max_s)
        self.jitter_fn = jitter_fn
        self.sleep_fn: Callable[[float], Awaitable[None]] = sleep_fn or asyncio.sleep
        self.dlq = dlq or DeadLetterQueue(self.backend)
        self.outbox = outbox or DurableOutbox(self.backend, taskmaster=taskmaster, dlq=self.dlq)

    def _check_fence(
        self,
        task_id: str,
        expected_head_sha: str,
        expected_generation: int,
        lease_token: str | None,
    ) -> tuple[TaskRecord | None, str | None]:
        rec = self.taskmaster.get_task(task_id)
        if rec is None:
            return None, "task_not_found"
        if rec.stage is Stage.SUPERSEDED:
            return rec, "task_superseded"
        if rec.cancelled:
            return rec, f"task_cancelled:{rec.cancel_reason or 'cancelled'}"
        if rec.head_sha.lower() != expected_head_sha.lower():
            return rec, f"head_sha_mismatch:{rec.head_sha}"
        if rec.generation != expected_generation:
            return rec, f"generation_mismatch:{rec.generation}!={expected_generation}"
        if lease_token is not None and rec.lease_token != lease_token:
            return rec, "lease_lost"
        cur = self.taskmaster.current_task(rec.repo, rec.pr_number)
        if cur is not None:
            if cur.task_id != task_id:
                return rec, f"superseded_by_current_task:{cur.task_id}"
            if cur.head_sha.lower() != expected_head_sha.lower():
                return rec, f"head_sha_advanced:{cur.head_sha}"
            if cur.generation != expected_generation:
                return rec, f"generation_advanced:{cur.generation}"
        return rec, None

    def _merge_checkpoint(self, graph: TaskGraph) -> list[str]:
        """Restore terminal node states from persisted ``wfgraph:{task_id}``."""
        persisted = TaskGraph.load(self.backend, graph.task_id)
        if persisted is None:
            return []
        skipped: list[str] = []
        for nid, node in graph.nodes.items():
            saved = persisted.nodes.get(nid)
            if saved is None:
                continue
            if saved.head_sha.lower() != node.head_sha.lower() or saved.generation != node.generation:
                continue
            if saved.status in _SATISFIED_DEPENDENCY_STATUSES:
                node.status = saved.status
                node.output = saved.output
                node.evidence_refs = list(saved.evidence_refs)
                node.attempt_count = saved.attempt_count
                node.started_at = saved.started_at
                node.completed_at = saved.completed_at
                node.error = saved.error
                skipped.append(nid)
            elif saved.status in (SubTaskStatus.DEAD_LETTER, SubTaskStatus.CANCELLED, SubTaskStatus.STALE):
                node.status = saved.status
                node.attempt_count = saved.attempt_count
                node.error = saved.error
                node.started_at = saved.started_at
                node.completed_at = saved.completed_at
        return skipped

    def _try_transition(
        self,
        task_id: str,
        target: Stage,
        expected_head_sha: str,
        expected_generation: int,
        lease_token: str,
        *,
        reason: str,
    ) -> tuple[TaskRecord | None, str | None]:
        rec, fence_err = self._check_fence(task_id, expected_head_sha, expected_generation, lease_token)
        if fence_err is not None or rec is None:
            return rec, fence_err or "fenced"
        if rec.stage is target:
            return rec, None
        if target not in ALLOWED_TRANSITIONS.get(rec.stage, frozenset()):
            return rec, None
        out = self.taskmaster.transition(
            task_id,
            target,
            expected_version=rec.version,
            lease_token=lease_token,
            reason=reason,
        )
        if isinstance(out, dict):
            code = str(out.get("conflict") or "conflict")
            if code in ("lease_conflict", "task_cancelled", "task_not_found"):
                return rec, code
            return self.taskmaster.get_task(task_id), None
        return out, None

    async def execute_graph(
        self,
        graph: TaskGraph,
        executor: ExecutorFn | ExecutorMap,
        *,
        final_stage: Stage | None = None,
        release_lease_on_exit: bool = True,
    ) -> OrchestrationResult:
        """Execute ``graph`` to completion, failure, or fencing conflict."""
        graph.validate()
        task_id = graph.task_id
        rec = self.taskmaster.get_task(task_id)
        if rec is None:
            raise ValueError(f"Task {task_id!r} not found in TaskMaster")

        expected_head_sha = rec.head_sha
        expected_generation = rec.generation

        # Check fencing before taking a lease
        _, pre_fence = self._check_fence(task_id, expected_head_sha, expected_generation, None)
        if pre_fence is not None:
            graph.mark_stale(pre_fence)
            graph.save(self.backend)
            return self._build_result(
                graph, rec, [], fenced=True, fence_reason=pre_fence
            )

        lease = self.taskmaster.acquire_lease(task_id, self.lease_owner, ttl_s=self.lease_ttl_s)
        if not isinstance(lease, str):
            reason = lease.get("conflict", "lease_conflict") if isinstance(lease, dict) else "lease_refused"
            return self._build_result(graph, rec, [], fenced=True, fence_reason=str(reason))
        lease_token = lease

        sem = asyncio.Semaphore(self.max_concurrency)
        save_lock = asyncio.Lock()
        fenced = False
        fence_reason: str | None = None
        skipped_from_checkpoint: list[str] = []

        async def _checkpoint(*, require_lease: bool = True) -> None:
            nonlocal fenced, fence_reason
            async with save_lock:
                if require_lease:
                    cur = self.taskmaster.get_task(task_id)
                    if cur is None or cur.lease_token != lease_token:
                        fenced = True
                        fence_reason = fence_reason or "lease_lost"
                        return
                if not graph.save(self.backend):
                    raise RuntimeError(f"checkpoint write refused for task {task_id}")

        async def _run_node(node: SubTaskSpec) -> None:
            nonlocal fenced, fence_reason
            async with sem:
                _, err = self._check_fence(task_id, expected_head_sha, expected_generation, lease_token)
                if err is not None:
                    fenced = True
                    fence_reason = err
                    node.status = SubTaskStatus.STALE
                    node.error = err
                    node.completed_at = _now_iso()
                    if err != "lease_lost":
                        await _checkpoint()
                    return

                node.status = SubTaskStatus.RUNNING
                if not node.started_at:
                    node.started_at = _now_iso()
                await _checkpoint()

                try:
                    fn = _resolve_executor(executor, node)
                except Exception as exc:
                    node.error = f"{type(exc).__name__}: {exc}"
                    async with save_lock:
                        cur = self.taskmaster.get_task(task_id)
                        if cur is None or cur.lease_token != lease_token:
                            fenced = True
                            fence_reason = fence_reason or "lease_lost"
                            return
                        graph.mark_failed(node.subtask_id, error=node.error, dead_letter=True)
                        self.dlq.record_dead_letter(
                            task_id,
                            node.subtask_id,
                            reason=node.error,
                            payload=node.model_dump(mode="json"),
                        )
                        if not graph.save(self.backend):
                            raise RuntimeError(f"checkpoint write refused for task {task_id}")
                    return

                while node.attempt_count < node.max_attempts:
                    _, pre_err = self._check_fence(
                        task_id, expected_head_sha, expected_generation, lease_token
                    )
                    if pre_err is not None:
                        fenced = True
                        fence_reason = pre_err
                        node.status = SubTaskStatus.STALE
                        node.error = pre_err
                        node.completed_at = _now_iso()
                        if pre_err != "lease_lost":
                            await _checkpoint()
                        return

                    node.attempt_count += 1
                    try:
                        raw_output = await _call_scoped_executor(fn, node)
                    except Exception as exc:
                        node.error = f"{type(exc).__name__}: {exc}"
                        if node.attempt_count < node.max_attempts:
                            delay = backoff_delay_s(
                                node.attempt_count,
                                self.backoff_base_s,
                                self.backoff_max_s,
                                self.jitter_fn,
                            )
                            await _checkpoint()
                            await self.sleep_fn(delay)
                            continue
                        # Retries exhausted -> DEAD_LETTER + cancel dependents + DLQ
                        async with save_lock:
                            cur = self.taskmaster.get_task(task_id)
                            if cur is None or cur.lease_token != lease_token:
                                fenced = True
                                fence_reason = fence_reason or "lease_lost"
                                return
                            graph.mark_failed(node.subtask_id, error=node.error, dead_letter=True)
                            self.dlq.record_dead_letter(
                                task_id,
                                node.subtask_id,
                                reason=node.error,
                                payload=node.model_dump(mode="json"),
                            )
                            if not graph.save(self.backend):
                                raise RuntimeError(f"checkpoint write refused for task {task_id}")
                        return

                    # Fence BEFORE committing node output
                    _, post_err = self._check_fence(
                        task_id, expected_head_sha, expected_generation, lease_token
                    )
                    if post_err is not None:
                        fenced = True
                        fence_reason = post_err
                        node.status = SubTaskStatus.STALE
                        node.error = post_err
                        node.completed_at = _now_iso()
                        if post_err != "lease_lost":
                            await _checkpoint()
                        return

                    output_dict = (
                        dict(raw_output)
                        if isinstance(raw_output, dict)
                        else {"result": raw_output}
                    )
                    ev_refs = output_dict.get("evidence_refs")
                    if isinstance(ev_refs, list):
                        for ref in ev_refs:
                            ref_s = str(ref)
                            if ref_s and ref_s not in node.evidence_refs:
                                node.evidence_refs.append(ref_s)
                    node.output = output_dict
                    node.error = None
                    node.status = (
                        SubTaskStatus.VERIFIED
                        if output_dict.get("verified") is True
                        else SubTaskStatus.COMPLETED
                    )
                    node.completed_at = _now_iso()
                    await _checkpoint()
                    return

                # Attempt budget already exhausted prior to restart
                async with save_lock:
                    cur = self.taskmaster.get_task(task_id)
                    if cur is None or cur.lease_token != lease_token:
                        fenced = True
                        fence_reason = fence_reason or "lease_lost"
                        return
                    reason = node.error or "max_attempts_exhausted"
                    graph.mark_failed(node.subtask_id, error=reason, dead_letter=True)
                    self.dlq.record_dead_letter(
                        task_id,
                        node.subtask_id,
                        reason=reason,
                        payload=node.model_dump(mode="json"),
                    )
                    if not graph.save(self.backend):
                        raise RuntimeError(f"checkpoint write refused for task {task_id}")

        try:
            skipped_from_checkpoint = self._merge_checkpoint(graph)
            # We hold the exclusive fencing lease: any node persisted as RUNNING
            # belonged to a crashed worker and is re-queued as PLANNED.
            for node in graph.nodes.values():
                if node.status is SubTaskStatus.RUNNING:
                    node.status = SubTaskStatus.PLANNED
            await _checkpoint()
            while not graph.is_complete():
                cur_rec, err = self._check_fence(
                    task_id, expected_head_sha, expected_generation, lease_token
                )
                if err is not None or cur_rec is None:
                    fenced = True
                    fence_reason = err or "fenced"
                    graph.mark_stale(fence_reason)
                    if fence_reason != "lease_lost":
                        await _checkpoint()
                    break

                self.taskmaster.renew_lease(task_id, lease_token, ttl_s=self.lease_ttl_s)

                ready = graph.ready_nodes()
                if not ready:
                    break

                # Advance TaskMaster stage for non-terminal stages of this batch
                seen_stages: set[Stage] = set()
                for node in ready:
                    try:
                        st = Stage(node.stage)
                    except ValueError:
                        continue
                    if st in TERMINAL_STAGES or st in seen_stages:
                        continue
                    seen_stages.add(st)
                    _, tr_err = self._try_transition(
                        task_id,
                        st,
                        expected_head_sha,
                        expected_generation,
                        lease_token,
                        reason=f"orchestrator_stage:{st.value}",
                    )
                    if tr_err is not None:
                        fenced = True
                        fence_reason = tr_err
                        break
                if fenced:
                    graph.mark_stale(fence_reason or "fenced")
                    await _checkpoint()
                    break

                await asyncio.gather(*(_run_node(n) for n in ready))
                if fenced:
                    graph.mark_stale(fence_reason or "fenced")
                    await _checkpoint()
                    break

            # Advance to terminal stage (e.g., MERGE_READY) only after all nodes succeed
            if not fenced and not graph.has_failures() and graph.is_complete():
                all_ok = all(
                    n.status in _SATISFIED_DEPENDENCY_STATUSES for n in graph.nodes.values()
                )
                if all_ok:
                    desired_final = final_stage
                    if desired_final is None:
                        for nid in reversed(graph.topological_order()):
                            try:
                                cand = Stage(graph.nodes[nid].stage)
                            except ValueError:
                                continue
                            if cand is Stage.MERGE_READY:
                                desired_final = Stage.MERGE_READY
                                break
                    if desired_final is not None:
                        _, tr_err = self._try_transition(
                            task_id,
                            desired_final,
                            expected_head_sha,
                            expected_generation,
                            lease_token,
                            reason=f"orchestrator_complete:{desired_final.value}",
                        )
                        if tr_err is not None:
                            fenced = True
                            fence_reason = tr_err
        finally:
            if release_lease_on_exit:
                self.taskmaster.release_lease(task_id, lease_token)

        latest = self.taskmaster.get_task(task_id) or rec
        return self._build_result(
            graph,
            latest,
            skipped_from_checkpoint,
            fenced=fenced,
            fence_reason=fence_reason,
        )

    def _build_result(
        self,
        graph: TaskGraph,
        rec: TaskRecord,
        skipped_from_checkpoint: list[str],
        *,
        fenced: bool,
        fence_reason: str | None,
    ) -> OrchestrationResult:
        completed: list[str] = []
        failed: list[str] = []
        dead_letter: list[str] = []
        cancelled: list[str] = []
        stale: list[str] = []
        for nid in graph.topological_order():
            st = graph.nodes[nid].status
            if st in _SATISFIED_DEPENDENCY_STATUSES:
                completed.append(nid)
            elif st is SubTaskStatus.FAILED:
                failed.append(nid)
            elif st is SubTaskStatus.DEAD_LETTER:
                dead_letter.append(nid)
            elif st is SubTaskStatus.CANCELLED:
                cancelled.append(nid)
            elif st is SubTaskStatus.STALE:
                stale.append(nid)
        return OrchestrationResult(
            task_id=graph.task_id,
            head_sha=rec.head_sha,
            generation=rec.generation,
            final_stage=rec.stage.value,
            completed_nodes=completed,
            failed_nodes=failed,
            dead_letter_nodes=dead_letter,
            cancelled_nodes=cancelled,
            stale_nodes=stale,
            skipped_from_checkpoint=list(skipped_from_checkpoint),
            fenced=fenced,
            fence_reason=fence_reason,
            graph=graph.to_dict(),
        )

    async def recover_pending(
        self,
        executor: ExecutorFn | ExecutorMap,
        *,
        graph_factory: Callable[[TaskRecord], TaskGraph | None] | None = None,
        final_stage: Stage | None = None,
    ) -> list[OrchestrationResult]:
        """Reconcile orphaned expired leases and resume all incomplete pending graphs."""
        self.taskmaster.reconcile_orphans()
        results: list[OrchestrationResult] = []
        for task in self.taskmaster.pending_tasks():
            graph = TaskGraph.load(self.backend, task.task_id)
            if graph is None and graph_factory is not None:
                graph = graph_factory(task)
            if graph is None:
                continue
            if graph.is_complete():
                # Still resume a complete, all-succeeded graph whose final_stage transition
                # did not commit before a crash.
                all_ok = not graph.has_failures() and all(
                    n.status in _SATISFIED_DEPENDENCY_STATUSES for n in graph.nodes.values()
                )
                needs_final = all_ok and (
                    (final_stage is not None and task.stage is not final_stage)
                    or any(n.stage == Stage.MERGE_READY.value for n in graph.nodes.values())
                )
                if not needs_final:
                    continue
            res = await self.execute_graph(graph, executor, final_stage=final_stage)
            results.append(res)
        return results


__all__ = [
    "DeadLetterEntry",
    "DeadLetterQueue",
    "DurableOutbox",
    "OrchestrationResult",
    "OutboxEntry",
    "OutboxStatus",
    "SubTaskSpec",
    "SubTaskStatus",
    "TaskGraph",
    "WorkflowOrchestrator",
    "backoff_delay_s",
    "dlq_key",
    "graph_key",
    "outbox_key",
]
