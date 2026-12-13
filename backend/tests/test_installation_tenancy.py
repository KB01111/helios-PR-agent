"""Authoritative installation-to-tenant mapping, multi-tenant isolation, token eviction,
webhook lifecycle handlers, revocation, and legacy migration tests (Helios Section 10)."""
from __future__ import annotations

import asyncio
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import datamodel as dm
import events
import github_app
import store
import tenancy
from tenancy import TenantContext


@pytest.fixture(scope="module")
def keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return pem, key.public_key()


@pytest.fixture()
def app_env(monkeypatch, keypair):
    pem, _pub = keypair
    monkeypatch.setenv("GITHUB_APP_ID", "4321")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", pem.replace("\n", "\\n"))
    monkeypatch.setenv("GITHUB_APP_SLUG", "helios-bot")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


class FakeResp:
    def __init__(self, status, data):
        self.status_code = status
        self._data = data

    def json(self):
        return self._data


class FakeClient:
    def __init__(self, routes, calls):
        self.routes, self.calls = routes, calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aclose(self):
        return None

    async def _do(self, method, url, headers=None, **_):
        self.calls.append((method, url, headers or {}))
        return self.routes[(method, url)]

    async def get(self, url, headers=None, **kw):
        return await self._do("GET", url, headers, **kw)

    async def post(self, url, headers=None, **kw):
        return await self._do("POST", url, headers, **kw)


def install_fake(monkeypatch, routes):
    calls = []
    monkeypatch.setattr(github_app.httpx, "AsyncClient", lambda *a, **k: FakeClient(routes, calls))
    return calls


# ---------------------------------------------------------------------------
# 1. Authoritative InstallationRecord persistence & lookup
# ---------------------------------------------------------------------------


def test_bind_get_list_installation_and_redis_keys():
    rec = tenancy.bind_installation(
        101,
        "org_alpha",
        account_login="AcmeCorp",
        account_type="Organization",
        permissions={"pull_requests": "write", "checks": "write"},
        repos=["AcmeCorp/API", "AcmeCorp/Web"],
        repo_ids={"AcmeCorp/API": 9001, "AcmeCorp/Web": 9002},
    )
    assert rec.installation_id == 101
    assert rec.tenant_id == "org_alpha"
    assert rec.status == "active"
    assert rec.account_login == "AcmeCorp"
    assert rec.account_type == "Organization"
    assert rec.permissions == {"pull_requests": "write", "checks": "write"}
    assert rec.repositories == ["acmecorp/api", "acmecorp/web"]
    assert rec.repo_ids == {"acmecorp/api": 9001, "acmecorp/web": 9002}
    assert rec.revoked_at is None

    # Verify Redis key layout
    assert store.rget_json("ghinstrec:101")["tenant_id"] == "org_alpha"
    assert store.rget_json("ghinst-tenant:org_alpha") == [101]
    assert store.rget_json("ghrepo-tenant:acmecorp/api") == {
        "installation_id": 101,
        "tenant_id": "org_alpha",
        "repo_id": 9001,
    }
    assert store.rget_json("ghrepo-id:9001") == {
        "repo": "acmecorp/api",
        "installation_id": 101,
        "tenant_id": "org_alpha",
    }

    fetched = tenancy.get_installation(101)
    assert fetched is not None and fetched.created_at == rec.created_at
    assert [r.installation_id for r in tenancy.list_tenant_installations("org_alpha")] == [101]
    assert tenancy.list_tenant_repos("org_alpha") == {"acmecorp/api", "acmecorp/web"}


def test_bind_installation_validation_and_rebind_moves_index():
    with pytest.raises(ValueError):
        tenancy.bind_installation(0, "org_a")
    with pytest.raises(ValueError):
        tenancy.bind_installation(10, "../evil")

    first = tenancy.bind_installation(201, "org_a", repos=["a/r1"])
    with pytest.raises(PermissionError):
        tenancy.bind_installation(201, "org_b", repos=["a/r1"])
    second = tenancy.bind_installation(201, "org_b", repos=["a/r1"], allow_reassign=True)
    assert second.created_at == first.created_at
    assert tenancy.list_tenant_installations("org_a") == []
    assert [r.installation_id for r in tenancy.list_tenant_installations("org_b")] == [201]
    assert tenancy.resolve_tenant_for_repo("a/r1") == "org_b"


# ---------------------------------------------------------------------------
# 2. Tenant resolution (fail-closed, never trusts external tenant_id)
# ---------------------------------------------------------------------------


def test_resolve_tenant_for_installation_fail_closed_and_legacy_fallback():
    # Unbound installation fails closed by default
    assert tenancy.resolve_tenant_for_installation(999) is None
    assert tenancy.resolve_tenant_for_installation(None) is None
    assert tenancy.resolve_tenant_for_installation(999, allow_legacy_fallback=True) == "default"
    assert tenancy.resolve_tenant_for_installation(None, allow_legacy_fallback=True) == "default"

    tenancy.bind_installation(301, "org_alpha", repos=["alpha/app"])
    assert tenancy.resolve_tenant_for_installation(301) == "org_alpha"

    # Suspended/deleted NEVER fall back to default, even with allow_legacy_fallback=True
    tenancy.set_installation_status(301, "suspended")
    assert tenancy.resolve_tenant_for_installation(301) is None
    assert tenancy.resolve_tenant_for_installation(301, allow_legacy_fallback=True) is None

    tenancy.set_installation_status(301, "active")
    assert tenancy.resolve_tenant_for_installation(301) == "org_alpha"

    tenancy.set_installation_status(301, "deleted")
    assert tenancy.resolve_tenant_for_installation(301) is None
    assert tenancy.resolve_tenant_for_installation(301, allow_legacy_fallback=True) is None


def test_resolve_tenant_for_repo_by_name_id_and_conflict_rejection():
    tenancy.bind_installation(401, "org_a", repos=["org-a/svc"], repo_ids={"org-a/svc": 7001})
    tenancy.bind_installation(402, "org_b", repos=["org-b/svc"], repo_ids={"org-b/svc": 7002})

    assert tenancy.resolve_tenant_for_repo("ORG-A/SVC") == "org_a"
    assert tenancy.resolve_tenant_for_repo("org-a/svc", repo_id=7001) == "org_a"
    assert tenancy.resolve_tenant_for_repo("org-a/svc", repo_id=7001, installation_id=401) == "org_a"

    # Cross-tenant installation spoofing fails closed
    assert tenancy.resolve_tenant_for_repo("org-a/svc", installation_id=402) is None
    assert tenancy.resolve_tenant_for_repo("org-a/svc", repo_id=7001, installation_id=402) is None
    # Unknown repo not in installation's repo list fails closed
    assert tenancy.resolve_tenant_for_repo("org-a/unknown", installation_id=401) is None
    # Unbound repo fails closed
    assert tenancy.resolve_tenant_for_repo("other/repo") is None


# ---------------------------------------------------------------------------
# 3. Cross-tenant isolation in repo_allowed, installation_allowed, tenant_can_claim_repo
# ---------------------------------------------------------------------------


def test_cross_tenant_isolation_and_fail_closed_access():
    ctx_a = TenantContext(tenant_id="org_a", user_id="ua", role="admin", legacy=False)
    ctx_b = TenantContext(tenant_id="org_b", user_id="ub", role="admin", legacy=False)
    legacy_ctx = TenantContext(tenant_id="default", user_id="", role="admin", legacy=True)

    tenancy.bind_installation(501, "org_a", repos=["acme/secret"], repo_ids={"acme/secret": 8001})

    # Tenant A owns the active installation
    assert tenancy.installation_allowed(ctx_a, 501) is True
    assert tenancy.installation_allowed(ctx_b, 501) is False
    assert tenancy.installation_allowed(ctx_a, 9999) is False
    assert tenancy.installation_allowed(legacy_ctx, 501) is True

    assert tenancy.tenant_can_claim_repo(ctx_a, "acme/secret") is True
    assert tenancy.tenant_can_claim_repo(ctx_b, "acme/secret") is False
    assert tenancy.tenant_can_claim_repo(ctx_a, "unmapped/repo") is True
    assert tenancy.tenant_can_claim_repo(ctx_a, "unmapped/repo", require_installation=True) is False

    # Even if Tenant B has a spoofed/stale agent listing acme/secret, repo_allowed FAILS CLOSED
    spoofed_b_agents = [{"id": "b1", "tenant_id": "org_b", "target_repos": ["acme/secret"]}]
    assert tenancy.repo_allowed(ctx_b, "acme/secret", spoofed_b_agents) is False
    assert tenancy.repo_allowed(ctx_a, "acme/secret", []) is True

    # Suspending installation 501 immediately fails closed for Tenant A even with an agent
    a_agents = [{"id": "a1", "tenant_id": "org_a", "target_repos": ["acme/secret"]}]
    tenancy.set_installation_status(501, "suspended")
    assert tenancy.installation_allowed(ctx_a, 501) is False
    assert tenancy.tenant_can_claim_repo(ctx_a, "acme/secret") is False
    assert tenancy.repo_allowed(ctx_a, "acme/secret", a_agents) is False
    assert tenancy.list_tenant_repos("org_a") == set()

    # Unsuspending restores access
    tenancy.set_installation_status(501, "active")
    assert tenancy.repo_allowed(ctx_a, "acme/secret", a_agents) is True
    assert tenancy.list_tenant_repos("org_a") == {"acme/secret"}


# ---------------------------------------------------------------------------
# 4. Token eviction, tenant-scoped repo listing, and fail-closed token_for_repo
# ---------------------------------------------------------------------------


def test_evict_installation_token_single_and_all(monkeypatch, app_env):
    expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
    routes = {
        ("POST", "https://api.github.com/app/installations/601/access_tokens"): FakeResp(
            201, {"token": "ghs_601_a", "expires_at": expires}
        ),
        ("POST", "https://api.github.com/app/installations/602/access_tokens"): FakeResp(
            201, {"token": "ghs_602_a", "expires_at": expires}
        ),
    }
    calls = install_fake(monkeypatch, routes)

    assert asyncio.run(github_app.installation_token(601)) == "ghs_601_a"
    assert asyncio.run(github_app.installation_token(602)) == "ghs_602_a"
    assert len(calls) == 2

    # Evict single installation
    assert github_app.evict_installation_token(601) == 1
    assert github_app.evict_installation_token(601) == 0

    # 601 re-mints, 602 still served from cache
    assert asyncio.run(github_app.installation_token(601)) == "ghs_601_a"
    assert asyncio.run(github_app.installation_token(602)) == "ghs_602_a"
    assert len(calls) == 3

    # Evict all
    assert github_app.evict_installation_token(None) == 2
    assert github_app.evict_installation_token(None) == 0


def test_token_for_repo_enforces_tenant_status_and_never_falls_back_to_pat(monkeypatch, app_env):
    # Global operator PAT is present — MUST NEVER leak on security denials!
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_global_operator_secret")
    expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))

    tenancy.bind_installation(701, "org_a", repos=["org-a/repo"])
    github_app.remember_installation("org-a/repo", 701)

    routes = {
        ("POST", "https://api.github.com/app/installations/701/access_tokens"): FakeResp(
            201, {"token": "ghs_org_a", "expires_at": expires}
        ),
    }
    install_fake(monkeypatch, routes)

    # Matching tenant succeeds
    assert asyncio.run(github_app.token_for_repo("org-a/repo", tenant_id="org_a")) == ("ghs_org_a", "app")
    # Cross-tenant fails closed (NO PAT fallback)
    assert asyncio.run(github_app.token_for_repo("org-a/repo", tenant_id="org_b")) == ("", "none")

    # Suspending installation evicts cached token and fails closed (NO PAT fallback)
    tenancy.set_installation_status(701, "suspended")
    assert asyncio.run(github_app.token_for_repo("org-a/repo")) == ("", "none")
    assert asyncio.run(github_app.token_for_repo("org-a/repo", tenant_id="org_a")) == ("", "none")
    with pytest.raises(github_app.GitHubAppError):
        asyncio.run(github_app.installation_token(701))

    # Reactivating works again
    tenancy.set_installation_status(701, "active")
    assert asyncio.run(github_app.token_for_repo("org-a/repo", tenant_id="org_a")) == ("ghs_org_a", "app")

    # Revoking tenant evicts cached token and fails closed (NO PAT fallback)
    rev = tenancy.revoke_tenant("org_a", reason="billing_cancelled")
    assert rev["revoked"] is True and rev["installation_ids"] == [701]
    assert asyncio.run(github_app.token_for_repo("org-a/repo")) == ("", "none")
    assert asyncio.run(github_app.token_for_repo("org-a/repo", tenant_id="org_a")) == ("", "none")

    # Unbound installation with explicit non-default tenant fails closed (NO PAT fallback)
    github_app.remember_installation("unbound/repo", 799)
    assert asyncio.run(github_app.token_for_repo("unbound/repo", tenant_id="org_b")) == ("", "none")


def test_list_repositories_for_installations_scopes_discovery(monkeypatch, app_env):
    api = github_app.GITHUB_API
    routes = {
        ("GET", f"{api}/app/installations?per_page=100"): FakeResp(
            200,
            [
                {"id": 11, "account": {"login": "org-a"}},
                {"id": 22, "account": {"login": "org-b"}},
                {"id": 33, "account": {"login": "org-c-suspended"}, "suspended_at": "2026-01-01T00:00:00Z"},
            ],
        ),
        ("POST", f"{api}/app/installations/11/access_tokens"): FakeResp(
            201, {"token": "ghs_11", "expires_at": "2099-01-01T00:00:00Z"}
        ),
        ("GET", f"{api}/installation/repositories?per_page=100&page=1"): FakeResp(
            200,
            {
                "repositories": [
                    {"full_name": "org-a/one", "private": True, "default_branch": "main", "html_url": "https://github.com/org-a/one"}
                ]
            },
        ),
    }
    calls = install_fake(monkeypatch, routes)

    # Empty allowed set makes zero API calls and returns empty list
    empty = asyncio.run(github_app.list_repositories_for_installations(set()))
    assert empty["configured"] is True and empty["repositories"] == [] and empty["problems"] == []
    assert calls == []

    # Scoped to installation 11 only: does not mint token for 22 or leak 33's suspended status
    out = asyncio.run(github_app.list_repositories_for_installations({11}))
    assert [r["full_name"] for r in out["repositories"]] == ["org-a/one"]
    assert out["problems"] == []
    assert not any("/installations/22/" in url for _, url, _ in calls)


# ---------------------------------------------------------------------------
# 5. Webhook lifecycle handlers (installation, installation_repositories, repository)
# ---------------------------------------------------------------------------


def test_installation_webhooks_lifecycle_and_untrusted_body_ignored(monkeypatch, app_env):
    # Pre-seed agent & bound installation for org_a
    tenancy.bind_installation(
        801,
        "org_a",
        account_login="org-a",
        repos=["org-a/r1"],
        repo_ids={"org-a/r1": 1101},
    )
    store.rset_json(
        "agent:ag-a",
        {"id": "ag-a", "tenant_id": "org_a", "target_repos": ["org-a/r1"], "enabled": True},
    )
    # Seed cached token in memory
    expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
    install_fake(
        monkeypatch,
        {
            ("POST", "https://api.github.com/app/installations/801/access_tokens"): FakeResp(
                201, {"token": "ghs_801", "expires_at": expires}
            ),
        },
    )
    assert asyncio.run(github_app.installation_token(801)) == "ghs_801"

    # 1. created webhook with spoofed tenant_id in body MUST NOT rebind or trust body tenant_id
    spoofed_created = {
        "action": "created",
        "tenant_id": "org_attacker",
        "installation": {
            "id": 802,
            "account": {"login": "victim", "type": "Organization"},
            "permissions": {"pull_requests": "write"},
        },
        "repositories": [{"id": 1200, "full_name": "victim/repo"}],
    }
    asyncio.run(events.route("installation", spoofed_created, "del-inst-spoof"))
    assert tenancy.get_installation(802) is None
    assert tenancy.resolve_tenant_for_installation(802) is None

    # 2. new_permissions_accepted updates permissions on bound installation
    perms_evt = {
        "action": "new_permissions_accepted",
        "installation": {
            "id": 801,
            "permissions": {"pull_requests": "write", "checks": "write", "contents": "read"},
        },
        "repositories": [],
    }
    asyncio.run(events.route("installation", perms_evt, "del-inst-perms"))
    rec = tenancy.get_installation(801)
    assert rec is not None and rec.permissions["contents"] == "read"

    # 3. suspend updates status, evicts cached token, and forgets ghinst cache
    github_app.remember_installation("org-a/r1", 801)
    susp_out = asyncio.run(
        events.route("installation", {"action": "suspend", "installation": {"id": 801}, "repositories": []}, "del-inst-susp")
    )
    assert susp_out.get("tokens_evicted") == 1
    assert tenancy.get_installation(801).status == "suspended"
    assert tenancy.resolve_tenant_for_installation(801) is None
    assert github_app.cached_installation("org-a/r1") is None

    # 4. unsuspend restores active status and re-caches stored repos
    asyncio.run(
        events.route("installation", {"action": "unsuspend", "installation": {"id": 801}, "repositories": []}, "del-inst-unsusp")
    )
    assert tenancy.get_installation(801).status == "active"
    assert tenancy.resolve_tenant_for_installation(801) == "org_a"
    assert github_app.cached_installation("org-a/r1") == 801

    # 5. deleted marks installation deleted, evicts token, forgets repos, and detaches from agents
    asyncio.run(github_app.installation_token(801))  # re-populate cache
    del_out = asyncio.run(
        events.route("installation", {"action": "deleted", "installation": {"id": 801}, "repositories": []}, "del-inst-del")
    )
    assert del_out.get("tokens_evicted") == 1
    assert tenancy.get_installation(801).status == "deleted"
    assert tenancy.resolve_tenant_for_repo("org-a/r1") is None
    assert github_app.cached_installation("org-a/r1") is None
    assert store.rget_json("agent:ag-a")["target_repos"] == []


def test_installation_repositories_tracks_names_and_immutable_repo_ids():
    tenancy.bind_installation(810, "org_a", repos=["org-a/init"], repo_ids={"org-a/init": 2000})
    store.rset_json(
        "agent:ag-810",
        {"id": "ag-810", "tenant_id": "org_a", "target_repos": ["org-a/init"], "enabled": True},
    )

    # Add repo with immutable id
    add_payload = {
        "action": "added",
        "installation": {"id": 810},
        "repositories_added": [{"id": 2001, "full_name": "org-a/new-svc"}],
        "repositories_removed": [],
    }
    asyncio.run(events.route("installation_repositories", add_payload, "del-ir-1"))
    assert tenancy.resolve_tenant_for_repo("org-a/new-svc", repo_id=2001) == "org_a"
    assert tenancy.get_installation(810).repo_ids["org-a/new-svc"] == 2001
    assert github_app.cached_installation("org-a/new-svc") == 810

    # Remove initial repo -> orphaned & detached from agent
    rm_payload = {
        "action": "removed",
        "installation": {"id": 810},
        "repositories_added": [],
        "repositories_removed": [{"id": 2000, "full_name": "org-a/init"}],
    }
    asyncio.run(events.route("installation_repositories", rm_payload, "del-ir-2"))
    assert tenancy.resolve_tenant_for_repo("org-a/init") is None
    assert tenancy.resolve_tenant_for_repo("org-a/init", repo_id=2000) is None
    assert github_app.cached_installation("org-a/init") is None
    assert store.rget_json("agent:ag-810")["target_repos"] == []


def test_repository_rename_transfer_delete_archive_and_visibility(monkeypatch, app_env):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_should_never_leak")

    tenancy.bind_installation(
        901,
        "org_a",
        account_login="org-a",
        repos=["org-a/old-name"],
        repo_ids={"org-a/old-name": 5001},
    )
    tenancy.bind_installation(
        902,
        "org_b",
        account_login="org-b",
        repos=["org-b/existing"],
        repo_ids={"org-b/existing": 5002},
    )
    github_app.remember_installation("org-a/old-name", 901)
    store.rset_json(
        "agent:ag-ren",
        {"id": "ag-ren", "tenant_id": "org_a", "target_repos": ["org-a/old-name"], "enabled": True},
    )

    # 1. Rename within same org -> rebound to same active installation
    rename_payload = {
        "action": "renamed",
        "installation": {"id": 901},
        "repository": {"id": 5001, "full_name": "org-a/new-name", "name": "new-name"},
        "changes": {"repository": {"name": {"from": "old-name"}}},
    }
    res_ren = asyncio.run(events.route("repository", rename_payload, "del-repo-1", auth_source="app"))
    assert res_ren["transfer"]["rebound"] is True
    assert tenancy.resolve_tenant_for_repo("org-a/old-name") is None
    assert tenancy.resolve_tenant_for_repo("org-a/new-name", repo_id=5001) == "org_a"
    assert github_app.cached_installation("org-a/old-name") is None
    assert github_app.cached_installation("org-a/new-name") == 901

    # 2. Transfer to an UNBOUND external org (even if webhook still carries old installation.id 901!)
    transfer_unbound = {
        "action": "transferred",
        "installation": {"id": 901},
        "repository": {"id": 5001, "full_name": "outsider/new-name", "name": "new-name"},
        "changes": {"owner": {"from": {"organization": {"login": "org-a"}}}},
    }
    res_tx1 = asyncio.run(events.route("repository", transfer_unbound, "del-repo-2", auth_source="app"))
    assert res_tx1["transfer"]["rebound"] is False
    assert res_tx1["transfer"]["orphaned"] is True
    assert tenancy.resolve_tenant_for_repo("org-a/new-name") is None
    assert tenancy.resolve_tenant_for_repo("outsider/new-name") is None
    assert tenancy.resolve_tenant_for_repo("outsider/new-name", repo_id=5001) is None
    assert github_app.cached_installation("outsider/new-name") is None
    # Fails closed on token_for_repo (NO PAT fallback!)
    assert asyncio.run(github_app.token_for_repo("outsider/new-name")) == ("", "none")

    ctx_a = TenantContext(tenant_id="org_a", user_id="u", role="admin", legacy=False)
    assert tenancy.repo_allowed(ctx_a, "org-a/new-name", [{"target_repos": ["org-a/new-name"]}]) is False
    assert tenancy.repo_allowed(ctx_a, "outsider/new-name", [{"target_repos": ["outsider/new-name"]}]) is False

    # 3. Transfer to a BOUND active org_b installation -> cleanly rebound to org_b
    transfer_bound = {
        "action": "transferred",
        "installation": {"id": 902},
        "repository": {"id": 5001, "full_name": "org-b/new-name", "name": "new-name"},
        "changes": {"owner": {"from": {"organization": {"login": "outsider"}}}},
    }
    res_tx2 = asyncio.run(events.route("repository", transfer_bound, "del-repo-3", auth_source="app"))
    assert res_tx2["transfer"]["rebound"] is True
    assert res_tx2["transfer"]["new_tenant_id"] == "org_b"
    assert tenancy.resolve_tenant_for_repo("org-b/new-name", repo_id=5001) == "org_b"
    assert github_app.cached_installation("org-b/new-name") == 902

    # 4. Archived / privatized / publicized invalidate repo config cache
    store.rset_json(dm.repo_config_key("org-b/new-name"), {"cached": True})
    arch_out = asyncio.run(
        events.route("repository", {"action": "archived", "repository": {"id": 5001, "full_name": "org-b/new-name"}}, "del-repo-4")
    )
    assert arch_out["archived"] is True
    assert store.rget(dm.repo_config_key("org-b/new-name")) is None

    store.rset_json(dm.repo_config_key("org-b/new-name"), {"cached": True})
    priv_out = asyncio.run(
        events.route("repository", {"action": "privatized", "repository": {"id": 5001, "full_name": "org-b/new-name"}}, "del-repo-5")
    )
    assert priv_out["private"] is True
    assert store.rget(dm.repo_config_key("org-b/new-name")) is None

    pub_out = asyncio.run(
        events.route("repository", {"action": "publicized", "repository": {"id": 5001, "full_name": "org-b/new-name"}}, "del-repo-6")
    )
    assert pub_out["private"] is False

    # 5. Repository deleted detaches from installation, cache, and agents
    store.rset_json(
        "agent:ag-b",
        {"id": "ag-b", "tenant_id": "org_b", "target_repos": ["org-b/new-name", "org-b/existing"], "enabled": True},
    )
    del_out = asyncio.run(
        events.route(
            "repository",
            {"action": "deleted", "installation": {"id": 902}, "repository": {"id": 5001, "full_name": "org-b/new-name"}},
            "del-repo-7",
        )
    )
    assert del_out["removed"] is True
    assert tenancy.resolve_tenant_for_repo("org-b/new-name", repo_id=5001) is None
    assert github_app.cached_installation("org-b/new-name") is None
    assert store.rget_json("agent:ag-b")["target_repos"] == ["org-b/existing"]


# ---------------------------------------------------------------------------
# 6. Tenant revocation & cannot-reactivate invariant
# ---------------------------------------------------------------------------


def test_revoke_tenant_blocks_all_operations_and_unsuspend_cannot_revive():
    tenancy.bind_installation(950, "org_rev", repos=["rev/r1"])
    tenancy.bind_installation(951, "org_rev", repos=["rev/r2"])
    ctx = TenantContext(tenant_id="org_rev", user_id="u1", role="admin", legacy=False)

    res = tenancy.revoke_tenant("org_rev", reason="abuse")
    assert res["tenant_id"] == "org_rev"
    assert res["revoked"] is True
    assert sorted(res["installation_ids"]) == [950, 951]
    assert tenancy.is_tenant_revoked("org_rev") is True

    # Both installations are suspended
    assert tenancy.get_installation(950).status == "suspended"
    assert tenancy.get_installation(951).status == "suspended"

    # All access checks fail closed
    assert tenancy.resolve_tenant_for_installation(950) is None
    assert tenancy.resolve_tenant_for_repo("rev/r1") is None
    assert tenancy.installation_allowed(ctx, 950) is False
    assert tenancy.tenant_can_claim_repo(ctx, "rev/r1") is False
    assert tenancy.repo_allowed(ctx, "rev/r1", [{"tenant_id": "org_rev", "target_repos": ["rev/r1"]}]) is False
    assert tenancy.visible_agents(ctx, [{"id": "a", "tenant_id": "org_rev"}]) == []
    assert tenancy.owns_agent(ctx, {"id": "a", "tenant_id": "org_rev"}) is False

    # Cannot bind new installation or reactivate existing one while revoked
    with pytest.raises(ValueError, match="revoked"):
        tenancy.bind_installation(952, "org_rev", repos=["rev/r3"])
    tenancy.set_installation_status(950, "active")
    assert tenancy.get_installation(950).status == "suspended"

    # Unsuspend webhook must not revive a revoked tenant's installation
    asyncio.run(
        events.route("installation", {"action": "unsuspend", "installation": {"id": 950}, "repositories": [{"full_name": "rev/r1"}]}, "del-rev-unsusp")
    )
    assert tenancy.get_installation(950).status == "suspended"
    assert github_app.cached_installation("rev/r1") is None


# ---------------------------------------------------------------------------
# 7. Backward-compatible single-tenant migration
# ---------------------------------------------------------------------------


def test_migrate_legacy_to_tenant_preserves_other_tenants():
    # Seed legacy unstamped + default agents, plus another tenant's agent
    store.rset_json("agent:legacy-1", {"id": "legacy-1", "target_repos": ["myorg/r1"], "enabled": True})
    store.rset_json("agent:legacy-2", {"id": "legacy-2", "tenant_id": "default", "target_repos": ["myorg/r2"]})
    store.rset_json("agent:other-1", {"id": "other-1", "tenant_id": "org_other", "target_repos": ["other/r1"]})

    # Seed unbound legacy ghinst cache entries and another tenant's bound installation
    github_app.remember_installation("myorg/r1", 1001)
    github_app.remember_installation("myorg/r2", 1001)
    tenancy.bind_installation(1002, "org_other", repos=["other/r1"])
    github_app.remember_installation("other/r1", 1002)

    # Seed a default-bound installation record too
    tenancy.bind_installation(1003, "default", account_login="myorg-extra", repos=["myorg/r3"])

    with pytest.raises(ValueError):
        tenancy.migrate_legacy_to_tenant("default")
    with pytest.raises(ValueError):
        tenancy.migrate_legacy_to_tenant("../bad")

    out = tenancy.migrate_legacy_to_tenant("org_migrated")
    assert out["tenant_id"] == "org_migrated"
    assert set(out["migrated_agents"]) == {"legacy-1", "legacy-2"}
    assert set(out["migrated_installations"]) == {1001, 1003}
    assert set(out["migrated_repos"]) == {"myorg/r1", "myorg/r2", "myorg/r3"}

    # Legacy agents now belong to org_migrated; other tenant untouched
    assert store.rget_json("agent:legacy-1")["tenant_id"] == "org_migrated"
    assert store.rget_json("agent:legacy-2")["tenant_id"] == "org_migrated"
    assert store.rget_json("agent:other-1")["tenant_id"] == "org_other"

    # Unbound & default installations adopted; org_other installation untouched
    assert tenancy.resolve_tenant_for_installation(1001) == "org_migrated"
    assert tenancy.resolve_tenant_for_installation(1003) == "org_migrated"
    assert tenancy.resolve_tenant_for_installation(1002) == "org_other"
    assert tenancy.list_tenant_repos("org_migrated") == {"myorg/r1", "myorg/r2", "myorg/r3"}
    assert tenancy.list_tenant_repos("org_other") == {"other/r1"}
