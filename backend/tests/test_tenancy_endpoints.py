"""HTTP-level tenancy: header-driven tenant/role enforcement in main.py.

Legacy requests (no X-PR-Agent-Tenant header — desktop, webhooks, tests) must
behave exactly as before; dashboard-proxied requests are tenant-scoped.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import main
import store

TOKEN = "test-token-for-tenancy-endpoints"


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


def test_legacy_me_and_audit_without_tenant_headers(client):
    me = client.get("/tenancy/me", headers=_auth())
    assert me.status_code == 200
    body = me.json()
    assert body["legacy"] is True
    assert body["tenantId"] == "default"

    audit = client.get("/tenancy/audit", headers=_auth())
    assert audit.status_code == 200
    assert audit.json()["items"] == []


def test_tenant_me_members_and_audit(client):
    headers = _tenant("org_acme", "admin", "user_admin1")
    me = client.get("/tenancy/me", headers=headers)
    assert me.status_code == 200
    body = me.json()
    assert body["legacy"] is False
    assert body["tenantId"] == "org_acme"
    assert body["role"] == "admin"
    assert body["userId"] == "user_admin1"

    created = client.post("/agents", headers=headers, json={"name": "Acme agent", "target_repos": ["acme/x"]})
    assert created.status_code == 200, created.text
    assert created.json()["tenant_id"] == "org_acme"

    members = client.get("/tenancy/members", headers=headers)
    assert members.status_code == 200
    assert {m["user_id"] for m in members.json()["items"]} == {"user_admin1"}

    audit = client.get("/tenancy/audit", headers=headers)
    actions = [entry["action"] for entry in audit.json()["items"]]
    assert any("POST /agents" in action for action in actions)


def test_viewer_cannot_mutate_and_member_cannot_admin(client):
    viewer = _tenant("org_acme", "viewer", "user_view1")
    resp = client.post("/repos/acme/x/pulls/1/review", headers=viewer, json={})
    assert resp.status_code == 403

    member = _tenant("org_acme", "member", "user_mem1")
    resp = client.put("/config/settings", headers=member, json={"values": {"LLM_MODEL": "x/y"}})
    assert resp.status_code == 403


def test_restricted_tenant_repo_and_org_scope_guards(client):
    a = _tenant("org_a", "admin", "user_a")
    # No agents yet: every repo/org-scoped read is denied, even for an admin.
    assert client.get("/repos/acme/x/memory", headers=a).status_code == 403
    assert client.get("/orgs/acme/memory", headers=a).status_code == 403
    assert client.get("/analytics?repo=acme/x", headers=a).status_code == 403

    created = client.post("/agents", headers=a, json={"name": "A agent", "target_repos": ["acme/x"]})
    assert created.status_code == 200, created.text

    assert client.get("/repos/acme/x/memory", headers=a).status_code == 200
    # Org memory follows the GitHub orgs that own the tenant's enabled repos.
    assert client.get("/orgs/acme/memory", headers=a).status_code == 200
    assert client.get("/orgs/otherorg/memory", headers=a).status_code == 403
    analytics = client.get("/analytics?repo=acme/x", headers=a)
    assert analytics.status_code == 200 and analytics.json()["history"] == []
    assert client.get("/analytics?repo=other/y", headers=a).status_code == 403


def test_restricted_tenant_agent_targets_must_be_explicit(client):
    a = _tenant("org_a", "admin", "user_a")
    wildcard = client.post("/agents", headers=a, json={"name": "Wild", "target_repos": ["*"]})
    assert wildcard.status_code == 422
    empty = client.post("/agents", headers=a, json={"name": "Empty", "target_repos": []})
    assert empty.status_code == 422
    malformed = client.post("/agents", headers=a, json={"name": "Bad", "target_repos": ["not-a-repo"]})
    assert malformed.status_code == 422
    # Legacy single-operator flow is unaffected by these restrictions.
    legacy = client.post("/agents", headers=_auth(), json={"name": "Legacy", "target_repos": ["*"]})
    assert legacy.status_code == 200, legacy.text


def test_agent_isolation_between_tenants(client):
    a = _tenant("org_a", "admin", "user_a")
    b = _tenant("org_b", "admin", "user_b")
    created = client.post("/agents", headers=a, json={"name": "A only", "target_repos": ["acme/x"]})
    assert created.status_code == 200, created.text
    agent_id = created.json()["id"]

    b_list = client.get("/agents", headers=b)
    assert b_list.status_code == 200
    assert agent_id not in {agent["id"] for agent in b_list.json()}

    assert client.get(f"/agents/{agent_id}", headers=b).status_code == 404
    assert client.get(f"/agents/{agent_id}", headers=a).status_code == 200

    # Legacy single-operator view still sees every agent.
    legacy_list = client.get("/agents", headers=_auth())
    assert agent_id in {agent["id"] for agent in legacy_list.json()}


@pytest.mark.anyio
@pytest.mark.parametrize("fails", [False, True])
async def test_manual_review_preserves_stored_stages(monkeypatch, fails):
    saved_pipeline = {"stages": [{"id": "walkthrough", "status": "done"}]}
    final_pipeline = {"stages": [*saved_pipeline["stages"], {"id": "readiness", "status": "degraded"}]}

    async def fake_run(self, cfg, pr_context):
        key = f"run:{pr_context['run_id']}"
        record = await store.arget_json(key)
        await store.arset_json(key, {**record, "pipeline": saved_pipeline, "logs": ["stage saved"]})
        if fails:
            raise RuntimeError("provider error")
        return {"status": "completed", "pipeline": final_pipeline}

    monkeypatch.setattr(main.ReviewOnlyProvider, "run", fake_run)
    await main._run_manual_review_for_pr("acme/x", 7, agent_cfg={"id": "manual"}, run_id="rev-manual")
    record = await store.arget_json("run:rev-manual")
    assert record["status"] == ("failed" if fails else "completed")
    assert record["pipeline"] == (saved_pipeline if fails else final_pipeline)
    assert record["logs"][0] == "stage saved"


def test_pr_detail_walkthrough_and_tenant_repo_gate(client):
    store.rset_json(
        "run:rev-seed1",
        {
            "run_id": "rev-seed1",
            "tenant_id": "org_a",
            "repo": "acme/x",
            "pr_number": 7,
            "status": "completed",
            "created_at": "2026-01-01T00:00:00+00:00",
            "walkthrough": {
                "summary": "Adds the thing.",
                "effort": 3,
                "file_table": [{"file": "a.py", "change_summary": "new module"}],
                "sequence_diagram": "sequenceDiagram\n A->>B: hi",
            },
        },
    )
    store.rset_json("run:design-seed", {
        "run_id": "design-seed", "agent_kind": "design", "tenant_id": "org_a",
        "repo": "acme/x", "pr_number": 7, "status": "completed", "created_at": "2026-01-02T00:00:00+00:00",
    })
    a = _tenant("org_a", "admin", "user_a")
    # Deny-by-default: a tenant with no agents has enabled nothing yet.
    assert client.get("/repos/acme/x/pulls/7/detail", headers=a).status_code == 403
    created_a = client.post("/agents", headers=a, json={"name": "A agent", "target_repos": ["acme/x"]})
    assert created_a.status_code == 200, created_a.text
    detail = client.get("/repos/acme/x/pulls/7/detail", headers=a)
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["walkthrough"]["summary"] == "Adds the thing."
    assert body["latest_code_review_run"]["run_id"] == "rev-seed1"
    assert body["latest_design_run"]["run_id"] == "design-seed"
    assert body["readiness"]["findings"] == []

    # Tenant B enabled a different repo only: acme/x is not theirs.
    b = _tenant("org_b", "admin", "user_b")
    created = client.post("/agents", headers=b, json={"name": "B agent", "target_repos": ["other/y"]})
    assert created.status_code == 200, created.text
    denied = client.get("/repos/acme/x/pulls/7/detail", headers=b)
    assert denied.status_code == 403

    # Legacy view is unrestricted.
    legacy = client.get("/repos/acme/x/pulls/7/detail", headers=_auth())
    assert legacy.status_code == 200
