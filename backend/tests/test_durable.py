"""Pi Durable bridge: staging, the token-fenced ensure lease, internal auth, fallback and reaper behaviour."""
import asyncio
import secrets
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import durable
import main
import store

RUN = "run123abc"
AGENT = {"id": "a1", "name": "a1", "runtime_mode": "review_only"}
PR = {"repo": "o/r", "pr_number": 7}
TOKEN = secrets.token_hex(8)
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class InlineExecutor:
    """Runs submitted work immediately, so tests do not depend on thread scheduling."""

    def __init__(self):
        self.calls = []

    def submit(self, fn, *args):
        self.calls.append(args)
        fn(*args)


class ParkedExecutor:
    """Accepts work but never runs it: a saturated pool."""

    def __init__(self):
        self.calls = []

    def submit(self, fn, *args):
        self.calls.append((fn, args))


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setenv("PI_DURABLE_URL", "http://worker.invalid")
    monkeypatch.setenv("PI_DURABLE_TOKEN", TOKEN)
    monkeypatch.delenv("BACKEND_API_TOKEN", raising=False)
    store._MEM.clear()
    store.rset_json(f"run:{RUN}", {"run_id": RUN, "status": "queued", "created_at": main._now_iso(), "logs": []})
    started = []
    executor = InlineExecutor()
    monkeypatch.setattr(main, "_RUN_EXECUTOR", executor)
    # Executing a run would call the real pipeline; record the hand-off instead.
    monkeypatch.setattr(main, "_dispatch_tracked", lambda agent, pr, run_id: started.append(run_id))
    return {"client": TestClient(main.app), "started": started, "executor": executor}


def stage():
    durable.stage(RUN, AGENT, PR)


def ensure(env):
    return env["client"].post(f"/internal/durable/runs/{RUN}/ensure", headers=AUTH).json()["state"]


def test_disabled_without_url_or_token(monkeypatch):
    monkeypatch.delenv("PI_DURABLE_URL", raising=False)
    monkeypatch.setenv("PI_DURABLE_TOKEN", TOKEN)
    assert durable.enabled() is False
    monkeypatch.delenv("PI_DURABLE_TOKEN")
    assert durable.verify_token("Bearer ") is False  # no configured token -> fails closed


# ---- dispatch / fallback -------------------------------------------------------------------------------------


def test_enqueue_dispatch_uses_the_worker_when_it_accepts(env, monkeypatch):
    calls = []
    monkeypatch.setattr(durable, "submit", lambda run_id: calls.append(run_id) or True)
    monkeypatch.setattr(main, "_enqueue_local", lambda *a, **k: pytest.fail("must not run in-process"))
    assert main.enqueue_dispatch(AGENT, PR, RUN) is True
    assert calls == [RUN]
    assert durable.load(RUN) == (AGENT, PR)


def test_fallback_wins_the_lease_clears_the_job_and_runs_locally_once(env, monkeypatch):
    monkeypatch.setattr(durable, "submit", lambda run_id: False)
    assert main.enqueue_dispatch(AGENT, PR, RUN) is False  # in-process: not crash-safe
    assert env["started"] == [RUN]
    assert durable.load(RUN) is None  # a late ensure from the worker finds nothing to execute
    assert ensure(env) == "missing"
    assert env["started"] == [RUN]  # and the lease was released after the local run ended
    assert store.rget(f"durablelease:{RUN}") is None


def test_ambiguous_submit_when_the_worker_already_holds_the_lease_does_not_run_locally(env, monkeypatch):
    """The worker committed the task and its ensure already claimed the run; the response was lost (timeout)."""
    stage()
    worker_lease = durable.Heartbeat.acquire(RUN)
    assert worker_lease is not None
    monkeypatch.setattr(durable, "submit", lambda run_id: False)  # the POST timed out
    monkeypatch.setattr(main, "_enqueue_local", lambda *a, **k: pytest.fail("a second execution must not start"))
    main.enqueue_dispatch(AGENT, PR, RUN)
    assert durable.load(RUN) == (AGENT, PR)  # the worker's job is left intact
    worker_lease.stop()


def test_ambiguous_submit_when_the_worker_has_not_claimed_yet_stands_it_down(env, monkeypatch):
    monkeypatch.setattr(durable, "submit", lambda run_id: False)
    main.enqueue_dispatch(AGENT, PR, RUN)
    # The worker's first ensure arrives after the fallback took over.
    assert ensure(env) == "missing"
    assert env["started"] == [RUN]


def test_enqueue_dispatch_is_unchanged_when_disabled(env, monkeypatch):
    monkeypatch.delenv("PI_DURABLE_URL")
    local = []
    monkeypatch.setattr(main, "_enqueue_local", lambda a, p, r, lease=None: local.append((r, lease)))
    monkeypatch.setattr(durable, "dispatch", lambda *a: pytest.fail("durable must not be touched"))
    main.enqueue_dispatch(AGENT, PR, RUN)
    assert local == [(RUN, None)]


def test_inline_dispatch_does_not_block_the_event_loop(env, monkeypatch):
    """_DirectTasks callers are async; the blocking worker call must run in a thread."""
    import threading

    seen = []
    monkeypatch.setattr(main, "enqueue_dispatch", lambda a, p, r: seen.append(threading.current_thread()))

    class Ctx:
        def model_dump(self):
            return PR

        label = ""

    async def go():
        main_thread = threading.current_thread()
        await main._create_runs([AGENT], "o/r", 7, "a" * 40, "opened", Ctx(), [], main._DirectTasks())
        return main_thread

    main_thread = asyncio.run(go())
    assert seen and seen[0] is not main_thread


# ---- ensure endpoint -----------------------------------------------------------------------------------------


def test_ensure_requires_the_durable_token(env):
    c = env["client"]
    assert c.post(f"/internal/durable/runs/{RUN}/ensure").status_code == 401
    assert c.post(f"/internal/durable/runs/{RUN}/ensure", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_ensure_is_503_when_not_configured(env, monkeypatch):
    monkeypatch.delenv("PI_DURABLE_URL")
    assert env["client"].post(f"/internal/durable/runs/{RUN}/ensure", headers=AUTH).status_code == 503


def test_ensure_rejects_a_malformed_run_id(env):
    assert env["client"].post("/internal/durable/runs/bad%20id/ensure", headers=AUTH).status_code == 400


def test_ensure_claims_once_then_reports_running(env):
    stage()
    parked = ParkedExecutor()
    main._RUN_EXECUTOR = parked
    assert ensure(env) == "started"
    assert len(parked.calls) == 1
    # the lease is held (even though the work is still queued), so a replay never starts a second execution
    assert ensure(env) == "running"
    assert len(parked.calls) == 1


def test_ensure_runs_the_job_and_releases_the_lease_afterwards(env):
    stage()
    assert ensure(env) == "started"
    assert env["started"] == [RUN]
    assert store.rget(f"durablelease:{RUN}") is None


def test_a_run_queued_behind_a_saturated_executor_keeps_its_lease(env, monkeypatch):
    """The reservation must outlive the wait for a free thread, so a later ensure cannot queue a duplicate."""
    monkeypatch.setenv("DURABLE_RUN_LEASE_S", "15")
    stage()
    parked = ParkedExecutor()
    monkeypatch.setattr(main, "_RUN_EXECUTOR", parked)
    assert ensure(env) == "started"
    fn, args = parked.calls[0]
    lease = args[-1]
    assert isinstance(lease, durable.Heartbeat) and lease._thread.is_alive()  # renewing while it waits
    assert ensure(env) == "running"
    assert len(parked.calls) == 1
    lease.stop()


def test_ensure_restarts_a_run_whose_lease_expired(env):
    stage()
    main._RUN_EXECUTOR = ParkedExecutor()
    assert ensure(env) == "started"
    store.rdelete(f"durablelease:{RUN}")  # the executing process died; its heartbeat stopped
    store.rset_json(f"run:{RUN}", {"run_id": RUN, "status": "running", "logs": []})
    assert ensure(env) == "started"


@pytest.mark.parametrize("status,expected", [("completed", "done"), ("skipped", "done"), ("failed", "failed")])
def test_ensure_reports_terminal_runs(env, status, expected):
    stage()
    store.rset_json(f"run:{RUN}", {"run_id": RUN, "status": status})
    assert ensure(env) == expected
    assert env["started"] == []


def test_ensure_missing_run_or_payload(env):
    assert ensure(env) == "missing"  # no payload
    store._MEM.clear()
    assert ensure(env) == "missing"  # no run


def test_ensure_reports_busy_when_the_local_queue_is_full(env, monkeypatch):
    stage()
    monkeypatch.setattr(main, "_pending_runs", main._MAX_PENDING_RUNS)
    assert ensure(env) == "busy"
    assert store.rget(f"durablelease:{RUN}") is None  # released so the next poll can claim it


def test_ensure_does_not_rerun_a_run_that_finished_between_the_read_and_the_claim(env, monkeypatch):
    stage()
    store.rset_json(f"run:{RUN}", {"run_id": RUN, "status": "running", "logs": []})
    real_acquire = durable.Heartbeat.acquire.__func__

    def acquire_after_finish(cls, run_id):
        store.rset_json(f"run:{run_id}", {"run_id": run_id, "status": "completed", "logs": []})
        return real_acquire(cls, run_id)

    monkeypatch.setattr(durable.Heartbeat, "acquire", classmethod(acquire_after_finish))
    assert ensure(env) == "done"
    assert env["started"] == []
    assert store.rget(f"durablelease:{RUN}") is None  # released, not leaked


# ---- lease fencing -------------------------------------------------------------------------------------------


def test_lease_is_fenced_by_a_per_claim_token(monkeypatch):
    monkeypatch.setenv("DURABLE_RUN_LEASE_S", "15")
    first = durable.Heartbeat.acquire(RUN)
    assert first is not None and durable.Heartbeat.acquire(RUN) is None
    # first goes silent past the TTL; a successor takes over
    store.rdelete(f"durablelease:{RUN}")
    second = durable.Heartbeat.acquire(RUN)
    assert second is not None and second.token != first.token
    # the former holder can neither renew over the successor nor delete its lease
    assert store.rexpire_if_equal(f"durablelease:{RUN}", first.token, 15) is False
    first.stop()
    assert store.rget(f"durablelease:{RUN}") == second.token
    second.stop()
    assert store.rget(f"durablelease:{RUN}") is None


def test_heartbeat_renews_its_own_lease_and_notices_a_takeover(monkeypatch):
    monkeypatch.setenv("DURABLE_RUN_LEASE_S", "15")
    lease = durable.Heartbeat.acquire(RUN)
    lease._stop.set()  # drive the beat by hand
    store._MEM[f"durablelease:{RUN}"] = (lease.token, time.time() + 1)
    assert store.rexpire_if_equal(f"durablelease:{RUN}", lease.token, 15)
    assert store._MEM[f"durablelease:{RUN}"][1] > time.time() + 10
    store._MEM[f"durablelease:{RUN}"] = ("someone-else", time.time() + 15)
    lease._stop.clear()
    monkeypatch.setattr(durable, "lease_seconds", lambda: 15)
    lease._stop = type("E", (), {"wait": lambda self, t: False, "set": lambda self: None})()  # one beat, then stop
    lease._beat()
    assert lease.lost is True


# ---- give-up -------------------------------------------------------------------------------------------------


def test_give_up_fails_the_run_and_clears_the_job(env):
    stage()
    r = env["client"].post(f"/internal/durable/runs/{RUN}/give-up", headers=AUTH, json={"reason": "worker deadline"})
    assert r.status_code == 200
    record = store.rget_json(f"run:{RUN}")
    assert record["status"] == "failed"
    assert any("worker deadline" in line for line in record["logs"])
    assert durable.load(RUN) is None


def test_give_up_leaves_a_finished_run_alone(env):
    stage()
    store.rset_json(f"run:{RUN}", {"run_id": RUN, "status": "completed", "logs": []})
    env["client"].post(f"/internal/durable/runs/{RUN}/give-up", headers=AUTH, json={})
    assert store.rget_json(f"run:{RUN}")["status"] == "completed"


def test_give_up_cannot_overwrite_a_result_stored_during_the_write(env, monkeypatch):
    """The run completes after give-up read it but before it wrote: compare-and-set must refuse the overwrite."""
    stage()
    real_cas = store.rset_if_equal
    state = {"raced": False}

    def cas_after_completion(key, expected, value):
        if not state["raced"]:
            state["raced"] = True
            store.rset_json(key, {"run_id": RUN, "status": "completed", "logs": ["review posted"]})
        return real_cas(key, expected, value)

    monkeypatch.setattr(store, "rset_if_equal", cas_after_completion)
    env["client"].post(f"/internal/durable/runs/{RUN}/give-up", headers=AUTH, json={"reason": "late"})
    record = store.rget_json(f"run:{RUN}")
    assert record["status"] == "completed" and record["logs"] == ["review posted"]


# ---- orphans & reaper ----------------------------------------------------------------------------------------


def test_orphaned_staged_run_is_resubmitted_once_old_enough(env, monkeypatch):
    submitted = []
    monkeypatch.setattr(durable, "submit", lambda run_id: submitted.append(run_id) or True)
    stage()
    assert durable.resubmit_orphans() == 0  # too fresh: the original submit may still be in flight
    job = store.rget_json(f"durablejob:{RUN}")
    job["staged_at"] = time.time() - 600
    store.rset_json(f"durablejob:{RUN}", job)
    assert durable.resubmit_orphans() == 1
    assert submitted == [RUN]
    store.rset(f"durablesub:{RUN}", "1")  # accepted by the worker: never resubmitted again
    assert durable.resubmit_orphans() == 0


def _ago(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


def test_reaper_spares_queued_runs_owned_by_the_worker(env):
    other = "otherrun1"
    store.rset_json(f"run:{RUN}", {"run_id": RUN, "status": "queued", "created_at": _ago(hours=2), "logs": []})
    store.rset_json(f"run:{other}", {"run_id": other, "status": "queued", "created_at": _ago(hours=2), "logs": []})
    stage()  # only RUN is owned by the durable worker
    main._reap_stale_queued_runs()
    assert store.rget_json(f"run:{other}")["status"] == "failed"  # in-process only: lost on restart, so reaped
    assert store.rget_json(f"run:{RUN}")["status"] == "queued"  # the worker is still delivering it


def test_reaper_spares_a_long_running_run_while_its_lease_is_alive(env):
    store.rset_json(f"run:{RUN}", {"run_id": RUN, "status": "running", "started_at": _ago(hours=3), "logs": []})
    stage()
    lease = durable.Heartbeat.acquire(RUN)
    main._reap_stale_queued_runs()
    assert store.rget_json(f"run:{RUN}")["status"] == "running"
    lease.stop()


def test_reaper_leaves_an_interrupted_durable_run_to_the_worker_until_its_deadline(env):
    """After a backend restart the lease has lapsed and the run is >1 h old: the worker will restart it."""
    store.rset_json(f"run:{RUN}", {"run_id": RUN, "status": "running", "started_at": _ago(hours=2), "logs": []})
    stage()
    main._reap_stale_queued_runs()
    assert store.rget_json(f"run:{RUN}")["status"] == "running"


def test_reaper_still_fails_a_worker_owned_run_past_the_workers_own_deadline(env):
    store.rset_json(f"run:{RUN}", {"run_id": RUN, "status": "queued", "created_at": _ago(days=2), "logs": []})
    stage()
    main._reap_stale_queued_runs()
    assert store.rget_json(f"run:{RUN}")["status"] == "failed"  # a dead worker cannot strand a run forever
    store.rset_json(f"run:{RUN}", {"run_id": RUN, "status": "running", "started_at": _ago(days=2), "logs": []})
    stage()
    main._reap_stale_queued_runs()
    assert store.rget_json(f"run:{RUN}")["status"] == "failed"


@pytest.mark.parametrize("worker_accepts", [True, False])
def test_ui_review_is_delivered_through_the_worker_and_replays_with_its_run_id(env, monkeypatch, worker_accepts):
    """A UI-triggered review must survive a restart like a webhook run.

    The queued path honours the agent's runtime_mode now (no forced
    review_only): with no stored agent the default cfg stays review-only
    unless a stored agent says ephemeral (covered in
    test_sandbox_execution_routing.py).
    """
    monkeypatch.setenv("BACKEND_API_TOKEN", "admin-tok")
    monkeypatch.setattr(main.runtime_settings, "refresh", lambda: None)
    submitted = []
    monkeypatch.setattr(durable, "submit", lambda run_id: submitted.append(run_id) or worker_accepts)
    if not worker_accepts:
        monkeypatch.setattr(main, "_pending_runs", main._MAX_PENDING_RUNS)
    local = []
    monkeypatch.setattr(main, "_run_manual_review_for_pr", lambda *a, **k: local.append(a))

    async def fake_head_meta(repo, pr_number, fallback_title):
        return ("b" * 40, "feature", "Title")

    monkeypatch.setattr(main, "_fetch_pr_head_meta", fake_head_meta)
    monkeypatch.setattr(main, "_repo_test_command", lambda repo: "pytest -q")

    response = env["client"].post(
        "/repos/Owner/Repo/pulls/9/review",
        headers={"Authorization": "Bearer admin-tok"},
        json={"queued": True, "force_full": True},
    )
    out = response.json()

    if not worker_accepts:
        assert response.status_code == 503  # nosec B101
        assert len(submitted) == 1  # nosec B101
        assert store.rget_json(f"run:{submitted[0]}")["status"] == "failed"  # nosec B101
        return

    assert out["status"] == "queued" and out["durable"] is True
    assert submitted == [out["run_id"]]
    assert local == []  # not left to an in-process background task that a restart would lose
    agent_cfg, pr = durable.load(out["run_id"])
    assert agent_cfg.get("runtime_mode", "review_only") == "review_only"  # nosec B101
    assert pr == {"repo": "Owner/Repo", "pr_number": 9, "sha": "b" * 40,  # nosec B101
                  "action": "manual", "force_full": True, "test_command": "pytest -q"}
    assert store.rget_json(f"run:{out['run_id']}")["status"] == "queued"


def test_dispatch_run_tags_the_review_with_its_run_id(monkeypatch):
    seen = {}

    class Router:
        def __init__(self, *a, **k):
            pass

        async def run_pr_agent(self, agent_cfg, pr):
            seen.update(pr)
            return {"status": "completed", "logs": []}

    import sandboxes.router as router_mod

    monkeypatch.setattr(router_mod, "SandboxRouter", Router)
    monkeypatch.setattr(main.runtime_settings, "refresh", lambda: None)
    store.rset_json("run:r1", {"run_id": "r1", "status": "queued", "logs": []})
    main.dispatch_run(AGENT, {"repo": "o/r", "pr_number": 7}, "r1")
    assert seen["run_id"] == "r1"
