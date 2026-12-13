"""Bridge to the Pi Durable worker (``durable/``): crash-safe delivery of PR Agent runs.

Without this, a run lives only in this process: ``enqueue_dispatch`` hands it to an in-memory thread pool, so a
restart or deploy loses every queued run (the reaper then marks it failed). With ``PI_DURABLE_URL`` and
``PI_DURABLE_TOKEN`` set, the job is persisted to the shared store and handed to a durable worker that keeps
asking this backend to *ensure* the run is executing until it is terminal, surviving restarts of either side.

The worker never runs a review. It owns delivery; the review pipeline stays here. Everything is idempotent:
The execution lease is token-fenced (see ``Heartbeat``), so a replayed ``ensure`` cannot start a second concurrent execution
of a run unless a holder goes silent for longer than the lease, and then it cannot disturb its successor.

Unset (the default) -> ``enabled()`` is False and the legacy in-process path is used unchanged.
"""
from __future__ import annotations

import hmac
import logging
import os
import threading
import time
import urllib.parse
import uuid
from typing import Any

import httpx

try:
    import store
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import store as store  # type: ignore[no-redef]

log = logging.getLogger("pr-agent.durable")

JOB_TTL_S = 7 * 24 * 3600
DLQ_TTL_S = 14 * 24 * 3600
SUBMIT_TIMEOUT_S = 5.0
# A staged job that was never accepted by the worker (process died in between) is re-submitted after this long.
ORPHAN_AFTER_S = 60


def _url() -> str:
    """Normalised worker URL: a bare ``host:port`` gets ``http://`` so a missing scheme is not a silent failure."""
    raw = os.getenv("PI_DURABLE_URL", "").strip().rstrip("/")
    if raw and "://" not in raw:
        raw = f"http://{raw}"
    return raw


def _token() -> str:
    return os.getenv("PI_DURABLE_TOKEN", "").strip()


def enabled() -> bool:
    return bool(_url() and _token())


def worker_url() -> str:
    return _url()


def worker_token() -> str:
    return _token()


def lease_seconds() -> int:
    """Short on purpose: the executing thread refreshes it, so a crashed run is picked up within this window."""
    try:
        return max(15, min(int(os.getenv("DURABLE_RUN_LEASE_S", "120")), 3600))
    except ValueError:
        return 120


def max_age_seconds() -> int:
    """How long the worker keeps a job alive before it gives up; the reaper must not fail a queued run sooner."""
    try:
        return max(60, int(os.getenv("PI_DURABLE_MAX_AGE_S", str(6 * 3600))))
    except ValueError:
        return 6 * 3600


def job_key(run_id: str) -> str:
    return f"durablejob:{run_id}"


def _submitted_key(run_id: str) -> str:
    return f"durablesub:{run_id}"


def _lease_key(run_id: str) -> str:
    return f"durablelease:{run_id}"


def verify_token(header: str | None) -> bool:
    """Constant-time check of the worker's bearer token. Fails closed when no token is configured."""
    token = _token()
    if not token:
        return False
    try:
        return hmac.compare_digest((header or "").strip().encode(), f"Bearer {token}".encode())
    except (UnicodeEncodeError, TypeError):
        return False


def stage(run_id: str, agent_cfg: dict[str, Any], pr: dict[str, Any]) -> None:
    """Persist what ``ensure`` needs to execute the run after any restart."""
    store.rset_json(job_key(run_id), {"agent_cfg": agent_cfg, "pr": pr, "staged_at": time.time()}, ex=JOB_TTL_S)


def load(run_id: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    job = store.rget_json(job_key(run_id))
    if not isinstance(job, dict) or not isinstance(job.get("agent_cfg"), dict) or not isinstance(job.get("pr"), dict):
        return None
    return job["agent_cfg"], job["pr"]


def has_job(run_id: str) -> bool:
    return isinstance(store.rget_json(job_key(run_id)), dict)


def submit(run_id: str) -> bool:
    """Hand a staged job to the worker. True only when the worker durably accepted it."""
    try:
        resp = httpx.post(
            f"{_url()}/v1/runs",
            # The deadline travels with the job, so the worker needs no matching setting of its own.
            json={"run_id": run_id, "max_age_s": max_age_seconds()},
            headers={"Authorization": f"Bearer {_token()}"},
            timeout=SUBMIT_TIMEOUT_S,
        )
        resp.raise_for_status()
    except Exception as exc:
        log.warning("durable worker did not accept run=%s: %s", run_id, exc)
        return False
    store.rset(_submitted_key(run_id), "1", ex=JOB_TTL_S)
    return True


def discard_job(run_id: str) -> None:
    """Drop the staged payload so a late ``ensure`` finds nothing to execute. Leaves any lease alone."""
    for key in (job_key(run_id), _submitted_key(run_id)):
        try:
            store.rdelete(key)
        except Exception as exc:
            log.warning("could not clear %s: %s", key, exc)


class Heartbeat:
    """An execution lease for one run, owned by a per-claim token.

    Acquire it *before* queueing the work, so a run waiting for a free executor thread keeps its reservation. The
    token fences both operations: a holder that lost the lease (heartbeat gap longer than the TTL) can neither
    renew over its successor nor delete the successor's lease.
    """

    def __init__(self, run_id: str, token: str) -> None:
        self.run_id = run_id
        self.token = token
        self.lost = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._beat, name=f"durable-lease-{run_id[:8]}", daemon=True)
        self._thread.start()

    @classmethod
    def acquire(cls, run_id: str) -> "Heartbeat | None":
        """Take the lease and start keeping it alive. ``None`` while another live execution holds it."""
        token = uuid.uuid4().hex
        if not store.rset(_lease_key(run_id), token, ex=lease_seconds(), nx=True):
            return None
        return cls(run_id, token)

    def _beat(self) -> None:
        interval = max(5.0, lease_seconds() / 3)
        while not self._stop.wait(interval):
            try:
                if not store.rexpire_if_equal(_lease_key(self.run_id), self.token, lease_seconds()):
                    self.lost = True
                    log.error("lease for run=%s was taken over; this execution no longer owns it", self.run_id)
                    return
            except Exception as exc:
                log.warning("lease heartbeat failed for run=%s: %s", self.run_id, exc)

    def stop(self) -> None:
        """Stop renewing and release the lease, but only if it is still ours."""
        self._stop.set()
        try:
            store.rdelete_if_equal(_lease_key(self.run_id), self.token)
        except Exception as exc:
            log.warning("could not release lease for run=%s: %s", self.run_id, exc)

    def __enter__(self) -> "Heartbeat":
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()


class Handoff:
    """Outcome of ``dispatch``: the worker accepted the run, or the caller must execute it locally under ``lease``."""

    def __init__(self, accepted: bool, lease: Heartbeat | None = None) -> None:
        self.accepted = accepted
        self.lease = lease


def dispatch(agent_cfg: dict[str, Any], pr: dict[str, Any], run_id: str) -> Handoff:
    """Stage and submit. If the worker did not (or may not have) accept it, decide who executes, exactly once.

    A timed-out submit is ambiguous: the worker may have committed the task. So the local fallback must win the
    run's lease before it starts. If it cannot, the worker already holds it and the run is theirs; if it can, the
    staged payload is dropped so a late ``ensure`` from the worker finds nothing and stands down.
    """
    try:
        stage(run_id, agent_cfg, pr)
    except Exception as exc:
        log.warning("could not stage run=%s for the durable worker: %s", run_id, exc)
        return Handoff(False, Heartbeat.acquire(run_id))
    if submit(run_id):
        return Handoff(True)
    lease = Heartbeat.acquire(run_id)
    if lease is None:
        log.warning("run=%s: submit was not confirmed but the worker already holds the lease; leaving it to the worker", run_id)
        return Handoff(True)
    discard_job(run_id)
    return Handoff(False, lease)


def lease_alive(run_id: str) -> bool:
    """True while an executing thread is refreshing the lease (a crashed one lets it expire)."""
    return bool(store.rget(_lease_key(run_id)))


def resubmit_orphan_workflows() -> int:
    """Re-submit staged workflow handoffs the durable worker never accepted."""
    if not enabled():
        return 0
    if os.getenv("HELIOS_WORKFLOW_SHADOW_ONLY", "").strip().lower() in ("1", "true", "yes"):
        return 0
    count = 0
    try:
        keys = store.rkeys("durablewf:*")
    except Exception as exc:
        log.warning("orphan workflow scan failed: %s", exc)
        return 0
    if not keys:
        return 0
    try:
        from workflow.taskmaster import TERMINAL_STAGES, StoreTaskBackend, TaskMaster
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow.taskmaster import TERMINAL_STAGES, StoreTaskBackend, TaskMaster  # type: ignore[no-redef]
    tm = TaskMaster(StoreTaskBackend(store))
    now = time.time()
    for key in keys:
        task_id = key.split(":", 1)[1]
        staged = store.rget_json(key)
        if not isinstance(staged, dict) or store.rget(_workflow_submitted_key(task_id)):
            continue
        if now - float(staged.get("staged_at") or 0) < ORPHAN_AFTER_S:
            continue
        rec = tm.get_task(task_id)
        if rec is None or rec.cancelled or rec.stage in TERMINAL_STAGES:
            store.rdelete(key)
            continue
        current = tm.current_task(rec.repo, rec.pr_number)
        if current is not None and current.task_id != rec.task_id:
            store.rdelete(key)
            continue
        if submit_workflow(task_id):
            count += 1
    return count


def resubmit_orphans() -> int:
    """Re-submit staged jobs and workflows the worker never accepted (the process died between staging and submitting)."""
    if not enabled():
        return 0
    count = 0
    try:
        keys = store.rkeys("durablejob:*")
    except Exception as exc:
        log.warning("orphan scan failed: %s", exc)
        keys = []
    for key in keys:
        run_id = key.split(":", 1)[1]
        job = store.rget_json(key)
        if not isinstance(job, dict) or store.rget(_submitted_key(run_id)):
            continue
        if time.time() - float(job.get("staged_at") or 0) < ORPHAN_AFTER_S:
            continue
        run = store.rget_json(f"run:{run_id}")
        if not isinstance(run, dict) or run.get("status") != "queued":
            store.rdelete(key)
            continue
        if submit(run_id):
            count += 1
    count += resubmit_orphan_workflows()
    return count


# ---------------------------------------------------------------------------
# Durable workflow staging, submission, cancellation, and DLQ
# ---------------------------------------------------------------------------


def workflow_key(task_id: str) -> str:
    return f"durablewf:{task_id}"


def _workflow_submitted_key(task_id: str) -> str:
    return f"durablewfsub:{task_id}"


def dlq_key(kind: str, item_id: str) -> str:
    safe_kind = str(kind or "unknown").strip() or "unknown"
    safe_id = str(item_id or "").strip()
    return f"durabledlq:{safe_kind}:{safe_id}"


def stage_workflow(task_id: str, payload: dict[str, Any]) -> None:
    """Persist workflow tick payload so the backend can resume/tick after restart."""
    store.rset_json(
        workflow_key(task_id),
        {"task_id": task_id, "payload": dict(payload), "staged_at": time.time()},
        ex=JOB_TTL_S,
    )


def load_staged_workflow(task_id: str) -> dict[str, Any] | None:
    """Load the staged payload for a durable workflow task, or None if missing."""
    raw = store.rget_json(workflow_key(task_id))
    if not isinstance(raw, dict):
        return None
    payload = raw.get("payload")
    if isinstance(payload, dict):
        return payload
    return raw


def discard_workflow(task_id: str, *, raise_on_error: bool = False) -> None:
    """Clear staged workflow payload and submitted marker."""
    first_exc: Exception | None = None
    for key in (workflow_key(task_id), _workflow_submitted_key(task_id)):
        try:
            store.rdelete(key)
        except Exception as exc:
            log.warning("could not clear %s: %s", key, exc)
            if first_exc is None:
                first_exc = exc
    if raise_on_error and first_exc is not None:
        raise first_exc


def submit_workflow(task_id: str, max_age_s: int | None = None) -> bool:
    """Submit a workflow task to the Pi Durable worker (POST /v1/workflows)."""
    if not enabled():
        return False
    age = int(max_age_s) if max_age_s is not None else max_age_seconds()
    try:
        resp = httpx.post(
            f"{_url()}/v1/workflows",
            json={"task_id": task_id, "max_age_s": age},
            headers={"Authorization": f"Bearer {_token()}"},
            timeout=SUBMIT_TIMEOUT_S,
        )
        resp.raise_for_status()
    except Exception as exc:
        log.warning("durable worker did not accept workflow=%s: %s", task_id, exc)
        return False
    store.rset(_workflow_submitted_key(task_id), "1", ex=JOB_TTL_S)
    return True


def cancel_workflow(task_id: str) -> bool:
    """Request cancellation of a live durable workflow tick task (POST /v1/workflows/{id}/cancel)."""
    if not enabled():
        return False
    encoded = urllib.parse.quote(str(task_id), safe="")
    try:
        resp = httpx.post(
            f"{_url()}/v1/workflows/{encoded}/cancel",
            headers={"Authorization": f"Bearer {_token()}"},
            timeout=SUBMIT_TIMEOUT_S,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and "cancelled" in data:
            return bool(data["cancelled"])
        return True
    except Exception as exc:
        log.warning("durable worker could not cancel workflow=%s: %s", task_id, exc)
        return False


def record_durable_dlq(
    kind: str,
    item_id: str,
    reason: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a dead-lettered durable run or workflow item with a bounded TTL."""
    safe_kind = str(kind or "unknown").strip() or "unknown"
    safe_id = str(item_id or uuid.uuid4().hex).strip()
    entry: dict[str, Any] = {
        "kind": safe_kind,
        "item_id": safe_id,
        "reason": str(reason or "unknown"),
        "payload": dict(payload) if isinstance(payload, dict) else (payload if payload is not None else None),
        "recorded_at": time.time(),
    }
    store.rset_json(dlq_key(safe_kind, safe_id), entry, ex=DLQ_TTL_S)
    return entry


def list_durable_dlq(limit: int = 50, *, kind: str | None = None) -> list[dict[str, Any]]:
    """Return dead-lettered durable entries (newest first), capped at ``limit``."""
    cap = max(0, int(limit))
    if cap == 0:
        return []
    pattern = f"durabledlq:{str(kind).strip()}:*" if kind else "durabledlq:*"
    try:
        keys = store.rkeys(pattern)
    except Exception as exc:
        log.warning("durable DLQ scan failed: %s", exc)
        return []
    items: list[dict[str, Any]] = []
    for key in keys:
        entry = store.rget_json(key)
        if isinstance(entry, dict):
            items.append(entry)
    items.sort(key=lambda item: float(item.get("recorded_at") or 0.0), reverse=True)
    return items[:cap]
