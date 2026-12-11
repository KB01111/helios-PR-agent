"""Workflow endpoint + webhook shadow hook (backend/main.py wiring).

Patterns copied from test_tenancy_endpoints.py (auth header / tenant helpers)
and test_events.py (unsigned webhook client + pull_request payloads). The
store is the conftest in-memory fake (real backend/store.py, _MEM backend).
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import datamodel as dm
import events
import main
import store
from workflow.context import Ledger, LedgerEvent, StoreAdapter, build_manifest, manifest_key
from workflow.taskmaster import StoreTaskBackend, TaskMaster

TOKEN = "test-token-for-workflow-endpoint"  # nosec B105 - fake test credential, not a real secret
REPO = "acme/x"
HEAD = "a" * 40
BASE = "b" * 40


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("BACKEND_API_TOKEN", TOKEN)
    monkeypatch.setattr(main, "BACKEND_API_TOKEN", "")
    return TestClient(main.app)


def _auth(**tenant_headers: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {TOKEN}"}
    headers.update(tenant_headers)
    return headers


def _tenant(tenant: str, role: str, user: str) -> dict[str, str]:
    return _auth(
        **{
            "X-PR-Agent-Tenant": tenant,
            "X-PR-Agent-Role": role,
            "X-PR-Agent-User": user,
        }
    )


def _webhook_client(monkeypatch) -> TestClient:
    monkeypatch.delenv("BACKEND_API_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("GITHUB_APP_WEBHOOK_SECRET", raising=False)
    monkeypatch.setattr(main, "GITHUB_WEBHOOK_SECRET", "")
    # _get_api_token falls back to the import-time cached token; delenv alone
    # would leave auth enabled if BACKEND_API_TOKEN was set at import.
    monkeypatch.setattr(main, "BACKEND_API_TOKEN", "")
    return TestClient(main.app)


def _seed_workflow_state(pr_number: int = 7, *, with_readiness: bool = True) -> dict:
    """Seed manifest + ledger event + task (+ readiness report + finding)."""
    manifest = build_manifest(
        repo=REPO,
        pr_number=pr_number,
        base_sha=BASE,
        head_sha=HEAD,
        coverage_gaps=["seeded gap: src/x.py not indexed"],
    )
    ledger = Ledger(StoreAdapter(store))
    ledger.persist_manifest(manifest)
    taskmaster = TaskMaster(StoreTaskBackend(store))
    task, _created = taskmaster.ensure_task(
        REPO, pr_number, HEAD, manifest_hash=manifest.context_hash, budget_mode="BALANCED"
    )
    ledger.append_event(
        REPO,
        pr_number,
        HEAD,
        LedgerEvent(
            event_id=f"manifest:{HEAD}",
            kind="manifest_built",
            idempotency_key=f"manifest:{HEAD}",
            payload={
                "stage": "NEW",
                "manifest_hash": manifest.context_hash,
                "generation": int(task.generation),
                "summary": "workflow shadow manifest built",
            },
        ),
    )
    if with_readiness:
        store.rset_json(
            dm.merge_report_key(REPO, pr_number),
            {
                "repo": REPO,
                "pr_number": pr_number,
                "head_sha": HEAD,
                "score": 80,
                "band": "needs_work",
                "items": [
                    {"kind": "should_fix", "code": "ctx", "text": "Context incomplete", "done": False}
                ],
                "policy_version": "v1",
                "computed_at": "2026-01-01T00:00:00+00:00",
            },
        )
        store.rset_json(
            dm.finding_key(REPO, pr_number, "a" * 32),
            {
                "fingerprint": "a" * 32,
                "title": "Bad thing",
                "file": "src/x.py",
                "severity": "major",
                "category": "bug",
                "start_line": 3,
                "state": "open",
            },
        )
    events.record_pr_activity(
        REPO, pr_number, {"kind": "review", "author": "coderabbit[bot]", "state": "commented"}, dirty=False
    )
    return {"manifest": manifest, "task": task}


def test_workflow_endpoint_404_when_nothing_stored(client):
    resp = client.get("/repos/acme/x/pulls/7/workflow", headers=_auth())
    assert resp.status_code == 404, resp.text  # nosec B101
    assert "workflow state not available" in resp.text  # nosec B101


def test_workflow_endpoint_seeded_state(client):
    _seed_workflow_state(7)
    resp = client.get("/repos/acme/x/pulls/7/workflow", headers=_auth())
    assert resp.status_code == 200, resp.text  # nosec B101
    body = resp.json()
    assert body["stage"] == "NEW"  # nosec B101
    assert body["head_sha"] == HEAD  # nosec B101
    assert body["generation"] == 1  # nosec B101
    # Coverage comes from the seeded manifest (incomplete case).
    assert body["coverage_complete"] is False  # nosec B101
    assert body["coverage_gaps"] == ["seeded gap: src/x.py not indexed"]  # nosec B101
    # Gate present (stored readiness exists) and honestly NOT MERGE_READY.
    assert body["gate"] is not None  # nosec B101
    assert body["gate"]["status"] == "VERIFICATION_INCOMPLETE"  # nosec B101
    assert body["gate"]["status"] != "MERGE_READY"  # nosec B101
    # Timeline contains the manifest_built ledger event.
    kinds = [e["kind"] for e in body["events"]]
    assert "manifest_built" in kinds  # nosec B101
    built = next(e for e in body["events"] if e["kind"] == "manifest_built")
    assert built["summary"] == "workflow shadow manifest built"  # nosec B101
    # External provider observed in activity.
    assert body["external_providers"] == [{"provider": "coderabbit", "state": "COMPLETED"}]  # nosec B101
    # Unified finding from the stored finding.
    assert body["unified_findings"] and body["unified_findings"][0]["title"] == "Bad thing"  # nosec B101
    assert body["unified_findings"][0]["evidence_count"] == 0  # nosec B101
    # Budget from the task record.
    assert body["budget"] == {"mode": "BALANCED", "remaining": None}  # nosec B101


def _pr_webhook_payload(action: str, number: int, sha: str) -> dict:
    return {
        "action": action,
        "pull_request": {
            "number": number,
            "title": "t",
            "head": {"sha": sha, "ref": "feat"},
            "base": {"sha": BASE, "ref": "main"},
        },
        "repository": {"full_name": REPO},
        "sender": {"type": "User"},
    }


def test_webhook_shadow_creates_manifest_and_task(monkeypatch):
    monkeypatch.delenv("HELIOS_WORKFLOW_ENABLED", raising=False)
    wh = _webhook_client(monkeypatch)
    sha = "c" * 40
    resp = wh.post(
        "/webhooks/github",
        json=_pr_webhook_payload("opened", 9, sha),
        headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "wf-shadow-1"},
    )
    # Response unchanged by the shadow hook (existing webhook contract).
    assert resp.status_code == 202, resp.text  # nosec B101
    assert store.rget(manifest_key(REPO, 9, sha)) is not None  # nosec B101
    assert store.rget(f"wfhead:{REPO}:9") is not None  # nosec B101
    assert store.rkeys("wf-task:*")  # nosec B101


def test_webhook_shadow_disabled_by_env(monkeypatch):
    monkeypatch.setenv("HELIOS_WORKFLOW_ENABLED", "0")
    wh = _webhook_client(monkeypatch)
    sha = "d" * 40
    resp = wh.post(
        "/webhooks/github",
        json=_pr_webhook_payload("opened", 10, sha),
        headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "wf-shadow-2"},
    )
    assert resp.status_code == 202, resp.text  # nosec B101
    assert store.rget(manifest_key(REPO, 10, sha)) is None  # nosec B101
    assert store.rget(f"wfhead:{REPO}:10") is None  # nosec B101
    assert not [k for k in store.rkeys("wf-task:*") if f":{REPO}:10:" in k]  # nosec B101
    assert not store.rkeys("wfmanifest:*")  # nosec B101


def test_workflow_endpoint_cross_tenant_denied(client):
    _seed_workflow_state(7)
    a = _tenant("org_a", "admin", "user_a")
    created = client.post("/agents", headers=a, json={"name": "A agent", "target_repos": ["acme/x"]})
    assert created.status_code == 200, created.text  # nosec B101
    assert client.get("/repos/acme/x/pulls/7/workflow", headers=a).status_code == 200  # nosec B101

    b = _tenant("org_b", "admin", "user_b")
    created_b = client.post("/agents", headers=b, json={"name": "B agent", "target_repos": ["other/y"]})
    assert created_b.status_code == 200, created_b.text  # nosec B101
    assert client.get("/repos/acme/x/pulls/7/workflow", headers=b).status_code == 403  # nosec B101


def test_workflow_endpoint_stale_report_head_prefers_task_head_and_null_gate(client):
    _seed_workflow_state(31)
    store.rset_json(
        dm.merge_report_key(REPO, 31),
        {"repo": REPO, "pr_number": 31, "head_sha": "9" * 40, "score": 80, "band": "needs_work",
         "items": [], "policy_version": "v1", "computed_at": "2026-01-01T00:00:00+00:00"},
    )
    resp = client.get("/repos/acme/x/pulls/31/workflow", headers=_auth())
    assert resp.status_code == 200, resp.text  # nosec B101
    body = resp.json()
    assert body["head_sha"] == HEAD  # task/pointer head wins over stale report head  # nosec B101
    assert body["gate"] is None  # report is for a different head  # nosec B101
    assert "manifest_built" in [e["kind"] for e in body["events"]]  # nosec B101


def test_workflow_endpoint_gate_signals_unknown_when_not_exposed(client):
    _seed_workflow_state(32)
    resp = client.get("/repos/acme/x/pulls/32/workflow", headers=_auth())
    assert resp.status_code == 200, resp.text  # nosec B101
    gate = resp.json()["gate"]
    assert gate is not None  # nosec B101
    assert "readiness_signals_unknown" in gate["incomplete"]  # nosec B101


def test_workflow_endpoint_503_when_storage_read_fails(client, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("storage down")

    monkeypatch.setattr(main.merge_mod, "get_stored_readiness", boom)
    resp = client.get("/repos/acme/x/pulls/88/workflow", headers=_auth())
    assert resp.status_code == 503, resp.text  # nosec B101
    assert "storage unavailable" in resp.text  # nosec B101


def _seeded_with_activity(pr_number: int) -> None:
    _seed_workflow_state(pr_number)
    store.rdelete(dm.activity_key(REPO, pr_number))


def test_workflow_endpoint_external_providers_human_user_excluded(client):
    _seeded_with_activity(33)
    events.record_pr_activity(
        REPO, 33,
        {"kind": "review", "author": "coderabbit-fan", "author_type": "User", "is_bot": False,
         "state": "commented"},
        dirty=False,
    )
    resp = client.get("/repos/acme/x/pulls/33/workflow", headers=_auth())
    assert resp.status_code == 200, resp.text  # nosec B101
    assert resp.json()["external_providers"] == []  # nosec B101


def test_workflow_endpoint_external_providers_own_app_excluded(client, monkeypatch):
    monkeypatch.setenv("GITHUB_APP_SLUG", "helios-test")
    _seeded_with_activity(34)
    events.record_pr_activity(
        REPO, 34,
        {"kind": "review", "author": "helios-test[bot]", "author_type": "Bot", "is_bot": True,
         "state": "commented"},
        dirty=False,
    )
    resp = client.get("/repos/acme/x/pulls/34/workflow", headers=_auth())
    assert resp.status_code == 200, resp.text  # nosec B101
    assert resp.json()["external_providers"] == []  # nosec B101


def test_workflow_endpoint_external_providers_review_comment_only_in_progress(client):
    _seeded_with_activity(35)
    events.record_pr_activity(
        REPO, 35,
        {"kind": "review_comment", "author": "coderabbit[bot]", "author_type": "Bot", "is_bot": True,
         "comment_id": 1, "commit_id": HEAD},
        dirty=False,
    )
    resp = client.get("/repos/acme/x/pulls/35/workflow", headers=_auth())
    assert resp.status_code == 200, resp.text  # nosec B101
    assert resp.json()["external_providers"] == [{"provider": "coderabbit", "state": "IN_PROGRESS"}]  # nosec B101

    # An older full review from the same provider upgrades it to COMPLETED.
    _seeded_with_activity(36)
    events.record_pr_activity(
        REPO, 36,
        {"kind": "review", "author": "coderabbit[bot]", "author_type": "Bot", "is_bot": True,
         "state": "commented", "commit_id": HEAD},
        dirty=False,
    )
    events.record_pr_activity(
        REPO, 36,
        {"kind": "review_comment", "author": "coderabbit[bot]", "author_type": "Bot", "is_bot": True,
         "comment_id": 2, "commit_id": HEAD},
        dirty=False,
    )
    resp = client.get("/repos/acme/x/pulls/36/workflow", headers=_auth())
    assert resp.status_code == 200, resp.text  # nosec B101
    assert resp.json()["external_providers"] == [{"provider": "coderabbit", "state": "COMPLETED"}]  # nosec B101


def test_shadow_hook_return_to_previous_sha_never_stamps_superseded(monkeypatch):
    monkeypatch.delenv("HELIOS_WORKFLOW_ENABLED", raising=False)
    sha_a, sha_b = "1" * 40, "2" * 40
    taskmaster = TaskMaster(StoreTaskBackend(store))
    taskmaster.ensure_task(REPO, 21, sha_a)
    taskmaster.supersede_on_new_head(REPO, 21, sha_b)
    superseded = taskmaster.get_task(TaskMaster.task_id_for(REPO, 21, sha_a))
    assert superseded is not None and str(superseded.stage.value) == "SUPERSEDED"  # nosec B101

    main._workflow_shadow_hook(REPO, 21, sha_a, BASE, {})

    ledger = Ledger(StoreAdapter(store))
    built = [e for e in ledger.events(REPO, 21, sha_a) if e.kind == "manifest_built"]
    for ev in built:
        assert ev.payload.get("stage") != "SUPERSEDED"  # nosec B101
        assert ev.payload.get("generation") != superseded.generation  # nosec B101


def test_shadow_hook_out_of_order_redelivery_does_not_supersede_current(monkeypatch):
    monkeypatch.delenv("HELIOS_WORKFLOW_ENABLED", raising=False)
    sha_a, sha_b = "1" * 40, "2" * 40
    main._workflow_shadow_hook(REPO, 22, sha_b, BASE, {"pull_request": {"updated_at": "2026-12-11T17:00:00Z"}})
    main._workflow_shadow_hook(REPO, 22, sha_a, BASE, {"pull_request": {"updated_at": "2026-12-11T16:00:00Z"}})
    tm = TaskMaster(StoreTaskBackend(store))
    current = tm.current_task(REPO, 22)
    assert current is not None and current.head_sha == sha_b  # nosec B101
    assert str(current.stage.value) != "SUPERSEDED"  # nosec B101
