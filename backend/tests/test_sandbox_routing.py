"""SandboxRouter preference routing: SANDBOX_DEFAULT_PROVIDER + quota failover."""
import asyncio

import pytest

import sandboxes.providers_box as box_mod
import sandboxes.providers_codesandbox as csb_mod
import sandboxes.providers_review as review_mod
import sandboxes.providers_vercel as vercel_mod
from sandboxes.router import SandboxRouter, _provider_preference


@pytest.fixture(autouse=True)
def _clean_pref(monkeypatch):
    monkeypatch.delenv("SANDBOX_DEFAULT_PROVIDER", raising=False)
    # Credential-specific tests set exactly the tokens they need.
    for name in ("VERCEL_TOKEN", "VERCEL_API_TOKEN", "CODESANDBOX_API_TOKEN", "CODESANDBOX_TOKEN", "UPSTASH_BOX_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def _fake_provider_class(name, calls, cpu=5.0):
    class Fake:
        provider_name = name

        async def run(self, agent_config, pr_context):
            calls.append(name)
            return {
                "provider": name, "status": "completed", "logs": [f"{name} ok"],
                "diff": "", "cpu_seconds": cpu, "pr_comment_posted": False,
            }

    return Fake


@pytest.fixture()
def providers(monkeypatch):
    calls = []
    monkeypatch.setattr(vercel_mod, "VercelSandboxProvider", _fake_provider_class("vercel_sandbox", calls))
    monkeypatch.setattr(box_mod, "UpstashBoxProvider", _fake_provider_class("upstash_box", calls))
    monkeypatch.setattr(csb_mod, "CodeSandboxProvider", _fake_provider_class("codesandbox", calls))
    monkeypatch.setattr(review_mod, "ReviewOnlyProvider", _fake_provider_class("review_only", calls, cpu=0.0))
    return calls


CTX = {"repo": "o/r", "pr_number": 7, "sha": "a" * 40}


def test_preference_helper(monkeypatch):
    assert _provider_preference() is None
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "auto")
    assert _provider_preference() is None
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "vercel")
    assert _provider_preference() == "vercel_sandbox"
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "box")
    assert _provider_preference() == "upstash_box"
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "codesandbox")
    assert _provider_preference() == "codesandbox"
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "bogus")
    assert _provider_preference() is None


def test_codesandbox_preference_wins_for_ephemeral(monkeypatch, providers):
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "codesandbox")
    router = SandboxRouter(None)
    result = asyncio.run(router.run_pr_agent({"id": "a", "runtime_mode": "ephemeral"}, CTX))
    assert providers == ["codesandbox"]
    assert result["provider"] == "codesandbox"
    assert router._get_usage("codesandbox") == 5.0


def test_unset_preference_preserves_vercel_path(providers):
    router = SandboxRouter(None)
    result = asyncio.run(router.run_pr_agent({"id": "a", "runtime_mode": "ephemeral"}, CTX))
    assert providers == ["vercel_sandbox", "review_only"]
    assert result["provider"] == "vercel_sandbox"


def test_auto_uses_codesandbox_when_vercel_unconfigured(monkeypatch, providers):
    monkeypatch.delenv("VERCEL_TOKEN", raising=False)
    monkeypatch.delenv("VERCEL_API_TOKEN", raising=False)
    monkeypatch.setenv("CODESANDBOX_API_TOKEN", "csb-token")
    result = asyncio.run(SandboxRouter(None).run_pr_agent({"id": "a", "runtime_mode": "ephemeral"}, CTX))
    assert providers == ["codesandbox"]
    assert result["provider"] == "codesandbox"


def test_auto_prefers_vercel_when_both_configured(monkeypatch, providers):
    monkeypatch.setenv("VERCEL_TOKEN", "vercel-token")
    monkeypatch.setenv("CODESANDBOX_API_TOKEN", "csb-token")
    result = asyncio.run(SandboxRouter(None).run_pr_agent({"id": "a", "runtime_mode": "ephemeral"}, CTX))
    assert providers == ["vercel_sandbox", "review_only"]
    assert result["provider"] == "vercel_sandbox"


def test_auto_preference_preserves_vercel_path(monkeypatch, providers):
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "auto")
    result = asyncio.run(SandboxRouter(None).run_pr_agent({"id": "a", "runtime_mode": "ephemeral"}, CTX))
    assert providers == ["vercel_sandbox", "review_only"]


def test_box_preference_is_primary_for_ephemeral(monkeypatch, providers):
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "box")
    result = asyncio.run(SandboxRouter(None).run_pr_agent({"id": "a", "runtime_mode": "ephemeral"}, CTX))
    assert providers == ["upstash_box", "review_only"]


def test_quota_full_preferred_falls_through_chain(monkeypatch, providers):
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "codesandbox")
    router = SandboxRouter(None)
    router._add_usage("codesandbox", router.failover_cutoff)
    result = asyncio.run(router.run_pr_agent({"id": "a", "runtime_mode": "ephemeral"}, CTX))
    assert providers == ["vercel_sandbox", "review_only"]
    assert result["provider"] == "vercel_sandbox"


def test_quota_full_chain_falls_back_to_review_only(monkeypatch, providers):
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "codesandbox")
    router = SandboxRouter(None)
    router._add_usage("codesandbox", router.failover_cutoff)
    router._add_usage("vercel_sandbox", router.failover_cutoff)
    result = asyncio.run(router.run_pr_agent({"id": "a", "runtime_mode": "ephemeral"}, CTX))
    assert providers == ["review_only"]
    assert result["provider"] == "review_only"


def test_review_only_mode_unaffected_by_preference(monkeypatch, providers):
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "codesandbox")
    result = asyncio.run(SandboxRouter(None).run_pr_agent({"id": "a", "runtime_mode": "review_only"}, CTX))
    assert providers == ["review_only"]


def test_interactive_mode_unaffected_by_preference(monkeypatch, providers):
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "codesandbox")
    result = asyncio.run(SandboxRouter(None).run_pr_agent({"id": "a", "runtime_mode": "interactive"}, CTX))
    assert providers == ["upstash_box", "review_only"]  # nosec B101
    assert result["provider"] == "upstash_box"  # nosec B101


def test_review_only_preference_honored_for_ephemeral(monkeypatch, providers):
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "review_only")
    monkeypatch.setenv("VERCEL_TOKEN", "vercel-token")
    result = asyncio.run(SandboxRouter(None).run_pr_agent({"id": "a", "runtime_mode": "ephemeral"}, CTX))
    assert providers == ["review_only"]
    assert result["provider"] == "review_only"


def test_design_codesandbox_choice_degrades_to_text_review(monkeypatch):
    calls = []

    async def fake_run(self, agent_config, pr_context, *, capture_provider=None):
        calls.append(capture_provider)
        return {
            "provider": "review_only", "status": "completed", "logs": ["ok"], "diff": "",
            "cpu_seconds": 0.0, "capture_attempted": False, "pr_comment_posted": False,
        }

    monkeypatch.setattr("design.provider.DesignReviewProvider.run", fake_run)
    router = SandboxRouter(None)
    result = asyncio.run(router.run_pr_agent(
        {"id": "design", "agent_kind": "design", "runtime_mode": "review_only",
         "design": {"sandbox": "codesandbox"}},
        CTX,
    ))
    # No capture path exists for CodeSandbox: the router must not pass it
    # through as a capture provider.
    assert calls == ["review_only"]
    assert result["sandbox_provider"] is None
    assert router._get_usage("codesandbox") == 0.0


def test_impeccable_codesandbox_choice_falls_back_to_local(monkeypatch):
    calls = []

    async def fake_run(self, agent_config, pr_context, *, scan_provider=None):
        calls.append(scan_provider)
        return {"status": "completed", "logs": ["x"], "cpu_seconds": 0.0, "capture_attempted": False}

    monkeypatch.setattr("impeccable.provider.ImpeccableReviewProvider.run", fake_run)
    router = SandboxRouter(None)
    result = asyncio.run(router.run_pr_agent(
        {"id": "ui", "agent_kind": "impeccable", "runtime_mode": "ephemeral",
         "impeccable": {"sandbox": "codesandbox"}},
        CTX,
    ))
    assert calls == ["local"]
    assert any("codesandbox" in line and "local" in line for line in result["logs"])


def test_auto_uses_codesandbox_with_only_csb_api_key(monkeypatch, providers):
    from sandboxes.router import _provider_configured

    # Only CSB_API_KEY configured (no CODESANDBOX_* token, no Vercel/box):
    # codesandbox must be recognized as configured so the auto chain can
    # route ephemeral runs to it instead of an unconfigured Vercel.
    for name in (
        "VERCEL_TOKEN", "VERCEL_API_TOKEN", "CODESANDBOX_API_TOKEN",
        "CODESANDBOX_TOKEN", "UPSTASH_BOX_API_KEY", "SANDBOX_DEFAULT_PROVIDER",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CSB_API_KEY", "csb-only-token")
    assert _provider_configured("codesandbox") is True  # nosec B101
    assert _provider_configured("vercel_sandbox") is False  # nosec B101
    result = asyncio.run(SandboxRouter(None).run_pr_agent({"id": "a", "runtime_mode": "ephemeral"}, CTX))
    assert providers == ["codesandbox"]  # nosec B101
    assert result["provider"] == "codesandbox"  # nosec B101
