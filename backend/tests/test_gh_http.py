"""GitHub API efficiency: rate-limit-aware transport, ETag replay, and the
callers that use it to avoid wasting quota (readiness, config, permissions,
Repo Wiki, Memory bootstrap)."""
from __future__ import annotations

import asyncio
import base64
import json
import time

import httpx
import pytest

import datamodel as dm
import gh_http
import store

API = "https://api.github.com"


def _rl_headers(remaining: int, limit: int = 5000, reset_in: int = 600) -> dict[str, str]:
    return {
        "x-ratelimit-limit": str(limit),
        "x-ratelimit-remaining": str(remaining),
        "x-ratelimit-reset": str(int(time.time()) + reset_in),
        "x-ratelimit-resource": "core",
    }


def _run(handler, *requests):
    """Send ``requests`` (method, url, headers) through a gh_http client backed by ``handler``."""

    async def go():
        out = []
        async with gh_http.client(transport=httpx.MockTransport(handler), timeout=5.0) as client:
            for method, url, headers in requests:
                out.append(await client.request(method, url, headers=headers))
        return out

    return asyncio.run(go())


AUTH = {"Authorization": "Bearer tok-a"}


@pytest.fixture(autouse=True)
def _no_github_token(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


def test_records_rate_limit_headers_per_credential_without_storing_the_token():
    def handler(request):
        return httpx.Response(200, json={"ok": True}, headers=_rl_headers(4321))

    (resp,) = _run(handler, ("GET", f"{API}/repos/o/r", AUTH))
    assert resp.status_code == 200  # nosec B101
    snap = gh_http.snapshot()
    (row,) = snap["buckets"]
    assert row["remaining"] == 4321 and row["limit"] == 5000  # nosec B101
    assert row["credential"] == gh_http.token_credential_id("tok-a")  # nosec B101
    assert "tok-a" not in json.dumps(snap)  # nosec B101
    assert gh_http.background_budget_ok()  # nosec B101


def test_non_github_hosts_pass_through_untouched():
    seen = []

    def handler(request):
        seen.append(dict(request.headers))
        return httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "9999999999"})

    _run(handler, ("GET", "https://openrouter.ai/api/v1/models", AUTH), ("GET", "https://openrouter.ai/x", AUTH))
    assert len(seen) == 2  # nosec B101 - no cooldown for non-GitHub hosts
    assert gh_http.snapshot()["buckets"] == []  # nosec B101


def test_primary_limit_starts_cooldown_and_later_calls_are_refused_locally():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(403, json={"message": "API rate limit exceeded"}, headers=_rl_headers(0))

    first, second = _run(handler, ("GET", f"{API}/repos/o/r/pulls/1", AUTH), ("GET", f"{API}/repos/o/r", AUTH))
    assert first.status_code == 403  # nosec B101
    assert second.status_code == 429 and gh_http.is_local_ratelimit(second)  # nosec B101
    assert int(second.headers["retry-after"]) > 0  # nosec B101
    assert calls == ["/repos/o/r/pulls/1"]  # nosec B101 - second request never left the process
    assert not gh_http.background_budget_ok()  # nosec B101
    assert gh_http.cooldown_remaining("tok-a") > 0  # nosec B101
    # Another credential (another installation) is unaffected.
    assert gh_http.cooldown_remaining("tok-b") == 0  # nosec B101
    assert gh_http.background_budget_ok("tok-b")  # nosec B101


def test_secondary_limit_honours_retry_after():
    def handler(request):
        return httpx.Response(
            403,
            json={"message": "You have exceeded a secondary rate limit."},
            headers={"retry-after": "42", **_rl_headers(3000)},
        )

    _run(handler, ("POST", f"{API}/repos/o/r/issues/1/comments", AUTH))
    wait = gh_http.cooldown_remaining("tok-a")
    assert 30 < wait <= 42  # nosec B101
    assert gh_http.snapshot()["buckets"][0]["cooldown_reason"] == "retry-after"  # nosec B101


def test_secondary_limit_detected_from_message_without_headers():
    def handler(request):
        return httpx.Response(403, json={"message": "You have exceeded a secondary rate limit"})

    _run(handler, ("GET", f"{API}/repos/o/r", AUTH))
    assert gh_http.cooldown_remaining("tok-a") > 0  # nosec B101


def test_plain_permission_403_does_not_start_a_cooldown():
    def handler(request):
        return httpx.Response(403, json={"message": "Resource not accessible by integration"}, headers=_rl_headers(4000))

    _run(handler, ("GET", f"{API}/repos/o/r", AUTH))
    assert gh_http.cooldown_remaining() == 0  # nosec B101


def test_etag_304_is_replayed_as_the_cached_200():
    sent_inm = []

    def handler(request):
        sent_inm.append(request.headers.get("if-none-match"))
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304, headers=_rl_headers(4999))
        return httpx.Response(200, json={"number": 7, "title": "t"}, headers={"etag": '"v1"', **_rl_headers(4999)})

    first, second = _run(handler, ("GET", f"{API}/repos/o/r/pulls/7", AUTH), ("GET", f"{API}/repos/o/r/pulls/7", AUTH))
    assert sent_inm == [None, '"v1"']  # nosec B101
    assert first.json() == second.json() == {"number": 7, "title": "t"}  # nosec B101
    assert second.status_code == 200 and second.headers.get(gh_http.ETAG_REPLAY_HEADER) == "1"  # nosec B101
    assert gh_http.snapshot()["buckets"][0]["etag_hits"] == 1  # nosec B101


def test_etag_cache_is_scoped_to_the_credential():
    sent_inm = []

    def handler(request):
        sent_inm.append(request.headers.get("if-none-match"))
        return httpx.Response(200, json={"n": 1}, headers={"etag": '"v1"'})

    _run(
        handler,
        ("GET", f"{API}/repos/o/r", {"Authorization": "Bearer tok-a"}),
        ("GET", f"{API}/repos/o/r", {"Authorization": "Bearer tok-b"}),
    )
    assert sent_inm == [None, None]  # nosec B101


def test_caller_supplied_if_none_match_passes_through_unchanged():
    def handler(request):
        return httpx.Response(304)

    (resp,) = _run(handler, ("GET", f"{API}/repos/o/r/contents/.pragent.yaml", {**AUTH, "If-None-Match": '"abc"'}))
    assert resp.status_code == 304  # nosec B101


def test_low_remaining_budget_defers_background_work():
    def handler(request):
        return httpx.Response(200, json={}, headers=_rl_headers(50))

    _run(handler, ("GET", f"{API}/repos/o/r", AUTH))
    assert not gh_http.background_budget_ok()  # nosec B101
    assert not gh_http.background_budget_ok("tok-a")  # nosec B101
    assert gh_http.background_budget_ok("tok-other")  # nosec B101


def test_client_factory_respects_monkeypatched_async_client(monkeypatch):
    made = []

    class _Fake:
        def __init__(self, **kwargs):
            made.append(kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Fake)
    gh_http.client(timeout=3.0)
    assert made == [{"timeout": 3.0}]  # nosec B101


def test_app_jwt_credentials_share_one_bucket():
    jwt_a = "Bearer eyJhbGciOi.eyJpYXQiOjF9.sig1"
    jwt_b = "Bearer eyJhbGciOi.eyJpYXQiOjJ9.sig2"
    assert gh_http.credential_id(jwt_a) == gh_http.credential_id(jwt_b) == "app-jwt"  # nosec B101


# ---------------------------------------------------------------------------
# Merge readiness: failure budget and sweep back-off
# ---------------------------------------------------------------------------


def test_failing_readiness_recompute_clears_dirty_marker_after_budget(monkeypatch):
    import main

    async def boom(*a, **k):
        raise RuntimeError("github down")

    monkeypatch.setattr(main, "_resolve_readiness_inputs", boom)
    store.rset(dm.dirty_key("o/r", 5), "tok", ex=3600)
    for _ in range(main._READINESS_MAX_FAILURES - 1):
        asyncio.run(main._bg_recompute_readiness("o/r", 5))
        assert store.rget(dm.dirty_key("o/r", 5)) == "tok"  # nosec B101
    asyncio.run(main._bg_recompute_readiness("o/r", 5))
    assert store.rget(dm.dirty_key("o/r", 5)) is None  # nosec B101
    assert store.rget(main._readiness_fail_key("o/r", 5, "tok")) is None  # nosec B101


def test_successful_recompute_resets_failure_count(monkeypatch):
    import main

    async def inputs(*a, **k):
        return {}, {}

    async def recompute(*a, **k):
        return {}

    monkeypatch.setattr(main, "_resolve_readiness_inputs", inputs)
    monkeypatch.setattr(main.merge_mod, "recompute_pr_readiness", recompute)
    store.rset(dm.dirty_key("o/r", 6), "tok")
    store.rset(main._readiness_fail_key("o/r", 6, "tok"), "3")
    asyncio.run(main._bg_recompute_readiness("o/r", 6))
    assert store.rget(main._readiness_fail_key("o/r", 6, "tok")) is None  # nosec B101


def test_dirty_sweep_is_deferred_while_github_is_cooling_down(monkeypatch):
    import main

    monkeypatch.setenv("GITHUB_TOKEN", "pat")
    recomputed = []

    async def fake_recompute(repo, pr, base_ref=""):
        recomputed.append((repo, pr))

    monkeypatch.setattr(main, "_bg_recompute_readiness", fake_recompute)
    store.rset(dm.dirty_key("o/r", 9), "tok", ex=3600)

    monkeypatch.setattr(gh_http, "background_budget_ok", lambda token=None: False)
    asyncio.run(main._sweep_dirty_prs())
    assert recomputed == []  # nosec B101

    monkeypatch.setattr(gh_http, "background_budget_ok", lambda token=None: True)
    asyncio.run(main._sweep_dirty_prs())
    assert recomputed == [("o/r", 9)]  # nosec B101


# ---------------------------------------------------------------------------
# Repo config negative cache
# ---------------------------------------------------------------------------


class _CountingClient:
    def __init__(self, status: int = 404, data=None):
        self.calls: list[str] = []
        self.status = status
        self.data = data or {"message": "Not Found"}

    async def get(self, url, headers=None, params=None):
        self.calls.append(url)
        return httpx.Response(self.status, json=self.data, request=httpx.Request("GET", url))

    async def aclose(self):
        pass


def test_absent_repo_config_is_cached_for_hot_paths_only():
    from review import config as cfg_mod

    client = _CountingClient(404)
    asyncio.run(cfg_mod.load_repo_config("o/r", "main", "tok", client=client, use_absent_cache=True))
    assert len(client.calls) == len(cfg_mod.ALL_CONFIG_FILENAMES)  # nosec B101
    asyncio.run(cfg_mod.load_repo_config("o/r", "main", "tok", client=client, use_absent_cache=True))
    assert len(client.calls) == len(cfg_mod.ALL_CONFIG_FILENAMES)  # nosec B101 - served from the marker
    # Reviews always look again so a newly added file is honoured.
    asyncio.run(cfg_mod.load_repo_config("o/r", "main", "tok", client=client))
    assert len(client.calls) == 2 * len(cfg_mod.ALL_CONFIG_FILENAMES)  # nosec B101
    # Another base ref is not covered by the marker.
    asyncio.run(cfg_mod.load_repo_config("o/r", "release", "tok", client=client, use_absent_cache=True))
    assert len(client.calls) == 3 * len(cfg_mod.ALL_CONFIG_FILENAMES)  # nosec B101


def test_default_branch_config_push_drops_the_absent_marker():
    import events

    store.rset(dm.repo_config_absent_key("o/r", "main"), "1", ex=600)
    payload = {
        "ref": "refs/heads/main",
        "repository": {"full_name": "o/r", "default_branch": "main"},
        "commits": [{"added": [".pragent.yaml"], "modified": [], "removed": []}],
    }
    res = asyncio.run(events.route("push", payload, "d-1"))
    assert res.get("config_invalidated") is True  # nosec B101
    assert store.rget(dm.repo_config_absent_key("o/r", "main")) is None  # nosec B101


# ---------------------------------------------------------------------------
# Collaborator permission cache
# ---------------------------------------------------------------------------


def test_collaborator_permission_lookups_are_cached(monkeypatch):
    import events

    monkeypatch.setenv("GITHUB_TOKEN", "pat")
    calls = []

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers=None):
            calls.append(url)
            perm = "write" if "alice" in url else "read"
            return httpx.Response(200, json={"permission": perm}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    for _ in range(3):
        assert asyncio.run(events._actor_has_write_permission("o/r", "alice")) is True  # nosec B101
        assert asyncio.run(events._actor_has_write_permission("o/r", "bob")) is False  # nosec B101
    assert len(calls) == 2  # nosec B101


# ---------------------------------------------------------------------------
# Repo Wiki
# ---------------------------------------------------------------------------


def test_wiki_key_file_text_is_cached_by_blob_sha():
    from wiki import service as wiki

    client = _CountingClient(200, {"encoding": "base64", "content": base64.b64encode(b"# Hello").decode()})
    for _ in range(3):
        text = asyncio.run(wiki._fetch_file_text(client, "o/r", "README.md", "main", {}, blob_sha="abc123"))
        assert text == "# Hello"  # nosec B101
    assert len(client.calls) == 1  # nosec B101


def test_merge_triggered_wiki_refreshes_are_coalesced(monkeypatch):
    import main

    runs = []

    async def fake_index(repo, force=False, **kw):
        runs.append(repo)
        return {}

    monkeypatch.setattr(main.wiki_mod, "get_wiki_settings", lambda repo: {"enabled": True, "auto_update_on_merge": True})
    monkeypatch.setattr(main.wiki_mod, "index_repo", fake_index)

    for _ in range(3):
        asyncio.run(main._bg_refresh_wiki_on_merge("o/r"))
    assert runs == ["o/r"]  # nosec B101
    assert store.rget(main._wiki_pending_key("o/r")).startswith("o/r:")  # nosec B101

    # Window still open: the trailing sweep waits.
    asyncio.run(main._sweep_pending_wiki_refreshes())
    assert runs == ["o/r"]  # nosec B101

    # Window over: one trailing refresh catches up with the later merges.
    store.rdelete(main._wiki_refresh_lock_key("o/r"))
    asyncio.run(main._sweep_pending_wiki_refreshes())
    assert runs == ["o/r", "o/r"]  # nosec B101
    assert store.rget(main._wiki_pending_key("o/r")) is None  # nosec B101


def test_wiki_refresh_on_merge_ignores_repos_that_did_not_opt_in(monkeypatch):
    import main

    runs = []

    async def fake_index(repo, force=False, **kw):
        runs.append(repo)

    monkeypatch.setattr(main.wiki_mod, "get_wiki_settings", lambda repo: {"enabled": False})
    monkeypatch.setattr(main.wiki_mod, "index_repo", fake_index)
    asyncio.run(main._bg_refresh_wiki_on_merge("o/r"))
    assert runs == [] and store.rget(main._wiki_pending_key("o/r")) is None  # nosec B101


# ---------------------------------------------------------------------------
# Memory bootstrap
# ---------------------------------------------------------------------------


def test_memory_bootstrap_lists_root_once_and_skips_absent_files():
    import memory

    files = {
        "package.json": json.dumps({"name": "x", "scripts": {"test": "vitest run"}}),
        "AGENTS.md": "- Always run the tests before opening a pull request.\n",
    }
    calls: list[str] = []

    class _Client:
        async def get(self, url, headers=None):
            calls.append(url)
            if url.endswith("/contents"):
                listing = [{"type": "file", "name": n, "path": n} for n in [*files, "README.md"]]
                listing.append({"type": "dir", "name": "src", "path": "src"})
                return httpx.Response(200, json=listing, request=httpx.Request("GET", url))
            path = url.split("/contents/", 1)[-1]
            if path in files:
                body = {"encoding": "base64", "content": base64.b64encode(files[path].encode()).decode()}
                return httpx.Response(200, json=body, request=httpx.Request("GET", url))
            raise AssertionError(f"unexpected request {url}")

    res = asyncio.run(memory.bootstrap_repo("o/r", github_token="tok", client=_Client()))
    assert len(calls) == 1 + len(files)  # nosec B101
    assert res["profile"]["test_commands"]  # nosec B101 - package.json was read


def test_client_preserves_environment_proxy_routes(monkeypatch):
    routed = []

    def transport(route):
        def handler(request):
            routed.append((request.url.host, route))
            return httpx.Response(200, headers=_rl_headers(4321))
        return httpx.MockTransport(handler)

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("NO_PROXY", "bypass.example")
    monkeypatch.setattr(httpx.AsyncClient, "_init_transport", lambda *a, **k: transport("direct"))
    monkeypatch.setattr(
        httpx.AsyncClient, "_init_proxy_transport", lambda self, proxy, **kw: transport(proxy.url.host)
    )

    async def run():
        async with gh_http.client() as client:
            await client.get(f"{API}/repos/o/r", headers=AUTH)
            await client.get("https://openrouter.ai/api/v1/models", headers=AUTH)
            await client.get("https://bypass.example")

    asyncio.run(run())
    assert routed == [
        ("api.github.com", "proxy.example"),
        ("openrouter.ai", "proxy.example"),
        ("bypass.example", "direct"),
    ]
    assert [bucket["remaining"] for bucket in gh_http.snapshot()["buckets"]] == [4321]


def test_readiness_failure_budget_cannot_consume_a_new_dirty_token(monkeypatch):
    import main

    dirty_key = dm.dirty_key("o/r", 5)
    calls = 0

    async def fail(*a, **k):
        nonlocal calls
        calls += 1
        if calls == 2:
            store.rset(dirty_key, "new")
        raise RuntimeError("github down")

    monkeypatch.setattr(main, "_READINESS_MAX_FAILURES", 2)
    monkeypatch.setattr(main, "_resolve_readiness_inputs", fail)
    store.rset(dirty_key, "old")
    for _ in range(3):
        asyncio.run(main._bg_recompute_readiness("o/r", 5))
    assert store.rget(dirty_key) == "new"
    asyncio.run(main._bg_recompute_readiness("o/r", 5))
    assert store.rget(dirty_key) is None


@pytest.mark.parametrize("cache_response", [None, 200, 304])
def test_live_config_lookup_clears_ref_absence(cache_response):
    from review import config

    absent_key = dm.repo_config_absent_key("o/r", "main")
    other_key = dm.repo_config_absent_key("o/r", "release")
    store.rset(absent_key, "1")
    store.rset(other_key, "1")
    if cache_response is not None:
        store.rset_json(dm.repo_config_key("o/r"), {
            "sha": "abc", "ref": "main", "path": ".pragent.yaml", "config": {"score_threshold": 70}, "warnings": [],
        })
    payload = {"sha": "abc", "content": base64.b64encode(b"score_threshold: 70").decode()}
    _, source = asyncio.run(config.load_repo_config_with_source(
        "o/r", "main", "tok", client=_CountingClient(cache_response or 200, payload)
    ))
    assert source == "repo"
    assert store.rget(absent_key) is None
    assert store.rget(other_key) == "1"


def test_config_push_invalidates_an_in_flight_absence_probe():
    import events
    from review import config

    class RacingClient(_CountingClient):
        async def get(self, url, headers=None, params=None):
            response = await super().get(url, headers, params)
            if len(self.calls) == len(config.CONFIG_FILENAMES):
                result = await events.route("push", {
                    "ref": "refs/heads/main",
                    "repository": {"full_name": "o/r", "default_branch": "main"},
                    "commits": [{"added": [".pragent.yaml"]}],
                }, "config-add")
                assert result["config_invalidated"]
            return response

    asyncio.run(config.load_repo_config("o/r", "main", "tok", client=RacingClient()))
    assert store.rget(dm.repo_config_absent_key("o/r", "main")) is None


@pytest.mark.parametrize("first_attempt", ["merge", "sweep"])
def test_wiki_retries_failures_and_keeps_merges_during_refresh(monkeypatch, first_attempt):
    import main

    repo = "o/r"
    pending_key = main._wiki_pending_key(repo)
    lock_key = main._wiki_refresh_lock_key(repo)
    attempts = 0

    async def index(repo, force):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("index failed")
        if attempts == 2:
            await main._bg_refresh_wiki_on_merge(repo)

    monkeypatch.setattr(main.wiki_mod, "get_wiki_settings", lambda repo: {"enabled": True, "auto_update_on_merge": True})
    monkeypatch.setattr(main.wiki_mod, "index_repo", index)
    if first_attempt == "merge":
        asyncio.run(main._bg_refresh_wiki_on_merge(repo))
    else:
        store.rset(pending_key, repo)
        asyncio.run(main._sweep_pending_wiki_refreshes())

    pending = store.rget(pending_key)
    assert pending
    store.rdelete(lock_key)
    asyncio.run(main._sweep_pending_wiki_refreshes())
    assert store.rget(pending_key) not in (None, pending)
    store.rdelete(lock_key)
    asyncio.run(main._sweep_pending_wiki_refreshes())
    assert attempts == 3
    assert store.rget(pending_key) is None


def test_memory_bootstrap_probes_unlisted_files_at_directory_limit():
    import memory
    from memory.service import BOOTSTRAP_FILES

    calls = []

    class Client:
        async def get(self, url, headers=None):
            if url.endswith("/contents"):
                return httpx.Response(200, json=[
                    {"type": "file", "path": f"filler{i}"} for i in range(1_000)
                ])
            path = url.split("/contents/", 1)[1]
            calls.append(path)
            if path == "package.json":
                content = base64.b64encode(b'{"scripts":{"test":"vitest run"}}').decode()
                return httpx.Response(200, json={"encoding": "base64", "content": content})
            return httpx.Response(404)

    result = asyncio.run(memory.bootstrap_repo("o/r", github_token="tok", client=Client()))
    assert set(calls) == set(BOOTSTRAP_FILES)
    assert result["profile"]["test_commands"]


def test_legacy_config_without_warnings_is_reparsed_even_for_same_sha():
    from review import config

    store.rset_json(dm.repo_config_key("o/r"), {
        "sha": "abc", "ref": "main", "path": ".pragent.yaml", "config": {"score_threshold": 70},
    })
    payload = {"sha": "abc", "content": base64.b64encode(b"score_threshold: 80\nprofle: chill").decode()}
    cfg = asyncio.run(config.load_repo_config("o/r", "main", "tok", client=_CountingClient(200, payload)))
    assert cfg.score_threshold == 80 and any("profle" in warning for warning in cfg.warnings)


def test_invalid_repo_gate_reaches_enforcement_instead_of_shadow():
    from review import config
    from workflow.gate import gate_mode

    payload = {"sha": "abc", "content": base64.b64encode(b"workflow_gate: enfroce").decode()}
    cfg = asyncio.run(config.load_repo_config("o/r", "main", "tok", client=_CountingClient(200, payload)))
    merged = config.merge_agent_and_repo_config({}, cfg)
    with pytest.raises(ValueError):
        gate_mode(merged["workflow_gate"])
