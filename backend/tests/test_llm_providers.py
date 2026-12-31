"""Command Code / OpenCode Go provider selection, status flags, and the
review-only request shape. No test touches the network: httpx is replaced."""
import asyncio

import pytest
from fastapi.testclient import TestClient

import main
from sandboxes import providers_review as pr

KEY_ENVS = (
    "LLM_PROVIDER", "LLM_MODEL", "OPENROUTER_API_KEY", "COMMANDCODE_API_KEY",
    "CMD_API_KEY", "OPENCODE_GO_API_KEY", "OPENCODE_API_KEY", "GITHUB_TOKEN",
    "BACKEND_API_TOKEN", "REVIEW_ENGINE_MODE", "OPENCODE_ZEN_API_KEY", "OPENCODE_ZEN_API",
)
FAKE_KEY = "test-key-1234567890"
DIFF = "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -0,0 +1 @@\n+print(1)\n"


@pytest.fixture(autouse=True)
def _clean_llm_env(monkeypatch):
    for name in KEY_ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "BACKEND_API_TOKEN", "")
    monkeypatch.setenv("GITHUB_TOKEN", "gh-token")


class _Resp:
    def __init__(self, status_code=200, *, text="", data=None):
        self.status_code, self.text, self._data = status_code, text, data

    def json(self):
        return self._data


def _install_fake_httpx(monkeypatch, calls, *, llm_status=200):
    """Replace httpx.AsyncClient with a recorder. Every request is appended to `calls`."""
    structured_reply = '{"summary":"LGTM","effort":1,"file_table":[{"file":"src/app.py","change_summary":"Prints 1"}],"sequence_diagram":null,"findings":[]}'

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def aclose(self):
            return None

        async def get(self, url, headers=None, params=None):
            calls.append({"method": "GET", "url": url, "headers": headers or {}})
            if "/contents/" in url:
                return _Resp(404, data={"message": "Not Found"})
            if url.endswith("/comments"):
                return _Resp(200, data=[])
            if url.endswith("/models"):
                return _Resp(llm_status)
            if url.endswith("/check-runs"):
                return _Resp(200, data={"check_runs": []})
            if url.endswith("/status"):
                return _Resp(200, data={"statuses": []})
            if url.endswith("/reviews"):
                return _Resp(200, data=[])
            return _Resp(200, text=DIFF, data={"head": {"sha": "abc"}, "base": {"ref": "main", "sha": "base0"}})

        async def post(self, url, headers=None, json=None):
            calls.append({"method": "POST", "url": url, "headers": headers or {}, "json": json})
            if url.endswith("/chat/completions"):
                return _Resp(llm_status, data={"choices": [{"message": {"content": structured_reply}}]})
            if url.endswith("/responses"):
                return _Resp(llm_status, data={
                    "output": [
                        {"type": "reasoning", "summary": []},
                        {"type": "message", "content": [{"type": "output_text", "text": structured_reply}]},
                    ],
                })
            return _Resp(201, data={})

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)


def _forbid_network(monkeypatch):
    import httpx

    class _Boom:
        def __init__(self, *args, **kwargs):
            raise AssertionError("network must not be used")

    monkeypatch.setattr(httpx, "AsyncClient", _Boom)


def _review(pr_number=7):
    agent = {"id": "agent-a", "name": "Agent A", "system_prompt": "sys"}
    ctx = {"repo": "owner/repo", "pr_number": pr_number, "sha": "abc", "action": "opened", "title": "T"}
    return asyncio.run(pr.ReviewOnlyProvider().run(agent, ctx))


def _llm_post(calls):
    return next(c for c in calls if c["method"] == "POST" and c["url"].endswith(("/chat/completions", "/responses")))


# --- provider resolution (no network) ---------------------------------------


def test_llm_provider_defaults_to_openrouter(monkeypatch):
    assert main._get_llm_provider() == "openrouter"  # nosec B101
    monkeypatch.setenv("LLM_PROVIDER", "  OpenCode_Go ")
    assert main._get_llm_provider() == "opencode_go"  # nosec B101
    monkeypatch.setenv("LLM_PROVIDER", "not-a-provider")
    assert main._get_llm_provider() == "openrouter"  # nosec B101


def test_key_resolution_uses_primary_then_alias(monkeypatch):
    assert pr.llm_key_for("commandcode") == ("", "COMMANDCODE_API_KEY")  # nosec B101
    monkeypatch.setenv("CMD_API_KEY", " alias-key ")
    assert pr.llm_key_for("commandcode") == ("alias-key", "CMD_API_KEY")  # nosec B101
    monkeypatch.setenv("COMMANDCODE_API_KEY", "primary-key")
    assert pr.llm_key_for("commandcode") == ("primary-key", "COMMANDCODE_API_KEY")  # nosec B101
    monkeypatch.setenv("OPENCODE_API_KEY", "oc-alias")
    assert pr.llm_key_for("opencode_go") == ("oc-alias", "OPENCODE_API_KEY")  # nosec B101


def test_status_model_uses_provider_default(monkeypatch):
    _forbid_network(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "commandcode")
    client = TestClient(main.app)
    body = client.get("/config/status").json()
    assert body["model"] == "openai/deepseek/deepseek-v4-flash"  # nosec B101

    # A stale OpenRouter route must not be reported (or sent) after switching.
    monkeypatch.setenv("LLM_MODEL", "openrouter/thinkingmachines/inkling-2-small:free")
    body = client.get("/config/status").json()
    assert body["model"] == "openai/deepseek/deepseek-v4-flash"  # nosec B101

    monkeypatch.setenv("LLM_MODEL", "openai/Qwen/Qwen3.7-Max")
    body = client.get("/config/status").json()
    assert body["model"] == "openai/Qwen/Qwen3.7-Max"  # nosec B101


def test_config_status_flags_without_network(monkeypatch):
    _forbid_network(monkeypatch)
    monkeypatch.setenv("OPENCODE_GO_API_KEY", FAKE_KEY)
    monkeypatch.setenv("LLM_PROVIDER", "opencode_go")
    body = TestClient(main.app).get("/config/status").json()
    assert body["opencode_go"] == {"configured": True}  # nosec B101
    assert body["commandcode"] == {"configured": False}  # nosec B101
    assert body["openrouter"] == {"configured": False}  # nosec B101
    assert body["llm_provider"] == "opencode_go"  # nosec B101
    assert FAKE_KEY not in str(body)  # nosec B101


# --- POST /config/test (fake httpx) -----------------------------------------


def test_config_test_commandcode_checks_models_with_bearer(monkeypatch):
    calls = []
    _install_fake_httpx(monkeypatch, calls)
    monkeypatch.setenv("CMD_API_KEY", FAKE_KEY)
    body = TestClient(main.app).post("/config/test", json={"provider": "commandcode"}).json()
    assert body["ok"] is True and body["configured"] is True  # nosec B101
    assert calls == [{  # nosec B101
        "method": "GET",
        "url": "https://api.commandcode.ai/provider/v1/models",
        "headers": {"Authorization": f"Bearer {FAKE_KEY}"},
    }]
    assert FAKE_KEY not in str(body)  # nosec B101


def test_config_test_opencode_go_rejected_key(monkeypatch):
    calls = []
    _install_fake_httpx(monkeypatch, calls, llm_status=401)
    monkeypatch.setenv("OPENCODE_GO_API_KEY", FAKE_KEY)
    body = TestClient(main.app).post("/config/test", json={"provider": "opencode_go"}).json()
    assert calls[0]["url"] == "https://opencode.ai/inference/go/v1/models"  # nosec B101
    assert body["ok"] is False and body["configured"] is True  # nosec B101
    assert "rejected" in body["details"] and FAKE_KEY not in str(body)  # nosec B101


def test_config_test_missing_key_names_env_var_and_skips_network(monkeypatch):
    _forbid_network(monkeypatch)
    client = TestClient(main.app)
    cc = client.post("/config/test", json={"provider": "commandcode"}).json()
    oc = client.post("/config/test", json={"provider": "opencode_go"}).json()
    assert cc["configured"] is False and "COMMANDCODE_API_KEY" in cc["details"]  # nosec B101
    assert oc["configured"] is False and "OPENCODE_GO_API_KEY" in oc["details"]  # nosec B101


# --- review-only request shape (fake httpx) ----------------------------------


def test_review_openrouter_request_is_unchanged(monkeypatch):
    calls = []
    _install_fake_httpx(monkeypatch, calls)
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "openai/gpt-4o")  # OpenRouter ids keep their prefix
    logs = _review()["logs"]
    post = _llm_post(calls)
    assert post["url"] == pr.OPENROUTER_URL  # nosec B101
    assert post["json"]["model"] == "openai/gpt-4o"  # nosec B101
    assert post["headers"] == {"Authorization": f"Bearer {FAKE_KEY}", "Content-Type": "application/json"}  # nosec B101
    assert not any(FAKE_KEY in line for line in logs)  # nosec B101


def test_structured_review_accepts_fallback_key_alone(monkeypatch):
    calls = []
    _install_fake_httpx(monkeypatch, calls)
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_FALLBACK_CHAIN", "commandcode")
    monkeypatch.setenv("COMMANDCODE_API_KEY", FAKE_KEY)
    assert _review()["status"] == "completed"
    assert "commandcode.ai" in _llm_post(calls)["url"]


def test_review_commandcode_strips_prefix_and_uses_alias_key(monkeypatch):
    calls = []
    _install_fake_httpx(monkeypatch, calls)
    monkeypatch.setenv("LLM_PROVIDER", "commandcode")
    monkeypatch.setenv("CMD_API_KEY", FAKE_KEY)
    result = _review()
    post = _llm_post(calls)
    assert post["url"] == "https://api.commandcode.ai/provider/v1/chat/completions"  # nosec B101
    assert post["json"]["model"] == "deepseek/deepseek-v4-flash"  # nosec B101
    assert post["headers"] == {"Authorization": f"Bearer {FAKE_KEY}", "Content-Type": "application/json"}  # nosec B101
    assert result["status"] == "completed"  # nosec B101


def test_opencode_free_model_uses_console_endpoint():
    url, _, model = pr.llm_chat_request("opencode_go", "deepseek-v4.1-flash-free", "owner/repo", 1)
    assert url == "https://opencode.ai/inference/openai/v1/chat/completions"
    assert model == "deepseek-v4.1-flash-free"


def test_exhausted_opencode_free_quota_uses_configured_free_fallback(monkeypatch):
    from review.pipeline import LLMCallError, call_llm

    monkeypatch.setenv("LLM_PROVIDER", "opencode_go")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v4.1-flash-free")
    monkeypatch.setenv("LLM_FALLBACK_CHAIN", "openrouter:google/gemma-4-26b-a4b-it:free")
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "opencode-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    calls = []

    class Client:
        async def post(self, url, *, headers, json):
            calls.append((url, headers["Authorization"], json["model"]))
            if len(calls) == 1:
                return _Resp(429)
            return _Resp(data={"choices": [{"message": {"content": "reviewed"}}]})

    assert asyncio.run(call_llm([], repo="owner/repo", pr_number=1, client=Client())) == "reviewed"
    assert calls[-1] == (
        "https://openrouter.ai/api/v1/chat/completions", "Bearer openrouter-key", "google/gemma-4-26b-a4b-it:free"
    )

    calls.clear()
    monkeypatch.delenv("LLM_FALLBACK_CHAIN")
    with pytest.raises(LLMCallError, match="429"):
        asyncio.run(call_llm([], repo="owner/repo", pr_number=1, client=Client()))
    assert len(calls) == 1


def test_openrouter_free_retries_timed_out_model_call_once(monkeypatch):
    from review.pipeline import LLMCallError, call_llm

    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "openrouter/free")

    class Client:
        def __init__(self, recover):
            self.recover = recover
            self.models = []

        async def post(self, url, *, headers, json):
            self.models.append(json["model"])
            if self.recover and len(self.models) == 2:
                return _Resp(data={"choices": [{"message": {"content": "reviewed"}}]})
            raise TimeoutError

    recovered = Client(recover=True)
    logs = []
    assert asyncio.run(call_llm([], repo="owner/repo", pr_number=1, client=recovered, logs=logs)) == "reviewed"
    assert recovered.models == ["openrouter/free", "openrouter/free"]
    assert any("outcome=timeout attempt=1" in line for line in logs)

    stalled = Client(recover=False)
    with pytest.raises(LLMCallError, match="exceeded the request deadline"):
        asyncio.run(call_llm([], repo="owner/repo", pr_number=1, client=stalled))
    assert stalled.models == ["openrouter/free", "openrouter/free"]


def test_review_opencode_go_sends_stable_session_header(monkeypatch):
    calls = []
    _install_fake_httpx(monkeypatch, calls)
    monkeypatch.setenv("LLM_PROVIDER", "opencode_go")
    monkeypatch.setenv("OPENCODE_GO_API_KEY", FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "openai/kimi-k3")
    _review(pr_number=7)
    post = _llm_post(calls)
    assert post["url"] == "https://opencode.ai/inference/go/openai/v1/chat/completions"  # nosec B101
    assert post["json"]["model"] == "kimi-k3"  # nosec B101
    session = post["headers"]["x-opencode-session"]
    assert session == pr.opencode_session_id("owner/repo", 7)  # nosec B101
    assert session.startswith("ses_") and len(session) == 4 + 24  # nosec B101
    assert pr.opencode_session_id("owner/repo", 8) != session  # nosec B101


def test_missing_key_error_names_env_var_not_value(monkeypatch):
    _forbid_network(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "opencode_go")
    result = _review()
    assert result["status"] == "failed"  # nosec B101
    assert any("OPENCODE_GO_API_KEY missing" in line for line in result["logs"])  # nosec B101


@pytest.mark.parametrize("provider", ["openrouter", "commandcode", "opencode_go", "opencode_zen"])
@pytest.mark.parametrize("model", [pr.DEFAULT_LLM_MODEL, "openrouter/custom", "openai/custom"])
def test_review_saved_model_fallback(monkeypatch, provider, model):
    calls = []
    _install_fake_httpx(monkeypatch, calls)
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv(pr.LLM_PROVIDERS[provider]["key_envs"][0], FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", model)
    _review()
    expected = model
    if provider != "openrouter":
        if model == pr.DEFAULT_LLM_MODEL or model.startswith("openrouter/"):
            expected = pr.LLM_PROVIDERS[provider]["default_model"]
        expected = expected.removeprefix("openai/")
    assert _llm_post(calls)["json"]["model"] == expected  # nosec B101


# --- OpenCode Zen (Muse Ember 1.1 Free, Responses API) -----------------------


def test_zen_ember_routes_to_responses_endpoint_with_session_header():
    url, headers, model = pr.llm_chat_request("opencode_zen", "muse-ember-1.1-free", "owner/repo", 7)
    assert url == "https://opencode.ai/inference/openai/v1/responses"  # nosec B101
    assert model == "muse-ember-1.1-free"  # nosec B101
    assert headers["x-opencode-session"] == pr.opencode_session_id("owner/repo", 7)  # nosec B101
    # Prefixed ids from other tools are accepted.
    assert pr.llm_chat_request("opencode_zen", "opencode/muse-ember-1.1-free", "o/r", 1)[2] == "muse-ember-1.1-free"  # nosec B101
    # Chat-completions models stay on /chat/completions; the env override wins.
    chat_url = pr.llm_chat_request("opencode_zen", "deepseek-v4.1-flash-free", "o/r", 1)[0]
    assert chat_url.endswith("/chat/completions")  # nosec B101


def test_zen_api_override(monkeypatch):
    monkeypatch.setenv("OPENCODE_ZEN_API", "chat")
    assert pr.llm_chat_request("opencode_zen", "muse-ember-1.1-free", "o/r", 1)[0].endswith("/chat/completions")  # nosec B101
    monkeypatch.setenv("OPENCODE_ZEN_API", "responses")
    assert pr.llm_chat_request("opencode_zen", "deepseek-v4.1-flash-free", "o/r", 1)[0].endswith("/responses")  # nosec B101


def test_adapt_payload_translates_chat_to_responses_only_for_responses_urls():
    chat = {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "response_format": {"type": "json_object"},
        "max_tokens": 99,
    }
    assert pr.adapt_llm_payload("https://x/v1/chat/completions", chat) is chat  # nosec B101
    out = pr.adapt_llm_payload("https://x/v1/responses", chat)
    assert out == {  # nosec B101
        "model": "m",
        "input": [{"role": "user", "content": "hi"}],
        "text": {"format": {"type": "json_object"}},
        "max_output_tokens": 99,
    }


def test_extract_content_handles_responses_and_chat_bodies():
    assert pr._extract_choice_content({"output_text": " hi "}) == "hi"  # nosec B101
    body = {"output": [
        {"type": "reasoning", "summary": []},
        {"type": "message", "content": [{"type": "output_text", "text": "a"}, {"type": "output_text", "text": "b"}]},
    ]}
    assert pr._extract_choice_content(body) == "ab"  # nosec B101
    assert pr._extract_choice_content({"choices": [{"message": {"content": "c"}}]}) == "c"  # nosec B101


def test_review_with_zen_ember_posts_to_responses_and_completes(monkeypatch):
    calls = []
    _install_fake_httpx(monkeypatch, calls)
    monkeypatch.setenv("LLM_PROVIDER", "opencode_zen")
    monkeypatch.setenv("OPENCODE_ZEN_API_KEY", FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "muse-ember-1.1-free")
    result = _review()
    post = next(c for c in calls if c["method"] == "POST" and c["url"].endswith("/responses"))
    assert post["url"] == "https://opencode.ai/inference/openai/v1/responses"  # nosec B101
    assert post["json"]["model"] == "muse-ember-1.1-free"  # nosec B101
    assert "messages" not in post["json"] and post["json"]["input"]  # nosec B101
    assert post["headers"]["Authorization"] == f"Bearer {FAKE_KEY}"  # nosec B101
    assert result["status"] == "completed"  # nosec B101


def test_zen_key_falls_back_to_shared_opencode_keys(monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", "shared-key")
    assert pr.llm_key_for("opencode_zen") == ("shared-key", "OPENCODE_API_KEY")  # nosec B101
    monkeypatch.setenv("OPENCODE_ZEN_API_KEY", "zen-key")
    assert pr.llm_key_for("opencode_zen") == ("zen-key", "OPENCODE_ZEN_API_KEY")  # nosec B101


def test_config_test_zen_runs_live_responses_call(monkeypatch):
    calls = []
    _install_fake_httpx(monkeypatch, calls)
    monkeypatch.setenv("OPENCODE_ZEN_API_KEY", FAKE_KEY)
    body = TestClient(main.app).post("/config/test", json={"provider": "opencode_zen"}).json()
    assert body["ok"] is True and body["configured"] is True  # nosec B101
    assert "muse-ember-1.1-free" in body["details"] and FAKE_KEY not in str(body)  # nosec B101
    assert calls[0]["url"] == "https://opencode.ai/inference/openai/v1/responses"  # nosec B101
    assert calls[0]["json"]["max_output_tokens"] == 64  # nosec B101


def test_config_test_zen_rejected_key_and_missing_key(monkeypatch):
    calls = []
    _install_fake_httpx(monkeypatch, calls, llm_status=401)
    monkeypatch.setenv("OPENCODE_ZEN_API_KEY", FAKE_KEY)
    client = TestClient(main.app)
    bad = client.post("/config/test", json={"provider": "opencode_zen"}).json()
    assert bad["ok"] is False and "rejected" in bad["details"] and FAKE_KEY not in str(bad)  # nosec B101
    monkeypatch.delenv("OPENCODE_ZEN_API_KEY")
    _forbid_network(monkeypatch)
    missing = client.post("/config/test", json={"provider": "opencode_zen"}).json()
    assert missing["configured"] is False and "OPENCODE_ZEN_API_KEY" in missing["details"]  # nosec B101


def test_openrouter_vendor_prefix_is_stripped_while_routers_stay():
    assert pr.normalize_openrouter_model("openrouter/thinkingmachines/inkling-2-small:free") == "thinkingmachines/inkling-2-small:free"  # nosec B101
    assert pr.normalize_openrouter_model("openrouter/free") == "openrouter/free"  # nosec B101
    assert pr.normalize_openrouter_model("openrouter/auto") == "openrouter/auto"  # nosec B101
    assert pr.normalize_openrouter_model("openai/gpt-4o") == "openai/gpt-4o"  # nosec B101


def test_glob_matches_preserves_dot_prefixed_paths_and_supports_brackets():
    assert pr._glob_matches(".github/workflows/ci.yml", ".github/**")  # nosec B101
    assert not pr._glob_matches("github/workflows/ci.yml", ".github/**")  # nosec B101
    assert pr._glob_matches("./.github/workflows/ci.yml", "./.github/**")  # nosec B101
    assert pr._glob_matches("src/a.py", "src/[ab].py")  # nosec B101
    assert not pr._glob_matches("src/c.py", "src/[ab].py")  # nosec B101
    assert pr._glob_matches("src/c.py", "src/[!ab].py")  # nosec B101


def test_review_normalizes_openrouter_model_uses_default_prompt_and_formats_heading(monkeypatch):
    calls = []
    _install_fake_httpx(monkeypatch, calls)
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "openrouter/thinkingmachines/inkling-2-small:free")
    agent = {
        "id": "agent-a",
        "name": "Agent A",
        "system_prompt": "",
        "profile": "assertive",
        "path_instructions": [
            {"path": "src/**/*.py", "instructions": "Always validate inputs."},
            {"path": "docs/**", "instructions": "Ignore me."},
        ],
    }
    ctx = {"repo": "owner/repo", "pr_number": 7, "sha": "abc", "action": "opened", "title": "T"}
    result = asyncio.run(pr.ReviewOnlyProvider().run(agent, ctx))
    assert result["status"] == "completed"  # nosec B101
    llm_posts = [c for c in calls if c["method"] == "POST" and c["url"].endswith("/chat/completions")]
    assert len(llm_posts) == 2  # Pass A walkthrough + Pass B findings  # nosec B101
    for post in llm_posts:
        assert post["json"]["model"] == "thinkingmachines/inkling-2-small:free"  # nosec B101
    # Pass A and B run concurrently, so identify them by content rather than request order.
    pass_b_sys = next(
        post["json"]["messages"][0]["content"]
        for post in llm_posts
        if "PR walkthrough" not in post["json"]["messages"][0]["content"]
    )
    assert pr.DEFAULT_SYSTEM_PROMPT in pass_b_sys  # nosec B101
    assert "assertive" in pass_b_sys  # nosec B101
    assert "Always validate inputs." in pass_b_sys  # nosec B101
    assert "Ignore me." not in pass_b_sys  # nosec B101
    review_comment_post = next(
        c for c in calls
        if c["method"] == "POST" and c["url"].endswith("/comments") and pr.review_marker("agent-a") in c["json"]["body"]
    )
    assert "## 🤖 Agent A — Code Review" in review_comment_post["json"]["body"]  # nosec B101


def test_review_legacy_single_pass_compatibility(monkeypatch):
    calls = []
    _install_fake_httpx(monkeypatch, calls)
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "openrouter/thinkingmachines/inkling-2-small:free")
    agent = {
        "id": "agent-a",
        "name": "Agent A",
        "system_prompt": "",
        "profile": "assertive",
        "legacy_single_pass": True,
        "path_instructions": [
            {"path": "src/**/*.py", "instructions": "Always validate inputs."},
            {"path": "docs/**", "instructions": "Ignore me."},
        ],
    }
    ctx = {"repo": "owner/repo", "pr_number": 7, "sha": "abc", "action": "opened", "title": "T"}
    result = asyncio.run(pr.ReviewOnlyProvider().run(agent, ctx))
    assert result["status"] == "completed"  # nosec B101
    post = _llm_post(calls)
    assert post["json"]["messages"][0]["content"] == pr.DEFAULT_SYSTEM_PROMPT  # nosec B101
    user_msg = post["json"]["messages"][1]["content"]
    assert "assertive" in user_msg and "Always validate inputs." in user_msg and "Ignore me." not in user_msg  # nosec B101
    comment_post = next(c for c in calls if c["method"] == "POST" and c["url"].endswith("/comments"))
    assert "\n## 🤖 Agent A (review_only, 0 CPU-sec)\n" in comment_post["json"]["body"]  # nosec B101


def test_review_legacy_redacts_credentials_before_llm(monkeypatch):
    import json
    import sys

    calls = []
    secret = "ghp_" + "A" * 36
    monkeypatch.setattr(sys.modules[__name__], "DIFF", DIFF + f"+token = '{secret}'\n")
    _install_fake_httpx(monkeypatch, calls)
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "openrouter/thinkingmachines/inkling-2-small:free")
    agent = {"id": "agent-a", "name": "Agent A", "system_prompt": "", "legacy_single_pass": True}
    ctx = {"repo": "owner/repo", "pr_number": 7, "sha": "abc", "action": "opened", "title": "T"}
    result = asyncio.run(pr.ReviewOnlyProvider().run(agent, ctx))
    assert result["status"] == "completed"  # nosec B101
    post = _llm_post(calls)
    sent = json.dumps(post["json"])
    assert secret not in sent  # nosec B101
    assert "[REDACTED]" in sent  # nosec B101


def test_review_openrouter_retries_with_free_router_on_429(monkeypatch):
    calls = []
    structured_reply = '{"summary":"Looks good","effort":1,"file_table":[],"sequence_diagram":null,"findings":[]}'

    class _FallbackClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def aclose(self):
            return None

        async def get(self, url, headers=None, params=None):
            calls.append(("GET", url, headers or {}))
            if "/contents/" in url:
                return _Resp(404, data={})
            if url.endswith("/comments"):
                return _Resp(200, data=[])
            return _Resp(200, text=DIFF, data={"head": {"sha": "abc"}, "base": {"ref": "main"}})

        async def post(self, url, headers=None, json=None):
            calls.append(("POST", url, json))
            if url.endswith("/chat/completions"):
                if json["model"] != pr.OPENROUTER_FALLBACK_MODEL:
                    return _Resp(429, text='{"error":{"message":"rate limited"}}', data={"error": {"message": "rate limited"}})
                return _Resp(200, data={"choices": [{"message": {"content": structured_reply}}]})
            return _Resp(201, data={})

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _FallbackClient)
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "openrouter/thinkingmachines/inkling-2-small:free")
    result = _review()
    assert result["status"] == "completed"  # nosec B101
    llm_posts = [c[2]["model"] for c in calls if c[0] == "POST" and c[1].endswith("/chat/completions")]
    assert llm_posts == [
        "thinkingmachines/inkling-2-small:free",
        "openrouter/free",
        "thinkingmachines/inkling-2-small:free",
        "openrouter/free",
    ]  # nosec B101


def test_review_falls_back_to_pr_files_on_406_large_diff(monkeypatch):
    calls = []

    class _LargeDiffClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers=None, params=None):
            calls.append(("GET", url, headers or {}))
            if url.endswith("/pulls/7") and (headers or {}).get("Accept") == "application/vnd.github.diff":
                return _Resp(406, text="diff too large")
            if url.endswith("/pulls/7/files"):
                return _Resp(200, data=[{"filename": "src/main.py", "status": "modified", "patch": "@@ -1 +1 @@\n+x = 1"}])
            if url.endswith("/comments"):
                return _Resp(200, data=[])
            return _Resp(200, data={"head": {"sha": "abc"}})

        async def post(self, url, headers=None, json=None):
            calls.append(("POST", url, json))
            if url.endswith("/chat/completions"):
                return _Resp(
                    200,
                    data={
                        "choices": [
                            {
                                "message": {
                                    "content": '{"summary":"Reviewed files","effort":1,"file_table":[],"sequence_diagram":null,"findings":[]}'
                                }
                            }
                        ]
                    },
                )
            return _Resp(201, data={})

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _LargeDiffClient)
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    result = _review()
    assert result["status"] == "completed"  # nosec B101
    assert "src/main.py" in result["diff"]  # nosec B101
    assert any("falling back to PR files patches" in line for line in result["logs"])  # nosec B101


@pytest.mark.parametrize("base", [None, "", "  "])
def test_omniroute_requires_explicit_base(monkeypatch, base):
    if base is None:
        monkeypatch.delenv("OMNIROUTE_API_BASE", raising=False)
    else:
        monkeypatch.setenv("OMNIROUTE_API_BASE", base)
    from review.pipeline import LLMCallError, call_llm

    class NoRequests:
        async def post(self, *args, **kwargs):
            pytest.fail("OmniRoute must not send a request without a configured base")

    monkeypatch.setenv("OMNIROUTE_API_KEY", FAKE_KEY)
    with pytest.raises(LLMCallError, match="OMNIROUTE_API_BASE is required"):
        asyncio.run(call_llm([], repo="o/r", pr_number=1, provider="omniroute", client=NoRequests()))


def test_omniroute_provider_builds_request_from_env(monkeypatch):
    import sandboxes.providers_review as pr

    monkeypatch.setenv("OMNIROUTE_API_BASE", "https://router.example/v1/")
    monkeypatch.setenv("CF_ACCESS_CLIENT_ID", "id.access")
    monkeypatch.setenv("CF_ACCESS_CLIENT_SECRET", "s3cret")
    url, headers, model = pr.llm_chat_request("omniroute", "my-combo", "o/r", 1)
    assert url == "https://router.example/v1/chat/completions" and model == "my-combo"
    assert headers == {"CF-Access-Client-Id": "id.access", "CF-Access-Client-Secret": "s3cret"}
    monkeypatch.delenv("CF_ACCESS_CLIENT_SECRET")
    assert pr.llm_chat_request("omniroute", "m", "o/r", 1)[1] == {}
    monkeypatch.setenv("OMNIROUTE_API_KEY", "k" * 12)
    assert pr.resolve_llm_provider("omniroute") == "omniroute" and pr.llm_key_for("omniroute")[0] == "k" * 12
