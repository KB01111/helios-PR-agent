"""Comprehensive tests for Helios Taskmaster v2, Typed TaskGraph Orchestrator,
Durable Outbox, Dead-Letter Queue, and Section 21 Config Schema.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from review.config import (
    CrossRepoMemoryConfig,
    DependenciesConfig,
    ExternalReviewsConfig,
    MergeGatePolicyConfig,
    RepairConfig,
    RepoConfig,
    SandboxVerificationConfig,
    VerificationConfig,
    WorkflowConfig,
    merge_agent_and_repo_config,
    parse_pragent_yaml,
    render_pragent_yaml,
)
from workflow.orchestrator import (
    DeadLetterQueue,
    DurableOutbox,
    OutboxEntry,
    SubTaskSpec,
    SubTaskStatus,
    TaskGraph,
    WorkflowOrchestrator,
    backoff_delay_s,
    dlq_key,
    graph_key,
    outbox_key,
)
from workflow.taskmaster import InMemoryBackend, Stage, TaskMaster


def _make_node(
    task_id: str,
    subtask_id: str,
    *,
    repo: str = "acme/helios",
    pr_number: int = 42,
    head_sha: str = "head-1",
    base_sha: str = "base-1",
    generation: int = 1,
    stage: Stage = Stage.REVIEWING,
    agent: str = "specialist",
    mission: str = "analyze diff",
    allowed_tools: list[str] | None = None,
    dependencies: list[str] | None = None,
    max_attempts: int = 3,
    deadline_s: float = 30.0,
) -> SubTaskSpec:
    return SubTaskSpec(
        subtask_id=subtask_id,
        task_id=task_id,
        tenant_id="tenant-acme",
        installation_id=9001,
        repo_id=777,
        repo=repo,
        pr_number=pr_number,
        head_sha=head_sha,
        base_sha=base_sha,
        generation=generation,
        stage=stage,
        assigned_agent=agent,
        mission=mission,
        allowed_tools=list(allowed_tools or ["read_diff"]),
        input_refs=[f"manifest:{head_sha}"],
        output_schema="helios.finding.v1",
        dependencies=list(dependencies or []),
        budget_allocation={"max_tokens": 8000},
        deadline_s=deadline_s,
        max_attempts=max_attempts,
    )


# ---------------------------------------------------------------------------
# 1. End-to-end Taskmaster DAG execution (parallelism, order, MERGE_READY)
# ---------------------------------------------------------------------------


def test_end_to_end_dag_parallel_execution_and_merge_ready():
    backend = InMemoryBackend()
    tm = TaskMaster(backend)
    rec, created = tm.ensure_task(
        "acme/helios",
        42,
        "head-1",
        manifest_hash="mh-1",
        tenant_id="tenant-acme",
        installation_id=9001,
        repo_id=777,
        base_sha="base-1",
        budget_allocation={"agent_tasks": 6},
        deadline_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    )
    assert created is True
    assert rec.tenant_id == "tenant-acme"
    assert rec.installation_id == 9001
    assert rec.repo_id == 777
    assert rec.base_sha == "base-1"
    assert rec.budget_allocation == {"agent_tasks": 6}
    assert rec.status == "pending"

    graph = TaskGraph(
        rec.task_id,
        [
            _make_node(
                rec.task_id,
                "snapshot",
                stage=Stage.SNAPSHOTTING,
                agent="snapshotter",
                mission="capture PR snapshot",
                allowed_tools=["git_diff", "read_file"],
            ),
            _make_node(
                rec.task_id,
                "ctx",
                stage=Stage.BUILDING_CONTEXT,
                agent="context_builder",
                mission="build context manifest",
                allowed_tools=["read_file"],
                dependencies=["snapshot"],
            ),
            _make_node(
                rec.task_id,
                "rev_sec",
                stage=Stage.REVIEWING,
                agent="security_reviewer",
                mission="audit auth and secrets",
                allowed_tools=["read_diff", "grep_symbols"],
                dependencies=["ctx"],
            ),
            _make_node(
                rec.task_id,
                "rev_perf",
                stage=Stage.REVIEWING,
                agent="performance_reviewer",
                mission="check algorithmic hotspots",
                allowed_tools=["read_diff"],
                dependencies=["ctx"],
            ),
            _make_node(
                rec.task_id,
                "reconcile",
                stage=Stage.RECONCILING,
                agent="reconciler",
                mission="unify findings and gate decision",
                allowed_tools=["read_findings"],
                dependencies=["rev_sec", "rev_perf"],
            ),
            _make_node(
                rec.task_id,
                "finalize",
                stage=Stage.MERGE_READY,
                agent="gatekeeper",
                mission="emit merge ready verdict",
                allowed_tools=["emit_verdict"],
                dependencies=["reconcile"],
            ),
        ],
    )

    execution_order: list[str] = []
    seen_scopes: dict[str, tuple[str, list[str]]] = {}
    in_flight = 0
    max_in_flight = 0
    both_parallel_started = asyncio.Event()
    parallel_running = 0

    async def executor(spec: SubTaskSpec, *, allowed_tools: list[str], mission: str):
        nonlocal in_flight, max_in_flight, parallel_running
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        seen_scopes[spec.subtask_id] = (mission, list(allowed_tools))
        try:
            if spec.subtask_id in ("rev_sec", "rev_perf"):
                parallel_running += 1
                if parallel_running == 2:
                    both_parallel_started.set()
                await asyncio.wait_for(both_parallel_started.wait(), timeout=2.0)
            execution_order.append(spec.subtask_id)
            return {
                "ok": True,
                "verified": spec.subtask_id == "finalize",
                "evidence_refs": [f"ev:{spec.subtask_id}"],
            }
        finally:
            in_flight -= 1

    orch = WorkflowOrchestrator(tm, max_concurrency=2)
    result = asyncio.run(orch.execute_graph(graph, executor))

    assert result.fenced is False
    assert result.final_stage == Stage.MERGE_READY.value
    assert tm.get_task(rec.task_id).stage is Stage.MERGE_READY
    assert tm.get_task(rec.task_id).status == "completed"
    assert tm.get_task(rec.task_id).lease_token is None  # released cleanly

    # True parallelism verified for independent review nodes
    assert max_in_flight == 2
    assert execution_order.index("snapshot") < execution_order.index("ctx")
    assert execution_order.index("ctx") < execution_order.index("rev_sec")
    assert execution_order.index("ctx") < execution_order.index("rev_perf")
    assert execution_order.index("rev_sec") < execution_order.index("reconcile")
    assert execution_order.index("rev_perf") < execution_order.index("reconcile")
    assert execution_order.index("reconcile") < execution_order.index("finalize")

    # Scoped missions & allowed_tools enforced per node
    assert seen_scopes["rev_sec"] == ("audit auth and secrets", ["read_diff", "grep_symbols"])
    assert seen_scopes["rev_perf"] == ("check algorithmic hotspots", ["read_diff"])
    assert graph.nodes["finalize"].status is SubTaskStatus.VERIFIED
    assert graph.nodes["rev_sec"].evidence_refs == ["ev:rev_sec"]

    # Persisted graph round-trips cleanly for dashboard rendering
    loaded = TaskGraph.load(backend, rec.task_id)
    assert loaded is not None
    rendered = loaded.to_dict()
    assert rendered["summary"]["complete"] is True
    assert rendered["summary"]["total"] == 6
    assert {"from": "rev_sec", "to": "reconcile"} in rendered["edges"]
    assert TaskGraph.from_dict(rendered).to_dict()["nodes"] == rendered["nodes"]


def test_task_graph_validation_rejects_cycles_missing_deps_and_wildcards():
    tid = "wf:o/r:1:h1"
    # Wildcard allowed_tools forbidden
    with pytest.raises(ValueError, match="wildcard"):
        _make_node(tid, "bad", allowed_tools=["*"])

    # Missing dependency
    with pytest.raises(ValueError, match="missing subtask"):
        TaskGraph(tid, [_make_node(tid, "a", dependencies=["ghost"])])

    # Self-dependency
    with pytest.raises(ValueError, match="Self-dependency"):
        TaskGraph(tid, [_make_node(tid, "a", dependencies=["a"])])

    # Cycle A -> B -> A
    with pytest.raises(ValueError, match="Cycle"):
        TaskGraph(
            tid,
            [
                _make_node(tid, "a", dependencies=["b"]),
                _make_node(tid, "b", dependencies=["a"]),
            ],
        )


# ---------------------------------------------------------------------------
# 2. Process restart checkpoint recovery (completed nodes never re-run)
# ---------------------------------------------------------------------------


def test_process_restart_checkpoint_recovery_skips_completed_nodes():
    backend = InMemoryBackend()
    tm1 = TaskMaster(backend)
    rec, _ = tm1.ensure_task("acme/helios", 10, "sha-restart", base_sha="base-1")

    def build_graph() -> TaskGraph:
        return TaskGraph(
            rec.task_id,
            [
                _make_node(rec.task_id, "step1", head_sha="sha-restart", stage=Stage.SNAPSHOTTING),
                _make_node(
                    rec.task_id,
                    "step2",
                    head_sha="sha-restart",
                    stage=Stage.REVIEWING,
                    dependencies=["step1"],
                ),
                _make_node(
                    rec.task_id,
                    "step3",
                    head_sha="sha-restart",
                    stage=Stage.RECONCILING,
                    dependencies=["step2"],
                ),
            ],
        )

    # Simulate process 1 completing step1, then crashing mid-step2 leaving a
    # RUNNING node and an expired lease on the backend.
    g1 = build_graph()
    calls_proc1: list[str] = []

    class _SimulatedCrash(BaseException):
        pass

    async def crashing_executor(spec: SubTaskSpec):
        calls_proc1.append(spec.subtask_id)
        if spec.subtask_id == "step2":
            raise _SimulatedCrash("process killed mid-step2")
        return {"step": spec.subtask_id}

    orch1 = WorkflowOrchestrator(tm1, lease_owner="worker-dead", lease_ttl_s=1)
    with pytest.raises(_SimulatedCrash):
        asyncio.run(orch1.execute_graph(g1, crashing_executor, release_lease_on_exit=False))

    assert calls_proc1 == ["step1", "step2"]
    saved = TaskGraph.load(backend, rec.task_id)
    assert saved is not None
    assert saved.nodes["step1"].status is SubTaskStatus.COMPLETED
    assert saved.nodes["step2"].status is SubTaskStatus.RUNNING

    # Expire worker-dead's lease to simulate TTL elapsed after process crash
    stale_rec = tm1.get_task(rec.task_id)
    stale_rec.lease_expires_at = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    backend.set(f"wf-task:{rec.task_id}", stale_rec.model_dump_json())

    # Brand new TaskMaster + WorkflowOrchestrator over same backend recovers pending work
    tm2 = TaskMaster(backend)
    orch2 = WorkflowOrchestrator(tm2, lease_owner="worker-restarted")
    calls_proc2: list[str] = []

    async def healthy_executor(spec: SubTaskSpec):
        calls_proc2.append(spec.subtask_id)
        return {"step": spec.subtask_id, "resumed": True}

    recovered = asyncio.run(orch2.recover_pending(healthy_executor, final_stage=Stage.MERGE_READY))
    assert len(recovered) == 1
    res = recovered[0]
    assert res.fenced is False
    assert res.final_stage == Stage.MERGE_READY.value
    assert "step1" in res.skipped_from_checkpoint
    # step1 was NOT re-executed after restart; step2 and step3 completed cleanly!
    assert calls_proc2 == ["step2", "step3"]
    assert tm2.get_task(rec.task_id).stage is Stage.MERGE_READY


# ---------------------------------------------------------------------------
# 3. Lease TTL, heartbeat renewal, expired reclamation, orphan reconciliation & cancel
# ---------------------------------------------------------------------------


def test_lease_ttl_heartbeat_reclaim_orphan_reconcile_and_cancel():
    backend = InMemoryBackend()
    tm = TaskMaster(backend)
    rec, _ = tm.ensure_task("acme/helios", 11, "sha-lease")

    # Acquire with positive TTL -> active lease blocks second worker
    tok1 = tm.acquire_lease(rec.task_id, "worker-1", ttl_s=120)
    assert isinstance(tok1, str)
    loaded = tm.get_task(rec.task_id)
    assert loaded.lease_expires_at is not None

    conflict = tm.acquire_lease(rec.task_id, "worker-2", ttl_s=120)
    assert isinstance(conflict, dict) and conflict["conflict"] == "lease_conflict"

    # Heartbeat renewal succeeds with matching token, fails with wrong token
    prev_exp = loaded.lease_expires_at
    assert tm.renew_lease(rec.task_id, "wrong-token", ttl_s=600) is False
    assert tm.renew_lease(rec.task_id, tok1, ttl_s=600) is True
    renewed = tm.get_task(rec.task_id)
    assert renewed.lease_expires_at != prev_exp

    # Force expiry into the past -> another worker reclaims cleanly
    renewed.lease_expires_at = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    backend.set(f"wf-task:{rec.task_id}", renewed.model_dump_json())

    tok2 = tm.acquire_lease(rec.task_id, "worker-2", ttl_s=60)
    assert isinstance(tok2, str) and tok2 != tok1
    reclaimed = tm.get_task(rec.task_id)
    assert reclaimed.lease_owner == "worker-2"
    assert any(h.get("reason") == "lease_reclaimed" for h in reclaimed.history)

    # Orphan reconciliation clears expired leases only and leaves active leases alone
    rec2, _ = tm.ensure_task("acme/helios", 12, "sha-active")
    tm.acquire_lease(rec2.task_id, "worker-healthy", ttl_s=600)

    reclaimed.lease_expires_at = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    backend.set(f"wf-task:{rec.task_id}", reclaimed.model_dump_json())

    orphans = tm.reconcile_orphans()
    assert [o.task_id for o in orphans] == [rec.task_id]
    cleared = tm.get_task(rec.task_id)
    assert cleared.lease_token is None and cleared.lease_owner is None
    assert any(h.get("reason") == "orphan_lease_cleared" for h in cleared.history)
    # Healthy active task untouched
    assert tm.get_task(rec2.task_id).lease_owner == "worker-healthy"

    # Cancel task blocks further transitions, clears lease, removes from pending_tasks
    cancelled = tm.cancel_task(rec2.task_id, reason="pr_closed")
    assert not isinstance(cancelled, dict)
    assert cancelled.cancelled is True
    assert cancelled.cancel_reason == "pr_closed"
    assert cancelled.status == "cancelled"
    assert cancelled.lease_token is None
    assert tm.renew_lease(rec2.task_id, "any") is False
    tr_conflict = tm.transition(rec2.task_id, Stage.REVIEWING, expected_version=cancelled.version)
    assert isinstance(tr_conflict, dict) and tr_conflict["conflict"] == "task_cancelled"
    assert rec2.task_id not in {t.task_id for t in tm.pending_tasks()}


# ---------------------------------------------------------------------------
# 4. Head SHA generation fencing & base branch change superseding
# ---------------------------------------------------------------------------


def test_base_branch_change_supersedes_and_fences_in_flight_orchestrator():
    backend = InMemoryBackend()
    tm = TaskMaster(backend)
    rec, _ = tm.ensure_task(
        "acme/helios",
        21,
        "head-abc",
        base_sha="base-v1",
        tenant_id="tenant-x",
        installation_id=55,
    )
    assert rec.generation == 1 and rec.base_sha == "base-v1"

    # Same base_sha is a no-op
    assert tm.supersede_on_base_change("acme/helios", 21, "head-abc", "base-v1") is None

    # Base branch retarget / merge queue synthetic commit supersedes and mints #gen2
    old = tm.supersede_on_base_change("acme/helios", 21, "head-abc", "base-v2")
    assert old is not None
    assert old.stage is Stage.SUPERSEDED
    assert old.superseded_by == f"{rec.task_id}#gen2"

    cur = tm.current_task("acme/helios", 21)
    assert cur is not None
    assert cur.task_id == f"{rec.task_id}#gen2"
    assert cur.generation == 2
    assert cur.base_sha == "base-v2"
    assert cur.tenant_id == "tenant-x"
    assert cur.installation_id == 55

    # Now test live generation fencing while an orchestrator is running a node
    g = TaskGraph(
        cur.task_id,
        [
            _make_node(
                cur.task_id,
                "n1",
                pr_number=21,
                head_sha="head-abc",
                base_sha="base-v2",
                generation=2,
                stage=Stage.REVIEWING,
            ),
            _make_node(
                cur.task_id,
                "n2",
                pr_number=21,
                head_sha="head-abc",
                base_sha="base-v2",
                generation=2,
                stage=Stage.RECONCILING,
                dependencies=["n1"],
            ),
        ],
    )

    executed: list[str] = []

    async def racing_executor(spec: SubTaskSpec):
        executed.append(spec.subtask_id)
        # While n1 is running, a new commit is pushed to the PR!
        tm.supersede_on_new_head("acme/helios", 21, "head-def")
        return {"should": "be_discarded"}

    orch = WorkflowOrchestrator(tm)
    res = asyncio.run(orch.execute_graph(g, racing_executor))

    assert res.fenced is True
    assert executed == ["n1"]  # n2 never launched
    assert g.nodes["n1"].status is SubTaskStatus.STALE
    assert g.nodes["n1"].output is None  # stale result discarded before commit!
    assert g.nodes["n2"].status is SubTaskStatus.STALE
    assert tm.get_task(cur.task_id).stage is Stage.SUPERSEDED
    assert tm.current_task("acme/helios", 21).head_sha == "head-def"


# ---------------------------------------------------------------------------
# 5. Bounded retries with backoff/jitter -> DeadLetterQueue + replay
# ---------------------------------------------------------------------------


def test_bounded_retry_backoff_dlq_and_replay():
    # Backoff math: deterministic, exponential, jittered, capped
    d1 = backoff_delay_s(1, base_s=1.0, max_s=10.0, jitter_fn=lambda: 0.0)
    d2 = backoff_delay_s(2, base_s=1.0, max_s=10.0, jitter_fn=lambda: 0.0)
    d3 = backoff_delay_s(3, base_s=1.0, max_s=10.0, jitter_fn=lambda: 0.0)
    d_cap = backoff_delay_s(8, base_s=1.0, max_s=10.0, jitter_fn=lambda: 1.0)
    assert (d1, d2, d3, d_cap) == (1.0, 2.0, 4.0, 10.0)
    dj = backoff_delay_s(2, base_s=1.0, max_s=10.0, jitter_fn=lambda: 0.8)
    assert d2 < dj <= 10.0

    backend = InMemoryBackend()
    tm = TaskMaster(backend)
    rec, _ = tm.ensure_task("acme/helios", 33, "sha-dlq")
    dlq = DeadLetterQueue(backend)

    graph = TaskGraph(
        rec.task_id,
        [
            _make_node(
                rec.task_id,
                "flaky_step",
                pr_number=33,
                head_sha="sha-dlq",
                stage=Stage.REVIEWING,
                max_attempts=3,
            ),
            _make_node(
                rec.task_id,
                "downstream",
                pr_number=33,
                head_sha="sha-dlq",
                stage=Stage.RECONCILING,
                dependencies=["flaky_step"],
            ),
        ],
    )

    sleeps: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleeps.append(s)

    should_fail = {"value": True}

    async def executor(spec: SubTaskSpec):
        if spec.subtask_id == "flaky_step" and should_fail["value"]:
            raise RuntimeError("upstream LLM 503")
        return {"ok": True}

    orch = WorkflowOrchestrator(
        tm,
        backoff_base_s=0.5,
        backoff_max_s=4.0,
        jitter_fn=lambda: 0.0,
        sleep_fn=fake_sleep,
        dlq=dlq,
    )
    res = asyncio.run(orch.execute_graph(graph, executor))

    assert res.dead_letter_nodes == ["flaky_step"]
    assert res.cancelled_nodes == ["downstream"]
    assert sleeps == [0.5, 1.0]  # 3 attempts -> 2 sleeps
    assert graph.nodes["flaky_step"].attempt_count == 3
    assert graph.nodes["downstream"].status is SubTaskStatus.CANCELLED
    assert graph.nodes["downstream"].error == "dependency_failed:flaky_step"

    entries = dlq.list_dead_letters()
    assert len(entries) == 1
    assert entries[0].key == dlq_key(rec.task_id, "flaky_step")
    assert "RuntimeError: upstream LLM 503" in entries[0].reason

    # Replay from DLQ resets dead-lettered node + cancelled downstream and succeeds
    should_fail["value"] = False
    replayed = dlq.replay_dead_letter(entries[0].key)
    assert replayed is not None and replayed.replayed is True and replayed.replay_count == 1

    reloaded_graph = TaskGraph.load(backend, rec.task_id)
    assert reloaded_graph is not None
    assert reloaded_graph.nodes["flaky_step"].status is SubTaskStatus.PLANNED
    assert reloaded_graph.nodes["downstream"].status is SubTaskStatus.PLANNED

    res2 = asyncio.run(orch.execute_graph(reloaded_graph, executor, final_stage=Stage.MERGE_READY))
    assert res2.completed_nodes == ["flaky_step", "downstream"]
    assert res2.final_stage == Stage.MERGE_READY.value


# ---------------------------------------------------------------------------
# 6. DurableOutbox idempotency & stale-head publication rejection
# ---------------------------------------------------------------------------


def test_durable_outbox_idempotency_stale_head_rejection_and_dead_letter():
    backend = InMemoryBackend()
    tm = TaskMaster(backend)
    rec, _ = tm.ensure_task("acme/helios", 55, "head-live")
    dlq = DeadLetterQueue(backend)
    outbox = DurableOutbox(backend, taskmaster=tm, dlq=dlq)

    entry = OutboxEntry(
        idempotency_key="check:acme/helios:55:head-live:gen1",
        task_id=rec.task_id,
        repo="acme/helios",
        pr_number=55,
        head_sha="head-live",
        generation=1,
        kind="check_run",
        payload={"conclusion": "success"},
    )
    e1, created1 = outbox.enqueue(entry)
    e2, created2 = outbox.enqueue(entry)
    assert created1 is True and created2 is False
    assert e1.idempotency_key == e2.idempotency_key
    assert backend.get(outbox_key(entry.idempotency_key)) is not None

    published_keys: list[str] = []

    async def publisher(item: OutboxEntry):
        published_keys.append(item.idempotency_key)

    # First publish succeeds when live head matches
    out1 = asyncio.run(
        outbox.publish_pending(publisher, live_head_checker=lambda r, p: "head-live")
    )
    assert len(out1) == 1 and out1[0].status == "published"
    assert published_keys == [entry.idempotency_key]

    # Retries / new DurableOutbox instance after restart never duplicate publication
    outbox_restarted = DurableOutbox(backend, taskmaster=tm, dlq=dlq)
    out2 = asyncio.run(
        outbox_restarted.publish_pending(publisher, live_head_checker=lambda r, p: "head-live")
    )
    assert out2 == []
    assert published_keys == [entry.idempotency_key]

    # Stale live GitHub head SHA -> superseded_skipped (never published!)
    stale_entry = OutboxEntry(
        idempotency_key="comment:acme/helios:55:head-live:gen1",
        task_id=rec.task_id,
        repo="acme/helios",
        pr_number=55,
        head_sha="head-live",
        generation=1,
        kind="review_comment",
        payload={"body": "LGTM"},
    )
    outbox.enqueue(stale_entry)
    out3 = asyncio.run(
        outbox.publish_pending(publisher, live_head_checker=lambda r, p: "head-newer-on-github")
    )
    assert len(out3) == 1 and out3[0].status == "superseded_skipped"
    assert "stale_live_head" in (out3[0].last_error or "")
    assert published_keys == [entry.idempotency_key]

    # Failing publisher exhausts max_attempts -> dead_letter + DLQ entry
    flaky_outbox_entry = OutboxEntry(
        idempotency_key="status:acme/helios:55:head-live:gen1",
        task_id=rec.task_id,
        repo="acme/helios",
        pr_number=55,
        head_sha="head-live",
        generation=1,
        kind="status_update",
        max_attempts=2,
    )
    outbox.enqueue(flaky_outbox_entry)

    async def failing_publisher(item: OutboxEntry):
        raise ConnectionError("github 502")

    r_try1 = asyncio.run(
        outbox.publish_pending(failing_publisher, live_head_checker=lambda r, p: "head-live")
    )
    assert r_try1[0].status == "pending" and r_try1[0].attempts == 1
    r_try2 = asyncio.run(
        outbox.publish_pending(failing_publisher, live_head_checker=lambda r, p: "head-live")
    )
    assert r_try2[0].status == "dead_letter" and r_try2[0].attempts == 2
    assert any(
        d.subtask_id == f"outbox:{flaky_outbox_entry.idempotency_key}"
        for d in dlq.list_dead_letters()
    )


# ---------------------------------------------------------------------------
# 7. Section 21 Unified Config Schema & 100% Backward Compatibility
# ---------------------------------------------------------------------------

SECTION_21_YAML = """\
profile: assertive
workflow:
  enabled: true
  mode: auto
  profile: precise
external_reviews:
  enabled: true
  adaptive_collection: true
  providers:
    - coderabbit
    - codeant
  max_wait_s: 450
  quiet_period_s: 60
specialists:
  enabled: true
  max_passes: 3
  roles:
    - security_reviewer
    - performance_reviewer
  dynamic_selection: true
  independent_validation: true
verification:
  enabled: true
  level: full
  require_ci_green: true
  flake_retries: 3
  benchmark_perf: true
  required_categories:
    - unit
    - security
  sandbox:
    enabled: true
    provider: docker
    timeout_s: 900
    allow_network: false
    commands:
      - pytest -q
repair:
  enabled: true
  mode: pr_branch
  max_attempts: 3
  require_verification: true
  allowed_paths:
    - backend/**
  forbidden_paths:
    - .github/**
merge_gate:
  mode: enforce
  auto_merge: false
  require_approvals: 2
  require_ci_green: true
  require_threads_resolved: true
  require_verification: true
  require_external_reviews: true
  block_on_severities:
    - critical
    - high
memory:
  enabled: true
  auto_approve: false
  learning_enabled: true
  cross_repo:
    enabled: true
    scope: org
    max_entries: 250
    share_patterns: true
dependencies:
  enabled: true
  track_transitives: true
  max_depth: 4
  check_vulnerabilities: true
  allowed_registries:
    - pypi.org
  blocked_packages:
    - evil-pkg
"""


@pytest.mark.parametrize("use_pyyaml", [True, False])
def test_section_21_yaml_parsing_round_trip_and_zero_warnings(use_pyyaml: bool):
    cfg = parse_pragent_yaml(SECTION_21_YAML, use_pyyaml=use_pyyaml)
    assert cfg.warnings == []

    # Workflow
    assert isinstance(cfg.workflow, WorkflowConfig)
    assert cfg.workflow.enabled is True
    assert cfg.workflow.mode == "auto"
    assert cfg.workflow.profile == "precise"

    # External reviews
    assert isinstance(cfg.external_reviews, ExternalReviewsConfig)
    assert cfg.external_reviews.providers == ["coderabbit", "codeant"]
    assert cfg.external_reviews.max_wait_s == 450
    assert cfg.external_reviews.quiet_period_s == 60

    # Specialists extensions
    assert cfg.specialists.enabled is True
    assert cfg.specialists.dynamic_selection is True
    assert cfg.specialists.independent_validation is True

    # Verification + sandbox
    assert isinstance(cfg.verification, VerificationConfig)
    assert isinstance(cfg.verification.sandbox, SandboxVerificationConfig)
    assert cfg.verification.level == "full"
    assert cfg.verification.sandbox.provider == "docker"
    assert cfg.verification.sandbox.allow_network is False
    assert cfg.verification.sandbox.commands == ["pytest -q"]

    # Repair
    assert isinstance(cfg.repair, RepairConfig)
    assert cfg.repair.enabled is True
    assert cfg.repair.mode == "pr_branch"
    assert cfg.repair.max_attempts == 3

    # Dual merge_gate: legacy string populated alongside structured policy
    assert cfg.merge_gate == "required"
    assert isinstance(cfg.merge_gate_policy, MergeGatePolicyConfig)
    assert cfg.merge_gate_policy.mode == "enforce"
    assert cfg.merge_gate_policy.auto_merge is False
    assert cfg.merge_gate_policy.require_approvals == 2

    # Memory + nested cross_repo
    assert cfg.memory.learning_enabled is True
    assert isinstance(cfg.memory.cross_repo, CrossRepoMemoryConfig)
    assert cfg.memory.cross_repo.enabled is True
    assert cfg.memory.cross_repo.scope == "org"
    assert cfg.memory.cross_repo.max_entries == 250

    # Dependencies
    assert isinstance(cfg.dependencies, DependenciesConfig)
    assert cfg.dependencies.max_depth == 4
    assert cfg.dependencies.blocked_packages == ["evil-pkg"]

    # Round-trip render preserves full config with zero warnings
    rendered = render_pragent_yaml(cfg)
    rt = parse_pragent_yaml(rendered, use_pyyaml=use_pyyaml)
    assert rt.warnings == []
    assert rt.model_dump() == cfg.model_dump()

    # Merged config surfaces all Section 21 sections
    merged = merge_agent_and_repo_config({"id": "agent-1"}, cfg)
    assert merged["merge_gate"] == "required"
    assert merged["merge_gate_policy"]["mode"] == "enforce"
    assert merged["merge_gate_policy"]["auto_merge"] is False
    assert merged["workflow"]["mode"] == "auto"
    assert merged["verification"]["sandbox"]["provider"] == "docker"
    assert merged["repair"]["mode"] == "pr_branch"
    assert merged["dependencies"]["max_depth"] == 4
    assert merged["memory"]["cross_repo"]["scope"] == "org"
    assert merged["specialists"]["dynamic_selection"] is True
    assert merged["specialists"]["independent_validation"] is True


def test_config_backward_compatibility_and_nested_unknown_key_warnings():
    # Defaults remain 100% backward compatible; auto_merge is strictly False
    default = RepoConfig()
    assert default.merge_gate == "advisory"
    assert default.merge_gate_policy.mode == "advisory"
    assert default.merge_gate_policy.auto_merge is False
    assert default.workflow.mode == "assist"
    assert default.workflow.profile == "balanced"

    # Observe / assist / auto workflow modes all validate cleanly
    for mode in ("observe", "assist", "auto"):
        c = parse_pragent_yaml(f"workflow:\n  mode: {mode}\n")
        assert c.workflow.mode == mode
        assert c.warnings == []

    # Legacy string merge_gate still works and syncs merge_gate_policy.mode
    legacy = parse_pragent_yaml("merge_gate: required\n")
    assert legacy.warnings == []
    assert legacy.merge_gate == "required"
    assert legacy.merge_gate_policy.mode == "required"
    assert legacy.merge_gate_policy.auto_merge is False
    assert "merge_gate: required" in render_pragent_yaml(legacy)

    # Nested typos emit helpful warnings
    typo = parse_pragent_yaml(
        "merge_gate:\n  mode: enforce\n  auto_mrge: true\n"
        "verification:\n  sandbox:\n    timeot_s: 100\n"
        "memory:\n  cross_repo:\n    scpe: org\n"
    )
    joined = " ".join(typo.warnings)
    assert "`merge_gate.auto_mrge`" in joined and "`auto_merge`" in joined
    assert "`verification.sandbox.timeot_s`" in joined and "`timeout_s`" in joined
    assert "`memory.cross_repo.scpe`" in joined and "`scope`" in joined
