"""Per-stage status for one review run.

A run record only knows ``queued``/``running``/``completed``/``failed``, so the
dashboard cannot tell which passes actually ran. This module keeps a stage list
(the diff fetch, the walkthrough, each findings batch, the static scanner, each
focused pass, pre-merge checks, the verifier, publication, merge readiness) and
persists it into the run record under ``pipeline`` as the review progresses.

Rules, in the spirit of the rest of the review engine:

- A stage is only ``done`` when its work actually happened. A walkthrough that
  fell back to a deterministic summary is ``degraded``, never ``done``.
- Recording is best effort: a store error or a write race must never change the
  review's outcome, so every write is guarded and every transition is local.
- Nothing here creates a run record. Without a ``run_id`` (unit tests, the
  Actions lite path) the recorder is a no-op.

No store import at module scope, so this stays importable (and testable) on its
own, like ``review.specialists``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Sequence

log = logging.getLogger("pr-agent.review.stages")

__all__ = [
    "STATUSES",
    "TERMINAL_STATUSES",
    "PENDING",
    "RUNNING",
    "DONE",
    "FAILED",
    "SKIPPED",
    "DEGRADED",
    "STAGE_LABELS",
    "ROLE_LABELS",
    "BASE_STAGES",
    "stage_id",
    "stage_label",
    "sort_key",
    "StageRecorder",
    "mark_stage",
    "recorder_for",
    "run_record_writer",
]

# --- statuses --------------------------------------------------------------

PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
SKIPPED = "skipped"
DEGRADED = "degraded"

STATUSES = frozenset({PENDING, RUNNING, DONE, FAILED, SKIPPED, DEGRADED})
TERMINAL_STATUSES = frozenset({DONE, FAILED, SKIPPED, DEGRADED})

#: Minimum gap between two persisted snapshots while a review runs. The final
#: snapshot is always written, so a throttled write is never the last word.
FLUSH_INTERVAL_S = 0.75

# --- vocabulary ------------------------------------------------------------

#: Display order and wording for the base stages (one stage per id below).
STAGE_LABELS: dict[str, str] = {
    "diff": "Diff & context",
    "walkthrough": "Walkthrough",
    "findings": "Findings",
    "static_scan": "Static scanner",
    "specialists": "Specialist pass",
    "pre_merge_checks": "Pre-merge checks",
    "linked_issues": "Linked issues",
    "verify": "Verifier & dedupe",
    "publish": "Publish to GitHub",
    "readiness": "Merge readiness",
}

#: Friendly names for ``specialists:<role>`` stage ids (mirrors
#: ``pipeline.ROLE_FOCUS_ORDER``; kept local so this module has no review import).
ROLE_LABELS: dict[str, str] = {
    "security_reviewer": "Security pass",
    "performance_reviewer": "Performance pass",
    "test_and_regression_agent": "Regression pass",
    "architecture_reviewer": "Architecture pass",
    "dependency_agent": "Dependency pass",
}

#: Stages every structured review plans up front, so a run that fails early
#: still reports which passes never got their turn instead of showing nothing.
#: Findings batches (``findings:<n>``) and specialist roles are planned once the
#: diff is known, since how many of each there are depends on it.
BASE_STAGES: tuple[str, ...] = (
    "diff",
    "walkthrough",
    "static_scan",
    "pre_merge_checks",
    "linked_issues",
    "verify",
    "publish",
)


def stage_id(kind: str, qualifier: Any = None) -> str:
    """``("findings", 2)`` -> ``"findings:2"``; a bare kind when no qualifier."""
    suffix = str(qualifier if qualifier is not None else "").strip()
    return f"{kind}:{suffix}" if suffix else kind


def stage_label(sid: str) -> str:
    """Human label for a stage id, split on the first ``:``."""
    kind, _, qualifier = sid.partition(":")
    base = STAGE_LABELS.get(kind, kind.replace("_", " "))
    if not qualifier:
        return base
    if kind == "specialists":
        return ROLE_LABELS.get(qualifier, f"{base}: {qualifier.replace('_', ' ')}")
    if kind == "findings":
        return f"{base} batch {qualifier}"
    return f"{base} {qualifier}"


#: Reading order for the checklist, independent of the order passes happen to be
#: planned or dispatched in (the batches and focused passes run concurrently).
_KIND_ORDER: dict[str, int] = {
    "diff": 0,
    "walkthrough": 1,
    "findings": 2,
    "static_scan": 3,
    "specialists": 4,
    "pre_merge_checks": 5,
    "linked_issues": 6,
    "verify": 7,
    "publish": 8,
    "readiness": 9,
}


def sort_key(sid: str) -> tuple[int, str]:
    kind, _, qualifier = sid.partition(":")
    return (_KIND_ORDER.get(kind, 50), f"{qualifier:0>4}" if qualifier else "")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# --- writer ----------------------------------------------------------------


StageWriter = Callable[[dict[str, Any]], Awaitable[Any]]


def _store_module() -> Any:
    try:  # cwd=backend / PYTHONPATH=backend
        import store as _store  # type: ignore[import-not-found]
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend import store as _store  # type: ignore[no-redef]
    return _store


def run_record_writer(run_id: str) -> StageWriter:
    """Writer that merges the stage snapshot into ``run:{run_id}`` via CAS.

    Uses compare-and-set with reload and retry so a concurrent status, log, or
    result update from another worker/dispatcher is never overwritten, and never
    creates the record for an unknown id.
    """

    async def _write(payload: dict[str, Any]) -> bool:
        try:
            store = _store_module()
            key = f"run:{run_id}"
            for _ in range(5):
                raw = await store.arget(key)
                if raw is None:
                    return False
                record = json.loads(raw)
                if not isinstance(record, dict):
                    return False
                record["pipeline"] = payload
                if await store.arset_if_equal(key, raw, json.dumps(record)):
                    return True
            log.warning("stage snapshot write lost CAS race for run=%s", run_id)
            return False
        except Exception as exc:  # never let telemetry break a review
            log.warning("stage snapshot write failed for run=%s (%s)", run_id, type(exc).__name__)
            return False

    return _write


def recorder_for(pr_context: dict[str, Any] | None) -> "StageRecorder":
    """Recorder bound to ``pr_context['run_id']``; a no-op recorder when absent."""
    run_id = str((pr_context or {}).get("run_id") or "").strip()
    if not run_id:
        return StageRecorder()
    return StageRecorder(run_id=run_id, write=run_record_writer(run_id))


# --- snapshot helpers ------------------------------------------------------


def _public(stage: dict[str, Any]) -> dict[str, Any]:
    """One stage as it leaves the process: internal timing keys stripped."""
    return {k: v for k, v in stage.items() if not k.startswith("_")}


def mark_stage(
    payload: dict[str, Any] | None,
    sid: str,
    status: str,
    *,
    detail: str | None = None,
    counts: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Set one stage on an existing snapshot dict (in place). Returns ``payload``.

    Used by the post-review steps (merge readiness) that run after the review
    orchestrator has already produced its snapshot.
    """
    if not isinstance(payload, dict) or status not in STATUSES:
        return payload
    stages = payload.get("stages")
    if not isinstance(stages, list):
        stages = []
        payload["stages"] = stages
    entry = next((s for s in stages if isinstance(s, dict) and s.get("id") == sid), None)
    if entry is None:
        entry = {"id": sid, "label": stage_label(sid), "started_at": None, "finished_at": None,
                 "duration_ms": None, "detail": None, "counts": {}}
        stages.append(entry)
    entry["status"] = status
    if detail is not None:
        entry["detail"] = str(detail)[:240] or None
    if counts is not None:
        entry["counts"] = dict(counts)
    if status in TERMINAL_STATUSES:
        entry["finished_at"] = _now_iso()
        if not entry.get("started_at"):
            entry["started_at"] = entry["finished_at"]
    payload["updated_at"] = _now_iso()
    return payload


# --- recorder --------------------------------------------------------------


class StageRecorder:
    """Tracks the stages of one review run and persists snapshots.

    Timing is monotonic per stage, so ``duration_ms`` is wall-clock-free and a
    clock jump cannot produce a negative duration. All methods are synchronous
    (the passes call them from inside coroutines) and the persistence is a
    background task, throttled to :data:`FLUSH_INTERVAL_S`.
    """

    def __init__(
        self,
        *,
        run_id: str = "",
        write: StageWriter | None = None,
        clock: Callable[[], float] = time.monotonic,
        flush_interval_s: float = FLUSH_INTERVAL_S,
    ) -> None:
        self.run_id = run_id
        self._write = write if run_id else None
        self._clock = clock
        self._flush_interval_s = max(0.0, float(flush_interval_s))
        self._stages: dict[str, dict[str, Any]] = {}
        self._task: asyncio.Task[Any] | None = None
        self._dirty = False
        self._closed = False
        self._last_write_at = 0.0

    # -- local state --------------------------------------------------------

    def plan(self, stage_ids: Iterable[str]) -> None:
        """Register stages as ``pending``; ids already known keep their state."""
        for raw in stage_ids:
            sid = str(raw or "").strip()
            if not sid or sid in self._stages:
                continue
            self._stages[sid] = {
                "id": sid,
                "label": stage_label(sid),
                "status": PENDING,
                "started_at": None,
                "finished_at": None,
                "duration_ms": None,
                "detail": None,
                "counts": {},
                "_t0": None,
            }
        self._schedule()

    def begin(self, sid: str, *, detail: str | None = None) -> None:
        """Mark a stage as running (re-beginning a finished stage restarts it)."""
        stage = self._stage(sid)
        stage["status"] = RUNNING
        stage["started_at"] = _now_iso()
        stage["finished_at"] = None
        stage["duration_ms"] = None
        stage["detail"] = str(detail)[:240] if detail else None
        stage["_t0"] = self._clock()
        self._schedule()

    def end(
        self,
        sid: str,
        status: str = DONE,
        *,
        detail: str | None = None,
        counts: dict[str, Any] | None = None,
    ) -> None:
        """Finish a stage with a terminal status, duration and (optional) counts."""
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"not a terminal stage status: {status!r}")
        stage = self._stage(sid)
        now = self._clock()
        t0 = stage.get("_t0")
        stage["status"] = status
        stage["finished_at"] = _now_iso()
        if isinstance(t0, (int, float)):
            stage["duration_ms"] = max(0, int(round((now - float(t0)) * 1000)))
        if not stage.get("started_at"):
            stage["started_at"] = stage["finished_at"]
        if detail is not None:
            stage["detail"] = str(detail)[:240] or None
        if counts is not None:
            stage["counts"] = {str(k): v for k, v in counts.items()}
        self._schedule()

    def skip(self, sid: str, reason: str = "") -> None:
        self.end(sid, SKIPPED, detail=reason or None)

    def fail(self, sid: str, reason: str = "") -> None:
        self.end(sid, FAILED, detail=reason or None)

    def degrade(self, sid: str, reason: str = "") -> None:
        self.end(sid, DEGRADED, detail=reason or None)

    def status_of(self, sid: str) -> str:
        stage = self._stages.get(sid)
        return str(stage.get("status")) if stage else ""

    def snapshot(self) -> dict[str, Any]:
        """The full stage list in reading order, as the run record stores it."""
        ordered = sorted(self._stages.values(), key=lambda s: sort_key(str(s.get("id") or "")))
        return {
            "run_id": self.run_id or None,
            "stages": [_public(s) for s in ordered],
            "updated_at": _now_iso(),
        }

    # -- persistence --------------------------------------------------------

    def _stage(self, sid: str) -> dict[str, Any]:
        stage = self._stages.get(sid)
        if stage is None:  # a stage the caller never planned is still recorded
            self.plan([sid])
            stage = self._stages[sid]
        return stage

    def _schedule(self) -> None:
        if self._write is None or self._closed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # sync context (unit tests, scripts): nothing to schedule
            return
        if self._task is not None and not self._task.done():
            self._dirty = True
            return
        self._dirty = False
        self._task = loop.create_task(self._flush_loop())

    async def _flush_loop(self) -> None:
        while True:
            self._dirty = False
            await self._write_snapshot()
            if self._closed or not self._dirty:
                return
            await asyncio.sleep(self._flush_interval_s)

    async def _write_snapshot(self) -> None:
        if self._write is None:
            return
        payload = self.snapshot()
        self._last_write_at = self._clock()
        try:
            await self._write(payload)
        except Exception as exc:  # a custom writer must not break the review either
            log.warning("stage writer failed for run=%s (%s)", self.run_id or "-", type(exc).__name__)

    async def flush(self) -> None:
        """Wait for any in-flight write and persist the current state once."""
        task = self._task
        if task is not None and not task.done():
            try:
                await task
            except Exception:  # pragma: no cover - _flush_loop swallows its own errors
                pass
        await self._write_snapshot()

    async def close(self, detail: str = "did not run in this review") -> None:
        """Settle the record: leftover stages become skipped/failed, then flush.

        A stage that never started did not run (``skipped``); a stage left
        mid-flight was cut off (``failed``). Neither is reported as done.
        """
        if self._closed:
            return
        self._closed = True
        for sid, stage in list(self._stages.items()):
            status = stage.get("status")
            if status == PENDING:
                self.end(sid, SKIPPED, detail=detail)
            elif status == RUNNING:
                self.end(sid, FAILED, detail=detail)
        await self.flush()
        self._task = None


def summarize(stages: Sequence[dict[str, Any]] | None) -> dict[str, int]:
    """Counts by status for a stage list (used by tests and callers that need a tally)."""
    out = {status: 0 for status in (PENDING, RUNNING, DONE, FAILED, SKIPPED, DEGRADED)}
    for stage in stages or []:
        if isinstance(stage, dict):
            status = str(stage.get("status") or "")
            if status in out:
                out[status] += 1
    return out
