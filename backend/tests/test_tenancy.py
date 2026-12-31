"""Multi-tenancy primitives: roles, headers, permission matrix, store records."""
import pytest

import tenancy
from tenancy import TenantContext


# ---------------------------------------------------------------------------
# normalize_role
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("admin", "admin"),
    ("org:admin", "admin"),
    ("ADMIN", "admin"),
    ("viewer", "viewer"),
    ("guest", "viewer"),
    ("read-only", "viewer"),
    ("reader", "viewer"),
    ("member", "member"),
    ("org:member", "member"),
    # Exact matching only: substrings and unknown custom roles fail closed.
    ("org:billing_admin", "viewer"),
    ("org:non_admin", "viewer"),
    ("org:editor", "viewer"),
    ("Org Admin", "viewer"),
    ("owner", "viewer"),
    ("", "member"),
    (None, "member"),
])
def test_normalize_role(raw, expected):
    assert tenancy.normalize_role(raw) == expected


# ---------------------------------------------------------------------------
# context_from_headers
# ---------------------------------------------------------------------------

def test_context_absent_headers_is_legacy_default():
    ctx = tenancy.context_from_headers({})
    assert ctx.tenant_id == "default"
    assert ctx.legacy is True
    assert ctx.role == "member"
    assert ctx.user_id == ""


def test_context_none_headers_is_legacy_default():
    ctx = tenancy.context_from_headers(None)
    assert ctx.tenant_id == "default" and ctx.legacy is True


def test_context_full_headers():
    ctx = tenancy.context_from_headers({
        "X-PR-Agent-Tenant": "org_123",
        "X-PR-Agent-Role": "viewer",
        "X-PR-Agent-User": "user_9",
    })
    assert ctx.tenant_id == "org_123"
    assert ctx.legacy is False
    assert ctx.role == "viewer"
    assert ctx.user_id == "user_9"


def test_context_dashboard_user_fallback_and_case_insensitive():
    ctx = tenancy.context_from_headers({
        "x-pr-agent-tenant": "orgabc",
        "x-pr-agent-role": "ADMIN",
        "x-pr-agent-dashboard-user": "dash_user",
    })
    assert ctx.tenant_id == "orgabc"
    assert ctx.role == "admin"
    assert ctx.user_id == "dash_user"


@pytest.mark.parametrize("evil", ["../evil", "..", ".", "has space", "a/b", "x" * 81, "semi;colon"])
def test_context_sanitizes_bad_tenant(evil):
    ctx = tenancy.context_from_headers({"X-PR-Agent-Tenant": evil})
    assert ctx.tenant_id == "default"


def test_sanitize_tenant_id():
    assert tenancy.sanitize_tenant_id("org_1.2-3") == "org_1.2-3"
    assert tenancy.sanitize_tenant_id("../evil") == "default"
    assert tenancy.sanitize_tenant_id("") == "default"
    assert tenancy.sanitize_tenant_id(None) == "default"


# ---------------------------------------------------------------------------
# can_access matrix
# ---------------------------------------------------------------------------

def test_viewer_read_only():
    assert tenancy.can_access("viewer", "GET", "/agents") is True
    assert tenancy.can_access("viewer", "HEAD", "/agents/x") is True
    assert tenancy.can_access("viewer", "GET", "/repos/o/r/pulls/1/findings") is True
    assert tenancy.can_access("viewer", "POST", "/repos/o/r/pulls/1/review") is False
    assert tenancy.can_access("viewer", "POST", "/repos/o/r/pulls/1/findings/abc/state") is False
    assert tenancy.can_access("viewer", "PUT", "/config/settings") is False
    assert tenancy.can_access("viewer", "DELETE", "/agents/x") is False


def test_member_allowed_normal_work():
    assert tenancy.can_access("member", "GET", "/agents") is True
    assert tenancy.can_access("member", "POST", "/repos/o/r/pulls/1/review") is True
    assert tenancy.can_access("member", "POST", "/repos/o/r/pulls/1/findings/abc/state") is True
    assert tenancy.can_access("member", "POST", "/repos/o/r/memory") is True
    assert tenancy.can_access("member", "POST", "/repos/o/r/memory/recall") is True
    assert tenancy.can_access("member", "POST", "/repos/o/r/wiki/ask") is True
    assert tenancy.can_access("member", "GET", "/github-app/health") is True


def test_member_denied_admin_only():
    denied = [
        ("PUT", "/config/settings"),
        ("POST", "/config/test"),
        ("POST", "/github-app/webhook"),
        ("POST", "/github-app/auto-configure"),
        ("POST", "/agents"),
        ("PUT", "/agents/a1"),
        ("DELETE", "/agents/a1"),
        ("DELETE", "/repos/o/r/memory/m1"),
        ("DELETE", "/orgs/o/memory/m1"),
        ("POST", "/repos/o/r/memory/m1/approve"),
        ("POST", "/repos/o/r/memory/merge"),
        ("POST", "/repos/o/r/memory/decay"),
        ("DELETE", "/repos/o/r/wiki/index"),
        ("POST", "/runs/run1/approve"),
        ("POST", "/sandboxes/smoke-test"),
        ("POST", "/workflow/learning/p1/approve"),
        ("POST", "/workflow/learning/p1/rollback"),
        ("POST", "/tenancy/installations/bind"),
        ("POST", "/tenancy/migrate-legacy"),
    ]
    for method, path in denied:
        assert tenancy.can_access("member", method, path) is False, (method, path)


def test_admin_everything():
    allowed = [
        ("PUT", "/config/settings"),
        ("POST", "/config/test"),
        ("POST", "/github-app/webhook"),
        ("POST", "/agents"),
        ("PUT", "/agents/a1"),
        ("DELETE", "/agents/a1"),
        ("DELETE", "/repos/o/r/memory/m1"),
        ("POST", "/repos/o/r/memory/merge"),
        ("POST", "/runs/run1/approve"),
        ("POST", "/repos/o/r/pulls/1/review"),
    ]
    for method, path in allowed:
        assert tenancy.can_access("admin", method, path) is True, (method, path)


def test_can_access_normalizes_inputs():
    assert tenancy.can_access("Admin", "post", "/agents") is True
    assert tenancy.can_access("viewer", "get", "/agents?x=1") is True
    assert tenancy.can_access("", "POST", "/config/test") is False  # empty -> member
    assert tenancy.can_access("member", "PUT", "/config/settings/") is False


# ---------------------------------------------------------------------------
# Tenant registry / membership / audit (in-memory store via conftest)
# ---------------------------------------------------------------------------

def test_tenant_registry_roundtrip_and_created_at_preserved():
    rec = tenancy.ensure_tenant("org_reg_1", name="Acme")
    assert rec["id"] == "org_reg_1"
    assert rec["name"] == "Acme"
    assert rec["created_at"]
    again = tenancy.ensure_tenant("org_reg_1", name="Renamed")
    assert again["created_at"] == rec["created_at"]
    got = tenancy.get_tenant("org_reg_1")
    assert got["id"] == "org_reg_1" and got["created_at"] == rec["created_at"]
    assert tenancy.get_tenant("org_missing_xyz") is None


def test_tenant_registry_default():
    rec = tenancy.ensure_tenant("default")
    assert rec["id"] == "default"
    assert tenancy.get_tenant("default")["id"] == "default"


def test_member_upsert_and_list():
    tenancy.upsert_member("org_mem_1", "user_a", "admin")
    tenancy.upsert_member("org_mem_1", "user_b", "viewer")
    tenancy.upsert_member("org_mem_1", "user_a", "member")  # overwrite role
    tenancy.upsert_member("org_other", "user_z", "member")
    members = tenancy.list_members("org_mem_1")
    by_user = {m["user_id"]: m for m in members}
    assert set(by_user) == {"user_a", "user_b"}
    assert by_user["user_a"]["role"] == "member"
    assert by_user["user_a"]["tenant_id"] == "org_mem_1"
    assert by_user["user_a"]["updated_at"]
    assert by_user["user_b"]["role"] == "viewer"


def test_audit_roundtrip_newest_first():
    ctx = TenantContext(tenant_id="org_audit_1", user_id="u1", role="member", legacy=False)
    tenancy.record_audit(ctx, "agent.update", "agents/a1", {"x": 1})
    tenancy.record_audit(ctx, "agent.delete", "agents/a1")
    entries = tenancy.list_audit("org_audit_1")
    assert [e["action"] for e in entries] == ["agent.delete", "agent.update"]
    assert entries[0]["tenant_id"] == "org_audit_1"
    assert entries[0]["user_id"] == "u1"
    assert entries[0]["role"] == "member"
    assert entries[0]["ts"]
    assert entries[1]["detail"] == {"x": 1}
    limited = tenancy.list_audit("org_audit_1", limit=1)
    assert len(limited) == 1 and limited[0]["action"] == "agent.delete"
    assert tenancy.list_audit("org_audit_none") == []


# ---------------------------------------------------------------------------
# Agent scoping + repo allowance
# ---------------------------------------------------------------------------

LEGACY = TenantContext(tenant_id="default", user_id="", role="admin", legacy=True)
DEFAULT_CTX = TenantContext(tenant_id="default", user_id="u", role="member", legacy=False)
ORG_CTX = TenantContext(tenant_id="org_1", user_id="u", role="member", legacy=False)

AGENTS = [
    {"id": "mine", "tenant_id": "org_1", "target_repos": ["Org/Repo"]},
    {"id": "theirs", "tenant_id": "org_2", "target_repos": ["other/repo"]},
    {"id": "unstamped", "target_repos": ["legacy/repo"]},
    {"id": "defaulted", "tenant_id": "default", "target_repos": []},
]


def test_agent_tenant():
    assert tenancy.agent_tenant({"tenant_id": "org_1"}) == "org_1"
    assert tenancy.agent_tenant({}) == "default"
    assert tenancy.agent_tenant({"tenant_id": ""}) == "default"
    assert tenancy.agent_tenant({"tenant_id": None}) == "default"
    assert tenancy.agent_tenant(None) == "default"


def test_visible_agents_legacy_and_default_see_all():
    assert [a["id"] for a in tenancy.visible_agents(LEGACY, AGENTS)] == \
        ["mine", "theirs", "unstamped", "defaulted"]
    assert [a["id"] for a in tenancy.visible_agents(DEFAULT_CTX, AGENTS)] == \
        ["mine", "theirs", "unstamped", "defaulted"]


def test_visible_agents_org_sees_only_own_stamped():
    visible = tenancy.visible_agents(ORG_CTX, AGENTS)
    assert [a["id"] for a in visible] == ["mine"]


def test_visible_agents_new_tenant_sees_empty():
    ctx = TenantContext(tenant_id="org_fresh", user_id="u", role="member", legacy=False)
    assert tenancy.visible_agents(ctx, AGENTS) == []


def test_owns_agent():
    assert tenancy.owns_agent(LEGACY, {"tenant_id": "org_2"}) is True
    assert tenancy.owns_agent(DEFAULT_CTX, {"tenant_id": "org_2"}) is True
    assert tenancy.owns_agent(ORG_CTX, {"tenant_id": "org_1"}) is True
    assert tenancy.owns_agent(ORG_CTX, {"tenant_id": "org_2"}) is False
    assert tenancy.owns_agent(ORG_CTX, {}) is False
    assert tenancy.owns_agent(ORG_CTX, {"tenant_id": "default"}) is False


def test_tenant_repo_union():
    # No agents yet -> deny-all (empty set), never unrestricted.
    assert tenancy.tenant_repo_union([]) == set()
    # Wildcards and empty target lists grant nothing for restricted tenants.
    assert tenancy.tenant_repo_union([{"target_repos": []}, {}]) == set()
    assert tenancy.tenant_repo_union([{"target_repos": ["*"]}]) == set()
    assert tenancy.tenant_repo_union([{"target_repos": ["o/r"]}, {"target_repos": ["*"]}]) == {"o/r"}
    assert tenancy.tenant_repo_union(
        [{"target_repos": ["Org/Repo"]}, {"target_repos": ["o/r2", "ORG/REPO"]}]
    ) == {"org/repo", "o/r2"}


def test_repo_allowed():
    visible = tenancy.visible_agents(ORG_CTX, AGENTS)
    assert tenancy.repo_allowed(ORG_CTX, "org/repo", visible) is True
    assert tenancy.repo_allowed(ORG_CTX, "ORG/REPO", visible) is True
    assert tenancy.repo_allowed(ORG_CTX, "other/repo", visible) is False
    # wildcard / empty-target agents grant nothing to a restricted tenant
    assert tenancy.repo_allowed(ORG_CTX, "anything/repo", [{"target_repos": ["*"]}]) is False
    # no agents yet -> deny-all until the tenant enables a repo
    assert tenancy.repo_allowed(ORG_CTX, "anything/repo", []) is False
    assert tenancy.repo_allowed(ORG_CTX, "anything/repo", [{"target_repos": []}]) is False
    # legacy / default bypass
    assert tenancy.repo_allowed(LEGACY, "nope/nope", AGENTS) is True
    assert tenancy.repo_allowed(DEFAULT_CTX, "nope/nope", AGENTS) is True
