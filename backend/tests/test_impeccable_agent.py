"""Impeccable UI-quality add-on: settings, scanner plumbing, report and routing."""
import asyncio
import io
import json
import tarfile

import pytest
from fastapi.testclient import TestClient

import github_app
import main
from datamodel import ImpeccableSettings, is_addon_kind
from impeccable.provider import auto_scan_provider, run_impeccable_review
from impeccable.report import (
    added_lines, build_review, impeccable_marker, normalize_findings, relativize, render_comment,
)
from impeccable.runner import (
    ScanUnavailable, build_scan_script, detect_args, extract_local, parse_detect_output,
    safe_scan_path, scan_paths,
)
from sandboxes.router import SandboxRouter

HEAD = "a" * 40
PATCH = "@@ -1,3 +1,4 @@\n a\n+<div style='border-left:4px'>\n b\n c"


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.delenv("BACKEND_API_TOKEN", raising=False)
    return TestClient(main.app)


def raw(rule="side-tab", file="/tmp/work/src/Card.tsx", line=2, **extra):
    return {"antipattern": rule, "name": "Side-tab accent border", "description": "d", "severity": "warning",
            "category": "slop", "file": file, "line": line, "snippet": "border-left: 4px", **extra}


# -- settings & routing helpers ---------------------------------------------

def test_agent_round_trip_and_kind_helpers(client):
    created = client.post("/agents", json={
        "name": "UI polish", "agent_kind": "impeccable", "runtime_mode": "ephemeral",
        "impeccable": {"scope": ["Type", "layout"], "ignore_rules": ["overused-font"], "max_listed": 5},
    })
    assert created.status_code == 200, created.text  # nosec B101
    agent = created.json()
    assert agent["agent_kind"] == "impeccable"  # nosec B101
    assert agent["impeccable"]["scope"] == ["type", "layout"]  # nosec B101
    assert is_addon_kind("impeccable") and is_addon_kind("design") and not is_addon_kind("code")  # nosec B101


@pytest.mark.parametrize("bad", [
    {"scope": ["type; rm -rf"]}, {"ignore_rules": ["bad rule"]}, {"project_dir": "../x"},
])
def test_settings_reject_unsafe_values(bad):
    with pytest.raises(ValueError):
        ImpeccableSettings(**bad)


def test_disabled_impeccable_agent_does_not_match():
    agent = {"agent_kind": "impeccable", "impeccable": {"enabled": False}, "target_repos": ["*"]}
    assert main._agent_matches(agent, "o/r", "opened", None) is False  # nosec B101
    agent["impeccable"]["enabled"] = True
    assert main._agent_matches(agent, "o/r", "opened", None) is True  # nosec B101


def test_auto_scan_provider_follows_runtime_mode():
    s = ImpeccableSettings()
    assert auto_scan_provider({"runtime_mode": "ephemeral"}, s) == "vercel_sandbox"  # nosec B101
    assert auto_scan_provider({"runtime_mode": "interactive"}, s) == "upstash_box"  # nosec B101
    assert auto_scan_provider({"runtime_mode": "review_only"}, s) == "local"  # nosec B101
    assert auto_scan_provider({}, ImpeccableSettings(sandbox="none")) == "none"  # nosec B101


# -- runner -----------------------------------------------------------------

def test_scan_path_safety_and_selection():
    assert safe_scan_path("app/(auth)/[id]/page.tsx")  # nosec B101
    for bad in ["../x.tsx", "-rf.tsx", "/etc/x.tsx", "a;b.tsx", "a$(x).tsx", "a\\b.tsx", ".env.tsx"]:
        assert not safe_scan_path(bad), bad  # nosec B101
    s = ImpeccableSettings(project_dir="apps/web", max_files=2)
    files = [
        {"filename": "apps/web/src/A.tsx", "status": "modified"},
        {"filename": "apps/web/src/B.css", "status": "removed"},
        {"filename": "apps/web/src/C.vue", "status": "added"},
        {"filename": "apps/web/src/D.svelte", "status": "added"},
        {"filename": "other/E.tsx", "status": "added"},
        {"filename": "apps/web/README.md", "status": "added"},
    ]
    assert scan_paths(files, s) == ["src/A.tsx", "src/C.vue"]  # nosec B101


def test_scan_script_quotes_paths_and_pins_package():
    s = ImpeccableSettings(scope=["type"], design_system=False, project_dir="apps/web")
    script = build_scan_script(s, "/box", ["src/a b.tsx", "app/(x)/p.tsx"])
    assert "impeccable@4.13.1" in script and "'./src/a b.tsx'" in script  # nosec B101
    assert "'./app/(x)/p.tsx'" in script and "--scope type" in script  # nosec B101
    assert "--no-design-system" in script and "cd work/apps/web" in script  # nosec B101
    assert detect_args(s, ["a.css"])[:3] == ["detect", "--json", "--no-advisory"]  # nosec B101


def test_parse_detect_output_exit_codes():
    assert parse_detect_output("0", b"[]") == []  # nosec B101
    assert parse_detect_output("2", json.dumps([raw()]).encode())[0]["antipattern"] == "side-tab"  # nosec B101
    for code, out in [("1", b"[]"), ("127", b""), ("2", b"not json"), ("0", b'"x"')]:
        with pytest.raises(ScanUnavailable):
            parse_detect_output(code, out)


def test_extract_local_is_selective_and_safe(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        def add(name, data=b"x"):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        add("o-r-abc/src/Card.tsx")
        add("o-r-abc/DESIGN.md")
        add("o-r-abc/big.bin", b"y" * 100)
        add("o-r-abc/../escape.css")
        link = tarfile.TarInfo("o-r-abc/src/link.css")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tar.addfile(link)
    extract_local(buf.getvalue(), str(tmp_path), ["src/Card.tsx"])
    names = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert names == ["DESIGN.md", "src/Card.tsx"]  # nosec B101
    assert not (tmp_path.parent / "escape.css").exists()  # nosec B101


# -- report -----------------------------------------------------------------

def test_added_lines_tracks_right_side_numbers():
    patch = "@@ -1,3 +1,4 @@\n a\n+b\n-c\n d\n@@ -10,1 +11,2 @@\n x\n+y"
    assert added_lines(patch) == {2, 12}  # nosec B101
    assert added_lines(None) == set()  # nosec B101


def test_normalize_maps_sandbox_paths_and_drops_bad_rows():
    rows = [raw(file="/vercel/sandbox/work/src/Card.tsx"), raw(rule="overused-font"), "junk",
            raw(rule="bad rule!"), {"antipattern": "x", "file": 1}]
    out = normalize_findings(rows, known=["src/Card.tsx"], prefix="apps/web/", ignore_rules=["overused-font"])
    assert [f["file"] for f in out] == ["apps/web/src/Card.tsx"]  # nosec B101
    assert out[0]["line"] == 2 and out[0]["severity"] == "warning"  # nosec B101
    assert relativize("C:\\w\\src\\a.css", ["C:\\w"]) == "src/a.css"  # nosec B101


def test_build_review_separates_new_existing_and_elsewhere():
    files = [{"filename": "src/Card.tsx", "patch": PATCH}, {"filename": "src/Old.css"}]
    findings = normalize_findings(
        [raw(file="src/Card.tsx", line=2), raw(file="src/Card.tsx", line=1, rule="gradient-text"),
         raw(file="src/Old.css", line=3), raw(file="src/Untouched.css", line=1),
         raw(file="src/Card.tsx", line=2)],  # duplicate
        known=["src/Card.tsx", "src/Old.css"])
    review = build_review(findings, files, scanned=2)
    assert (review["new_total"], review["existing_total"], review["elsewhere"]) == (1, 2, 1)  # nosec B101
    assert review["verdict"] == "warn" and review["new"][0]["line"] == 2  # nosec B101
    clean = build_review([], files, scanned=2)
    assert clean["verdict"] == "pass" and "no UI anti-patterns" in clean["summary"]  # nosec B101


def test_render_comment_has_marker_links_and_escapes():
    files = [{"filename": "src/Card (1).tsx", "patch": PATCH}]
    f = normalize_findings([raw(file="src/Card (1).tsx", name="A|B")], known=["src/Card (1).tsx"])
    f[0]["snippet"] = "x`y"
    review = build_review(f, files, scanned=1)
    marker = impeccable_marker("ui-polish")
    body = render_comment(agent_name="UI polish", repo="o/r", sha=HEAD, review=review, marker=marker)
    assert body.startswith(marker + "\n")  # nosec B101
    assert f"blob/{HEAD}/src/Card%20%281%29.tsx#L2" in body or "Card%20" in body  # nosec B101
    assert "A|B" not in body and "non-blocking" in body  # nosec B101
    assert impeccable_marker("x_y") != impeccable_marker("x-y")  # nosec B101


# -- provider ---------------------------------------------------------------

class _Resp:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data
        self.content = b"{}" if data is not None else b""

    def json(self):
        return self._data


class _FakeGitHub:
    def __init__(self, files=None, head=HEAD):
        self.posted = []
        self.head = head
        self.files = files if files is not None else [
            {"filename": "src/Card.tsx", "status": "modified", "patch": PATCH},
            {"filename": "server/app.py", "status": "modified", "patch": "+x"},
        ]

    async def get(self, url, headers=None, params=None):
        if url.endswith("/pulls/7"):
            return _Resp(200, {"title": "t", "base": {"sha": "b" * 40}, "head": {"sha": self.head}})
        if url.endswith("/pulls/7/files"):
            return _Resp(200, self.files)
        if url.endswith("/issues/7/comments"):
            return _Resp(200, [])
        return _Resp(404)

    async def post(self, url, headers=None, json=None):
        self.posted.append((url, json))
        if url.endswith("/issues/7/comments"):
            return _Resp(201, {"html_url": "https://github.com/o/r/pull/7#issuecomment-9"})
        return _Resp(201, {"id": 1})

    async def patch(self, url, headers=None, json=None):
        return _Resp(200, {"html_url": "https://github.com/o/r/pull/7#issuecomment-9"})

    async def aclose(self):
        return None


@pytest.fixture()
def token(monkeypatch):
    async def fake(repo):
        return "ghp_test", "pat"
    monkeypatch.setattr(github_app, "token_for_repo", fake)


def _run(scanner, github=None, cfg=None):
    return asyncio.run(run_impeccable_review(
        {"id": "ui-polish", "name": "UI polish", "agent_kind": "impeccable", **(cfg or {})},
        {"repo": "o/r", "pr_number": 7, "sha": HEAD},
        scan_provider="local", github_client=github or _FakeGitHub(), scanner=scanner,
    ))


def test_review_posts_sticky_comment_and_non_blocking_check(token, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/npx")
    seen = {}

    async def scanner(provider, settings, paths, archive, logs):
        seen["paths"] = paths
        return [raw(file="/w/src/Card.tsx", line=2)]

    github = _FakeGitHub()
    result = _run(scanner, github)
    assert result["status"] == "completed" and result["pr_comment_posted"] is True  # nosec B101
    assert seen["paths"] == ["src/Card.tsx"]  # python file is not scanned  # nosec B101
    assert result["impeccable_review"]["new_total"] == 1  # nosec B101
    assert result["design_comment_url"].endswith("issuecomment-9")  # nosec B101
    comment = next(b for u, b in github.posted if u.endswith("/issues/7/comments"))
    assert impeccable_marker("ui-polish") in comment["body"]  # nosec B101
    check = next(b for u, b in github.posted if u.endswith("/check-runs"))
    assert check["conclusion"] == "neutral" and check["name"].startswith("PR Agent")  # nosec B101


def test_clean_scan_reports_success_check(token, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/npx")

    async def scanner(*args):
        return []

    github = _FakeGitHub()
    result = _run(scanner, github)
    assert result["impeccable_review"]["verdict"] == "pass"  # nosec B101
    assert next(b for u, b in github.posted if u.endswith("/check-runs"))["conclusion"] == "success"  # nosec B101


def test_non_ui_pr_and_scan_failures_post_nothing(token, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/npx")

    async def never(*args):
        raise AssertionError("scanner must not run")

    backend_only = _FakeGitHub(files=[{"filename": "server/app.py", "status": "modified"}])
    assert _run(never, backend_only)["status"] == "completed_no_comment"  # nosec B101
    assert backend_only.posted == []  # nosec B101

    async def broken(*args):
        raise ScanUnavailable("The Impeccable detector could not scan one or more files.")

    github = _FakeGitHub()
    failed = _run(broken, github)
    assert failed["status"] == "failed" and github.posted == []  # nosec B101
    assert any("could not scan" in line for line in failed["logs"])  # nosec B101


def test_stale_head_is_not_published(token, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/npx")

    async def scanner(*args):
        return [raw(file="src/Card.tsx")]

    github = _FakeGitHub(head="c" * 40)
    result = asyncio.run(run_impeccable_review(
        {"id": "ui"}, {"repo": "o/r", "pr_number": 7, "sha": HEAD},
        scan_provider="local", github_client=github, scanner=scanner))
    assert result["status"] == "completed_stale" and github.posted == []  # nosec B101


def test_local_scan_without_npx_explains_itself(token, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    result = asyncio.run(run_impeccable_review(
        {"id": "ui"}, {"repo": "o/r", "pr_number": 7, "sha": HEAD},
        scan_provider="local", github_client=_FakeGitHub()))
    assert result["status"] == "failed"  # nosec B101
    assert any("npx is not available" in line for line in result["logs"])  # nosec B101


# -- router -----------------------------------------------------------------

def test_router_dispatches_impeccable_agents_and_tracks_sandbox_quota(monkeypatch):
    calls = []

    async def fake_run(self, agent_config, pr_context, *, scan_provider=None):
        calls.append(scan_provider)
        return {"status": "completed", "logs": ["x"], "cpu_seconds": 4.0, "capture_attempted": True,
                "impeccable_review": {"verdict": "pass", "summary": "ok"}}

    monkeypatch.setattr("impeccable.provider.ImpeccableReviewProvider.run", fake_run)
    router = SandboxRouter()
    result = asyncio.run(router.run_pr_agent(
        {"id": "ui", "agent_kind": "impeccable", "runtime_mode": "ephemeral"}, {"repo": "o/r", "pr_number": 1}))
    assert calls == ["vercel_sandbox"]  # nosec B101
    assert result["sandbox_provider"] == "vercel_sandbox" and router._get_usage("vercel_sandbox") == 4.0  # nosec B101

    router._add_usage("vercel_sandbox", router.failover_cutoff)
    asyncio.run(router.run_pr_agent(
        {"id": "ui", "agent_kind": "impeccable", "runtime_mode": "ephemeral"}, {"repo": "o/r", "pr_number": 1}))
    assert calls[-1] == "local"  # nosec B101
