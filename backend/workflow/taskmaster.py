"""Deterministic PR Taskmaster state machine (standalone, stdlib + pydantic only).

One task record per (repo, PR, head_sha). Creation is NX-idempotent like
``store.eval_register``: exactly one caller wins per head commit and replaying
the same ensure returns the existing record unchanged. Mutations carry an
optimistic ``version`` and an optional fencing ``lease_token``; conflicts are
*returned* (``{"conflict": ...}``) rather than raised, matching the
decision-flow style elsewhere in the backend.

New-head semantics: pushing a new commit supersedes the old head's task
(``supersede_on_new_head``). This is a *state* cancellation of incompatible
work — it does NOT cancel runs/agents already executing. A stale worker that
tries to transition a SUPERSEDED task, or that holds an old lease/version,
gets a conflict and its results must be discarded by the caller.

Budget modes scale spend (agent tasks, diff chars, sandbox use) but NEVER
weaken mandatory gates: ``mandatory_gates_enforced`` is always True.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Protocol

from pydantic import BaseModel, Field

_log = logging.getLogger(__name__)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat()


def _parse_iso(ts: str | None) -> datetime | None:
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


def _is_lease_expired(rec: "TaskRecord", now: datetime | None = None) -> bool:
    if rec.lease_token is None or not rec.lease_expires_at:
        return False
    exp = _parse_iso(rec.lease_expires_at)
    if exp is None:
        return False
    cur = now if now is not None else _now_utc()
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    return exp <= cur


def _status_for_stage(stage: "Stage", *, cancelled: bool = False) -> str:
    if cancelled:
        return "cancelled"
    if stage is Stage.SUPERSEDED:
        return "superseded"
    if stage is Stage.MERGE_READY:
        return "completed"
    if stage is Stage.NEW:
        return "pending"
    return "running"


def _eval_id(repo: str, pr_number: int, head_sha: str) -> str:
    """Stable id for one (repo, pr, head) evaluation.

    Mirrors ``store.eval_id`` exactly (same hash inputs) so a workflow task and
    a store evaluation for the same head carry the same id, without importing
    the store (this module must import standalone).
    """
    raw = f"{str(repo).lower()}|{int(pr_number)}|{str(head_sha).lower()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


class Stage(str, Enum):
    NEW = "NEW"
    SNAPSHOTTING = "SNAPSHOTTING"
    COLLECTING_EXTERNAL_REVIEWS = "COLLECTING_EXTERNAL_REVIEWS"
    BUILDING_CONTEXT = "BUILDING_CONTEXT"
    ANALYZING_IMPACT = "ANALYZING_IMPACT"
    REVIEWING = "REVIEWING"
    VALIDATING_FINDINGS = "VALIDATING_FINDINGS"
    PLANNING_FIXES = "PLANNING_FIXES"
    FIXING = "FIXING"
    VERIFYING_FIX = "VERIFYING_FIX"
    AWAITING_CI = "AWAITING_CI"
    INDEPENDENT_REVIEW = "INDEPENDENT_REVIEW"
    RECONCILING = "RECONCILING"
    MERGE_READY = "MERGE_READY"
    REPAIR_REQUIRED = "REPAIR_REQUIRED"
    HUMAN_REQUIRED = "HUMAN_REQUIRED"
    BLOCKED = "BLOCKED"
    SUPERSEDED = "SUPERSEDED"


# Backward escape hatches available from every active stage: a worker can
# always park work for repair, escalate to a human, block, or be superseded
# by a new head. SUPERSEDED is terminal (no outgoing transitions).
_ESCAPES = frozenset({Stage.REPAIR_REQUIRED, Stage.BLOCKED, Stage.HUMAN_REQUIRED, Stage.SUPERSEDED})

_MAIN_CHAIN: dict[Stage, frozenset[Stage]] = {
    Stage.NEW: frozenset({Stage.SNAPSHOTTING, Stage.BUILDING_CONTEXT, Stage.REVIEWING}),
    Stage.SNAPSHOTTING: frozenset(
        {Stage.COLLECTING_EXTERNAL_REVIEWS, Stage.BUILDING_CONTEXT, Stage.ANALYZING_IMPACT, Stage.REVIEWING}
    ),
    Stage.COLLECTING_EXTERNAL_REVIEWS: frozenset(
        {Stage.BUILDING_CONTEXT, Stage.ANALYZING_IMPACT, Stage.REVIEWING, Stage.VALIDATING_FINDINGS}
    ),
    # Skipping ANALYZING_IMPACT (straight to REVIEWING / VALIDATING) is allowed:
    # impact analysis is parallel-ish enrichment, not a hard predecessor.
    Stage.BUILDING_CONTEXT: frozenset(
        {Stage.ANALYZING_IMPACT, Stage.REVIEWING, Stage.VALIDATING_FINDINGS}
    ),
    Stage.ANALYZING_IMPACT: frozenset({Stage.REVIEWING, Stage.VALIDATING_FINDINGS}),
    Stage.REVIEWING: frozenset(
        {Stage.VALIDATING_FINDINGS, Stage.PLANNING_FIXES, Stage.AWAITING_CI, Stage.INDEPENDENT_REVIEW, Stage.RECONCILING}
    ),
    Stage.VALIDATING_FINDINGS: frozenset(
        {Stage.PLANNING_FIXES, Stage.FIXING, Stage.AWAITING_CI, Stage.RECONCILING, Stage.INDEPENDENT_REVIEW}
    ),
    Stage.PLANNING_FIXES: frozenset({Stage.FIXING, Stage.VERIFYING_FIX, Stage.AWAITING_CI, Stage.REVIEWING}),
    Stage.FIXING: frozenset({Stage.VERIFYING_FIX, Stage.AWAITING_CI, Stage.PLANNING_FIXES}),
    Stage.VERIFYING_FIX: frozenset(
        {Stage.AWAITING_CI, Stage.RECONCILING, Stage.INDEPENDENT_REVIEW, Stage.FIXING}
    ),
    Stage.AWAITING_CI: frozenset(
        {Stage.INDEPENDENT_REVIEW, Stage.RECONCILING, Stage.VERIFYING_FIX, Stage.FIXING}
    ),
    Stage.INDEPENDENT_REVIEW: frozenset({Stage.RECONCILING, Stage.MERGE_READY, Stage.VALIDATING_FINDINGS}),
    Stage.RECONCILING: frozenset({Stage.MERGE_READY, Stage.FIXING, Stage.PLANNING_FIXES, Stage.AWAITING_CI}),
    Stage.MERGE_READY: frozenset(),
    Stage.REPAIR_REQUIRED: frozenset(
        {Stage.FIXING, Stage.PLANNING_FIXES, Stage.REVIEWING, Stage.VERIFYING_FIX, Stage.BUILDING_CONTEXT, Stage.NEW}
    ),
    Stage.HUMAN_REQUIRED: frozenset({Stage.REVIEWING, Stage.FIXING, Stage.BUILDING_CONTEXT}),
    Stage.BLOCKED: frozenset({Stage.BUILDING_CONTEXT, Stage.REVIEWING}),
    Stage.SUPERSEDED: frozenset(),
}

ALLOWED_TRANSITIONS: dict[Stage, frozenset[Stage]] = {
    stage: frozenset() if stage is Stage.SUPERSEDED else (targets | _ESCAPES)
    for stage, targets in _MAIN_CHAIN.items()
}
# MERGE_READY may only be superseded (by a new head); it is otherwise terminal.
ALLOWED_TRANSITIONS[Stage.MERGE_READY] = frozenset({Stage.SUPERSEDED})

TERMINAL_STAGES = frozenset({Stage.SUPERSEDED, Stage.MERGE_READY})


class TaskRecord(BaseModel):
    task_id: str
    repo: str
    pr_number: int
    head_sha: str
    eval_id: str
    manifest_hash: str | None = None
    stage: Stage = Stage.NEW
    generation: int = 1
    version: int = 1
    lease_owner: str | None = None
    lease_token: str | None = None
    lease_expires_at: str | None = None
    idempotency_keys: list[str] = Field(default_factory=list)
    superseded_by: str | None = None
    budget_mode: str | None = None
    # Section 4 typed contract fields (all defaulted for 100% backward compat)
    tenant_id: str = "default"
    installation_id: int | None = None
    repo_id: int | None = None
    base_sha: str | None = None
    assigned_agent: str | None = None
    input_refs: list[str] = Field(default_factory=list)
    output_schema: str | None = None
    dependencies: list[str] = Field(default_factory=list)
    budget_allocation: dict[str, Any] = Field(default_factory=dict)
    deadline_at: str | None = None
    attempt_count: int = 0
    evidence_refs: list[str] = Field(default_factory=list)
    status: str = "pending"
    cancelled: bool = False
    cancel_reason: str | None = None
    history: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str = Field(default_factory=_now_iso)
    updated_at: str = Field(default_factory=_now_iso)


class TaskBackend(Protocol):
    """Minimal storage contract (mirrors backend/store.py: get / set-NX / lock)."""

    def get(self, key: str) -> str | None: ...

    def set(self, key: str, value: str) -> bool: ...

    def nx_set(self, key: str, value: str) -> bool: ...

    def keys(self, pattern: str) -> list[str]: ...

    def lock(self, key: str): ...  # context manager yielding a token


class InMemoryBackend:
    """Thread-safe in-process backend for tests and local dev (no TTL)."""

    def __init__(self) -> None:
        self._data: dict[str, str] = {}
        self._lock = threading.RLock()
        self._key_locks: dict[str, threading.RLock] = {}

    def get(self, key: str) -> str | None:
        with self._lock:
            return self._data.get(key)

    def set(self, key: str, value: str) -> bool:
        with self._lock:
            self._data[key] = value
            return True

    def nx_set(self, key: str, value: str) -> bool:
        with self._lock:
            if key in self._data:
                return False
            self._data[key] = value
            return True

    def keys(self, pattern: str) -> list[str]:
        with self._lock:
            if pattern.endswith("*"):
                prefix = pattern[:-1]
                return [k for k in self._data if k.startswith(prefix)]
            return [pattern] if pattern in self._data else []

    @contextlib.contextmanager
    def lock(self, key: str):
        with self._lock:
            lk = self._key_locks.setdefault(key, threading.RLock())
        lk.acquire()
        try:
            yield uuid.uuid4().hex
        finally:
            lk.release()


class StoreTaskBackend:
    """Adapt the real ``backend/store.py`` surface to :class:`TaskBackend`.

    ``store`` exposes ``rget``/``rset(key, value, ex=None, nx=False)``/
    ``rkeys``/``key_lock`` (see context.py's StoreAdapter for the same
    mapping). When no store is supplied it is imported lazily on first use
    (``import store``, falling back to ``backend.store``) so this module
    stays importable standalone and no import cycle is created. ``key_lock``
    is a cross-worker lease context manager yielding a token; when the
    supplied backend has no ``key_lock`` (or ``lock``), a per-key thread lock
    is used as a fallback (single-process correctness only).
    """

    def __init__(self, store_module: Any = None) -> None:
        self._store = store_module
        self._local_locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.RLock()

    def _resolve(self) -> Any:
        if self._store is not None:
            return self._store
        try:
            import store as store_module  # lazy: avoid import-time cycles
        except ImportError:  # pragma: no cover - repo-root import layout
            from backend import store as store_module  # type: ignore[no-redef]
        self._store = store_module
        return store_module

    def get(self, key: str) -> str | None:
        store = self._resolve()
        val: Any = None
        if hasattr(store, "rget"):
            val = store.rget(key)
        elif hasattr(store, "get"):
            val = store.get(key)
        elif hasattr(store, "rget_json"):
            val = store.rget_json(key)
        if val is None or isinstance(val, str):
            return val
        if isinstance(val, (dict, list)):
            return json.dumps(val)
        return str(val)

    def set(self, key: str, value: str) -> bool:
        store = self._resolve()
        if hasattr(store, "rset"):
            # Every wf* write refreshes a bounded TTL so abandoned PRs'
            # task records, head pointers and delivery markers expire.
            return bool(store.rset(key, value, ex=WORKFLOW_TTL_S))
        if hasattr(store, "set"):
            result = store.set(key, value)
            return True if result is None else bool(result)
        raise TypeError("store backend provides no rset/set")

    def nx_set(self, key: str, value: str) -> bool:
        store = self._resolve()
        if hasattr(store, "nx_set"):
            return bool(store.nx_set(key, value))
        if hasattr(store, "rset"):
            return bool(store.rset(key, value, ex=WORKFLOW_TTL_S, nx=True))
        if hasattr(store, "set"):
            try:
                return bool(store.set(key, value, nx=True))
            except TypeError:
                return bool(store.set(key, value, None, True))
        raise TypeError("store backend provides no nx_set/rset")

    def keys(self, pattern: str) -> list[str]:
        store = self._resolve()
        if hasattr(store, "rkeys"):
            return list(store.rkeys(pattern) or [])
        if hasattr(store, "keys"):
            return list(store.keys(pattern) or [])
        for attr in ("_data", "_kv"):
            data = getattr(store, attr, None)
            if isinstance(data, dict):
                if pattern.endswith("*"):
                    prefix = pattern[:-1]
                    return [k for k in data if k.startswith(prefix)]
                return [pattern] if pattern in data else []
        return []

    @contextlib.contextmanager
    def lock(self, key: str):
        store = self._resolve()
        key_lock = getattr(store, "key_lock", None)
        if callable(key_lock):
            with key_lock(key) as token:
                yield token
            return
        backend_lock = getattr(store, "lock", None)
        if callable(backend_lock):
            with backend_lock(key) as token:
                yield token
            return
        # Thread-lock fallback (no cross-worker lease available).
        with self._locks_guard:
            local = self._local_locks.setdefault(key, threading.RLock())
        local.acquire()
        try:
            yield uuid.uuid4().hex
        finally:
            local.release()


# Task records, head pointers and delivery markers expire after this long
# without a write (each write refreshes it). Default 30 days; override with
# HELIOS_WORKFLOW_TTL_S (minimum 1 day so an active PR never loses state).
def _workflow_ttl() -> int:
    try:
        raw = int(os.environ.get("HELIOS_WORKFLOW_TTL_S", "") or 30 * 24 * 3600)
    except ValueError:
        raw = 30 * 24 * 3600
    return max(24 * 3600, raw)


WORKFLOW_TTL_S = _workflow_ttl()


def _task_key(task_id: str) -> str:
    # Normalize the repo segment (wf:{repo}:{pr}:{head}[#genN]) so reads and
    # writes agree regardless of repo casing.
    parts = str(task_id).split(":")
    if len(parts) >= 4 and parts[0] == "wf":
        parts[1] = parts[1].lower()
        task_id = ":".join(parts)
    return f"wf-task:{task_id}"


def _pointer_key(repo: str, pr_number: int) -> str:
    return f"wfhead:{str(repo).lower()}:{pr_number}"


def _head_lock_key(repo: str, pr_number: int) -> str:
    return f"wfheadlock:{str(repo).lower()}:{pr_number}"


_UPDATABLE_METADATA_FIELDS = frozenset(
    {"tenant_id", "installation_id", "repo_id", "base_sha", "budget_mode", "budget_allocation", "manifest_hash"}
)


def _conflict(code: str, task_id: str, detail: str, **extra: Any) -> dict[str, Any]:
    return {"conflict": code, "task_id": task_id, "detail": detail, **extra}


class TaskMaster:
    """PR workflow state machine over a minimal get/set-NX + lock backend."""

    def __init__(self, backend: TaskBackend | None = None) -> None:
        self.backend: TaskBackend = backend or InMemoryBackend()

    # -- storage helpers ---------------------------------------------------
    def _load(self, task_id: str) -> TaskRecord | None:
        raw = self.backend.get(_task_key(task_id))
        if raw is None:
            return None
        return TaskRecord.model_validate_json(raw)

    def _save(self, rec: TaskRecord) -> bool:
        """Persist ``rec``; False when the backend refused the write."""
        rec.updated_at = _now_iso()
        ok = self.backend.set(_task_key(rec.task_id), rec.model_dump_json()) is not False
        if ok:
            # Keep the head pointer TTL fresh while its current task is still active.
            try:
                pointer = self._read_pointer(rec.repo, rec.pr_number)
                if isinstance(pointer, dict) and str(pointer.get("task_id") or "") == rec.task_id:
                    self._write_pointer(
                        rec.repo,
                        rec.pr_number,
                        rec.task_id,
                        rec.head_sha,
                        rec.generation,
                        base_sha=rec.base_sha,
                    )
            except Exception as exc:
                _log.debug("taskmaster pointer TTL refresh skipped: %s", exc)
        return ok

    def _read_pointer(self, repo: str, pr_number: int) -> dict[str, Any] | None:
        raw = self.backend.get(_pointer_key(repo, pr_number))
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _write_pointer(
        self,
        repo: str,
        pr_number: int,
        task_id: str,
        head_sha: str,
        generation: int,
        *,
        base_sha: str | None = None,
    ) -> bool:
        payload: dict[str, Any] = {"task_id": task_id, "head_sha": head_sha, "generation": generation}
        if base_sha is not None:
            payload["base_sha"] = base_sha
        return self.backend.set(_pointer_key(repo, pr_number), json.dumps(payload)) is not False

    def _repair_pointer(self, repo: str, pr_number: int, rec: TaskRecord) -> None:
        """Best-effort pointer repair (called under the pointer lock).

        If the pointer is absent, or points at a missing record, and this
        task's generation is >= the pointer generation (or there is no
        pointer), rewrite the pointer to this task. This recovers a
        previous ensure_task whose pointer write never landed.
        """
        try:
            pointer = self._read_pointer(repo, pr_number)
            if pointer is None:
                self._write_pointer(
                    repo, pr_number, rec.task_id, rec.head_sha, rec.generation, base_sha=rec.base_sha
                )
                return
            pointed_id = str(pointer.get("task_id") or "")
            if pointed_id and self._load(pointed_id) is not None:
                return
            if rec.generation >= int(pointer.get("generation") or 1):
                self._write_pointer(
                    repo, pr_number, rec.task_id, rec.head_sha, rec.generation, base_sha=rec.base_sha
                )
        except Exception as exc:
            # Repair is best-effort; never break ensure_task.
            _log.debug("taskmaster pointer repair skipped: %s", exc)

    def current_task(self, repo: str, pr_number: int) -> TaskRecord | None:
        """Task record the head pointer currently names, or None."""
        pointer = self._read_pointer(repo, pr_number)
        if not pointer:
            return None
        task_id = str(pointer.get("task_id") or "")
        return self._load(task_id) if task_id else None

    @staticmethod
    def task_id_for(repo: str, pr_number: int, head_sha: str) -> str:
        return f"wf:{str(repo).lower()}:{pr_number}:{head_sha}"

    def get_task(self, task_id: str) -> TaskRecord | None:
        return self._load(task_id)

    @contextlib.contextmanager
    def _head_lock(self, repo: str, pr_number: int):
        """Acquire the unified per-(repo, PR) head/pointer lock.

        Propagates lock-acquisition failures (including TimeoutError) so callers
        never mutate head/generation state without holding ownership.
        """
        lock_fn = getattr(self.backend, "lock", None)
        if not callable(lock_fn):
            yield None
            return
        with lock_fn(_head_lock_key(repo, pr_number)) as token:
            yield token

    # -- lifecycle ----------------------------------------------------------
    def ensure_task(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        manifest_hash: str | None = None,
        *,
        eval_id: str | None = None,
        budget_mode: str | None = None,
        tenant_id: str = "default",
        installation_id: int | None = None,
        repo_id: int | None = None,
        base_sha: str | None = None,
        budget_allocation: dict[str, Any] | None = None,
        deadline_at: str | None = None,
    ) -> tuple[TaskRecord, bool]:
        """NX-create the task for one head; replay returns the existing record.

        ``eval_id`` may be supplied by a caller that already registered the
        evaluation in the store; otherwise it is derived deterministically
        (same algorithm as ``store.eval_id``).
        """
        with self._head_lock(repo, pr_number):
            return self._ensure_task_locked(
                repo,
                pr_number,
                head_sha,
                manifest_hash,
                eval_id=eval_id,
                budget_mode=budget_mode,
                tenant_id=tenant_id,
                installation_id=installation_id,
                repo_id=repo_id,
                base_sha=base_sha,
                budget_allocation=budget_allocation,
                deadline_at=deadline_at,
            )

    def _ensure_task_locked(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        manifest_hash: str | None = None,
        *,
        eval_id: str | None = None,
        budget_mode: str | None = None,
        tenant_id: str = "default",
        installation_id: int | None = None,
        repo_id: int | None = None,
        base_sha: str | None = None,
        budget_allocation: dict[str, Any] | None = None,
        deadline_at: str | None = None,
    ) -> tuple[TaskRecord, bool]:
        """Internal ensure_task body; caller MUST already hold ``_head_lock``."""
        task_id = self.task_id_for(repo, pr_number, head_sha)
        existing = self._load(task_id)
        if existing is not None:
            self._repair_pointer(repo, pr_number, existing)
            return existing, False
        pointer = self._read_pointer(repo, pr_number)
        if pointer is None:
            generation = 1
        elif str(pointer.get("head_sha")) == head_sha:
            generation = int(pointer.get("generation") or 1)
        else:
            generation = int(pointer.get("generation") or 1) + 1
        rec = TaskRecord(
            task_id=task_id,
            repo=repo,
            pr_number=int(pr_number),
            head_sha=head_sha,
            eval_id=eval_id or _eval_id(repo, pr_number, head_sha),
            manifest_hash=manifest_hash,
            stage=Stage.NEW,
            generation=generation,
            version=1,
            budget_mode=str(budget_mode) if budget_mode else None,
            tenant_id=str(tenant_id or "default"),
            installation_id=installation_id,
            repo_id=repo_id,
            base_sha=base_sha,
            budget_allocation=dict(budget_allocation or {}),
            deadline_at=deadline_at,
            status="pending",
            history=[{"from": None, "to": Stage.NEW.value, "reason": "created", "at": _now_iso(), "version": 1}],
        )
        if not self.backend.nx_set(_task_key(task_id), rec.model_dump_json()):
            # Lost an NX race outside the pointer lock (should not happen
            # with a locking backend); idempotent replay wins.
            raced = self._load(task_id)
            if raced is not None:
                self._repair_pointer(repo, pr_number, raced)
            return (raced, False) if raced is not None else (rec, False)
        self._write_pointer(repo, pr_number, task_id, head_sha, generation, base_sha=base_sha)
        return rec, True

    def update_metadata(self, task_id: str, **fields: Any) -> TaskRecord | None:
        """Safely update non-None task metadata fields under ``wflock:{task_id}``."""
        with self.backend.lock(f"wflock:{task_id}"):
            rec = self._load(task_id)
            if rec is None:
                return None
            changed = False
            for name in _UPDATABLE_METADATA_FIELDS:
                val = fields.get(name)
                if val is None:
                    continue
                if name in ("tenant_id", "budget_mode", "manifest_hash"):
                    val = str(val)
                elif name == "budget_allocation":
                    if not isinstance(val, dict):
                        continue
                    val = dict(val)
                if getattr(rec, name) != val:
                    setattr(rec, name, val)
                    changed = True
            if not changed:
                return rec
            rec.version += 1
            if not self._save(rec):
                return None
            return rec

    def transition(
        self,
        task_id: str,
        to: Stage | str,
        *,
        expected_version: int,
        lease_token: str | None = None,
        reason: str = "",
    ) -> TaskRecord | dict[str, Any]:
        """Move a task to ``to``. Returns the record, or a conflict dict.

        Conflicts (returned, never raised): task missing, version mismatch
        (stale writer), lease fencing (a lease is set and the token does not
        match), cancelled task, or a transition outside ALLOWED_TRANSITIONS.
        """
        try:
            # NB: str(Stage.X) is "Stage.X", not the value — unwrap .value.
            target = Stage(str(getattr(to, "value", to)))
        except ValueError:
            return _conflict("invalid_transition", task_id, f"unknown stage {to!r}")
        with self.backend.lock(f"wflock:{task_id}"):
            rec = self._load(task_id)
            if rec is None:
                return _conflict("task_not_found", task_id, "no such task")
            if rec.cancelled and target is not Stage.SUPERSEDED:
                return _conflict(
                    "task_cancelled", task_id,
                    f"task was cancelled ({rec.cancel_reason or 'cancelled'})",
                    current_stage=rec.stage.value,
                )
            if rec.version != expected_version:
                return _conflict(
                    "version_conflict", task_id,
                    f"expected version {expected_version}, have {rec.version}",
                    current_version=rec.version, current_stage=rec.stage.value,
                )
            if rec.lease_token is not None and lease_token != rec.lease_token:
                return _conflict("lease_conflict", task_id, "lease token mismatch (fenced)")
            if target not in ALLOWED_TRANSITIONS.get(rec.stage, frozenset()):
                return _conflict(
                    "invalid_transition", task_id,
                    f"{rec.stage.value} -> {target.value} is not allowed",
                    current_stage=rec.stage.value,
                )
            previous = rec.stage
            rec.stage = target
            rec.status = _status_for_stage(target, cancelled=rec.cancelled)
            rec.version += 1
            rec.history.append(
                {"from": previous.value, "to": target.value, "reason": reason, "at": _now_iso(), "version": rec.version}
            )
            if not self._save(rec):
                return _conflict("storage_error", task_id, "backend refused task write")
            return rec

    def acquire_lease(
        self, task_id: str, owner: str, *, ttl_s: int | float | None = None
    ) -> str | dict[str, Any] | None:
        """Take the fencing lease; returns the token, or a conflict dict if held.

        If an existing lease has ``lease_expires_at`` in the past, it is
        reclaimed cleanly and ``lease_reclaimed`` is recorded in history.
        """
        with self.backend.lock(f"wflock:{task_id}"):
            rec = self._load(task_id)
            if rec is None:
                return _conflict("task_not_found", task_id, "no such task")
            if rec.cancelled:
                return _conflict("task_cancelled", task_id, "cannot lease cancelled task")
            now = _now_utc()
            reclaimed = False
            prev_owner: str | None = None
            if rec.lease_token is not None:
                if _is_lease_expired(rec, now=now):
                    reclaimed = True
                    prev_owner = rec.lease_owner
                else:
                    return _conflict("lease_conflict", task_id, "lease already held", lease_owner=rec.lease_owner)
            token = uuid.uuid4().hex
            rec.lease_owner = owner
            rec.lease_token = token
            rec.lease_expires_at = (now + timedelta(seconds=float(ttl_s))).isoformat() if ttl_s is not None else None
            rec.version += 1
            at = now.isoformat()
            if reclaimed:
                rec.history.append(
                    {
                        "from": rec.stage.value,
                        "to": rec.stage.value,
                        "reason": "lease_reclaimed",
                        "previous_owner": prev_owner,
                        "new_owner": owner,
                        "at": at,
                        "version": rec.version,
                    }
                )
            rec.history.append(
                {"from": rec.stage.value, "to": rec.stage.value, "reason": f"lease_acquired:{owner}",
                 "at": at, "version": rec.version}
            )
            if not self._save(rec):
                return None  # no token handed out when the write was refused
            return token

    def renew_lease(self, task_id: str, token: str, *, ttl_s: int | float = 300) -> bool:
        """Compare-and-renew heartbeat for a held lease.

        Returns False if the token mismatches, the task is missing, cancelled,
        or in a terminal stage.
        """
        with self.backend.lock(f"wflock:{task_id}"):
            rec = self._load(task_id)
            if rec is None or rec.stage in TERMINAL_STAGES or rec.cancelled:
                return False
            if rec.lease_token is None or rec.lease_token != token:
                return False
            rec.lease_expires_at = (_now_utc() + timedelta(seconds=float(ttl_s))).isoformat()
            return self._save(rec)

    def release_lease(self, task_id: str, token: str) -> bool:
        """Release only when ``token`` matches the held lease (compare-and-clear)."""
        with self.backend.lock(f"wflock:{task_id}"):
            rec = self._load(task_id)
            if rec is None or rec.lease_token is None or rec.lease_token != token:
                return False
            rec.lease_owner = None
            rec.lease_token = None
            rec.lease_expires_at = None
            rec.version += 1
            rec.history.append(
                {"from": rec.stage.value, "to": rec.stage.value, "reason": "lease_released",
                 "at": _now_iso(), "version": rec.version}
            )
            return self._save(rec)

    def reconcile_orphans(self) -> list[TaskRecord]:
        """Scan pending tasks, clear expired leases, and record ``orphan_lease_cleared``."""
        reconciled: list[TaskRecord] = []
        now = _now_utc()
        for candidate in self.pending_tasks():
            if candidate.lease_token is None or not _is_lease_expired(candidate, now=now):
                continue
            with self.backend.lock(f"wflock:{candidate.task_id}"):
                rec = self._load(candidate.task_id)
                if rec is None or rec.stage in TERMINAL_STAGES or rec.cancelled:
                    continue
                if rec.lease_token is None or not _is_lease_expired(rec, now=now):
                    continue
                prev_owner = rec.lease_owner
                rec.lease_owner = None
                rec.lease_token = None
                rec.lease_expires_at = None
                rec.version += 1
                rec.history.append(
                    {
                        "from": rec.stage.value,
                        "to": rec.stage.value,
                        "reason": "orphan_lease_cleared",
                        "previous_owner": prev_owner,
                        "at": _now_iso(),
                        "version": rec.version,
                    }
                )
                if self._save(rec):
                    reconciled.append(rec)
        return reconciled

    def cancel_task(self, task_id: str, *, reason: str = "cancelled") -> TaskRecord | dict[str, Any]:
        """Cancel a non-terminal task and clear any held lease."""
        with self.backend.lock(f"wflock:{task_id}"):
            rec = self._load(task_id)
            if rec is None:
                return _conflict("task_not_found", task_id, "no such task")
            if rec.stage in TERMINAL_STAGES:
                return _conflict(
                    "invalid_transition",
                    task_id,
                    f"cannot cancel task in terminal stage {rec.stage.value}",
                    current_stage=rec.stage.value,
                )
            if rec.cancelled:
                return rec
            rec.cancelled = True
            rec.cancel_reason = str(reason or "cancelled")
            rec.status = "cancelled"
            rec.lease_owner = None
            rec.lease_token = None
            rec.lease_expires_at = None
            rec.version += 1
            rec.history.append(
                {
                    "from": rec.stage.value,
                    "to": rec.stage.value,
                    "reason": f"cancelled:{rec.cancel_reason}",
                    "at": _now_iso(),
                    "version": rec.version,
                }
            )
            if not self._save(rec):
                return _conflict("storage_error", task_id, "backend refused task write")
            return rec

    def claim_idempotency_key(self, task_id: str, key: str) -> bool:
        """Record an idempotency key on the task; False if already claimed."""
        with self.backend.lock(f"wflock:{task_id}"):
            rec = self._load(task_id)
            if rec is None or key in rec.idempotency_keys:
                return False
            rec.idempotency_keys.append(key)
            rec.version += 1
            return self._save(rec)

    def supersede_on_new_head(
        self,
        repo: str,
        pr_number: int,
        new_head: str,
        manifest_hash: str | None = None,
        *,
        tenant_id: str | None = None,
        installation_id: int | None = None,
        repo_id: int | None = None,
        base_sha: str | None = None,
        budget_mode: str | None = None,
    ) -> TaskRecord | None:
        """Supersede the previous head's task when a new head is pushed.

        The old task moves to SUPERSEDED (``superseded_by`` = new task id) and
        the head pointer generation bumps; the new head gets a fresh task at
        generation+1. Returns the old record, or None when there was no
        different-head predecessor. This cancels incompatible *state* only —
        it does not cancel runs already executing (see module docstring).

        A->B->A (return to a previously superseded head): the base task for
        the revisited head is SUPERSEDED, so a replacement record
        ``{base_id}#gen{gen}`` is minted at NEW; ``ensure_task`` alone would
        return the superseded base record unchanged (callers that need the
        live task should use :meth:`current_task` via the pointer).

        Serialized per PR under ``wfheadlock:{repo}:{pr}`` when the backend
        provides a lock.
        """
        with self._head_lock(repo, pr_number):
            return self._supersede_on_new_head_inner(
                repo,
                pr_number,
                new_head,
                manifest_hash,
                tenant_id=tenant_id,
                installation_id=installation_id,
                repo_id=repo_id,
                base_sha=base_sha,
                budget_mode=budget_mode,
            )

    def _supersede_on_new_head_inner(
        self,
        repo: str,
        pr_number: int,
        new_head: str,
        manifest_hash: str | None,
        *,
        tenant_id: str | None = None,
        installation_id: int | None = None,
        repo_id: int | None = None,
        base_sha: str | None = None,
        budget_mode: str | None = None,
    ) -> TaskRecord | None:
        pointer = self._read_pointer(repo, pr_number)
        if pointer is None or str(pointer.get("head_sha")) == new_head:
            self._ensure_task_locked(
                repo,
                pr_number,
                new_head,
                manifest_hash=manifest_hash,
                tenant_id=tenant_id or "default",
                installation_id=installation_id,
                repo_id=repo_id,
                base_sha=base_sha,
                budget_mode=budget_mode,
            )
            return None
        old_id = str(pointer.get("task_id") or "")
        base_id = self.task_id_for(repo, pr_number, new_head)
        existing_new = self._load(base_id) if base_id else None
        if existing_new is not None and existing_new.stage is not Stage.SUPERSEDED:
            # new_head already has a live task: a late/out-of-order
            # redelivery of an older head. Never supersede the current
            # pointer task in that case.
            return None
        # Determine the new task id: a fresh mint for a never-seen head, or a
        # #gen replacement when returning to a superseded head (A->B->A).
        if existing_new is not None:
            gen = int(pointer.get("generation") or existing_new.generation or 1) + 1
            new_id = f"{base_id}#gen{gen}"
        else:
            gen = int(pointer.get("generation") or 1) + 1
            new_id = base_id
        old = self._load(old_id) if old_id else None
        if old is None:
            if existing_new is not None:
                self._mint_replacement(
                    repo,
                    pr_number,
                    new_head,
                    existing_new,
                    gen,
                    new_id,
                    manifest_hash,
                    tenant_id=tenant_id,
                    installation_id=installation_id,
                    repo_id=repo_id,
                    base_sha=base_sha,
                    budget_mode=budget_mode,
                )
            else:
                self._ensure_task_locked(
                    repo,
                    pr_number,
                    new_head,
                    manifest_hash=manifest_hash,
                    tenant_id=tenant_id or "default",
                    installation_id=installation_id,
                    repo_id=repo_id,
                    base_sha=base_sha,
                    budget_mode=budget_mode,
                )
            return None
        if old.stage is not Stage.SUPERSEDED:
            with self.backend.lock(f"wflock:{old_id}"):
                old = self._load(old_id) or old
                previous = old.stage
                old.stage = Stage.SUPERSEDED
                old.status = "superseded"
                old.superseded_by = new_id
                old.version += 1
                old.history.append(
                    {"from": previous.value, "to": Stage.SUPERSEDED.value,
                     "reason": "new_head_pushed", "at": _now_iso(), "version": old.version}
                )
                self._save(old)
        if existing_new is not None:
            self._mint_replacement(
                repo,
                pr_number,
                new_head,
                existing_new,
                gen,
                new_id,
                manifest_hash,
                tenant_id=tenant_id,
                installation_id=installation_id,
                repo_id=repo_id,
                base_sha=base_sha,
                budget_mode=budget_mode,
            )
        else:
            self._ensure_task_locked(
                repo,
                pr_number,
                new_head,
                manifest_hash=manifest_hash,
                tenant_id=tenant_id if tenant_id is not None else old.tenant_id,
                installation_id=installation_id if installation_id is not None else old.installation_id,
                repo_id=repo_id if repo_id is not None else old.repo_id,
                base_sha=base_sha if base_sha is not None else old.base_sha,
                budget_mode=budget_mode if budget_mode is not None else old.budget_mode,
            )
        return old

    def supersede_on_base_change(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        new_base_sha: str,
        *,
        manifest_hash: str | None = None,
    ) -> TaskRecord | None:
        """Supersede the current task and mint a fresh ``#gen{N}`` task when
        the PR's base branch SHA changes (merge queue, base retarget, or
        synthetic merge commit).

        Returns the superseded predecessor record, or None when no active task
        needed superseding (e.g. first task, stale head, or unchanged base_sha).
        """
        with self._head_lock(repo, pr_number):
            return self._supersede_on_base_change_inner(
                repo, pr_number, head_sha, new_base_sha, manifest_hash=manifest_hash
            )

    def _supersede_on_base_change_inner(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        new_base_sha: str,
        *,
        manifest_hash: str | None = None,
    ) -> TaskRecord | None:
        pointer = self._read_pointer(repo, pr_number)
        if pointer is None:
            self._ensure_task_locked(
                repo, pr_number, head_sha, manifest_hash=manifest_hash, base_sha=new_base_sha
            )
            return None
        old_id = str(pointer.get("task_id") or "")
        old = self._load(old_id) if old_id else None
        if old is None:
            self._ensure_task_locked(
                repo, pr_number, head_sha, manifest_hash=manifest_hash, base_sha=new_base_sha
            )
            return None
        # Reject base-change events for a head that is no longer current.
        if str(old.head_sha or "").strip().lower() != str(head_sha or "").strip().lower():
            return None
        if (
            old.base_sha == new_base_sha
            and old.stage is not Stage.SUPERSEDED
            and not old.cancelled
        ):
            return None
        # Retry recovery: finish committing pointer if predecessor was already superseded.
        if old.stage is Stage.SUPERSEDED and old.superseded_by:
            existing_repl = self._load(old.superseded_by)
            if existing_repl is not None and existing_repl.base_sha == new_base_sha:
                if not self._write_pointer(
                    repo, pr_number, existing_repl.task_id, existing_repl.head_sha,
                    existing_repl.generation, base_sha=existing_repl.base_sha,
                ):
                    raise RuntimeError(f"failed to commit head pointer for {existing_repl.task_id}")
                return old
        gen = max(int(pointer.get("generation") or 1), int(old.generation or 1)) + 1
        base_id = self.task_id_for(repo, pr_number, head_sha)
        new_id = f"{base_id}#gen{gen}"
        replacement = self._create_replacement_record(
            repo,
            pr_number,
            head_sha,
            old,
            gen,
            new_id,
            manifest_hash if manifest_hash is not None else old.manifest_hash,
            base_sha=new_base_sha,
            reason="base_sha_changed",
        )
        if old.stage is not Stage.SUPERSEDED:
            with self.backend.lock(f"wflock:{old.task_id}"):
                old = self._load(old.task_id) or old
                previous = old.stage
                old.stage = Stage.SUPERSEDED
                old.status = "superseded"
                old.superseded_by = new_id
                old.version += 1
                old.history.append(
                    {
                        "from": previous.value,
                        "to": Stage.SUPERSEDED.value,
                        "reason": "base_sha_changed",
                        "old_base_sha": old.base_sha,
                        "new_base_sha": new_base_sha,
                        "at": _now_iso(),
                        "version": old.version,
                    }
                )
                if not self._save(old):
                    raise RuntimeError(f"failed to persist superseded task {old.task_id}")
        if not self._write_pointer(
            repo, pr_number, replacement.task_id, head_sha, replacement.generation, base_sha=replacement.base_sha
        ):
            raise RuntimeError(f"failed to commit head pointer for {replacement.task_id}")
        return old

    def reopen_for_late_finding(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        *,
        reason: str = "late_finding_reopen",
    ) -> tuple[TaskRecord | None, TaskRecord | None]:
        """Invalidate a ``MERGE_READY`` task on ``head_sha`` and mint a fresh
        generation-suffixed replacement task at ``Stage.NEW`` so the PR head is
        never wedged in terminal ``SUPERSEDED``.

        Returns ``(old_superseded, new_replacement)`` or ``(None, None)`` when
        no ``MERGE_READY`` task exists for the current head.
        """
        with self._head_lock(repo, pr_number):
            pointer = self._read_pointer(repo, pr_number)
            head_norm = str(head_sha or "").strip().lower()
            old: TaskRecord | None = None
            if pointer is not None:
                if str(pointer.get("head_sha") or "").strip().lower() != head_norm:
                    return None, None
                old_id = str(pointer.get("task_id") or "")
                old = self._load(old_id) if old_id else None
            else:
                old = self._load(self.task_id_for(repo, pr_number, head_sha))
            if old is None:
                return None, None
            # Retry recovery: finish committing pointer if an earlier reopen was interrupted.
            if old.stage is Stage.SUPERSEDED and old.superseded_by:
                pending_repl = self._load(old.superseded_by)
                if pending_repl is not None and pending_repl.head_sha.lower() == head_norm:
                    if not self._write_pointer(
                        repo, pr_number, pending_repl.task_id, pending_repl.head_sha,
                        pending_repl.generation, base_sha=pending_repl.base_sha,
                    ):
                        return None, None
                    return old, pending_repl
                return None, None
            if old.stage is not Stage.MERGE_READY:
                return None, None

            pointer_gen = int(pointer.get("generation") or 1) if pointer else 1
            gen = max(pointer_gen, int(old.generation or 1)) + 1
            base_id = self.task_id_for(repo, pr_number, old.head_sha)
            new_id = f"{base_id}#gen{gen}"

            replacement = self._create_replacement_record(
                repo,
                pr_number,
                old.head_sha,
                old,
                gen,
                new_id,
                old.manifest_hash,
                base_sha=old.base_sha,
                reason="reopened_for_late_finding",
            )

            with self.backend.lock(f"wflock:{old.task_id}"):
                old = self._load(old.task_id) or old
                if old.stage is not Stage.MERGE_READY:
                    return None, None
                previous = old.stage
                old.stage = Stage.SUPERSEDED
                old.status = "superseded"
                old.superseded_by = new_id
                old.version += 1
                old.history.append(
                    {
                        "from": previous.value,
                        "to": Stage.SUPERSEDED.value,
                        "reason": str(reason or "late_finding_reopen"),
                        "at": _now_iso(),
                        "version": old.version,
                    }
                )
                if not self._save(old):
                    return None, None

            if not self._write_pointer(
                repo, pr_number, replacement.task_id, old.head_sha, replacement.generation, base_sha=replacement.base_sha
            ):
                return None, None
            return old, replacement

    def _create_replacement_record(
        self,
        repo: str,
        pr_number: int,
        new_head: str,
        base_rec: TaskRecord,
        generation: int,
        replacement_id: str,
        manifest_hash: str | None,
        *,
        tenant_id: str | None = None,
        installation_id: int | None = None,
        repo_id: int | None = None,
        base_sha: str | None = None,
        budget_mode: str | None = None,
        reason: str = "created",
    ) -> TaskRecord:
        replacement = self._load(replacement_id)
        effective_base = base_sha if base_sha is not None else base_rec.base_sha
        effective_tenant = str(tenant_id) if tenant_id is not None else base_rec.tenant_id
        effective_inst = installation_id if installation_id is not None else base_rec.installation_id
        effective_repo_id = repo_id if repo_id is not None else base_rec.repo_id
        effective_budget = str(budget_mode) if budget_mode is not None else base_rec.budget_mode
        if replacement is None:
            replacement = TaskRecord(
                task_id=replacement_id,
                repo=base_rec.repo,
                pr_number=int(pr_number),
                head_sha=new_head,
                eval_id=_eval_id(base_rec.repo, pr_number, new_head) if new_head != base_rec.head_sha else base_rec.eval_id,
                manifest_hash=manifest_hash if manifest_hash is not None else base_rec.manifest_hash,
                stage=Stage.NEW,
                generation=generation,
                version=1,
                budget_mode=effective_budget,
                tenant_id=effective_tenant,
                installation_id=effective_inst,
                repo_id=effective_repo_id,
                base_sha=effective_base,
                budget_allocation=dict(base_rec.budget_allocation),
                deadline_at=base_rec.deadline_at,
                status="pending",
                history=[{"from": None, "to": Stage.NEW.value, "reason": reason,
                          "at": _now_iso(), "version": 1}],
            )
            if not self.backend.nx_set(_task_key(replacement_id), replacement.model_dump_json()):
                loaded = self._load(replacement_id)
                if loaded is None:
                    raise RuntimeError(f"failed to persist replacement task {replacement_id}")
                replacement = loaded
        return replacement

    def _mint_replacement(
        self,
        repo: str,
        pr_number: int,
        new_head: str,
        base_rec: TaskRecord,
        generation: int,
        replacement_id: str,
        manifest_hash: str | None,
        *,
        tenant_id: str | None = None,
        installation_id: int | None = None,
        repo_id: int | None = None,
        base_sha: str | None = None,
        budget_mode: str | None = None,
        reason: str = "created",
    ) -> TaskRecord:
        replacement = self._create_replacement_record(
            repo, pr_number, new_head, base_rec, generation, replacement_id, manifest_hash,
            tenant_id=tenant_id, installation_id=installation_id, repo_id=repo_id,
            base_sha=base_sha, budget_mode=budget_mode, reason=reason,
        )
        if not self._write_pointer(
            repo, pr_number, replacement.task_id, new_head, replacement.generation, base_sha=replacement.base_sha
        ):
            raise RuntimeError(f"failed to commit head pointer for {replacement.task_id}")
        return replacement

    def claim_delivery(self, delivery_id: str) -> bool:
        """NX dedupe for webhook deliveries: True the first time only."""
        return bool(self.backend.nx_set(f"wf-delivery:{delivery_id}", "1"))

    def pending_tasks(self) -> list[TaskRecord]:
        """All non-terminal, non-cancelled tasks (oldest first) for sweeper reconstruction."""
        out: list[TaskRecord] = []
        for key in self.backend.keys("wf-task:*"):
            raw = self.backend.get(key)
            if raw is None:
                continue
            try:
                rec = TaskRecord.model_validate_json(raw)
            except Exception:  # nosec B112 - skip malformed stored record
                continue
            if rec.stage not in TERMINAL_STAGES and not rec.cancelled:
                out.append(rec)
        out.sort(key=lambda r: (r.created_at, r.task_id))
        return out


# ---------------------------------------------------------------------------
# Budgets. Modes scale spend; mandatory gates are NEVER weakened by budget.
# ---------------------------------------------------------------------------

class BudgetMode(str, Enum):
    BUDGET = "BUDGET"
    BALANCED = "BALANCED"
    PRECISE = "PRECISE"
    ULTRA = "ULTRA"


class BudgetConfig(BaseModel):
    mode: BudgetMode
    risk_band: str = "normal"
    max_agent_tasks: int
    diff_char_budget: int
    sandbox_allowed: bool
    verification_level: str
    mandatory_gates_enforced: bool = True


# (base agent tasks, base diff-char budget) per mode; risk adds on top.
_BUDGET_BASE: dict[BudgetMode, tuple[int, int]] = {
    BudgetMode.BUDGET: (1, 20_000),
    BudgetMode.BALANCED: (3, 60_000),
    BudgetMode.PRECISE: (6, 150_000),
    BudgetMode.ULTRA: (12, 400_000),
}
_RISK_BANDS = ("low", "normal", "high", "critical")


def _norm_risk(risk_band: Any) -> str:
    raw = getattr(risk_band, "value", risk_band)
    band = str(raw or "").strip().lower()
    return band if band in _RISK_BANDS else "normal"


def budget_for(mode: BudgetMode | str, risk_band: str) -> BudgetConfig:
    """Pure budget table. ULTRA is highest, BUDGET lowest, monotonic in risk.

    Invariants: ``mandatory_gates_enforced`` is ALWAYS True (budget never
    weakens gates), and ``sandbox_allowed`` is False only for BUDGET+low.
    High/critical risk always gets full verification regardless of mode.
    """
    m = mode if isinstance(mode, BudgetMode) else BudgetMode(str(getattr(mode, "value", mode)).upper())
    band = _norm_risk(risk_band)
    base_tasks, base_diff = _BUDGET_BASE[m]
    task_add = {"low": 0, "normal": 0, "high": 1, "critical": 2}[band]
    diff_mult = {"low": 1.0, "normal": 1.0, "high": 1.5, "critical": 2.0}[band]
    if band in ("high", "critical") or m in (BudgetMode.PRECISE, BudgetMode.ULTRA):
        level = "full"
    elif m is BudgetMode.BALANCED:
        level = "targeted"
    else:  # BUDGET at low/normal risk
        level = "targeted"
    return BudgetConfig(
        mode=m,
        risk_band=band,
        max_agent_tasks=base_tasks + task_add,
        diff_char_budget=int(base_diff * diff_mult),
        sandbox_allowed=not (m is BudgetMode.BUDGET and band == "low"),
        verification_level=level,
        mandatory_gates_enforced=True,
    )


def remaining_budget(
    task: TaskRecord,
    spent: dict[str, Any] | int,
    budget: BudgetConfig | None = None,
) -> dict[str, Any]:
    """Honest remaining-budget arithmetic (remaining may go negative = over).

    ``spent`` is ``{"agent_tasks": int, "diff_chars": int}`` (missing keys = 0)
    or a bare int meaning agent tasks spent. When ``budget`` is omitted it is
    derived from the task's stored ``budget_mode`` at normal risk — callers
    that know the risk band should pass ``budget_for(...)`` explicitly.
    """
    cfg = budget or budget_for(task.budget_mode or BudgetMode.BALANCED, "normal")
    if isinstance(spent, dict):
        spent_tasks = int(spent.get("agent_tasks") or 0)
        spent_diff = int(spent.get("diff_chars") or 0)
    else:
        spent_tasks, spent_diff = int(spent), 0
    remaining_tasks = cfg.max_agent_tasks - spent_tasks
    remaining_diff = cfg.diff_char_budget - spent_diff
    return {
        "mode": cfg.mode.value,
        "risk_band": cfg.risk_band,
        "max_agent_tasks": cfg.max_agent_tasks,
        "spent_agent_tasks": spent_tasks,
        "remaining_agent_tasks": remaining_tasks,
        "diff_char_budget": cfg.diff_char_budget,
        "spent_diff_chars": spent_diff,
        "remaining_diff_chars": remaining_diff,
        "exhausted": remaining_tasks <= 0 or remaining_diff <= 0,
        "mandatory_gates_enforced": cfg.mandatory_gates_enforced,
    }
