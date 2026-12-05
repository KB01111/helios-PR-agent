"""Design add-on agent: settings, UI detection, screenshots, router and comment."""
import asyncio
import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import github_app
import events
import main
import store
from design.config import changed_ui_files, is_ui_file
from design.provider import _upsert_comment, run_design_review
from design.prompt import (
    build_design_prompt,
    design_marker,
    normalize_review,
    parse_review,
    render_design_comment,
)
from design.capture import (
    CaptureUnavailable,
    _read_results,
    build_capture_script,
    capture_plan,
    fetch_archive,
    preview_origin,
)
from design.screenshots import upload_screenshots
from datamodel import DesignSettings
from sandboxes.router import SandboxRouter
from review.pipeline import LLMCallError

HEAD = "a" * 40
BASE = "b" * 40


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.delenv("BACKEND_API_TOKEN", raising=False)
    return TestClient(main.app)


def test_design_agent_defaults_and_round_trip(client):
    created = client.post("/agents", json={
        "name": "Visual QA",
        "agent_kind": "design",
        "runtime_mode": "ephemeral",
        "design": {"routes": ["/settings"], "themes": "dark", "viewports": ["mobile"],
                   "project_dir": "apps/web", "ready_selector": "[data-ready]", "analyze_images": True},
    })
    assert created.status_code == 200, created.text  # nosec B101
    agent = created.json()
    assert agent["agent_kind"] == "design"  # nosec B101
    assert agent["design"]["routes"] == ["/settings"]  # nosec B101
    assert agent["design"]["themes"] == "dark"  # nosec B101
    assert agent["design"]["viewports"] == ["mobile"]  # nosec B101
    assert agent["design"]["preview_url"].startswith("http://")  # nosec B101
    assert agent["design"]["screenshots"] is True  # nosec B101

    got = client.get(f"/agents/{agent['id']}").json()
    assert got["agent_kind"] == "design"  # nosec B101
    assert got["design"]["routes"] == ["/settings"]  # nosec B101
    assert got["design"]["project_dir"] == "apps/web"
    assert got["design"]["ready_selector"] == "[data-ready]"
    assert got["design"]["analyze_images"] is True


def test_code_agent_still_defaults_to_code_kind(client):
    agent = client.post("/agents", json={"name": "Code"}).json()
    assert agent["agent_kind"] == "code"  # nosec B101
    assert agent["design"]["enabled"] is True  # nosec B101


def test_stored_agent_without_kind_reads_as_code(client):
    store.rset_json("agent:legacy", {"id": "legacy", "name": "Legacy"})
    got = client.get("/agents/legacy").json()
    assert got["agent_kind"] == "code"  # nosec B101
    assert got["design"]["ui_globs"]  # nosec B101


@pytest.mark.parametrize("bad", [
    {"design": {"routes": ["bad route"]}},
    {"design": {"routes": ["//example.test"]}},
    {"design": {"project_dir": "apps/../web"}},
    {"design": {"viewports": "desktop"}},
])
def test_invalid_design_settings_are_rejected(client, bad):
    res = client.post("/agents", json={"name": "x", "agent_kind": "design", **bad})
    assert res.status_code == 422  # nosec B101


def test_ui_file_detection():
    assert is_ui_file("src/App.tsx")  # nosec B101
    assert is_ui_file("src/styles/theme.css")  # nosec B101
    assert is_ui_file("tailwind.config.ts")  # nosec B101
    assert is_ui_file("docs/button.stories.mdx") is False  # nosec B101
    assert is_ui_file("backend/main.py") is False  # nosec B101
    assert is_ui_file("src/screens/Checkout.tsx", ["src/screens/**"])  # nosec B101


def test_capture_script_builds_theme_viewport_routes():
    settings = DesignSettings(
        routes=["/", "/settings"],
        themes="dark",
        viewports=["mobile"],
        max_screenshots=4,
        preview_url="http://localhost:3000",
    )
    plan = capture_plan(settings)
    assert plan[0] == {"name": "view-1.png", "route": "/", "theme": "dark",
                       "viewport": "mobile", "width": 390, "height": 844}
    assert plan[1]["route"] == "/settings"
    script = build_capture_script(settings, "/work folder")
    assert "cd '/work folder'" in script
    assert "tar -xzf source.tar.gz" in script
    assert "http://localhost:3000" in script


@pytest.mark.parametrize("url", ["javascript:alert(1)", "https://example.test", "http://u@localhost", "http://localhost/app"])
def test_capture_rejects_non_loopback_preview_origins(url):
    with pytest.raises(CaptureUnavailable):
        preview_origin(url)


def test_capture_reads_only_expected_bounded_pngs():
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    plan = capture_plan(DesignSettings(routes=["/settings/a-b?tab=ui#anchor", "/failed"]))
    responses = {
        "results.json": json.dumps([
            {"name": "view-1.png"}, {"name": "view-2.png"}, {"name": "view-3.png", "reason": "HTTP 404"},
            {"name": "../unexpected.png"},
        ]).encode(),
        "view-1.png": png,
        "view-2.png": b"not-png",
    }

    async def read_file(name, limit):
        return responses[name][:limit]

    shots, failures = asyncio.run(_read_results(read_file, plan))
    assert shots[0]["route"] == "/settings/a-b?tab=ui#anchor"
    assert base64.b64decode(shots[0]["data"]) == png
    assert [item["reason"] for item in failures] == ["capture incomplete", "HTTP 404", "capture incomplete"]


def test_normalize_and_render_design_comment():
    review = parse_review(json.dumps({
        "verdict": "needs-work",
        "summary": "Dark mode contrast regressed.",
        "score": 72,
        "scores": {"consistency": 80, "accessibility": 55, "responsiveness": 90},
        "observations": [
            {"severity": "major", "area": "accessibility", "file": "src/Button.tsx",
             "line": 22, "message": "Muted text is too light.", "suggestion": "Use text-muted-foreground."},
            {"severity": "nit", "area": "unknown", "message": "Tiny spacing drift."},
        ],
        "wins": ["Nice focus rings."],
    }))
    assert review is not None  # nosec B101
    assert review["verdict"] == "warn"  # nosec B101
    assert review["observations"][1]["severity"] == "low"  # nosec B101
    assert review["observations"][1]["area"] == "consistency"  # nosec B101

    body = render_design_comment(
        agent_name="Visual QA",
        pr_context={"repo": "o/r", "pr_number": 1},
        review=review,
        screenshots=[{"name": "light-desktop-home.png", "url": "https://raw.githubusercontent.com/o/r/b/x.png",
                      "theme": "light", "viewport": "desktop", "route": "/"}],
        marker=design_marker("visual-qa"),
    )
    assert design_marker("visual-qa") in body  # nosec B101
    assert "Design review · Visual QA" in body  # nosec B101
    assert "src/Button.tsx:22" in body  # nosec B101
    assert "https://raw.githubusercontent.com/o/r/b/x.png" in body  # nosec B101
    assert "does not affect merge readiness" in body  # nosec B101


def test_design_prompt_stays_in_design_scope():
    settings = DesignSettings()
    prompt, patches = build_design_prompt(
        {"repo": "o/r", "pr_number": 1, "title": "T", "action": "opened"},
        [{"filename": "src/App.tsx", "status": "modified", "additions": 3, "deletions": 1,
          "patch": "+<div className='p-2' />"}],
        settings,
    )
    assert "Changed UI files" in prompt  # nosec B101
    assert "src/App.tsx" in prompt  # nosec B101
    assert "+<div className='p-2' />" in prompt  # nosec B101
    assert patches == {"src/App.tsx": "+<div className='p-2' />"}


def test_design_agents_are_not_chat_participants():
    assert main._match_comment_agents(  # nosec B101
        [{"id": "d", "agent_kind": "design", "target_repos": ["*"]}], "o/r") == []


def test_design_addon_cannot_be_chosen_for_default_code_review(client):
    store.rset_json("agent:a-design", {"id": "a-design", "agent_kind": "design", "target_repos": ["o/r"]})
    assert asyncio.run(main._find_repo_agent("o/r")) is None
    result = events.sync_installed_repos_to_agents(added=["o/r", "o/new"])
    assert result["agent_created"]
    assert set(result["newly_enabled"]) == {"o/r", "o/new"}
    assert asyncio.run(main._find_repo_agent("o/r"))["id"] == "default-reviewer"
    events.sync_installed_repos_to_agents(removed=["o/r"])
    design = store.rget_json("agent:a-design")
    assert design["design"]["enabled"] is False
    assert not main._agent_matches(design, "o/new", "opened", None)


def test_router_routes_design_agents_to_screenshots(monkeypatch):
    calls = []

    async def fake_run(self, agent_config, pr_context, *, capture_provider=None):
        calls.append(capture_provider)
        return {
            "provider": "vercel_sandbox", "status": "completed", "logs": ["ok"], "diff": "",
            "cpu_seconds": 12.0, "capture_attempted": True, "pr_comment_posted": True, "review_posted": True,
            "design_review": {"verdict": "pass"}, "screenshots": [{"name": "a.png"}],
        }

    monkeypatch.setattr("design.provider.DesignReviewProvider.run", fake_run)
    router = SandboxRouter(None)
    result = asyncio.run(router.run_pr_agent(
        {"id": "design", "agent_kind": "design", "runtime_mode": "ephemeral"},
        {"repo": "o/r", "pr_number": 7, "sha": "abc"},
    ))
    assert calls == ["vercel_sandbox"]  # nosec B101
    assert result["provider"] == "vercel_sandbox"  # nosec B101
    assert result["sandbox_provider"] == "vercel_sandbox"  # nosec B101
    assert router._get_usage("vercel_sandbox") == 12.0  # nosec B101


def test_router_does_not_repeat_a_failed_design_run(monkeypatch):
    calls = []

    async def fake_run(self, agent_config, pr_context, *, capture_provider=None):
        calls.append(capture_provider)
        return {
            "status": "failed", "logs": ["model unavailable"], "cpu_seconds": 7.0,
            "capture_attempted": True, "pr_comment_posted": False,
        }

    monkeypatch.setattr("design.provider.DesignReviewProvider.run", fake_run)
    router = SandboxRouter(None)
    result = asyncio.run(router.run_pr_agent(
        {"id": "design", "agent_kind": "design", "runtime_mode": "ephemeral"},
        {"repo": "o/r", "pr_number": 8, "sha": "def"},
    ))
    assert calls == ["vercel_sandbox"]
    assert result["status"] == "failed"
    assert router._get_usage("vercel_sandbox") == 7.0


class _Resp:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data
        self.content = b"{}" if data is not None else b""

    def json(self):
        return self._data

    @property
    def text(self):
        return json.dumps(self._data or {})


class _FakeGitHub:
    def __init__(self):
        self.posted = []

    async def get(self, url, headers=None, params=None):
        if url.endswith("/pulls/7"):
            return _Resp(200, {"title": "Design PR", "body": "Theme update",
                               "base": {"sha": BASE}, "head": {"sha": HEAD}})
        if url.endswith("/pulls/7/files"):
            return _Resp(200, [{
                "filename": "src/Button.tsx", "status": "modified", "additions": 2,
                "deletions": 1, "patch": "+<button className='p-2' />",
            }])
        if url.endswith("/issues/7/comments"):
            return _Resp(200, [])
        return _Resp(404)

    async def post(self, url, headers=None, json=None):
        self.posted.append((url, json))
        if url.endswith("/issues/7/comments"):
            return _Resp(201, {"html_url": "https://github.com/o/r/pull/7#issuecomment-1"})
        if url.endswith("/check-runs"):
            return _Resp(201, {"id": 1})
        return _Resp(404)

    async def patch(self, url, headers=None, json=None):
        return _Resp(200, {"html_url": "https://github.com/o/r/pull/7#issuecomment-1"})

    async def aclose(self):
        return None


def test_design_review_posts_sticky_comment_and_check(monkeypatch):
    async def fake_token(repo):
        return "ghp_test", "pat"

    async def fake_llm(messages, json_mode):
        return json.dumps({
            "verdict": "warn",
            "summary": "Spacing is inconsistent in dark mode.",
            "score": 74,
            "scores": {"consistency": 70, "accessibility": 80, "responsiveness": 72},
            "observations": [{
                "severity": "medium", "area": "spacing", "file": "src/Button.tsx", "line": 4,
                "message": "Padding drifted from the 8px scale.", "suggestion": "Use p-2.",
            }],
            "wins": ["Improved focus ring."],
        })

    monkeypatch.setattr(github_app, "token_for_repo", fake_token)
    fake = _FakeGitHub()
    result = asyncio.run(run_design_review(
        {"id": "visual-qa", "name": "Visual QA", "agent_kind": "design",
         "design": {"enabled": True, "screenshots": False}},
        {"repo": "o/r", "pr_number": 7, "sha": HEAD, "title": "Design PR", "action": "opened"},
        capture_provider="review_only",
        github_client=fake,
        llm_call=fake_llm,
    ))
    assert result["status"] == "completed"  # nosec B101
    assert result["pr_comment_posted"] is True  # nosec B101
    comment_posts = [body for url, body in fake.posted if url.endswith("/issues/7/comments")]
    assert comment_posts and design_marker("visual-qa") in comment_posts[0]["body"]  # nosec B101
    assert "8px scale" in comment_posts[0]["body"]  # nosec B101
    assert any(url.endswith("/check-runs") for url, _ in fake.posted)  # nosec B101


def test_design_review_skips_non_ui_pull_request(monkeypatch):
    async def fake_token(repo):
        return "ghp_test", "pat"

    class BackendOnly(_FakeGitHub):
        async def get(self, url, headers=None, params=None):
            if url.endswith("/pulls/7/files"):
                return _Resp(200, [{"filename": "backend/main.py", "status": "modified",
                                    "additions": 1, "deletions": 0, "patch": "+x = 1"}])
            return await super().get(url, headers=headers, params=params)

    monkeypatch.setattr(github_app, "token_for_repo", fake_token)
    fake = BackendOnly()
    result = asyncio.run(run_design_review(
        {"id": "visual-qa", "name": "Visual QA", "agent_kind": "design",
         "design": {"screenshots": False}},
        {"repo": "o/r", "pr_number": 7, "sha": HEAD, "action": "opened"},
        capture_provider="review_only",
        github_client=fake,
        llm_call=lambda messages, json_mode: None,
    ))
    assert result["status"] == "completed_no_comment"  # nosec B101
    assert result["design_review"]["verdict"] == "skip"  # nosec B101
    assert not fake.posted  # nosec B101


@pytest.mark.parametrize("supports_images", [True, False])
def test_design_reviews_capture_then_publish_with_truthful_coverage(monkeypatch, supports_images):
    async def token(repo):
        return "ghp_test", "app"

    async def archive(client, repo, sha, headers):
        assert sha == HEAD
        return b"fixture"

    async def capture(provider, settings, views, source, logs):
        assert source == b"fixture"
        assert provider == "vercel_sandbox"
        return [{**views[0], "data": "aW1hZ2U="}], [{**views[1], "reason": "HTTP 404"}], "Chromium could not finish the capture."

    async def upload(client, **kwargs):
        assert kwargs["head_sha"] == HEAD
        assert kwargs["private"] is True
        return [{**{k: v for k, v in kwargs["shots"][0].items() if k != "data"},
                 "url": "https://github.com/o/r/blob/pr-agent-design/view-1.png"}]

    calls = []

    async def model(messages, json_mode):
        content = messages[-1]["content"]
        calls.append(content)
        if isinstance(content, list):
            assert content[1]["image_url"]["url"] == "data:image/png;base64,aW1hZ2U="
            if not supports_images:
                raise LLMCallError("unsupported")
        return json.dumps({
            "verdict": "fail",
            "summary": "Settings spacing needs adjustment.",
            "score": 40,
            "observations": [
                {"severity": "high", "screenshot": "view-1.png", "message": "Primary action is clipped."},
                {"file": "src/Button.tsx", "line": 999, "message": "Check padding."},
                {"file": "other.tsx", "screenshot": "view-999.png", "message": "Unverified."},
            ],
        })

    monkeypatch.setattr(github_app, "token_for_repo", token)
    monkeypatch.setattr("design.provider.fetch_archive", archive)
    monkeypatch.setattr("design.provider.run_capture", capture)
    monkeypatch.setattr("design.provider.upload_screenshots", upload)
    github = _FakeGitHub()
    result = asyncio.run(run_design_review(
        {"id": "ui", "design": {"analyze_images": True}}, {"repo": "o/r", "pr_number": 7, "sha": HEAD},
        capture_provider="vercel_sandbox", github_client=github, llm_call=model,
    ))
    assert result["status"] == "completed"
    assert len(calls) == (1 if supports_images else 2)
    assert result["design_coverage"]["model_images"] == int(supports_images)
    assert result["design_coverage"]["attached"] == 1
    assert result["design_review"]["verdict"] == ("fail" if supports_images else "warn")
    assert all(o["line"] is None for o in result["design_review"]["observations"])
    comment, check = [body for _, body in github.posted]
    assert "HTTP 404" in comment["body"]
    assert "Chromium could not finish the capture." in comment["body"]
    assert "Open screenshot" in comment["body"]
    assert "Unverified." not in comment["body"]
    assert "aW1hZ2U=" not in str(result) + str(comment)
    assert check["conclusion"] == "neutral"


def test_source_archive_uses_exact_sha_without_forwarding_auth():
    def handle(request):
        if request.url.host == "api.github.com":
            assert request.url.path == f"/repos/o/r/tarball/{HEAD}"
            assert request.headers["authorization"] == "Bearer fixture"
            return httpx.Response(302, headers={"location": "https://codeload.github.com/o/r/tar.gz/fixture"})
        assert request.url.host == "codeload.github.com"
        assert "authorization" not in request.headers
        return httpx.Response(200, content=b"\x1f\x8bfixture")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await fetch_archive(client, "o/r", HEAD, {"Authorization": "Bearer fixture"})

    assert asyncio.run(run()) == b"\x1f\x8bfixture"


def test_stale_design_run_does_not_replace_the_comment(monkeypatch):
    async def token(repo):
        return "ghp_test", "app"

    monkeypatch.setattr(github_app, "token_for_repo", token)
    github = _FakeGitHub()
    result = asyncio.run(run_design_review(
        {"id": "ui"}, {"repo": "o/r", "pr_number": 7, "sha": BASE}, github_client=github,
    ))
    assert result["status"] == "completed_stale"
    assert github.posted == []


def test_private_screenshot_upload_uses_repository_links_and_reuses_blob():
    files = set()

    def handle(request):
        if "/git/ref/heads/" in request.url.path:
            return httpx.Response(200)
        assert request.url.path.startswith(f"/repos/o/r/contents/.pr-agent/design/pr-7/{HEAD}/")
        if request.method == "PUT":
            files.add(request.url.path)
            return httpx.Response(201)
        return httpx.Response(200 if request.url.path in files else 404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            args = dict(repo="o/r", base_sha=BASE, head_sha=HEAD, pr_number=7, agent_key="design",
                        private=True, shots=[{"name": "view-1.png", "data": "aW1hZ2U="}], headers={}, logs=[])
            first = await upload_screenshots(client, **args)
            assert await upload_screenshots(client, **args) == first
            return first

    shots = asyncio.run(run())
    assert shots[0]["url"].startswith("https://github.com/o/r/blob/pr-agent-design/")
    assert not shots[0]["image_url"]
    assert "data" not in shots[0]
    assert len(files) == 1


def test_renaming_out_of_ui_preserves_the_original_record():
    renamed = {"filename": "docs/button.txt", "previous_filename": "src/Button.tsx", "status": "renamed"}
    assert changed_ui_files([renamed])[0] is renamed


def test_default_reviewer_creation_preserves_conflicting_design_agent():
    agent = {"id": "default-reviewer", "name": "Visual QA", "agent_kind": "design"}
    store.rset_json("agent:default-reviewer", agent)
    result = events.sync_installed_repos_to_agents(["o/r"])
    assert result["agent_created"] is False
    assert result["newly_enabled"] == []
    assert store.rget_json("agent:default-reviewer") == agent


def test_marker_keeps_unambiguous_legacy_identity_and_distinguishes_collisions():
    assert design_marker("visual-qa") == "<!-- pr-agent-control:design:visual-qa -->"
    ids = ["a" * 64, "a" * 65, "test one", "test_one", "pr-agent", ""]
    assert len({design_marker(agent_id) for agent_id in ids}) == len(ids)


def test_prompt_evidence_excludes_omitted_paths_and_lines():
    files = [{"filename": f"{n}.tsx", "patch": "@@ -0,0 +1,2 @@\n+" + "x" * 2200 + "\n+hidden"}
             for n in range(21)]
    prompt, patches = build_design_prompt({}, files, DesignSettings())
    assert "omitted from this prompt" in prompt
    assert "20.tsx" not in patches
    review = parse_review(json.dumps({
        "verdict": "fail", "summary": "There may be a regression.",
        "observations": [
            {"severity": "high", "file": "20.tsx", "message": "Omitted file."},
            {"severity": "low", "file": "0.tsx", "line": 2, "message": "Omitted line."},
        ],
    }), patches=patches)
    assert review["verdict"] == "warn"
    assert [(item["file"], item["line"]) for item in review["observations"]] == [("0.tsx", None)]


def test_sticky_publication_serializes_github_writes(monkeypatch):
    monkeypatch.setattr(github_app, "app_id", lambda: "1")
    marker = design_marker("visual-qa")

    async def run():
        entered_patch, release_patch, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        current = BASE
        writes = []
        lookups = []

        class GitHub:
            async def get(self, url, **kwargs):
                if url.endswith("/comments"):
                    lookups.append(current)
                    return _Resp(200, [{"id": 1, "body": marker + "\n", "performed_via_github_app": {"id": 1}}])
                return _Resp(200, {"head": {"sha": current}})

            async def patch(self, url, *, json, **kwargs):
                if json["body"] == "older":
                    entered_patch.set()
                    await release_patch.wait()
                writes.append(json["body"])
                return _Resp(200, {})

        github = GitHub()
        old = asyncio.create_task(_upsert_comment(github, "O/R", 7, {}, marker, "older", [], sha=BASE, auth_kind="app"))
        await entered_patch.wait()
        current = HEAD

        async def publish_new():
            second_started.set()
            await _upsert_comment(github, "o/r", 7, {}, marker, "newer", [], sha=HEAD, auth_kind="app")

        newer = asyncio.create_task(publish_new())
        await second_started.wait()
        try:
            # A yielded lock acquisition is allowed; comment lookup must wait.
            await asyncio.wait_for(asyncio.shield(newer), timeout=0.05)
        except TimeoutError:
            pass
        assert lookups == [BASE]
        release_patch.set()
        await asyncio.gather(old, newer)
        assert writes == ["older", "newer"]

    asyncio.run(asyncio.wait_for(run(), timeout=2))


def test_upload_transport_error_keeps_prior_links_and_conflict_retry():
    attempts = 0

    def handle(request):
        nonlocal attempts
        if "/git/ref/heads/" in request.url.path:
            return httpx.Response(200)
        if "view-2-" in request.url.path:
            raise httpx.ReadTimeout("lookup timed out")
        if request.method == "PUT":
            attempts += 1
            return httpx.Response(409 if attempts == 1 else 201)
        return httpx.Response(404)

    async def run():
        logs = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            shots = await upload_screenshots(
                client, repo="o/r", base_sha=BASE, head_sha=HEAD, pr_number=7, agent_key="design",
                private=False, shots=[{"name": f"view-{i}.png", "data": "aW1hZ2U="} for i in (1, 2)],
                headers={}, logs=logs,
            )
        assert [shot["name"] for shot in shots] == ["view-1.png"]
        assert attempts == 2
        assert any("transport error" in line for line in logs)

    asyncio.run(run())


@pytest.mark.parametrize("attached", [False, True])
def test_failed_model_requires_an_attached_screenshot(monkeypatch, attached):
    async def token(repo):
        return "ghp_test", "app"

    async def archive(*args):
        return b"archive"

    async def capture(provider, settings, views, source, logs):
        return [{**views[0], "data": "aW1hZ2U="}], [], ""

    async def model(messages, json_mode):
        raise LLMCallError("unavailable")

    async def upload(client, **kwargs):
        return [{**kwargs["shots"][0], "url": "https://github.com/o/r/blob/branch/view.png"}] if attached else []

    monkeypatch.setattr(github_app, "token_for_repo", token)
    monkeypatch.setattr("design.provider.fetch_archive", archive)
    monkeypatch.setattr("design.provider.run_capture", capture)
    monkeypatch.setattr("design.provider.upload_screenshots", upload)
    github = _FakeGitHub()
    result = asyncio.run(run_design_review(
        {"id": "ui"}, {"repo": "o/r", "pr_number": 7, "sha": HEAD},
        capture_provider="vercel_sandbox", github_client=github, llm_call=model,
    ))
    assert result["design_coverage"]["attached"] == int(attached)
    assert result["status"] == ("completed" if attached else "failed")
    if attached:
        [(url, payload)] = github.posted
        assert "/comments" in url
        assert "review model was unavailable" in payload["body"]
    else:
        assert github.posted == []


@pytest.mark.parametrize("executor", ["vercel", "box"])
@pytest.mark.parametrize("stage,manifest_exists", [(25, True), (25, False), (24, True)])
def test_capture_executors_recover_only_after_capture_starts(monkeypatch, executor, stage, manifest_exists):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import upstash_box
    from vercel import api, sandbox

    from design.capture import _exec_box, _exec_vercel

    settings = DesignSettings()
    views = capture_plan(settings)
    files = {
        "results.json": json.dumps([{"name": views[0]["name"]}]).encode(),
        views[0]["name"]: b"\x89PNG\r\n\x1a\n" + b"x" * 25,
    }
    if not manifest_exists:
        del files["results.json"]
    reads = []
    active = False

    @asynccontextmanager
    async def vercel_read(name, mode):
        assert active
        reads.append(name)
        if name not in files:
            raise sandbox.SandboxPathNotFoundError(name, operation="read", cwd=None, cause=None)
        yield SimpleNamespace(read=AsyncMock(return_value=files[name]))

    async def box_read(path, **kwargs):
        assert active
        name = path.rsplit("/", 1)[-1]
        reads.append(name)
        if name not in files:
            raise upstash_box.BoxError("missing", 404)
        return base64.b64encode(files[name])

    class Box:
        cwd = "/work"
        fs = SimpleNamespace(open=vercel_read, write_bytes=AsyncMock())
        files = SimpleNamespace(read=AsyncMock(side_effect=box_read), upload=AsyncMock())
        exec = SimpleNamespace(command=AsyncMock(return_value=SimpleNamespace(status="completed", result=str(stage))))
        run_command = AsyncMock(return_value=SimpleNamespace(returncode=stage))
        delete = AsyncMock()

        async def __aenter__(self):
            nonlocal active
            active = True
            return self

        async def __aexit__(self, *exc):
            nonlocal active
            active = False

    @asynccontextmanager
    async def session(**kwargs):
        yield

    if executor == "vercel":
        monkeypatch.delenv("VERCEL_TOKEN", raising=False)
        monkeypatch.delenv("VERCEL_API_TOKEN", raising=False)
        monkeypatch.setenv("VERCEL_OIDC_TOKEN", "fixture")
        monkeypatch.setattr(api, "session", session)
        monkeypatch.setattr(sandbox, "create_sandbox", lambda **kwargs: Box())
        run = _exec_vercel(settings, views, {})
    else:
        monkeypatch.setenv("UPSTASH_BOX_API_KEY", "fixture")
        monkeypatch.setattr(upstash_box.AsyncEphemeralBox, "create", AsyncMock(return_value=Box()))
        run = _exec_box(settings, views, {}, [])

    if stage != 25:
        with pytest.raises(CaptureUnavailable, match="preview did not start"):
            asyncio.run(run)
        assert reads == []
    else:
        shots, failures, error = asyncio.run(run)
        assert "Chromium could not finish" in error
        assert [shot["name"] for shot in shots] == ([views[0]["name"]] if manifest_exists else [])
        assert [failure["reason"] for failure in failures] == ["capture incomplete"] * (len(views) - len(shots))
        assert not active
