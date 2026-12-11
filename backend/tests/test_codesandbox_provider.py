"""CodeSandbox provider: fallback without token/REST exec, payload + URL helpers."""
import asyncio

import pytest

import sandboxes.providers_codesandbox as csb
import sandboxes.providers_review as review_mod
from sandboxes.providers_codesandbox import CodeSandboxProvider, _build_create_payload, _sandbox_url
from sandboxes.safety import UnsafeSandboxInput

AGENT = {"id": "reviewer", "name": "Reviewer"}
CTX = {"repo": "octo/api", "pr_number": 7, "sha": "a" * 40}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("CODESANDBOX_API_TOKEN", "CODESANDBOX_TOKEN", "CODESANDBOX_TEAM_ID", "CODESANDBOX_API_BASE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def fake_review(monkeypatch):
    async def fake_run(self, agent_config, pr_context):
        return {
            "provider": "review_only", "status": "completed", "logs": ["review ok"],
            "diff": "diff", "cpu_seconds": 0.0, "pr_comment_posted": True,
        }

    monkeypatch.setattr(review_mod.ReviewOnlyProvider, "run", fake_run)
    return fake_run


def test_no_token_falls_back_without_raising(fake_review):
    result = asyncio.run(CodeSandboxProvider().run(AGENT, CTX))
    assert result["provider"] == "codesandbox"
    assert result["cpu_seconds"] == 0.0
    assert result["status"] == "completed_fallback"
    assert any("missing" in line for line in result["logs"])
    assert "sandbox_url" not in result


def test_token_helper_prefers_api_token_env(monkeypatch):
    assert csb.codesandbox_token() == ""
    monkeypatch.setenv("CODESANDBOX_TOKEN", "legacy-token")
    assert csb.codesandbox_token() == "legacy-token"
    monkeypatch.setenv("CODESANDBOX_API_TOKEN", "primary-token")
    assert csb.codesandbox_token() == "primary-token"


def test_build_create_payload_shape_and_team():
    payload = _build_create_payload("octo/api", "a" * 40, "team-1")
    assert payload["source"] == "git"
    assert payload["url"] == "https://github.com/octo/api.git"
    assert payload["ref"] == "a" * 40
    assert payload["sha"] == "a" * 40
    assert payload["teamId"] == "team-1"
    bare = _build_create_payload("octo/api", "main", None)
    assert "teamId" not in bare


@pytest.mark.parametrize("repo,sha", [
    ("../evil", "a" * 40),
    ("octo/api; rm -rf /", "a" * 40),
    ("octo/api", "-rf"),
    ("octo/api", "a/../b"),
    ("octo/api", ""),
])
def test_build_create_payload_rejects_unsafe_input(repo, sha):
    with pytest.raises(UnsafeSandboxInput):
        _build_create_payload(repo, sha, None)


def test_sandbox_url_extraction():
    assert _sandbox_url({"sandbox_id": "abc123"}) == "https://codesandbox.io/s/abc123"
    assert _sandbox_url({"sandboxId": "xyz", "sandboxUrl": "https://codesandbox.io/s/xyz?x=1"}) \
        == "https://codesandbox.io/s/xyz?x=1"
    assert _sandbox_url({"id": "m1", "url": "https://example.com/s/m1"}) == "https://example.com/s/m1"
    assert _sandbox_url({"sandbox": {"id": "nested1"}}) == "https://codesandbox.io/s/nested1"
    assert _sandbox_url({}) == ""
    assert _sandbox_url(None) == ""
    assert _sandbox_url("nope") == ""


class _Resp:
    def __init__(self, status, data=None):
        self.status_code = status
        self._data = data or {}
        self.content = b"{}" if data is not None else b""
        self.text = str(self._data)

    def json(self):
        return self._data


class _FakeClient:
    calls = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        type(self).calls.append(("POST", url, headers, json))
        if type(self).fail:
            return _Resp(500, {"error": "boom"})
        return _Resp(201, {"sandbox_id": "csb1234567890"})

    async def delete(self, url, headers=None):
        type(self).calls.append(("DELETE", url, headers, None))
        return _Resp(204)


_FakeClient.fail = False


@pytest.fixture()
def fake_httpx(monkeypatch):
    _FakeClient.calls = []
    _FakeClient.fail = False
    monkeypatch.setattr(csb.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setenv("CODESANDBOX_API_TOKEN", "sekret-token-123")
    return _FakeClient


def test_create_failure_falls_back(fake_review, fake_httpx):
    fake_httpx.fail = True
    result = asyncio.run(CodeSandboxProvider().run(AGENT, CTX))
    assert result["provider"] == "codesandbox"
    assert result["cpu_seconds"] == 0.0
    assert result["status"] == "completed_fallback"
    assert "sandbox_url" not in result
    assert fake_httpx.calls[0][0] == "POST"
    assert "sekret-token-123" not in " ".join(result["logs"])


def test_create_success_returns_sandbox_url_then_review_fallback(fake_review, fake_httpx):
    result = asyncio.run(CodeSandboxProvider().run(AGENT, CTX))
    assert result["provider"] == "codesandbox"
    assert result["status"] == "completed_fallback"
    assert result["cpu_seconds"] == 0.0
    assert result["sandbox_url"] == "https://codesandbox.io/s/csb1234567890"
    methods = [c[0] for c in fake_httpx.calls]
    assert methods == ["POST", "DELETE"]  # create, then best-effort teardown
    assert "/sandboxes/define?json=1" in fake_httpx.calls[0][1]
    assert fake_httpx.calls[0][2]["Authorization"] == "Bearer sekret-token-123"
    assert "sekret-token-123" not in " ".join(result["logs"])
    assert any("no documented remote-exec" in line for line in result["logs"])


def test_invalid_repo_never_calls_api(fake_review, fake_httpx):
    result = asyncio.run(CodeSandboxProvider().run(AGENT, {"repo": "../evil", "sha": "a" * 40}))
    assert result["provider"] == "codesandbox"
    assert result["status"] == "completed_fallback"
    assert fake_httpx.calls == []
