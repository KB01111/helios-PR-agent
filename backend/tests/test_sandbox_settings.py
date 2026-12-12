"""Runtime settings for sandbox routing + CodeSandbox keys (plain/secret/validation)."""
import pytest

import runtime_settings as rs
import store

TOKEN = "t" * 40
SECRET = "csb-secret-token-1234567890"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("SANDBOX_DEFAULT_PROVIDER", "CODESANDBOX_TEAM_ID", "CODESANDBOX_API_BASE",
                 "CODESANDBOX_API_TOKEN", "SETTINGS_ENCRYPTION_KEY", "BACKEND_API_TOKEN"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def secured(monkeypatch):
    monkeypatch.setenv("BACKEND_API_TOKEN", TOKEN)
    return TOKEN


def test_plain_sandbox_keys_roundtrip():
    out = rs.update({
        "SANDBOX_DEFAULT_PROVIDER": "codesandbox",
        "CODESANDBOX_TEAM_ID": "team-123",
        "CODESANDBOX_API_BASE": "https://codesandbox.io/api/v1",
    })
    assert out["values"]["SANDBOX_DEFAULT_PROVIDER"] == "codesandbox"
    assert out["values"]["CODESANDBOX_TEAM_ID"] == "team-123"
    assert out["values"]["CODESANDBOX_API_BASE"] == "https://codesandbox.io/api/v1"


@pytest.mark.parametrize("value", ["auto", "vercel", "box", "codesandbox", "review_only"])
def test_sandbox_default_provider_accepts_known_values(value):
    out = rs.update({"SANDBOX_DEFAULT_PROVIDER": value})
    assert out["values"]["SANDBOX_DEFAULT_PROVIDER"] == value


@pytest.mark.parametrize("value", ["kubernetes", "vercel_sandbox", "upstash", "code sandbox"])
def test_sandbox_default_provider_rejects_unknown(value):
    with pytest.raises(rs.SettingsError):
        rs.update({"SANDBOX_DEFAULT_PROVIDER": value})


@pytest.mark.parametrize("url", [
    "https://codesandbox.io/api/v1",
    "https://api.codesandbox.io/v1",
])
def test_codesandbox_api_base_accepts(url):
    out = rs.update({"CODESANDBOX_API_BASE": url})
    assert out["values"]["CODESANDBOX_API_BASE"] == url


@pytest.mark.parametrize("url", [
    "http://codesandbox.io/api/v1",            # plain http off localhost
    "codesandbox.io/api/v1",                    # no scheme
    "https://user:pass@codesandbox.io/api/v1",  # credentials
    "https://codesandbox.io/api v1",            # whitespace
    "ftp://codesandbox.io/api/v1",
    "https://example.com/api/v1",
    "http://localhost:8765/api/v1",
])
def test_codesandbox_api_base_rejects(url):
    with pytest.raises(rs.SettingsError):
        rs.update({"CODESANDBOX_API_BASE": url})


def test_refresh_ignores_saved_codesandbox_origin_outside_allowlist(monkeypatch):
    key = "CODESANDBOX_API_BASE"
    deployment_url = "https://codesandbox.io/api/v1"
    monkeypatch.setenv(key, deployment_url)
    store.rset_json(rs.SETTINGS_KEY, {"values": {key: {"v": "https://example.com/api/v1"}}})

    rs.refresh(force=True)

    assert rs.describe()["values"][key] == deployment_url  # nosec B101


def test_codesandbox_team_id_single_token():
    with pytest.raises(rs.SettingsError):
        rs.update({"CODESANDBOX_TEAM_ID": "has space"})


def test_codesandbox_token_is_secret_and_never_returned(secured):
    out = rs.update({"CODESANDBOX_API_TOKEN": SECRET})
    raw = str(store.rget_json(rs.SETTINGS_KEY))
    assert SECRET not in raw and "enc" in raw
    assert SECRET not in str(out)
    assert out["secrets"]["CODESANDBOX_API_TOKEN"] == {"set": True, "cloud": True}
    assert "CODESANDBOX_API_TOKEN" not in out["values"]


def test_codesandbox_token_needs_encryption_secret():
    with pytest.raises(rs.SettingsNotReady):
        rs.update({"CODESANDBOX_API_TOKEN": SECRET})
