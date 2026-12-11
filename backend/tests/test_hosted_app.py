"""Hosted (shared public App) mode detection + health() fields."""
import asyncio

import pytest

import github_app


@pytest.fixture(autouse=True)
def _clean_hosted_env(monkeypatch):
    for name in ("HOSTED_GITHUB_APP_SLUG", "HOSTED_MODE", "GITHUB_APP_PUBLIC"):
        monkeypatch.delenv(name, raising=False)
    github_app.clear_token_cache()
    yield
    github_app.clear_token_cache()


def test_default_is_byo_not_hosted_not_public():
    assert github_app.is_hosted() is False
    assert github_app.is_public() is False
    assert github_app.app_mode() == "byo"
    assert github_app.hosted_slug() == ""


def test_install_url_prefers_hosted_slug_over_byo_slug(monkeypatch):
    monkeypatch.setenv("HOSTED_GITHUB_APP_SLUG", "shared-cloud-app")
    monkeypatch.setenv("GITHUB_APP_SLUG", "my-byo-app")
    assert github_app.install_url() == "https://github.com/apps/shared-cloud-app/installations/new"


def test_install_url_uses_byo_slug_when_not_hosted(monkeypatch):
    monkeypatch.setenv("GITHUB_APP_SLUG", "my-byo-app")
    assert github_app.install_url() == "https://github.com/apps/my-byo-app/installations/new"


def test_hosted_slug_env_enables_hosted_mode(monkeypatch):
    monkeypatch.setenv("HOSTED_GITHUB_APP_SLUG", "pr-agent-cloud")
    assert github_app.HOSTED_SLUG_ENV == "HOSTED_GITHUB_APP_SLUG"
    assert github_app.is_hosted() is True
    assert github_app.app_mode() == "hosted"
    assert github_app.is_public() is True
    assert github_app.hosted_slug() == "pr-agent-cloud"


@pytest.mark.parametrize("var", ["HOSTED_MODE", "GITHUB_APP_PUBLIC"])
@pytest.mark.parametrize("val", ["1", "true", "yes", "TRUE"])
def test_hosted_mode_env_switches(monkeypatch, var, val):
    monkeypatch.setenv(var, val)
    assert github_app.is_hosted() is True
    assert github_app.app_mode() == "hosted"


@pytest.mark.parametrize("val", ["0", "false", "no", ""])
def test_hosted_mode_env_off_values(monkeypatch, val):
    monkeypatch.setenv("HOSTED_MODE", val)
    monkeypatch.setenv("GITHUB_APP_PUBLIC", val)
    assert github_app.is_hosted() is False
    assert github_app.is_public() is False


def test_github_app_public_makes_public(monkeypatch):
    monkeypatch.setenv("GITHUB_APP_PUBLIC", "true")
    assert github_app.is_public() is True


def test_health_unconfigured_byo_fields_no_network():
    out = asyncio.run(github_app.health())
    assert out["configured"] is False
    assert out["ok"] is False
    assert out["problems"] == ["GitHub App credentials are not set on the backend"]
    assert out["mode"] == "byo"
    assert out["public"] is False
    assert out["hosted_slug"] is None
    assert out["install_url"] is None


def test_health_unconfigured_hosted_fields_no_network(monkeypatch):
    monkeypatch.setenv("HOSTED_GITHUB_APP_SLUG", "pr-agent-cloud")
    out = asyncio.run(github_app.health())
    assert out["configured"] is False
    assert out["mode"] == "hosted"
    assert out["public"] is True
    assert out["hosted_slug"] == "pr-agent-cloud"
    # The install link is valid even before backend credentials are wired.
    assert out["install_url"] == "https://github.com/apps/pr-agent-cloud/installations/new"


def test_check_app_info_records_public(monkeypatch):
    out, problems = {}, []
    github_app._check_app_info(
        {"slug": "some-app", "name": "Some", "html_url": "https://x", "public": True,
         "permissions": {}, "events": []},
        out, problems,
    )
    assert out["public"] is True
    assert github_app.is_public() is True
    assert out["install_url"] == "https://github.com/apps/some-app/installations/new"


def test_check_app_info_public_false():
    out, problems = {}, []
    github_app._check_app_info(
        {"slug": "priv-app", "public": False, "permissions": {}, "events": []},
        out, problems,
    )
    assert out["public"] is False
    assert github_app.is_public() is False


def test_check_app_info_no_public_field_leaves_unknown():
    out, problems = {}, []
    github_app._check_app_info(
        {"slug": "priv-app", "permissions": {}, "events": []}, out, problems,
    )
    assert "public" not in out
    assert github_app.is_public() is False
