"""Phase-0 hardening: ``agent.enabled`` write path, bot-ingestion separation,
thread-unresolve bot guard, and tenant-scoped installation sync.

Bot comments/reviews must be *collected* (PR activity recorded, delivery
deduped) without triggering privileged actions (chat mentions, /review runs).
``events.route`` preserves the historical ``skipped == "bot"`` response shape
asserted by test_events.py while recording activity (comment handlers use
``dirty=False``, so that test's ``not is_dirty`` assertion still holds).
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

import datamodel as dm
import decision_flow
import events
import main
import review as review_mod
import store

REPO = "o/r"
SHA = "c" * 40
TOKEN = "test-token-phase0-hardening"  # nosec B105 - fake test credential, not a real secret


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.delenv("BACKEND_API_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    monkeypatch.setattr(main, "GITHUB_WEBHOOK_SECRET", "")
    # _get_api_token falls back to the import-time cached token; delenv alone
    # would leave auth enabled if BACKEND_API_TOKEN was set at import.
    monkeypatch.setattr(main, "BACKEND_API_TOKEN", "")
    return TestClient(main.app)


@pytest.fixture()
def authed_client(monkeypatch):
    monkeypatch.setenv("BACKEND_API_TOKEN", TOKEN)
    monkeypatch.setattr(main, "BACKEND_API_TOKEN", "")
    return TestClient(main.app)


def _auth(**tenant_headers: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {TOKEN}"}
    headers.update(tenant_headers)
    return headers


def _tenant(tenant: str, role: str, user: str) -> dict[str, str]:
    return _auth(**{
        "X-PR-Agent-Tenant": tenant,
        "X-PR-Agent-Role": role,
        "X-PR-Agent-User": user,
    })


def send(client, event, payload, delivery=None):
    headers = {"X-GitHub-Event": event}
    if delivery:
        headers["X-GitHub-Delivery"] = delivery
    return client.post("/webhooks/github", json=payload, headers=headers)


# ---------------------------------------------------------------------------
# 1. agent.enabled write path
# ---------------------------------------------------------------------------

def test_enabled_defaults_true_and_legacy_false_preserved_in_v2_fill(client):
    assert main._agent_v2({})["enabled"] is True  # nosec B101
    assert main._agent_v2({"id": "x"})["enabled"] is True  # nosec B101
    assert main._agent_v2({"id": "x", "enabled": False})["enabled"] is False  # nosec B101


def test_create_with_enabled_false_persists_and_roundtrips(client):
    resp = client.post("/agents", json={"name": "Off", "target_repos": [REPO], "enabled": False})
    assert resp.status_code == 200, resp.text  # nosec B101
    body = resp.json()
    assert body["enabled"] is False  # nosec B101
    assert store.rget_json(f"agent:{body['id']}")["enabled"] is False  # nosec B101
    got = client.get(f"/agents/{body['id']}")
    assert got.status_code == 200 and got.json()["enabled"] is False  # nosec B101
    # Default (omitted) stays enabled.
    defaulted = client.post("/agents", json={"name": "On", "target_repos": [REPO]}).json()
    assert defaulted["enabled"] is True  # nosec B101


def test_v1_put_preserves_stored_enabled_false_and_explicit_values_win(client):
    created = client.post("/agents", json={"name": "Rev", "target_repos": [REPO], "enabled": False}).json()
    v1 = {k: created[k] for k in ("name", "system_prompt", "target_repos", "trigger", "trigger_label", "runtime_mode")}
    v1["name"] = "Renamed"
    updated = client.put(f"/agents/{created['id']}", json=v1)
    assert updated.status_code == 200, updated.text  # nosec B101
    assert updated.json()["enabled"] is False  # nosec B101
    assert store.rget_json(f"agent:{created['id']}")["enabled"] is False  # nosec B101
    # Explicit false/true still wins over the preserved value.
    assert client.put(f"/agents/{created['id']}", json={**v1, "enabled": True}).json()["enabled"] is True  # nosec B101
    assert client.put(f"/agents/{created['id']}", json={**v1, "enabled": False}).json()["enabled"] is False  # nosec B101
    # A legacy stored agent (no enabled key in the payload sent by a v1 client,
    # enabled:false in store) is not silently re-enabled by the PUT.
    store.rset_json("agent:legacy-off", {"id": "legacy-off", "name": "Legacy", "enabled": False,
                                         "trigger": "on_commit", "runtime_mode": "review_only", "target_repos": [REPO]})
    legacy_put = client.put("/agents/legacy-off", json={"name": "Legacy2", "target_repos": [REPO]})
    assert legacy_put.status_code == 200, legacy_put.text  # nosec B101
    assert legacy_put.json()["enabled"] is False  # nosec B101


def test_agent_matches_rejects_disabled_agent(client):
    base = {"target_repos": [REPO], "trigger": "on_commit"}
    assert main._agent_matches({**base, "enabled": False}, REPO, "opened", None) is False  # nosec B101
    assert main._agent_matches({**base, "enabled": True}, REPO, "opened", None) is True  # nosec B101
    assert main._agent_matches(base, REPO, "opened", None) is True  # nosec B101


def test_dispatch_skips_agent_disabled_at_dispatch_time(monkeypatch):
    dispatched = []

    async def fake_dispatch(agents, pr, meta):
        dispatched.extend(a["id"] for a in agents)
        return [f"run-{a['id']}" for a in agents]

    monkeypatch.setattr(decision_flow, "_dispatch_agents", fake_dispatch)
    store.rset_json("agent:off", {"id": "off", "enabled": False, "target_repos": [REPO]})
    store.rset_json("agent:on", {"id": "on", "enabled": True, "target_repos": [REPO]})

    _c1, rec_off = store.eval_register(REPO, 7, SHA, {"state": "dispatching", "agent_ids": ["off"], "pr": {"repo": REPO}})
    run_ids = asyncio.run(decision_flow._dispatch(rec_off["id"], lambda a: "review_only", None))
    assert run_ids == [] and dispatched == []  # nosec B101

    _c2, rec_on = store.eval_register(REPO, 8, SHA, {"state": "dispatching", "agent_ids": ["on"], "pr": {"repo": REPO}})
    run_ids = asyncio.run(decision_flow._dispatch(rec_on["id"], lambda a: "review_only", None))
    assert dispatched == ["on"] and len(run_ids) == 1  # nosec B101


# ---------------------------------------------------------------------------
# 2. Bot ingestion: collected, never privileged
# ---------------------------------------------------------------------------

def test_bot_review_is_collected_but_not_privileged(client):
    payload = {
        "action": "submitted",
        "pull_request": {"number": 7, "title": "t", "head": {"sha": SHA, "ref": "feat"}},
        "review": {"id": 11, "state": "COMMENTED", "author_association": "NONE",
                   "user": {"login": "ext-reviewer[bot]", "type": "Bot"}},
        "repository": {"full_name": REPO},
        "sender": {"login": "ext-reviewer[bot]", "type": "Bot"},
    }
    body = send(client, "pull_request_review", payload, "bot-rev-1").json()
    assert body["skipped"] == "bot" and body["bot_collected"] is True and body["recorded"] == 1  # nosec B101
    assert "runs" not in body and "chat_queued" not in body  # nosec B101
    kinds = [(a["kind"], a.get("author")) for a in events.pr_activity(REPO, 7)]
    assert ("review", "ext-reviewer[bot]") in kinds  # nosec B101
    # Redelivery of the same bot delivery is deduped, not re-recorded.
    again = send(client, "pull_request_review", payload, "bot-rev-1").json()
    assert again.get("duplicate") is True  # nosec B101
    assert len(events.pr_activity(REPO, 7)) == 1  # nosec B101


def test_bot_issue_comment_collected_without_dirty_or_trigger(client):
    store.rset_json("agent:rev", {"id": "rev", "enabled": True, "chat_enabled": True, "target_repos": [REPO]})
    payload = {
        "action": "created",
        "repository": {"full_name": REPO},
        "sender": {"login": "ext[bot]", "type": "Bot"},
        "issue": {"number": 9, "title": "t", "pull_request": {}},
        "comment": {"id": 42, "body": "@pr-agent /review please run", "author_association": "OWNER",
                    "user": {"login": "ext[bot]", "type": "Bot"}},
    }
    body = send(client, "issue_comment", payload, "bot-comment-1").json()
    # Historical shape preserved (test_events.py: skipped == "bot"), activity
    # collected, mentions stripped so no chat/review trigger can fire.
    assert body["skipped"] == "bot" and body["bot_collected"] is True  # nosec B101
    assert body.get("mentions_agent") is False  # nosec B101
    assert "runs" not in body and "chat_queued" not in body  # nosec B101
    act = events.pr_activity(REPO, 9)
    assert len(act) == 1 and act[0]["kind"] == "comment" and act[0]["mentions_agent"] is True  # nosec B101
    assert not events.is_dirty(REPO, 9)  # comments alone do not change readiness  # nosec B101


def test_bot_thread_unresolved_does_not_reopen_resolved_finding():
    fp = dm.finding_fingerprint("a.py", "snippet", "security", "SQLi")
    review_mod.save_pr_findings(REPO, 42, [{
        "fingerprint": fp, "file": "a.py", "start_line": 1, "end_line": 1,
        "severity": "major", "category": "security", "title": "SQLi",
        "comment_id": 9123, "state": "resolved",
    }])
    assert store.rget_json(dm.finding_key(REPO, 42, fp))["state"] == "resolved"  # nosec B101

    def thread_payload(sender):
        return {
            "action": "unresolved",
            "pull_request": {"number": 42},
            "thread": {"node_id": "T1", "comments": [{"id": 9123, "path": "a.py"}]},
            "repository": {"full_name": REPO},
            "sender": sender,
        }

    bot_out = asyncio.run(events.route(
        "pull_request_review_thread",
        thread_payload({"login": "ext[bot]", "type": "Bot"}),
        "bot-unres-1",
    ))
    assert "finding_updated" not in bot_out  # nosec B101
    assert store.rget_json(dm.finding_key(REPO, 42, fp))["state"] == "resolved"  # nosec B101
    assert any(a["kind"] == "thread" and a["action"] == "unresolved" for a in events.pr_activity(REPO, 42))  # nosec B101

    # Control: a human unresolved still reopens the finding.
    human_out = asyncio.run(events.route(
        "pull_request_review_thread",
        thread_payload({"login": "alice", "type": "User"}),
        "human-unres-1",
    ))
    assert human_out.get("finding_updated") == {"fingerprint": fp, "state": "open"}  # nosec B101


# ---------------------------------------------------------------------------
# 3/4. Tenant isolation + tenant-scoped installation sync
# ---------------------------------------------------------------------------

def test_cross_tenant_agent_not_visible_or_mutable(authed_client):
    a = _tenant("org_a", "admin", "user_a")
    b = _tenant("org_b", "admin", "user_b")
    created = authed_client.post("/agents", headers=a, json={"name": "A only", "target_repos": [REPO], "enabled": False})
    assert created.status_code == 200, created.text  # nosec B101
    agent_id = created.json()["id"]
    assert created.json()["tenant_id"] == "org_a" and created.json()["enabled"] is False  # nosec B101

    assert agent_id not in {x["id"] for x in authed_client.get("/agents", headers=b).json()}  # nosec B101
    assert authed_client.get(f"/agents/{agent_id}", headers=b).status_code == 404  # nosec B101
    assert authed_client.put(f"/agents/{agent_id}", headers=b, json={"name": "Hijack", "enabled": True}).status_code == 404  # nosec B101
    assert authed_client.delete(f"/agents/{agent_id}", headers=b).status_code == 404  # nosec B101

    stored = store.rget_json(f"agent:{agent_id}")
    assert stored["tenant_id"] == "org_a" and stored["enabled"] is False and stored["name"] == "A only"  # nosec B101
    mine = authed_client.get(f"/agents/{agent_id}", headers=a)
    assert mine.status_code == 200 and mine.json()["enabled"] is False  # nosec B101


def test_installation_sync_scoped_to_tenant(authed_client):
    store.rset_json("agent:a-rev", {"id": "a-rev", "tenant_id": "org_a", "agent_kind": "code",
                                    "target_repos": ["a/x"], "enabled": True})
    store.rset_json("agent:b-rev", {"id": "b-rev", "tenant_id": "org_b", "agent_kind": "code",
                                    "target_repos": ["b/x"], "enabled": True})
    # Tenant-scoped sync only considers repos already in tenant A's targets:
    # tenant B's repo (and any not-yet-targeted repo) must not be attached
    # to tenant A's reviewer, and no default reviewer is created for A.
    result = events.sync_installed_repos_to_agents(added=["a/x", "b/x", "a/y"], tenant_id="org_a")
    assert result["agent_created"] is False and result["newly_enabled"] == []  # nosec B101
    assert store.rget_json("agent:a-rev")["target_repos"] == ["a/x"]  # nosec B101
    # Tenant B's reviewer is untouched (not reviewers[0] across all tenants).
    assert store.rget_json("agent:b-rev")["target_repos"] == ["b/x"]  # nosec B101

    a = _tenant("org_a", "admin", "user_a")
    b = _tenant("org_b", "admin", "user_b")
    assert any(x["id"] == "a-rev" for x in authed_client.get("/agents", headers=a).json())  # nosec B101
    assert not any(x["id"] == "a-rev" for x in authed_client.get("/agents", headers=b).json())  # nosec B101


def test_tenant_sync_with_no_tenant_agents_adds_nothing():
    import hashlib

    result = events.sync_installed_repos_to_agents(added=["c/x"], tenant_id="org_c")
    assert result["agent_created"] is False and result["newly_enabled"] == []  # nosec B101
    hashed = "default-reviewer-" + hashlib.sha256(b"org_c").hexdigest()[:12]
    assert store.rget_json(f"agent:{hashed}") is None  # nosec B101
    assert not store.rkeys("agent:*")  # nosec B101


def test_tenant_default_reviewer_id_uses_hash_suffix_without_collision():
    import hashlib

    ids = {}
    for tenant, repo, design_id in (("org_a", "a/x", "design-a"), (".org_a", "dot/x", "design-dot")):
        store.rset_json(
            f"agent:{design_id}",
            {"id": design_id, "tenant_id": tenant, "agent_kind": "design",
             "target_repos": [repo], "enabled": True},
        )
        result = events.sync_installed_repos_to_agents(added=[repo], tenant_id=tenant)
        expected = "default-reviewer-" + hashlib.sha256(tenant.encode()).hexdigest()[:12]
        ids[tenant] = expected
        assert result["agent_created"] is True  # nosec B101
        created = store.rget_json(f"agent:{expected}")
        assert created is not None and created["tenant_id"] == tenant  # nosec B101
        assert created["target_repos"] == [repo]  # nosec B101
    assert ids["org_a"] != ids[".org_a"]  # nosec B101


def test_default_tenant_sync_still_attaches_installed_repos():
    result = events.sync_installed_repos_to_agents(added=["d/x"])
    assert result["agent_created"] is True and result["newly_enabled"] == ["d/x"]  # nosec B101
    created = store.rget_json("agent:default-reviewer")
    assert created is not None and created["target_repos"] == ["d/x"]  # nosec B101
