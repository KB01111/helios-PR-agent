"""Regression tests for verified audit findings:
- BLOCKER-1: sandbox _validate_argv hardening & honest run_operator_smoke_test
- MINOR-2: CodeSandboxProvider expected_sha verification
- MAJOR-1 & MAJOR-2: TaskMaster unified head lock, update_metadata, supersede metadata kwargs,
  reopen_for_late_finding & collector.handle_late_finding un-wedging MERGE_READY
- MAJOR-5: DurableOutbox lock-free CAS publish_pending & WorkflowOrchestrator missing executor handling
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from datetime import datetime, timedelta, timezone

import pytest

import sandboxes.providers_codesandbox_cloud as csb_cloud_mod
import sandboxes.providers_review as review_mod
from sandboxes.execution import (
    DisallowedCommandError,
    ExecutionResult,
    ExecutionStatus,
    _validate_argv,
    run_operator_smoke_test,
)
from sandboxes.providers_codesandbox import CodeSandboxProvider
from workflow import collector
from workflow.orchestrator import (
    DeadLetterQueue,
    DurableOutbox,
    OutboxEntry,
    OutboxStatus,
    SubTaskSpec,
    SubTaskStatus,
    TaskGraph,
    WorkflowOrchestrator,
    outbox_key,
)
from workflow.taskmaster import InMemoryBackend, Stage, TaskMaster


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 1. BLOCKER-1: _validate_argv hardening & honest run_operator_smoke_test
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        # node inline eval / preload flags
        ["node", "-e", "console.log(1)"],
        ["node", "--eval", "1+1"],
        ["node", "--eval=process.exit(0)"],
        ["node", "-p", "process.env"],
        ["node", "--print", "1"],
        ["node", "--print=1"],
        ["node", "--check", "index.js"],
        ["node", "-r", "./preload.js", "index.js"],
        ["node", "--require", "./preload.js", "index.js"],
        ["node", "--require=./preload.js", "index.js"],
        ["node", "--import", "data:text/javascript,console.log(1)"],
        ["node", "--import=data:text/javascript,1"],
        ["node", "--loader", "./loader.mjs", "index.js"],
        ["node", "--loader=./loader.mjs", "index.js"],
        ["node", "-pe", "1+1"],
        ["node", "app.js", "--eval", "console.log(1)"],
        # python -c at any position + combined short flags + expanded deny patterns
        ["python", "-u", "-c", "import subprocess; subprocess.run(['id'])"],
        ["python3", "-I", "-c", "import pathlib; print(pathlib.Path('.env').read_text())"],
        ["py", "-B", "-c", "import os; os.system('id')"],
        ["python", "-u", "-c", "import sys; print(sys.modules)"],
        ["python", "-c", "import socket; socket.socket()"],
        ["python", "-c", "import ctypes; print(ctypes)"],
        ["python", "-c", "import urllib.request"],
        ["python", "-c", "import http.client"],
        ["python", "-c", "import shutil; shutil.rmtree('.')"],
        ["python", "-c", "import importlib; importlib.import_module('os')"],
        ["python", "-c", "__import__('os').system('id')"],
        ["python", "-c", "eval('1+1')"],
        ["python", "-c", "exec('x=1')"],
        ["python", "-c", "compile('1', '', 'eval')"],
        ["python", "-c", "open('README.md').read()"],
        ["python", "-c", "from os import system; system('id')"],
        ["python", "-uc", "print(1)"],
        ["python3", "-Ic", "print(1)"],
        ["python", "-c"],
        # git -c / --config-env at any position
        ["git", "-C", ".", "-c", "core.sshCommand=evil", "status"],
        ["git", "status", "-c", "pager.status=evil"],
        ["git", "-c=core.pager=evil", "log"],
        ["git", "--config-env", "core.sshCommand=EVIL", "fetch"],
        ["git", "-C", ".", "--config-env=core.sshCommand=EVIL", "fetch"],
    ],
)
def test_validate_argv_rejects_bypass_vectors(argv):
    with pytest.raises(DisallowedCommandError):
        _validate_argv(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["python", "-c", "print('helios-smoke-ok')"],
        ["python", "-u", "-c", "print('benign')"],
        ["python", "-c", "import sys; sys.exit(3)"],
        ["python", "-c", "import os; print(os.getcwd())"],
        ["node", "--version"],
        ["node", "scripts/check.js"],
        ["git", "status"],
        ["git", "diff", "--cached"],
        ["git", "-C", ".", "rev-parse", "HEAD"],
    ],
)
def test_validate_argv_allows_benign_commands(argv):
    assert _validate_argv(argv) == argv


def test_operator_smoke_test_commit_sha_without_repo_path_is_honest():
    res = _run(run_operator_smoke_test("local", commit_sha="a" * 40))
    assert res["ok"] is True
    assert res["smoke_verified"] is True
    assert res["exit_code"] == 0
    assert res["cleaned_up"] is True
    assert res["execution_gate_satisfied"] is False
    assert (
        res["gate_note"]
        == "synthetic smoke probe without checked-out repository commit cannot satisfy commit-bound merge gate"
    )


# ---------------------------------------------------------------------------
# 2. MINOR-2: CodeSandboxProvider enforces expected_sha on execution gate
# ---------------------------------------------------------------------------


def test_codesandbox_provider_rejects_mismatched_sha(monkeypatch):
    expected_sha = "a" * 40
    wrong_sha = "b" * 40

    class WrongShaCloudBackend:
        def __init__(self, *, repo=None, git_access_token=None, **kwargs):
            self.workspace_id = "csb-ws-mismatch"

        async def create_workspace(self):
            return self.workspace_id

        async def checkout_snapshot(self, sha):
            return wrong_sha

        async def run_command(self, cmd, timeout_s=120.0):
            return ExecutionResult(
                provider="codesandbox",
                workspace_id=self.workspace_id,
                code_sha_or_candidate_hash=wrong_sha,
                command=[str(cmd)],
                exit_code=0,
                execution_status=ExecutionStatus.SUCCEEDED,
                outcome="passed",
            )

        async def destroy_workspace(self):
            return True

    async def fake_review(self, agent_config, pr_context):
        return {
            "provider": "review_only",
            "status": "completed",
            "logs": ["review ok"],
            "diff": "diff",
            "cpu_seconds": 0.0,
            "pr_comment_posted": True,
        }

    monkeypatch.setattr(csb_cloud_mod, "CodeSandboxCloudBackend", WrongShaCloudBackend)
    monkeypatch.setattr(review_mod.ReviewOnlyProvider, "run", fake_review)
    monkeypatch.setenv("CODESANDBOX_API_TOKEN", "csb-tok")
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")

    ctx = {"repo": "acme/repo", "sha": expected_sha, "test_command": "pytest -q"}
    res = _run(CodeSandboxProvider().run({"id": "reviewer"}, ctx))
    assert res["status"] == "completed_fallback"
    assert res["cpu_seconds"] == 0.0
    assert any("did not verify" in line for line in res["logs"])


# ---------------------------------------------------------------------------
# 3. MAJOR-1 & MAJOR-2: Unified head lock, metadata updates & late-finding reopen
# ---------------------------------------------------------------------------


class _NonReentrantRecordingBackend(InMemoryBackend):
    """Uses non-reentrant threading.Lock per key so any double-lock raises immediately."""

    def __init__(self) -> None:
        super().__init__()
        self._strict_locks: dict[str, threading.Lock] = {}
        self.acquired_keys: list[str] = []
        self.contention_keys: list[str] = []

    @contextlib.contextmanager
    def lock(self, key: str):
        with self._lock:
            lk = self._strict_locks.setdefault(key, threading.Lock())
        acquired = lk.acquire(blocking=False)
        if not acquired:
            self.contention_keys.append(key)
            raise RuntimeError(f"Non-reentrant double-lock detected on key {key!r}")
        self.acquired_keys.append(key)
        try:
            yield "strict-token"
        finally:
            lk.release()


def test_taskmaster_unified_head_lock_no_double_lock_and_metadata_propagation():
    backend = _NonReentrantRecordingBackend()
    tm = TaskMaster(backend)

    # ensure_task uses wfheadlock:{repo}:{pr}
    rec1, created = tm.ensure_task(
        "Acme/Helios",
        7,
        "sha-1",
        tenant_id="t1",
        installation_id=101,
        repo_id=202,
        base_sha="base-1",
        budget_mode="BALANCED",
    )
    assert created is True
    assert "wfheadlock:acme/helios:7" in backend.acquired_keys
    assert not any(k.startswith("wflock:pointer:") for k in backend.acquired_keys)
    assert backend.contention_keys == []

    # supersede_on_new_head propagates optional metadata kwargs and never double-locks
    old = tm.supersede_on_new_head(
        "Acme/Helios",
        7,
        "sha-2",
        tenant_id="t2",
        installation_id=303,
        repo_id=404,
        base_sha="base-2",
        budget_mode="PRECISE",
    )
    assert old is not None and old.stage is Stage.SUPERSEDED
    cur = tm.current_task("Acme/Helios", 7)
    assert cur is not None and cur.head_sha == "sha-2"
    assert cur.tenant_id == "t2"
    assert cur.installation_id == 303
    assert cur.repo_id == 404
    assert cur.base_sha == "base-2"
    assert cur.budget_mode == "PRECISE"
    assert backend.contention_keys == []

    # A -> B -> A revisit also propagates metadata kwargs cleanly
    tm.supersede_on_new_head(
        "Acme/Helios",
        7,
        "sha-1",
        tenant_id="t3",
        installation_id=505,
        repo_id=606,
        base_sha="base-3",
        budget_mode="ULTRA",
    )
    revisited = tm.current_task("Acme/Helios", 7)
    assert revisited is not None and revisited.task_id.endswith("#gen3")
    assert revisited.tenant_id == "t3"
    assert revisited.installation_id == 505
    assert revisited.repo_id == 606
    assert revisited.base_sha == "base-3"
    assert revisited.budget_mode == "ULTRA"

    # supersede_on_base_change never double-locks and uses unified lock key
    sup_base = tm.supersede_on_base_change("Acme/Helios", 7, "sha-1", "base-4")
    assert sup_base is not None and sup_base.stage is Stage.SUPERSEDED
    assert not any(k.startswith("wflock:pointer:") for k in backend.acquired_keys)
    assert backend.contention_keys == []

    # update_metadata updates only non-None allowed fields safely under wflock:{task_id}
    live = tm.current_task("Acme/Helios", 7)
    assert live is not None
    prev_version = live.version
    updated = tm.update_metadata(
        live.task_id,
        tenant_id="t-updated",
        installation_id=None,  # ignored
        budget_mode="BUDGET",
        stage="SUPERSEDED",  # disallowed field, ignored
    )
    assert updated is not None
    assert updated.version == prev_version + 1
    assert updated.tenant_id == "t-updated"
    assert updated.installation_id == 505  # preserved
    assert updated.budget_mode == "BUDGET"
    assert updated.stage is Stage.NEW
    assert f"wflock:{live.task_id}" in backend.acquired_keys
    assert tm.update_metadata("wf:missing:1:none", tenant_id="x") is None


def test_reopen_for_late_finding_unwedges_merge_ready_head():
    backend = _NonReentrantRecordingBackend()
    tm = TaskMaster(backend)
    repo, pr_num, head = "acme/helios", 99, "d" * 40

    rec, _ = tm.ensure_task(repo, pr_num, head, base_sha="base-a", tenant_id="tenant-1")
    rec = tm.transition(rec.task_id, Stage.REVIEWING, expected_version=rec.version)
    rec = tm.transition(rec.task_id, Stage.RECONCILING, expected_version=rec.version)
    rec = tm.transition(rec.task_id, Stage.MERGE_READY, expected_version=rec.version)
    assert rec.stage is Stage.MERGE_READY

    late_finding = collector.ExternalFinding(
        provider="coderabbit",
        severity="critical",
        observed_head_sha=head,
        file="src/auth.py",
        root_cause="Missing authorization check",
        evidence=["Missing auth check on admin endpoint"],
    )
    res = collector.handle_late_finding(
        repo, pr_num, head, late_finding, taskmaster=tm, store_mod=None
    )
    assert res["reopened"] is True
    assert res["task_invalidated"] is True
    assert res["task_id"] == rec.task_id
    assert res["replacement_task_id"] == f"{rec.task_id}#gen2"

    # Old task is SUPERSEDED pointing at replacement
    old_after = tm.get_task(rec.task_id)
    assert old_after is not None
    assert old_after.stage is Stage.SUPERSEDED
    assert old_after.superseded_by == f"{rec.task_id}#gen2"

    # Pointer now names the fresh non-terminal replacement task at Stage.NEW
    live = tm.current_task(repo, pr_num)
    assert live is not None
    assert live.task_id == f"{rec.task_id}#gen2"
    assert live.stage is Stage.NEW
    assert live.generation == 2
    assert live.tenant_id == "tenant-1"
    assert live.base_sha == "base-a"
    assert live.history[0]["reason"] == "reopened_for_late_finding"

    # Replacement can advance cleanly all the way back to MERGE_READY
    live = tm.transition(live.task_id, Stage.REVIEWING, expected_version=live.version)
    live = tm.transition(live.task_id, Stage.VALIDATING_FINDINGS, expected_version=live.version)
    live = tm.transition(live.task_id, Stage.RECONCILING, expected_version=live.version)
    live = tm.transition(live.task_id, Stage.MERGE_READY, expected_version=live.version)
    assert live.stage is Stage.MERGE_READY


# ---------------------------------------------------------------------------
# 4. MAJOR-5: DurableOutbox lock-free async CAS & Orchestrator missing executor
# ---------------------------------------------------------------------------


class _LockTrackingBackend(InMemoryBackend):
    def __init__(self) -> None:
        super().__init__()
        self.active_locks = 0

    @contextlib.contextmanager
    def lock(self, key: str):
        with super().lock(key) as tok:
            self.active_locks += 1
            try:
                yield tok
            finally:
                self.active_locks -= 1


def test_durable_outbox_concurrent_publish_single_delivery_and_no_lock_across_await():
    backend = _LockTrackingBackend()
    tm = TaskMaster(backend)
    rec, _ = tm.ensure_task("acme/helios", 77, "head-cas")
    outbox = DurableOutbox(backend, taskmaster=tm)

    entry = OutboxEntry(
        idempotency_key="comment:acme/helios:77:head-cas:gen1",
        task_id=rec.task_id,
        repo="acme/helios",
        pr_number=77,
        head_sha="head-cas",
        generation=1,
        kind="review_comment",
        payload={"body": "Verified"},
    )
    outbox.enqueue(entry)

    publish_calls: list[str] = []
    locks_during_await: list[int] = []

    async def slow_live_head(repo: str, pr_number: int) -> str:
        locks_during_await.append(backend.active_locks)
        await asyncio.sleep(0.02)
        locks_during_await.append(backend.active_locks)
        return "head-cas"

    async def slow_publisher(item: OutboxEntry) -> None:
        locks_during_await.append(backend.active_locks)
        await asyncio.sleep(0.03)
        locks_during_await.append(backend.active_locks)
        publish_calls.append(item.idempotency_key)

    async def scenario():
        results = await asyncio.gather(
            *(
                outbox.publish_pending(slow_publisher, live_head_checker=slow_live_head)
                for _ in range(5)
            )
        )
        return results

    all_results = _run(scenario())
    # Single delivery across 5 concurrent callers on the same event loop!
    assert publish_calls == [entry.idempotency_key]
    assert sum(len(r) for r in all_results) == 1
    assert locks_during_await and all(depth == 0 for depth in locks_during_await)

    final_entry = outbox.get(entry.idempotency_key)
    assert final_entry is not None
    assert final_entry.status is OutboxStatus.PUBLISHED
    assert final_entry.claim_token is None
    assert final_entry.claim_expires_at is None


def test_durable_outbox_reclaims_stale_publishing_claim():
    backend = InMemoryBackend()
    tm = TaskMaster(backend)
    rec, _ = tm.ensure_task("acme/helios", 78, "head-stale-claim")
    outbox = DurableOutbox(backend, taskmaster=tm)

    expired_at = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    stale_claimed = OutboxEntry(
        idempotency_key="check:acme/helios:78:head-stale-claim:gen1",
        task_id=rec.task_id,
        repo="acme/helios",
        pr_number=78,
        head_sha="head-stale-claim",
        generation=1,
        status=OutboxStatus.PUBLISHING,
        claim_token="crashed-worker-token",
        claim_expires_at=expired_at,
    )
    backend.set(outbox_key(stale_claimed.idempotency_key), stale_claimed.model_dump_json())

    delivered: list[str] = []

    async def publisher(item: OutboxEntry) -> None:
        delivered.append(item.idempotency_key)

    processed = _run(
        outbox.publish_pending(publisher, live_head_checker=lambda r, p: "head-stale-claim")
    )
    assert len(processed) == 1
    assert processed[0].status is OutboxStatus.PUBLISHED
    assert delivered == [stale_claimed.idempotency_key]


def test_orchestrator_missing_executor_marks_node_dead_letter_without_aborting():
    backend = InMemoryBackend()
    tm = TaskMaster(backend)
    rec, _ = tm.ensure_task("acme/helios", 88, "head-missing-exec")
    dlq = DeadLetterQueue(backend)

    graph = TaskGraph(
        rec.task_id,
        [
            SubTaskSpec(
                subtask_id="ok_node",
                task_id=rec.task_id,
                repo="acme/helios",
                pr_number=88,
                head_sha="head-missing-exec",
                stage=Stage.REVIEWING,
                assigned_agent="present_agent",
                allowed_tools=["read_diff"],
            ),
            SubTaskSpec(
                subtask_id="missing_node",
                task_id=rec.task_id,
                repo="acme/helios",
                pr_number=88,
                head_sha="head-missing-exec",
                stage=Stage.REVIEWING,
                assigned_agent="unregistered_agent",
                allowed_tools=["read_diff"],
            ),
            SubTaskSpec(
                subtask_id="dependent_node",
                task_id=rec.task_id,
                repo="acme/helios",
                pr_number=88,
                head_sha="head-missing-exec",
                stage=Stage.RECONCILING,
                assigned_agent="present_agent",
                allowed_tools=["read_findings"],
                dependencies=["missing_node"],
            ),
        ],
    )

    async def present_executor(spec: SubTaskSpec):
        return {"ok": True}

    orch = WorkflowOrchestrator(tm, max_concurrency=2, dlq=dlq)
    res = _run(orch.execute_graph(graph, {"present_agent": present_executor}))

    assert res.completed_nodes == ["ok_node"]
    assert res.dead_letter_nodes == ["missing_node"]
    assert res.cancelled_nodes == ["dependent_node"]
    assert graph.nodes["missing_node"].status is SubTaskStatus.DEAD_LETTER
    assert "KeyError" in (graph.nodes["missing_node"].error or "")
    assert graph.nodes["dependent_node"].status is SubTaskStatus.CANCELLED
    assert tm.get_task(rec.task_id).lease_token is None

    dlq_entries = dlq.list_dead_letters()
    assert len(dlq_entries) == 1
    assert dlq_entries[0].subtask_id == "missing_node"
    assert "KeyError" in dlq_entries[0].reason
