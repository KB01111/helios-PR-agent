"""End-to-end integration tests for Helios live backend wiring.

Covers:
1. Multi-tenant isolation, authoritative installation binding, fail-closed webhook gating,
   tenant-scoped repo discovery, and tenancy admin endpoints.
2. Live Taskmaster progression, TaskGraph persistence, base-SHA superseding,
   durable workflow tick/give-up, external review webhook ingestion & late-finding reopen,
   CI failure diagnosis persistence, and orphan lease reconciliation.
3. Enforced merge gate fail-closed BLOCKED error semantics and rich `/workflow` response.
4. Operator control endpoints (reconcile, retry, cancel, verify, budget, branch protection
   enforcement audit, sandbox smoke test, reputation, and governed learning approve/rollback).
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import datamodel as dm
import durable
import github_app
import main
import store
import tenancy
import workflow
from merge import publisher as merge_pub
from workflow.budgets import BudgetLedger, UsageEvent
from workflow.context import Ledger, StoreAdapter
from workflow.learning import LearningEngine
from workflow.orchestrator import DeadLetterQueue, SubTaskStatus, TaskGraph
from workflow.reviewer_memory import ReviewerMemory
from workflow.taskmaster import Stage, StoreTaskBackend, TaskMaster
from workflow.validator import ValidationState, ValidationVerdict, save_verdicts

TOKEN = "test-token-production-integration"  # nosec B105 - fake test credential
DURABLE_TOKEN = secrets.token_hex(8)
REPO = "acme/helios"
HEAD_1 = "1" * 40
HEAD_2 = "2" * 40
BASE_1 = "a" * 40
BASE_2 = "b" * 40


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("BACKEND_API_TOKEN", TOKEN)
    monkeypatch.setattr(main, "BACKEND_API_TOKEN", "")
    monkeypatch.delenv("HELIOS_WORKFLOW_ENABLED", raising=False)
    monkeypatch.delenv("HELIOS_WORKFLOW_SHADOW_ONLY", raising=False)
    monkeypatch.delenv("HELIOS_COLLECTOR_ENABLED", raising=False)
    monkeypatch.delenv("PI_DURABLE_URL", raising=False)
    monkeypatch.delenv("PI_DURABLE_TOKEN", raising=False)
    return TestClient(main.app)


def _webhook_client(monkeypatch) -> TestClient:
    monkeypatch.delenv("BACKEND_API_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("GITHUB_APP_WEBHOOK_SECRET", raising=False)
    monkeypatch.setattr(main, "GITHUB_WEBHOOK_SECRET", "")
    monkeypatch.setattr(main, "BACKEND_API_TOKEN", "")
    monkeypatch.delenv("HELIOS_WORKFLOW_ENABLED", raising=False)
    monkeypatch.delenv("HELIOS_WORKFLOW_SHADOW_ONLY", raising=False)
    monkeypatch.delenv("HELIOS_COLLECTOR_ENABLED", raising=False)
    return TestClient(main.app)


def _auth(**extra: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {TOKEN}"}
    headers.update(extra)
    return headers


def _tenant(tenant: str, role: str, user: str) -> dict[str, str]:
    return _auth(
        **{
            "X-PR-Agent-Tenant": tenant,
            "X-PR-Agent-Role": role,
            "X-PR-Agent-User": user,
        }
    )


def _pr_payload(
    *,
    repo: str = REPO,
    pr_number: int = 11,
    head_sha: str = HEAD_1,
    base_sha: str = BASE_1,
    installation_id: int | None = None,
    repo_id: int | None = 9001,
    spoofed_tenant_id: str | None = None,
    action: str = "opened",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "action": action,
        "pull_request": {
            "number": pr_number,
            "title": "feat: production wiring",
            "head": {"sha": head_sha, "ref": "feat/wiring"},
            "base": {"sha": base_sha, "ref": "main"},
        },
        "repository": {"full_name": repo, "id": repo_id},
        "sender": {"type": "User", "login": "dev"},
    }
    if installation_id is not None:
        body["installation"] = {"id": installation_id}
    if spoofed_tenant_id is not None:
        body["tenant_id"] = spoofed_tenant_id
    return body


# ---------------------------------------------------------------------------
# 1. Tenant isolation, installation binding & tenancy admin endpoints
# ---------------------------------------------------------------------------


def test_tenancy_admin_endpoints_and_cross_tenant_claim_guard(client):
    org_a_admin = _tenant("org_alpha", "admin", "u_alpha_admin")
    org_a_member = _tenant("org_alpha", "member", "u_alpha_mem")
    org_b_admin = _tenant("org_beta", "admin", "u_beta_admin")

    # Member cannot bind installation
    denied_bind = client.post(
        "/tenancy/installations/bind",
        headers=org_a_member,
        json={"installation_id": 501, "repos": ["alpha/core"]},
    )
    assert denied_bind.status_code == 403  # nosec B101

    # Restricted tenant admin cannot self-bind an arbitrary GitHub installation
    denied_tenant_bind = client.post(
        "/tenancy/installations/bind",
        headers=org_a_admin,
        json={"installation_id": 501, "repos": ["alpha/core"]},
    )
    assert denied_tenant_bind.status_code == 403  # nosec B101

    # Platform operator binds installation 501 to org_alpha
    bound = client.post(
        "/tenancy/installations/bind",
        headers=_auth(),
        json={
            "installation_id": 501,
            "tenant_id": "org_alpha",
            "account_login": "alpha",
            "account_type": "Organization",
            "repos": ["alpha/core"],
            "repo_ids": {"alpha/core": 7001},
        },
    )
    assert bound.status_code == 200, bound.text  # nosec B101
    assert bound.json()["tenant_id"] == "org_alpha"  # nosec B101

    # org_alpha lists its installation; org_beta does not see it
    list_a = client.get("/tenancy/installations", headers=org_a_admin)
    assert list_a.status_code == 200  # nosec B101
    assert [i["installation_id"] for i in list_a.json()["items"]] == [501]  # nosec B101

    list_b = client.get("/tenancy/installations", headers=org_b_admin)
    assert list_b.status_code == 200  # nosec B101
    assert list_b.json()["items"] == []  # nosec B101

    # org_beta cannot steal installation 501 via bind
    steal = client.post(
        "/tenancy/installations/bind",
        headers=org_b_admin,
        json={"installation_id": 501, "repos": ["alpha/core"]},
    )
    assert steal.status_code == 403  # nosec B101

    # org_beta cannot claim alpha/core in an agent config (_validate_restricted_targets)
    claim_denied = client.post(
        "/agents",
        headers=org_b_admin,
        json={"name": "Sneaky", "target_repos": ["alpha/core"]},
    )
    assert claim_denied.status_code == 403  # nosec B101

    # org_alpha CAN create an agent for its own bound repo
    claim_ok = client.post(
        "/agents",
        headers=org_a_admin,
        json={"name": "Alpha Reviewer", "target_repos": ["alpha/core"]},
    )
    assert claim_ok.status_code == 200, claim_ok.text  # nosec B101


def test_migrate_legacy_endpoint_adopts_default_agents_and_installations(client):
    # Seed a legacy agent + unbound ghinst cache
    legacy_agent = client.post("/agents", headers=_auth(), json={"name": "Legacy", "target_repos": ["legacy/app"]})
    assert legacy_agent.status_code == 200  # nosec B101
    github_app.remember_installation("legacy/app", 602)

    member = _tenant("org_migrated", "member", "u_m")
    assert client.post("/tenancy/migrate-legacy", headers=member, json={}).status_code == 403  # nosec B101

    # Restricted org admin cannot adopt global legacy state across shared deployment
    admin = _tenant("org_migrated", "admin", "u_a")
    assert client.post("/tenancy/migrate-legacy", headers=admin, json={}).status_code == 403  # nosec B101

    # Platform operator performs the adoption into org_migrated
    res = client.post("/tenancy/migrate-legacy", headers=_auth(), json={"tenant_id": "org_migrated"})
    assert res.status_code == 200, res.text  # nosec B101
    body = res.json()
    assert body["ok"] is True  # nosec B101
    assert body["tenant_id"] == "org_migrated"  # nosec B101
    assert 602 in body["migrated_installations"]  # nosec B101
    assert "legacy/app" in body["migrated_repos"]  # nosec B101


def test_github_app_repositories_and_auto_configure_scoped_per_tenant(client, monkeypatch):
    tenancy.bind_installation(801, "org_one", repos=["org1/r1"])
    tenancy.bind_installation(802, "org_two", repos=["org2/r2"])

    captured_allowed: list[set[int] | None] = []

    async def fake_list_repos(client=None, *, allowed_installation_ids=None):
        captured_allowed.append(allowed_installation_ids)
        all_repos = [
            {"full_name": "org1/r1", "installation_id": 801, "archived": False},
            {"full_name": "org2/r2", "installation_id": 802, "archived": False},
        ]
        if allowed_installation_ids is not None:
            all_repos = [r for r in all_repos if r["installation_id"] in allowed_installation_ids]
        return {"configured": True, "install_url": None, "repositories": all_repos, "problems": []}

    async def fake_health():
        return {"configured": True, "ok": True, "slug": "helios", "name": "Helios", "webhook_url": "https://h.test/webhooks/github", "problems": []}

    monkeypatch.setattr(github_app, "list_repositories", fake_list_repos)
    monkeypatch.setattr(github_app, "health", fake_health)
    monkeypatch.setattr(main.runtime_settings, "refresh", lambda: None)

    # Restricted tenant org_one ONLY sees org1/r1
    r1 = client.get("/github-app/repositories", headers=_tenant("org_one", "admin", "u1"))
    assert r1.status_code == 200  # nosec B101
    assert [r["full_name"] for r in r1.json()["repositories"]] == ["org1/r1"]  # nosec B101
    assert captured_allowed[-1] == {801}  # nosec B101

    # auto-configure for org_two ONLY sees org2/r2
    r2 = client.post("/github-app/auto-configure", headers=_tenant("org_two", "admin", "u2"), json={"enable_repos": False})
    assert r2.status_code == 200  # nosec B101
    assert r2.json()["installed_count"] == 1  # nosec B101
    assert captured_allowed[-1] == {802}  # nosec B101

    # Legacy single-tenant caller sees all installations
    r_leg = client.get("/github-app/repositories", headers=_auth())
    assert r_leg.status_code == 200  # nosec B101
    assert len(r_leg.json()["repositories"]) == 2  # nosec B101
    assert captured_allowed[-1] is None  # nosec B101


def test_webhook_ignores_suspended_or_revoked_and_never_trusts_body_tenant_id(monkeypatch):
    wh = _webhook_client(monkeypatch)
    tenancy.bind_installation(901, "org_real", repos=[REPO], repo_ids={REPO: 9001})

    # Active installation: webhook resolves org_real even when body spoofs tenant_id="org_evil"
    r_ok = wh.post(
        "/webhooks/github",
        json=_pr_payload(pr_number=12, head_sha=HEAD_1, installation_id=901, spoofed_tenant_id="org_evil"),
        headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "wh-tenant-1"},
    )
    assert r_ok.status_code == 202, r_ok.text  # nosec B101
    tm = TaskMaster(StoreTaskBackend(store))
    task = tm.current_task(REPO, 12)
    assert task is not None  # nosec B101
    assert task.tenant_id == "org_real"  # nosec B101
    assert task.installation_id == 901  # nosec B101

    # Suspend installation -> webhook fails closed
    tenancy.set_installation_status(901, "suspended")
    r_susp = wh.post(
        "/webhooks/github",
        json=_pr_payload(pr_number=13, head_sha=HEAD_2, installation_id=901),
        headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "wh-tenant-2"},
    )
    assert r_susp.status_code == 202  # nosec B101
    assert r_susp.json() == {"status": "ignored", "reason": "installation_suspended_or_revoked"}  # nosec B101
    assert tm.current_task(REPO, 13) is None  # nosec B101

    # Reactivate, then revoke tenant -> webhook fails closed
    tenancy.set_installation_status(901, "active")
    tenancy.revoke_tenant("org_real", reason="billing")
    r_rev = wh.post(
        "/webhooks/github",
        json=_pr_payload(pr_number=14, head_sha=HEAD_2, installation_id=901),
        headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "wh-tenant-3"},
    )
    assert r_rev.status_code == 202  # nosec B101
    assert r_rev.json() == {"status": "ignored", "reason": "installation_suspended_or_revoked"}  # nosec B101
    assert tm.current_task(REPO, 14) is None  # nosec B101


# ---------------------------------------------------------------------------
# 2. Live Taskmaster progression, TaskGraph, base-SHA supersede, webhooks & orphans
# ---------------------------------------------------------------------------


def test_live_taskmaster_progression_task_graph_and_base_sha_supersede(monkeypatch):
    wh = _webhook_client(monkeypatch)
    submitted: list[str] = []
    monkeypatch.setenv("PI_DURABLE_URL", "http://durable.invalid")
    monkeypatch.setenv("PI_DURABLE_TOKEN", DURABLE_TOKEN)
    monkeypatch.setattr(durable, "submit_workflow", lambda tid, max_age_s=None: submitted.append(tid) or True)

    resp = wh.post(
        "/webhooks/github",
        json=_pr_payload(pr_number=20, head_sha=HEAD_1, base_sha=BASE_1),
        headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "live-tm-1"},
    )
    assert resp.status_code == 202, resp.text  # nosec B101

    backend = StoreTaskBackend(store)
    tm = TaskMaster(backend)
    task = tm.current_task(REPO, 20)
    assert task is not None  # nosec B101
    assert task.stage is Stage.COLLECTING_EXTERNAL_REVIEWS  # nosec B101
    assert task.base_sha == BASE_1  # nosec B101
    assert submitted == [task.task_id]  # nosec B101

    # Persisted 8-node scoped TaskGraph
    graph = TaskGraph.load(backend, task.task_id)
    assert graph is not None  # nosec B101
    assert set(graph.nodes.keys()) == {
        "snapshot",
        "collect_external_reviews",
        "build_context",
        "analyze_impact",
        "specialist_review",
        "validate_findings",
        "verify",
        "reconcile_gate",
    }  # nosec B101
    assert graph.get("snapshot").status is SubTaskStatus.COMPLETED  # nosec B101
    assert graph.get("collect_external_reviews").status is SubTaskStatus.RUNNING  # nosec B101

    # Same head_sha, new base_sha -> supersede_on_base_change bumps generation
    resp2 = wh.post(
        "/webhooks/github",
        json=_pr_payload(pr_number=20, head_sha=HEAD_1, base_sha=BASE_2, action="synchronize"),
        headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "live-tm-2"},
    )
    assert resp2.status_code == 202  # nosec B101
    task2 = tm.current_task(REPO, 20)
    assert task2 is not None and task2.task_id != task.task_id  # nosec B101
    assert task2.generation == 2 and task2.base_sha == BASE_2  # nosec B101
    old = tm.get_task(task.task_id)
    assert old is not None and old.stage is Stage.SUPERSEDED  # nosec B101


def test_shadow_only_env_keeps_task_at_new(monkeypatch):
    wh = _webhook_client(monkeypatch)
    monkeypatch.setenv("HELIOS_WORKFLOW_SHADOW_ONLY", "1")
    resp = wh.post(
        "/webhooks/github",
        json=_pr_payload(pr_number=21, head_sha=HEAD_1, base_sha=BASE_1),
        headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "shadow-only-1"},
    )
    assert resp.status_code == 202  # nosec B101
    task = TaskMaster(StoreTaskBackend(store)).current_task(REPO, 21)
    assert task is not None and task.stage is Stage.NEW  # nosec B101


def test_webhook_ingests_external_review_and_reopens_on_late_critical_and_ci_failure(monkeypatch):
    wh = _webhook_client(monkeypatch)
    # 1. Open PR to create task + manifest
    assert wh.post(
        "/webhooks/github",
        json=_pr_payload(pr_number=25, head_sha=HEAD_1, base_sha=BASE_1),
        headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "ing-1"},
    ).status_code == 202  # nosec B101

    # Simulate collection already completed and task moved to MERGE_READY
    from workflow import scheduler as wf_scheduler
    store.rset_json(
        wf_scheduler.result_key(REPO, 25, HEAD_1),
        {"head_sha": HEAD_1, "complete": True, "providers": {"coderabbit": "COMPLETED"}},
    )
    tm = TaskMaster(StoreTaskBackend(store))
    t = tm.current_task(REPO, 25)
    assert t is not None  # nosec B101
    for st in (Stage.BUILDING_CONTEXT, Stage.REVIEWING, Stage.RECONCILING, Stage.MERGE_READY):
        t = tm.transition(t.task_id, st, expected_version=t.version, reason="test_advance")
    assert t.stage is Stage.MERGE_READY  # nosec B101

    # 2. Late critical external review comment arrives -> persisted in wfext + reopens validation
    rc_payload = {
        "action": "created",
        "repository": {"full_name": REPO},
        "pull_request": {"number": 25, "head": {"sha": HEAD_1}, "base": {"ref": "main"}},
        "comment": {
            "id": 991,
            "path": "backend/auth.py",
            "line": 42,
            "commit_id": HEAD_1,
            "body": "CRITICAL security issue: SQL injection in login query",
            "user": {"login": "coderabbitai[bot]", "type": "Bot"},
            "html_url": "https://github.com/acme/helios/pull/25#discussion_r991",
        },
        "sender": {"login": "coderabbitai[bot]", "type": "Bot"},
    }
    r_rc = wh.post(
        "/webhooks/github",
        json=rc_payload,
        headers={"X-GitHub-Event": "pull_request_review_comment", "X-GitHub-Delivery": "ing-2"},
    )
    assert r_rc.status_code == 202  # nosec B101
    ext_findings = wf_scheduler.load_findings(REPO, 25, HEAD_1)
    assert len(ext_findings) == 1  # nosec B101
    assert ext_findings[0]["provider"] == "coderabbit"  # nosec B101
    # Late critical finding invalidated MERGE_READY: old task is SUPERSEDED and pointer advances to new generation
    old_reloaded = tm.get_task(t.task_id)
    assert old_reloaded is not None and old_reloaded.stage is Stage.SUPERSEDED  # nosec B101
    cur_after_late = tm.current_task(REPO, 25)
    assert cur_after_late is not None and cur_after_late.task_id != t.task_id  # nosec B101
    assert cur_after_late.head_sha == HEAD_1 and cur_after_late.generation > t.generation  # nosec B101
    ledger = Ledger(StoreAdapter(store))
    kinds = [e.kind for e in ledger.events(REPO, 25, HEAD_1)]
    assert "late_finding_reopen" in kinds or "late_finding_reopened" in kinds  # nosec B101

    # 3. Failing check_run webhook -> records ci_check_observed ledger event + wfci diagnosis snapshot
    cr_payload = {
        "action": "completed",
        "repository": {"full_name": REPO},
        "check_run": {
            "id": 555,
            "name": "pytest",
            "head_sha": HEAD_1,
            "status": "completed",
            "conclusion": "failure",
            "app": {"slug": "github-actions"},
            "pull_requests": [{"number": 25}],
            "output": {
                "title": "Pytest failed",
                "summary": "FAILED backend/tests/test_auth.py::test_login - AssertionError",
                "text": "FAILED backend/tests/test_auth.py::test_login",
            },
        },
        "sender": {"login": "github-actions[bot]", "type": "Bot"},
    }
    r_cr = wh.post(
        "/webhooks/github",
        json=cr_payload,
        headers={"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "ing-3"},
    )
    assert r_cr.status_code == 202  # nosec B101
    kinds_after = [e.kind for e in ledger.events(REPO, 25, HEAD_1)]
    assert "ci_check_observed" in kinds_after  # nosec B101
    ci_snap = store.rget_json(f"wfci:{REPO.lower()}:25:{HEAD_1}")
    assert isinstance(ci_snap, dict)  # nosec B101
    assert ci_snap["job_name"] == "pytest"  # nosec B101
    assert ci_snap["diagnosis"]["failure_class"] in ("CODE_REGRESSION", "TEST_REGRESSION")  # nosec B101


def test_reconcile_taskmaster_orphans_clears_expired_lease():
    backend = StoreTaskBackend(store)
    tm = TaskMaster(backend)
    rec, _ = tm.ensure_task(REPO, 29, HEAD_1)
    tok = tm.acquire_lease(rec.task_id, "worker-dead", ttl_s=60)
    assert isinstance(tok, str)  # nosec B101
    # Backdate lease_expires_at into the past
    loaded = tm.get_task(rec.task_id)
    assert loaded is not None  # nosec B101
    loaded.lease_expires_at = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    tm._save(loaded)

    cleared = main._reconcile_taskmaster_orphans()
    assert cleared >= 1  # nosec B101
    after = tm.get_task(rec.task_id)
    assert after is not None and after.lease_token is None  # nosec B101


# ---------------------------------------------------------------------------
# 3. Internal Pi Durable workflow tick & give-up endpoints
# ---------------------------------------------------------------------------


def test_durable_workflow_tick_and_give_up(client, monkeypatch):
    monkeypatch.setenv("PI_DURABLE_URL", "http://worker.invalid")
    monkeypatch.setenv("PI_DURABLE_TOKEN", DURABLE_TOKEN)
    d_headers = {"Authorization": f"Bearer {DURABLE_TOKEN}"}

    # Unauthenticated -> 401
    assert client.post("/internal/durable/workflows/wf:acme/helios:30:aaaa/tick").status_code == 401  # nosec B101
    # Missing task -> state="missing"
    r_miss = client.post("/internal/durable/workflows/wf:acme/helios:30:aaaa/tick", headers=d_headers)
    assert r_miss.status_code == 200 and r_miss.json() == {"state": "missing"}  # nosec B101

    backend = StoreTaskBackend(store)
    tm = TaskMaster(backend)
    task, _ = tm.ensure_task(REPO, 30, HEAD_1)

    # First tick advances NEW -> SNAPSHOTTING -> COLLECTING_EXTERNAL_REVIEWS (returns running)
    r1 = client.post(f"/internal/durable/workflows/{task.task_id}/tick", headers=d_headers)
    assert r1.status_code == 200 and r1.json() == {"state": "running"}  # nosec B101
    assert tm.get_task(task.task_id).stage is Stage.COLLECTING_EXTERNAL_REVIEWS  # nosec B101

    # Second tick while collection incomplete -> waiting
    r2 = client.post(f"/internal/durable/workflows/{task.task_id}/tick", headers=d_headers)
    assert r2.status_code == 200 and r2.json() == {"state": "waiting"}  # nosec B101

    # Mark collection complete -> tick advances to BUILDING_CONTEXT
    from workflow import scheduler as wf_scheduler
    store.rset_json(wf_scheduler.result_key(REPO, 30, HEAD_1), {"head_sha": HEAD_1, "complete": True})
    r3 = client.post(f"/internal/durable/workflows/{task.task_id}/tick", headers=d_headers)
    assert r3.status_code == 200 and r3.json() == {"state": "running"}  # nosec B101
    assert tm.get_task(task.task_id).stage is Stage.BUILDING_CONTEXT  # nosec B101

    # Cancelled task -> state="cancelled"
    tm.cancel_task(task.task_id, reason="stop")
    r_cancel = client.post(f"/internal/durable/workflows/{task.task_id}/tick", headers=d_headers)
    assert r_cancel.status_code == 200 and r_cancel.json() == {"state": "cancelled"}  # nosec B101

    # Give-up records durable DLQ entry
    durable.stage_workflow(task.task_id, {"repo": REPO, "pr_number": 30})
    r_gu = client.post(
        f"/internal/durable/workflows/{task.task_id}/give-up",
        headers=d_headers,
        json={"reason": "max retries exceeded"},
    )
    assert r_gu.status_code == 200 and r_gu.json() == {"ok": True}  # nosec B101
    dlq_entries = durable.list_durable_dlq(kind="workflow")
    assert any(e["item_id"] == task.task_id and "max retries" in e["reason"] for e in dlq_entries)  # nosec B101
    assert durable.load_staged_workflow(task.task_id) is None  # nosec B101


# ---------------------------------------------------------------------------
# 4. Enforced workflow gate error semantics & rich `/workflow` endpoint
# ---------------------------------------------------------------------------


def test_enforced_workflow_gate_fails_closed_as_blocked_on_exception(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("gate crash")

    monkeypatch.setattr(workflow.gate, "gate_from_merge_signals", boom)
    res = merge_pub._enforced_workflow_gate(REPO, 40, HEAD_1, {}, {"workflow_gate": "enforce"}, False)
    assert res is not None  # nosec B101
    assert res["status"] == "BLOCKED"  # nosec B101
    assert res["status"] != "ERROR"  # nosec B101
    assert res["incomplete"] == ["gate_evaluation_error"]  # nosec B101
    assert res["blockers"][0]["code"] == "gate_evaluation_error"  # nosec B101


def test_rich_workflow_endpoint_returns_all_production_sections(client):
    # Seed via live hook so TaskGraph + budget_allocation + metadata exist
    main._workflow_shadow_hook(REPO, 41, HEAD_1, BASE_1, {"files": ["backend/auth.py"]})
    backend = StoreTaskBackend(store)
    tm = TaskMaster(backend)
    task = tm.current_task(REPO, 41)
    assert task is not None  # nosec B101

    # Record usage in BudgetLedger
    BudgetLedger(backend).record(
        UsageEvent(
            tenant_id=task.tenant_id,
            repo=REPO,
            pr_key=f"{REPO}#41",
            workflow_id=task.task_id,
            provider="openrouter",
            llm_calls=2,
            input_tokens=1500,
            output_tokens=500,
            cost_usd=0.012,
            github_api_requests=4,
            sandbox_seconds=3.5,
            agent_tasks=1,
        )
    )

    # Seed finding + validation verdict + stored readiness with live signals + CI diagnosis + enforcement cache
    fp = "f" * 32
    store.rset_json(
        dm.finding_key(REPO, 41, fp),
        {
            "fingerprint": fp,
            "title": "Auth bypass",
            "file": "backend/auth.py",
            "severity": "critical",
            "category": "security",
            "start_line": 10,
            "state": "open",
            "source": "coderabbit",
            "suggestion_patch": "if not user: raise HTTPException(401)",
        },
    )
    save_verdicts(
        REPO,
        41,
        HEAD_1,
        [
            ValidationVerdict(
                finding_id=fp,
                fingerprint=fp,
                state=ValidationState.CONFIRMED,
                reasoning_summary="Confirmed by static check on head.",
            )
        ],
        store_mod=store,
    )
    store.rset_json(
        dm.merge_report_key(REPO, 41),
        {
            "repo": REPO,
            "pr_number": 41,
            "head_sha": HEAD_1,
            "score": 55,
            "band": "blocked",
            "items": [{"kind": "blocker", "code": "critical_finding", "text": "Auth bypass", "done": False}],
            "incomplete_signals": [],
            "signals": {"passed_checks": 2, "failing_checks": [], "pending_checks": [], "has_conflicts": False},
            "policy_version": "v1",
            "computed_at": "2026-01-01T00:00:00+00:00",
        },
    )
    store.rset_json(f"wfci:{REPO.lower()}:41:{HEAD_1}", {"job_name": "pytest", "status": "diagnosed"})
    store.rset_json(f"wf-enforce:{REPO.lower()}:main", {"repo": REPO, "branch": "main", "enforcement_active": True})

    resp = client.get(f"/repos/{REPO}/pulls/41/workflow", headers=_auth())
    assert resp.status_code == 200, resp.text  # nosec B101
    body = resp.json()

    assert body["base_sha"] == BASE_1  # nosec B101
    assert body["tenant_id"] == "default"  # nosec B101
    assert body["cancelled"] is False  # nosec B101
    assert body["status"] == "running"  # nosec B101
    assert body["task_graph"] is not None and body["task_graph"]["summary"]["total"] == 8  # nosec B101
    assert isinstance(body["active_specialists"], list) and body["active_specialists"]  # nosec B101
    assert any(s["role"] == "security_reviewer" for s in body["active_specialists"])  # nosec B101
    assert len(body["validation_verdicts"]) == 1  # nosec B101
    assert body["ci_repair"]["job_name"] == "pytest"  # nosec B101
    assert body["enforcement"]["enforcement_active"] is True  # nosec B101
    assert "provider_health" in body["sandbox_verification"]  # nosec B101
    assert body["fixes"] == []  # nosec B101
    assert body["gate"]["status"] == "BLOCKED"  # nosec B101

    # Enriched unified_findings fields
    uf = body["unified_findings"][0]
    assert uf["fingerprint"] == fp  # nosec B101
    assert uf["id"] == fp  # nosec B101
    assert uf["validation_state"] == "CONFIRMED"  # nosec B101
    assert uf["source_provider"] == "coderabbit"  # nosec B101
    assert uf["suggested_repair"] == "if not user: raise HTTPException(401)"  # nosec B101
    assert "Confirmed by static check" in uf["evidence_summary"]  # nosec B101

    # Rich BudgetLedger accounting
    budget = body["budget"]
    assert budget["mode"] == "BALANCED"  # nosec B101
    assert budget["llm_calls"] == 2  # nosec B101
    assert budget["input_tokens"] == 1500  # nosec B101
    assert budget["output_tokens"] == 500  # nosec B101
    assert budget["known_cost_usd"] == pytest.approx(0.012)  # nosec B101
    assert budget["unknown_cost_calls"] == 0  # nosec B101
    assert budget["cost_complete"] is True  # nosec B101
    assert budget["github_api_requests"] == 4  # nosec B101
    assert budget["sandbox_seconds"] == pytest.approx(3.5)  # nosec B101
    assert budget["remaining"] is not None  # nosec B101


# ---------------------------------------------------------------------------
# 5. Operator control endpoints: reconcile, retry, cancel, verify, budget,
#    enforcement, sandbox smoke test, reputation & learning
# ---------------------------------------------------------------------------


def test_operator_workflow_control_endpoints_and_tenant_scoping(client):
    main._workflow_shadow_hook(REPO, 50, HEAD_1, BASE_1, {})
    backend = StoreTaskBackend(store)
    tm = TaskMaster(backend)
    task = tm.current_task(REPO, 50)
    assert task is not None  # nosec B101

    # Cross-tenant denied on operator endpoints
    org_other = _tenant("org_other", "admin", "u_other")
    assert client.post(f"/repos/{REPO}/pulls/50/workflow/reconcile", headers=org_other).status_code == 403  # nosec B101
    assert client.post(f"/repos/{REPO}/pulls/50/workflow/budget", headers=org_other, json={"mode": "ULTRA"}).status_code == 403  # nosec B101

    # Reconcile
    r_rec = client.post(f"/repos/{REPO}/pulls/50/workflow/reconcile", headers=_auth())
    assert r_rec.status_code == 200 and r_rec.json()["ok"] is True  # nosec B101

    # Budget mode update + invalid mode rejected
    assert client.post(
        f"/repos/{REPO}/pulls/50/workflow/budget", headers=_auth(), json={"mode": "INVALID"}
    ).status_code == 422  # nosec B101
    r_bud = client.post(
        f"/repos/{REPO}/pulls/50/workflow/budget", headers=_auth(), json={"mode": "PRECISE"}
    )
    assert r_bud.status_code == 200 and r_bud.json()["mode"] == "PRECISE"  # nosec B101

    # Retry replays dead-lettered / failed subtask and moves BLOCKED -> BUILDING_CONTEXT
    tm.transition(task.task_id, Stage.BLOCKED, expected_version=tm.get_task(task.task_id).version, reason="fail")
    graph = TaskGraph.load(backend, task.task_id)
    assert graph is not None  # nosec B101
    graph.mark_failed("build_context", "boom", dead_letter=True)
    graph.save(backend)
    DeadLetterQueue(backend).record_dead_letter(task.task_id, "build_context", "boom")

    r_retry = client.post(f"/repos/{REPO}/pulls/50/workflow/retry", headers=_auth())
    assert r_retry.status_code == 200, r_retry.text  # nosec B101
    assert r_retry.json()["stage"] == "BUILDING_CONTEXT"  # nosec B101
    assert "build_context" in r_retry.json()["replayed_subtasks"]  # nosec B101

    # Verify runs local smoke test and persists wfsandbox result
    r_ver = client.post(
        f"/repos/{REPO}/pulls/50/workflow/verify",
        headers=_auth(),
        json={"provider": "local", "command": ["python", "-c", "print('ok')"]},
    )
    assert r_ver.status_code == 200, r_ver.text  # nosec B101
    assert r_ver.json()["verification"]["provider"] == "local"  # nosec B101
    assert store.rget_json(f"wfsandbox:{REPO.lower()}:50:{HEAD_1}") is not None  # nosec B101

    # Cancel cancels task and graph
    r_can = client.post(
        f"/repos/{REPO}/pulls/50/workflow/cancel",
        headers=_auth(),
        json={"reason": "superseded manually"},
    )
    assert r_can.status_code == 200, r_can.text  # nosec B101
    assert r_can.json()["cancelled"] is True  # nosec B101
    assert r_can.json()["cancel_reason"] == "superseded manually"  # nosec B101


def test_branch_protection_enforcement_and_sandbox_smoke_test(client, monkeypatch):
    def gh_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/branches/main/protection"):
            return httpx.Response(
                200,
                json={
                    "required_status_checks": {"contexts": ["PR Agent · Merge readiness"]},
                    "enforce_admins": {"enabled": True},
                    "required_pull_request_reviews": {"required_approving_review_count": 1},
                    "required_conversation_resolution": {"enabled": True},
                },
            )
        if request.url.path.endswith("/rules/branches/main"):
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    monkeypatch.setattr(
        main.gh_http,
        "client",
        lambda timeout=15.0: httpx.AsyncClient(transport=httpx.MockTransport(gh_handler)),
    )
    monkeypatch.setattr(main.runtime_settings, "refresh", lambda: None)

    async def fake_tok(_repo, *, tenant_id=None):
        return "ghs_mock", "app"

    monkeypatch.setattr(github_app, "token_for_repo", fake_tok)

    r_enf = client.get(f"/repos/{REPO}/merge-gate/enforcement?branch=main", headers=_auth())
    assert r_enf.status_code == 200, r_enf.text  # nosec B101
    body = r_enf.json()
    assert body["enforcement_active"] is True  # nosec B101
    assert body["check_required"] is True  # nosec B101
    assert body["missing_requirements"] == []  # nosec B101
    assert store.rget_json(f"wf-enforce:{REPO.lower()}:main")["enforcement_active"] is True  # nosec B101

    # Sandbox smoke test endpoint (admin-gated for non-legacy callers)
    r_mem = client.post(
        "/sandboxes/smoke-test",
        headers=_tenant("org_s", "member", "u_m"),
        json={"provider": "local"},
    )
    assert r_mem.status_code == 403  # nosec B101

    r_smoke = client.post(
        "/sandboxes/smoke-test",
        headers=_auth(),
        json={"provider": "local", "command": ["python", "-c", "print('helios-smoke-ok')"]},
    )
    assert r_smoke.status_code == 200, r_smoke.text  # nosec B101
    sb = r_smoke.json()
    assert sb["ok"] is True  # nosec B101
    assert sb["smoke_test"]["cleaned_up"] is True  # nosec B101
    assert "local" in sb["provider_health"]["available_providers"]  # nosec B101


def test_reputation_and_governed_learning_endpoints(client):
    # Seed ReviewerMemory snapshot
    mem = ReviewerMemory()
    for _ in range(5):
        mem.record("coderabbit", outcome="confirmed", latency_s=12.0)
    mem.save_to_store(store)

    r_rep = client.get("/workflow/reputation", headers=_auth())
    assert r_rep.status_code == 200, r_rep.text  # nosec B101
    rep = r_rep.json()
    assert rep["providers"]["coderabbit"]["confirmed_unique"] == 5  # nosec B101
    assert rep["routing_hints"]["coderabbit"]["validation_priority"] == "high"  # nosec B101

    # Seed LearningProposal for org_learn, evaluate, list, approve, rollback
    eng = LearningEngine(store_mod=store)
    prop = eng.propose_from_outcome(
        source_repo=REPO,
        rule_text="Always validate tenant ownership before minting installation tokens.",
        evidence_refs=["ev:1"],
        tenant_id="org_learn",
    )
    eng.evaluate_proposal(prop.proposal_id, tenant_id="org_learn", eval_passed=True)

    admin_hdr = _tenant("org_learn", "admin", "alice")
    member_hdr = _tenant("org_learn", "member", "bob")
    other_hdr = _tenant("org_other", "admin", "eve")

    # Tenant isolation on list
    r_list = client.get("/workflow/learning", headers=admin_hdr)
    assert r_list.status_code == 200  # nosec B101
    assert [p["proposal_id"] for p in r_list.json()["items"]] == [prop.proposal_id]  # nosec B101

    r_other = client.get("/workflow/learning", headers=other_hdr)
    assert r_other.status_code == 200 and r_other.json()["items"] == []  # nosec B101

    # Member cannot approve
    assert client.post(f"/workflow/learning/{prop.proposal_id}/approve", headers=member_hdr, json={}).status_code == 403  # nosec B101

    # Admin approves
    r_app = client.post(f"/workflow/learning/{prop.proposal_id}/approve", headers=admin_hdr, json={})
    assert r_app.status_code == 200, r_app.text  # nosec B101
    assert r_app.json()["proposal"]["status"] == "approved"  # nosec B101
    assert r_app.json()["proposal"]["approved_by"] == "alice"  # nosec B101

    # Admin rolls back
    r_rb = client.post(
        f"/workflow/learning/{prop.proposal_id}/rollback",
        headers=admin_hdr,
        json={"reason": "false positive drift"},
    )
    assert r_rb.status_code == 200, r_rb.text  # nosec B101
    assert r_rb.json()["proposal"]["status"] == "rolled_back"  # nosec B101
    assert r_rb.json()["proposal"]["rolled_back_by"] == "alice"  # nosec B101


def test_workflow_package_exports_all_new_modules():
    for name in (
        "budgets",
        "ci_repair",
        "gate",
        "learning",
        "orchestrator",
        "reviewer_memory",
        "scheduler",
        "specialists",
        "taskmaster",
        "validator",
        "TaskGraph",
        "BudgetLedger",
        "FindingValidator",
        "LearningEngine",
        "ReviewerMemory",
        "CIRepairAgent",
    ):
        assert hasattr(workflow, name), f"missing export {name}"  # nosec B101


# ---------------------------------------------------------------------------
# Security Audit Regression Tests (BLOCKER-1..4, MAJOR-3, MAJOR-6, MINOR-1)
# ---------------------------------------------------------------------------

def test_audit_security_regressions_tenancy_and_platform_guards(client, monkeypatch):
    org_a_admin = _tenant("org_alpha", "admin", "alice")
    org_b_admin = _tenant("org_beta", "admin", "mallory")
    org_a_member = _tenant("org_alpha", "member", "bob")

    # BLOCKER-1: Restricted tenants cannot invoke /sandboxes/smoke-test or local /workflow/verify
    assert client.post("/sandboxes/smoke-test", headers=org_b_admin, json={"provider": "local"}).status_code == 403  # nosec B101
    tenancy.bind_installation(910, "org_alpha", repos=["alpha/sec"])
    assert client.post(
        "/repos/alpha/sec/pulls/1/workflow/verify",
        headers=org_a_member,
        json={"provider": "local"},
    ).status_code == 403  # nosec B101
    assert client.post(
        "/repos/alpha/sec/pulls/1/workflow/verify",
        headers=org_a_admin,
        json={"provider": "local"},
    ).status_code == 403  # nosec B101

    # BLOCKER-2: Restricted admin cannot hijack suspended installation or repos bound to another tenant
    tenancy.set_installation_status(910, "suspended")
    assert client.post(
        "/tenancy/installations/bind",
        headers=org_b_admin,
        json={"installation_id": 910, "repos": ["alpha/sec"]},
    ).status_code == 403  # nosec B101
    tenancy.set_installation_status(910, "active")
    assert client.post(
        "/tenancy/installations/bind",
        headers=org_b_admin,
        json={"installation_id": 911, "repos": ["alpha/sec"]},
    ).status_code == 403  # nosec B101

    # BLOCKER-3: Restricted admin cannot mutate global settings or App webhook, and health filters installations
    assert client.put("/config/settings", headers=org_b_admin, json={"values": {"LLM_MODEL": "evil/model"}}).status_code == 403  # nosec B101
    assert client.post("/github-app/webhook", headers=org_b_admin, json={"base_url": "https://evil.example"}).status_code == 403  # nosec B101

    async def fake_health():
        return {
            "configured": True,
            "ok": True,
            "webhook_url": "https://internal.example/webhooks/github",
            "installations": [
                {"id": 910, "account": "alpha"},
                {"id": 920, "account": "beta"},
            ],
            "installation_count": 2,
        }

    monkeypatch.setattr(github_app, "health", fake_health)
    monkeypatch.setattr(main.runtime_settings, "refresh", lambda: None)
    r_h = client.get("/github-app/health", headers=org_a_admin)
    assert r_h.status_code == 200  # nosec B101
    h_body = r_h.json()
    assert [i["id"] for i in h_body["installations"]] == [910]  # nosec B101
    assert "webhook_url" not in h_body  # nosec B101

    # MAJOR-6: Client policy_allows_auto cannot bypass evaluation gate and approver identity cannot be forged
    eng = LearningEngine(store_mod=store)
    uneval = eng.propose_from_outcome(
        source_repo="alpha/sec",
        rule_text="Check CSRF tokens on state-changing routes.",
        evidence_refs=["ev:csrf"],
        tenant_id="org_alpha",
    )
    r_bypass = client.post(
        f"/workflow/learning/{uneval.proposal_id}/approve",
        headers=org_a_admin,
        json={"policy_allows_auto": True, "approver": "forged_admin"},
    )
    assert r_bypass.status_code in (403, 422)  # nosec B101
    eng.evaluate_proposal(uneval.proposal_id, tenant_id="org_alpha", eval_passed=True)
    r_ok = client.post(
        f"/workflow/learning/{uneval.proposal_id}/approve",
        headers=org_a_admin,
        json={"approver": "forged_admin"},
    )
    assert r_ok.status_code == 200  # nosec B101
    assert r_ok.json()["proposal"]["approved_by"] == "alice"  # nosec B101

    # MINOR-1: /workflow/reputation is partitioned per restricted tenant
    mem_global = ReviewerMemory()
    mem_global.record("coderabbit", outcome="confirmed")
    mem_global.save_to_store(store, key="wfrepmem:snapshot")
    r_rep_b = client.get("/workflow/reputation", headers=org_b_admin)
    assert r_rep_b.status_code == 200  # nosec B101
    assert r_rep_b.json()["providers"] == {}  # nosec B101
    assert r_rep_b.json()["reviewers"] == []  # nosec B101
