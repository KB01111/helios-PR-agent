"""Sandbox execution/routing fixes: test_command plumbing, honest exec, billing, doctor."""
import asyncio
import shutil
import subprocess  # nosec B404
import sys
import types
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import doctor
import main
import runtime_settings as rs
import sandboxes.providers_review as review_mod
import sandboxes.providers_vercel as vercel_mod
import store
from sandboxes.providers_box import UpstashBoxProvider
from sandboxes.providers_vercel import _build_command as vercel_build_command
from sandboxes.router import SandboxRouter

SANDBOX_ENV = (
    "SANDBOX_DEFAULT_PROVIDER", "CODESANDBOX_API_TOKEN", "CODESANDBOX_TOKEN", "CSB_API_KEY",
    "HELIOS_CODESANDBOX_EXEC", "HELIOS_NODE_BIN", "VERCEL_TOKEN", "VERCEL_API_TOKEN",
    "UPSTASH_BOX_API_KEY", "BACKEND_API_TOKEN",
)


@pytest.fixture(autouse=True)
def _clean_sandbox_env(monkeypatch):
    for name in SANDBOX_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "BACKEND_API_TOKEN", "")


@pytest.fixture()
def fake_review(monkeypatch):
    calls = []

    async def fake_run(self, agent_config, pr_context):
        calls.append((agent_config, pr_context))
        return {
            "provider": "review_only", "status": "completed", "logs": ["review ok"],
            "diff": "diff", "cpu_seconds": 0.0, "pr_comment_posted": True,
            "findings": [{"title": "Example finding"}],
            "review_posted": True,
            "reviewed_sha": pr_context["sha"],
        }

    monkeypatch.setattr(review_mod.ReviewOnlyProvider, "run", fake_run)
    return calls


# ---- _repo_test_command ----------------------------------------------------

def test_repo_test_command_first_non_empty(monkeypatch):
    monkeypatch.setattr(
        main.memory_mod, "get_repo_profile",
        lambda repo: {"test_commands": ["", "  ", "  pytest -q  ", "npm test"]},
    )
    assert main._repo_test_command("o/r") == "pytest -q"  # nosec B101


def test_repo_test_command_no_profile_or_empty(monkeypatch):
    monkeypatch.setattr(main.memory_mod, "get_repo_profile", lambda repo: None)
    assert main._repo_test_command("o/r") == ""  # nosec B101
    monkeypatch.setattr(main.memory_mod, "get_repo_profile", lambda repo: {"test_commands": []})
    assert main._repo_test_command("o/r") == ""  # nosec B101
    monkeypatch.setattr(main.memory_mod, "get_repo_profile", lambda repo: {})
    assert main._repo_test_command("o/r") == ""  # nosec B101


def test_repo_test_command_rejects_unsafe_or_long(monkeypatch):
    monkeypatch.setattr(
        main.memory_mod, "get_repo_profile",
        lambda repo: {"test_commands": ["pytest\nrm -rf /"]},
    )
    assert main._repo_test_command("o/r") == ""  # nosec B101
    monkeypatch.setattr(
        main.memory_mod, "get_repo_profile",
        lambda repo: {"test_commands": ["x" * 501]},
    )
    assert main._repo_test_command("o/r") == ""  # nosec B101
    monkeypatch.setattr(
        main.memory_mod, "get_repo_profile",
        lambda repo: {"test_commands": ["pytest\x07"]},
    )
    assert main._repo_test_command("o/r") == ""  # nosec B101


def test_repo_test_command_never_raises(monkeypatch):
    def boom(repo):
        raise RuntimeError("store down")

    monkeypatch.setattr(main.memory_mod, "get_repo_profile", boom)
    assert main._repo_test_command("o/r") == ""  # nosec B101


# ---- dispatch_run ----------------------------------------------------------

def test_dispatch_run_fills_test_command_and_persists_execution(monkeypatch):
    seen = {}

    class Router:
        def __init__(self, *a, **k):
            pass

        async def run_pr_agent(self, agent_cfg, pr):
            seen.update(pr)
            return {
                "status": "completed_fallback", "provider": "codesandbox", "logs": ["ran"],
                "diff": "", "cpu_seconds": 3.0, "pr_comment_posted": False,
                "execution": {"exit_code": 0, "command": ["pytest -q"]},
            }

    import sandboxes.router as router_mod

    monkeypatch.setattr(router_mod, "SandboxRouter", Router)
    monkeypatch.setattr(main.runtime_settings, "refresh", lambda: None)
    monkeypatch.setattr(
        main.memory_mod, "get_repo_profile",
        lambda repo: {"test_commands": ["pytest -q"]},
    )
    store.rset_json("run:r-dispatch", {"run_id": "r-dispatch", "status": "queued", "logs": []})
    main.dispatch_run(
        {"id": "a1", "runtime_mode": "ephemeral"},
        {"repo": "o/r", "pr_number": 7, "sha": "a" * 40},
        "r-dispatch",
    )
    assert seen["test_command"] == "pytest -q"  # nosec B101
    assert seen["run_id"] == "r-dispatch"  # nosec B101
    record = store.rget_json("run:r-dispatch")
    assert record["sha"] == "a" * 40  # nosec B101
    assert record["execution"] == {"exit_code": 0, "command": ["pytest -q"]}  # nosec B101


# ---- manual queued review --------------------------------------------------

def test_manual_queued_preserves_ephemeral_mode_and_job_fields(monkeypatch):
    monkeypatch.setenv("BACKEND_API_TOKEN", "admin-tok")
    monkeypatch.setattr(main.runtime_settings, "refresh", lambda: None)
    captured = {}

    def fake_enqueue(cfg, pr_job, run_id):
        captured["cfg"] = dict(cfg)
        captured["pr_job"] = dict(pr_job)
        captured["run_id"] = run_id
        return True

    monkeypatch.setattr(main, "enqueue_dispatch", fake_enqueue)

    async def fake_find_agent(repo):
        return {
            "id": "eph-agent", "name": "Eph", "runtime_mode": "ephemeral",
            "target_repos": ["Owner/Repo"], "tenant_id": "default",
        }

    monkeypatch.setattr(main, "_find_repo_agent", fake_find_agent)

    async def fake_head_meta(repo, pr_number, fallback_title):
        return ("c" * 40, "feature", "Title")

    monkeypatch.setattr(main, "_fetch_pr_head_meta", fake_head_meta)
    monkeypatch.setattr(main, "_repo_test_command", lambda repo: "pytest -q")

    out = TestClient(main.app).post(
        "/repos/Owner/Repo/pulls/9/review",
        headers={"Authorization": "Bearer admin-tok"},
        json={"queued": True, "force_full": True},
    )
    assert out.status_code == 200, out.text  # nosec B101
    body = out.json()
    assert body["status"] == "queued" and body["durable"] is True  # nosec B101
    assert captured["cfg"]["runtime_mode"] == "ephemeral"  # not forced to review_only  # nosec B101
    assert captured["pr_job"] == {  # nosec B101
        "repo": "Owner/Repo", "pr_number": 9, "sha": "c" * 40,
        "action": "manual", "force_full": True, "test_command": "pytest -q",
    }
    record = store.rget_json(f"run:{body['run_id']}")
    assert record["agent_id"] == "eph-agent"  # nosec B101
    assert record["sha"] == "c" * 40  # nosec B101
    assert record["status"] == "queued"  # nosec B101


# ---- config_status ---------------------------------------------------------

def test_config_status_csb_alias_and_exec_enabled(monkeypatch):
    monkeypatch.setattr(main.runtime_settings, "refresh", lambda *a, **k: None)
    monkeypatch.setenv("CSB_API_KEY", "csb-token-123456")
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")
    body = TestClient(main.app).get("/config/status").json()
    assert body["codesandbox"]["configured"] is True  # nosec B101
    assert body["codesandbox"]["exec_enabled"] is True  # nosec B101

    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "0")
    body = TestClient(main.app).get("/config/status").json()
    assert body["codesandbox"]["exec_enabled"] is False  # nosec B101


# ---- runtime_settings ------------------------------------------------------

def test_runtime_settings_codesandbox_exec_validation():
    assert "HELIOS_CODESANDBOX_EXEC" in rs.PLAIN_KEYS  # nosec B101
    assert rs._clean_value("HELIOS_CODESANDBOX_EXEC", "1") == "1"  # nosec B101
    assert rs._clean_value("HELIOS_CODESANDBOX_EXEC", "0") == "0"  # nosec B101
    with pytest.raises(rs.SettingsError, match="HELIOS_CODESANDBOX_EXEC must be 0 or 1"):
        rs._clean_value("HELIOS_CODESANDBOX_EXEC", "2")
    with pytest.raises(rs.SettingsError, match="HELIOS_CODESANDBOX_EXEC must be 0 or 1"):
        rs._clean_value("HELIOS_CODESANDBOX_EXEC", "true")


# ---- doctor ----------------------------------------------------------------

def _doctor_ids():
    return {p["id"]: p for p in doctor._sandbox_problems()}


def test_doctor_codesandbox_provider_unconfigured(monkeypatch):
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "codesandbox")
    problems = _doctor_ids()
    assert problems["sandbox_provider_unconfigured"]["severity"] == "error"  # nosec B101
    assert "CODESANDBOX_API_TOKEN" in problems["sandbox_provider_unconfigured"]["fix"]  # nosec B101


def test_doctor_codesandbox_exec_disabled_warning(monkeypatch):
    monkeypatch.setenv("CSB_API_KEY", "csb-token")
    problems = _doctor_ids()
    assert problems["codesandbox_exec_disabled"]["severity"] == "warning"  # nosec B101
    assert "HELIOS_CODESANDBOX_EXEC=1" in problems["codesandbox_exec_disabled"]["fix"]  # nosec B101


def test_doctor_codesandbox_node_and_sdk_missing(monkeypatch):
    monkeypatch.setenv("CSB_API_KEY", "csb-token")
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    assert "codesandbox_node_missing" in _doctor_ids()  # nosec B101

    class _FakePath:
        def __init__(self, *args):
            self.parent = self

        def __truediv__(self, other):
            return self

        def exists(self):
            return False

    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(doctor, "Path", _FakePath)
    problems = _doctor_ids()
    assert problems["codesandbox_sdk_missing"]["severity"] == "error"  # nosec B101
    assert "npm ci" in problems["codesandbox_sdk_missing"]["fix"]  # nosec B101


def test_doctor_no_sandbox_config_no_problems():
    assert doctor._sandbox_problems() == []  # nosec B101


def test_doctor_respects_codesandbox_helper_override(monkeypatch, tmp_path):
    helper = tmp_path / "custom-helper.mjs"
    monkeypatch.setenv("CSB_API_KEY", "csb-token")
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")
    monkeypatch.setenv("HELIOS_CODESANDBOX_HELPER", str(helper))
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/node")
    assert "codesandbox_helper_missing" in _doctor_ids()  # nosec B101
    helper.touch()
    assert _doctor_ids() == {}  # nosec B101


# ---- vercel _build_command + exec honesty ----------------------------------

AGENT = {"id": "reviewer", "name": "Reviewer"}
CTX = {"repo": "o/r", "pr_number": 7, "sha": "a" * 40}


@pytest.fixture()
def local_sandbox(tmp_path):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("local sandbox tests require sh")
    git = tmp_path / "git"
    git.write_bytes(
        b'#!/bin/sh\n'
        b'case "$1" in\n'
        b'    clone) mkdir work ;;\n'
        b'    fetch) : > fetched ;;\n'
        b'    checkout) test -f fetched ;;\n'
        b'esac\n'
    )
    git.chmod(0o755)

    def run(command):
        # Commands are constructed from local test fixtures.
        return subprocess.run(  # nosec B603
            [shell, "-c", 'export PATH="$PWD:$PATH"; exec "$@"', "sandbox", *command],
            cwd=tmp_path,
            capture_output=True, text=True, timeout=5,
        )

    return run


def test_vercel_build_command_without_test_command_uses_default():
    cmd = vercel_build_command(AGENT, CTX)
    assert "npm run lint || npm test" in cmd  # nosec B101


class _Resp:
    def __init__(self, status, data=None):
        self.status_code = status
        self._data = data or {}
        self.content = b"{}"
        self.text = str(self._data)

    def json(self):
        return self._data


@pytest.mark.parametrize("exit_code", [0, 7, None, "http_error"])
def test_vercel_exec_checks_status(monkeypatch, fake_review, local_sandbox, exit_code):
    calls = []

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, params=None, json=None):
            calls.append(("POST", url))
            if url.endswith("/exec"):
                if exit_code == "http_error":
                    return _Resp(500, {"error": "boom"})
                await asyncio.sleep(0.02)
                proc = local_sandbox(json["command"])
                assert proc.returncode == (exit_code or 0)  # nosec B101
                return _Resp(200, {"exitCode": None if exit_code is None else proc.returncode,
                                   "stdout": proc.stdout})
            return _Resp(201, {"id": "sb-1234567890"})

        async def delete(self, url, headers=None, params=None):
            calls.append(("DELETE", url))
            return _Resp(204)

    monkeypatch.setattr(vercel_mod.httpx, "AsyncClient", FakeClient)
    monkeypatch.setenv("VERCEL_TOKEN", "vercel-token")
    _assert_ephemeral_result("vercel_sandbox", exit_code, fake_review)
    assert any(kind == "DELETE" for kind, _url in calls)  # nosec B101


# ---- box provider ----------------------------------------------------------

@pytest.mark.parametrize("mode", ["ephemeral", "interactive"])
@pytest.mark.parametrize("exit_code", [0, 7])
def test_box_provider_checks_status(monkeypatch, fake_review, local_sandbox, exit_code, mode):
    created = {}
    deleted = []

    class FakeExec:
        async def command(self, cmd):
            await asyncio.sleep(0.02)  # real exec takes measurable time; round(elapsed, 2) > 0
            proc = local_sandbox(["sh", "-c", cmd])
            assert proc.returncode == exit_code  # nosec B101
            return SimpleNamespace(status="completed", result=proc.stdout, exit_code=proc.returncode)

    class FakeBox:
        def __init__(self):
            self.exec = FakeExec()

        @classmethod
        async def create(cls, **kwargs):
            created.update(kwargs)
            return cls()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def delete(self):
            deleted.append(True)

    fake_module = types.ModuleType("upstash_box")
    fake_module.AsyncEphemeralBox = FakeBox
    monkeypatch.setitem(sys.modules, "upstash_box", fake_module)
    monkeypatch.setenv("UPSTASH_BOX_API_KEY", "box-key")

    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "box")
    _assert_ephemeral_result("upstash_box", exit_code, fake_review, mode)
    assert created == {"api_key": "box-key", "runtime": "node", "ttl": 600}  # nosec B101
    assert deleted == [True]  # nosec B101


def _assert_ephemeral_result(provider, exit_code, review_calls, mode="ephemeral"):
    # Printing far more than the limit must not SIGPIPE a successful command
    # or hide a failing one. Include stderr and a shell pipeline in the command.
    code = exit_code if isinstance(exit_code, int) else 0
    ctx = {**CTX, "test_command": f"echo test-output >&2; seq 1 1000000 | cat; exit {code}"}
    agent = {**AGENT, "runtime_mode": mode}
    router = SandboxRouter(None)
    result = asyncio.run(router.run_pr_agent(agent, ctx))
    assert result["provider"] == provider  # nosec B101
    review_context = {**ctx, "pin_review_head": True} if exit_code == 0 else ctx
    assert review_calls == [(agent, review_context)]  # nosec B101
    assert result["findings"] == [{"title": "Example finding"}]  # nosec B101
    assert result["review_posted"] and result["diff"] == "diff"  # nosec B101
    if exit_code == 0:
        assert result["status"] == "completed"  # nosec B101
        assert result["execution"]["exit_code"] == 0  # nosec B101
        assert result["execution"]["sha"] == ctx["sha"]  # nosec B101
        output = result["execution"]["stdout"].splitlines()
        assert output[:2] == ["test-output", "1"] and "40" not in output  # nosec B101
        assert router._get_usage(provider) == result["cpu_seconds"] > 0  # nosec B101
    else:
        assert result["status"] == "completed_fallback"  # nosec B101
        assert "execution" not in result  # nosec B101
        assert router._get_usage(provider) == result["cpu_seconds"] == 0.0  # nosec B101


def test_box_checkout_prefers_queued_sha():
    from sandboxes.providers_box import _build_script

    assert f"git fetch origin {CTX['sha']}" in _build_script(AGENT, CTX)  # nosec B101
    assert "git fetch origin pull/7/head" in _build_script(AGENT, {**CTX, "sha": ""})  # nosec B101


def test_router_omits_sandbox_output_from_review_of_another_revision(monkeypatch):
    import sandboxes.providers_box as box_mod

    box = {"provider": "upstash_box", "status": "completed", "executed_sha": CTX["sha"], "diff": "command output"}
    review = {"provider": "review_only", "status": "completed", "reviewed_sha": "b" * 40, "diff": "other diff"}
    monkeypatch.setattr(box_mod, "UpstashBoxProvider", _fake_provider_class("upstash_box", box))
    monkeypatch.setattr(review_mod, "ReviewOnlyProvider", _fake_provider_class("review_only", review))

    result = asyncio.run(SandboxRouter(None).run_pr_agent({"runtime_mode": "interactive"}, CTX))

    assert result["reviewed_sha"] == "b" * 40  # nosec B101
    assert result["diff"] == "other diff" and "execution" not in result  # nosec B101


def test_box_provider_missing_key_falls_back(monkeypatch, fake_review):
    monkeypatch.delenv("UPSTASH_BOX_API_KEY", raising=False)
    result = asyncio.run(UpstashBoxProvider().run(AGENT, CTX))
    assert result["provider"] == "upstash_box"  # nosec B101
    assert result["status"] == "completed_fallback"  # nosec B101
    assert result["cpu_seconds"] == 0.0  # nosec B101
    assert any("missing" in line for line in result["logs"])  # nosec B101


def test_box_provider_has_no_rest_fallback():
    assert not hasattr(UpstashBoxProvider, "_run_via_rest")  # nosec B101


# ---- router billing --------------------------------------------------------

def _fake_provider_class(name, result):
    class Fake:
        provider_name = name

        async def run(self, agent_config, pr_context):
            return dict(result)

    return Fake


def _patch_providers(monkeypatch, csb_result):
    import sandboxes.providers_box as box_mod
    import sandboxes.providers_codesandbox as csb_mod
    import sandboxes.providers_vercel as vercel_pkg

    monkeypatch.setattr(csb_mod, "CodeSandboxProvider", _fake_provider_class("codesandbox", csb_result))
    monkeypatch.setattr(vercel_pkg, "VercelSandboxProvider", _fake_provider_class(
        "vercel_sandbox",
        {"provider": "vercel_sandbox", "status": "completed", "logs": [], "diff": "",
         "cpu_seconds": 5.0, "pr_comment_posted": False}))
    monkeypatch.setattr(box_mod, "UpstashBoxProvider", _fake_provider_class(
        "upstash_box",
        {"provider": "upstash_box", "status": "completed", "logs": [], "diff": "",
         "cpu_seconds": 5.0, "pr_comment_posted": False}))
    monkeypatch.setattr(review_mod, "ReviewOnlyProvider", _fake_provider_class(
        "review_only",
        {"provider": "review_only", "status": "completed", "logs": [], "diff": "",
         "cpu_seconds": 0.0, "pr_comment_posted": False}))


def test_router_bills_verified_codesandbox_completed_fallback(monkeypatch):
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "codesandbox")
    _patch_providers(monkeypatch, {
        "provider": "codesandbox", "status": "completed_fallback", "logs": ["verified"],
        "diff": "", "cpu_seconds": 7.5, "pr_comment_posted": False,
        "execution": {"exit_code": 0},
    })
    router = SandboxRouter(None)
    result = asyncio.run(router.run_pr_agent({"id": "a", "runtime_mode": "ephemeral"}, CTX))
    assert result["status"] == "completed_fallback"  # nosec B101
    assert router._get_usage("codesandbox") == 7.5  # nosec B101


def test_router_does_not_bill_unverified_codesandbox_fallback(monkeypatch):
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "codesandbox")
    _patch_providers(monkeypatch, {
        "provider": "codesandbox", "status": "completed_fallback", "logs": ["unverified"],
        "diff": "", "cpu_seconds": 7.5, "pr_comment_posted": False,
        "execution": {"exit_code": 1},
    })
    router = SandboxRouter(None)
    asyncio.run(router.run_pr_agent({"id": "a", "runtime_mode": "ephemeral"}, CTX))
    assert router._get_usage("codesandbox") == 0.0  # nosec B101
