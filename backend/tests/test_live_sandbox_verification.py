"""Tests for Section 9: Live Sandbox Verification, Provider Evidence & Operator Smoke Test."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess  # nosec B404 - test-only local git fixture
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

import sandboxes.providers_review as review_mod
import sandboxes.providers_vercel as vercel_mod
from sandboxes.execution import (
    ExecutionResult,
    ExecutionStatus,
    LocalExecutionBackend,
    execution_gate_satisfied,
    provider_health_check,
    run_operator_smoke_test,
)
from sandboxes.providers_box import UpstashBoxProvider, _build_script as box_build_script
from sandboxes.providers_codesandbox import CodeSandboxProvider
from sandboxes.providers_vercel import VercelSandboxProvider, _build_command as vercel_build_command
from sandboxes.router import SandboxRouter, select_execution_provider
from workflow.verification import (
    RepoVerificationPlan,
    TestOutcomeClass as OutcomeClass,
    VerificationCategory,
    build_repo_verification_plan,
    classify_test_outcome,
    compare_perf,
    plan_verification,
)

SHA = "a" * 40
SECRET_GH_TOKEN = "ghp_superSecretPrivateRepoToken987654321"  # nosec B105 - synthetic test token

ALL_PROVIDER_ENV = (
    "VERCEL_TOKEN",
    "VERCEL_API_TOKEN",
    "VERCEL_TEAM_ID",
    "VERCEL_PROJECT_ID",
    "UPSTASH_BOX_API_KEY",
    "CODESANDBOX_API_TOKEN",
    "CODESANDBOX_TOKEN",
    "CSB_API_KEY",
    "HELIOS_CODESANDBOX_EXEC",
    "HELIOS_CODESANDBOX_HELPER",
    "HELIOS_NODE_BIN",
    "HELIOS_LOCAL_SANDBOX",
    "SANDBOX_DEFAULT_PROVIDER",
    "GITHUB_TOKEN",
    "GH_TOKEN",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in ALL_PROVIDER_ENV:
        monkeypatch.delenv(key, raising=False)


def _run(coro):
    return asyncio.run(coro)


def _make_git_repo(tmp_path: Path, name: str = "repo") -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    def git(*args: str) -> str:
        return subprocess.run(  # nosec B603 B607 - local temp repo fixture
            ["git", *args], cwd=str(repo), check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "helios@example.com")
    git("config", "user.name", "Helios Test")
    git("add", ".")
    git("commit", "-qm", "initial commit")
    return repo, git("rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# 1. Repository-specific verification plan discovery
# ---------------------------------------------------------------------------


def test_python_repo_targeted_and_full_verification_plans():
    files = ["pyproject.toml", "mypy.ini", "src/calc.py", "tests/test_calc.py"]
    targeted = build_repo_verification_plan(
        files,
        changed_paths=["src/calc.py"],
        impact_flags=["logic"],
        risk_band="normal",
        budget_verification_level="targeted",
        matched_tests=["tests/test_calc.py"],
    )
    assert isinstance(targeted, RepoVerificationPlan)
    assert targeted.level == "targeted"
    assert targeted.required_isolation == "standard"
    assert targeted.matched_tests == ["tests/test_calc.py"]
    assert VerificationCategory.UNIT_TESTS in targeted.categories
    assert VerificationCategory.TYPECHECK in targeted.categories
    unit_cmds = [c for c in targeted.commands if c.category is VerificationCategory.UNIT_TESTS]
    assert len(unit_cmds) == 1
    assert unit_cmds[0].argv == ["pytest", "-q", "tests/test_calc.py"]
    assert any(c.argv == ["mypy", "."] for c in targeted.commands)
    assert targeted.estimated_duration_s > 0

    full = build_repo_verification_plan(
        files,
        changed_paths=["src/auth/rbac.py", "requirements.txt"],
        impact_flags=["auth", "security"],
        risk_band="high",
        budget_verification_level="none",  # high risk must escalate to full!
        matched_tests=["tests/test_calc.py"],
    )
    assert full.level == "full"
    assert full.required_isolation == "strict"
    assert VerificationCategory.SECURITY_SCAN in full.categories
    assert VerificationCategory.DEPENDENCY_CHECK in full.categories
    assert VerificationCategory.LINT in full.categories
    assert any(c.argv == ["pytest", "-q"] for c in full.commands)
    assert any(c.argv == ["bandit", "-q", "-r", "."] for c in full.commands)
    assert any(c.argv == ["pip-audit"] for c in full.commands)
    assert any(c.argv == ["ruff", "check", "."] for c in full.commands)


def test_node_typescript_repo_verification_plan():
    files = [
        "package.json",
        "pnpm-lock.yaml",
        "tsconfig.json",
        "vitest.config.ts",
        "playwright.config.ts",
        "src/Button.tsx",
        "src/Button.test.tsx",
    ]
    plan = build_repo_verification_plan(
        files,
        changed_paths=["src/Button.tsx"],
        impact_flags=["ui"],
        risk_band="normal",
        budget_verification_level="targeted",
        matched_tests=["src/Button.test.tsx"],
    )
    assert VerificationCategory.TYPECHECK in plan.categories
    assert VerificationCategory.BUILD in plan.categories
    assert VerificationCategory.UNIT_TESTS in plan.categories
    assert VerificationCategory.UI_SMOKE in plan.categories
    assert any(c.argv == ["npx", "tsc", "--noEmit"] for c in plan.commands)
    assert any(c.argv == ["pnpm", "run", "build"] for c in plan.commands)
    assert any(c.argv == ["npx", "vitest", "run", "src/Button.test.tsx"] for c in plan.commands)
    assert any(c.argv == ["npx", "playwright", "test"] for c in plan.commands)


def test_rust_and_dotnet_and_go_verification_plans():
    rust_plan = build_repo_verification_plan(
        ["Cargo.toml", "Cargo.lock", "src/main.rs"],
        changed_paths=["Cargo.toml"],
        risk_band="normal",
        budget_verification_level="full",
    )
    assert any(c.argv == ["cargo", "check", "--all-targets"] for c in rust_plan.commands)
    assert any(c.argv == ["cargo", "test"] for c in rust_plan.commands)
    assert any(c.argv[:2] == ["cargo", "clippy"] for c in rust_plan.commands)
    assert any(c.argv == ["cargo", "audit"] for c in rust_plan.commands)

    dotnet_plan = build_repo_verification_plan(
        ["MyService.csproj", "Program.cs"],
        risk_band="normal",
        budget_verification_level="targeted",
    )
    assert any(c.argv == ["dotnet", "build"] for c in dotnet_plan.commands)
    assert any(c.argv == ["dotnet", "test"] for c in dotnet_plan.commands)

    go_plan = build_repo_verification_plan(
        ["go.mod", "main.go"],
        risk_band="normal",
        budget_verification_level="full",
    )
    assert any(c.argv == ["go", "build", "./..."] for c in go_plan.commands)
    assert any(c.argv == ["go", "test", "./..."] for c in go_plan.commands)
    assert any(c.argv == ["go", "vet", "./..."] for c in go_plan.commands)


def test_monorepo_scoping_and_pragent_yaml_overrides():
    files = [
        "backend/pyproject.toml",
        "backend/tests/test_api.py",
        "frontend/package.json",
        "frontend/tsconfig.json",
    ]
    scoped = build_repo_verification_plan(
        files,
        changed_paths=["backend/app.py"],
        matched_tests=["backend/tests/test_api.py"],
        budget_verification_level="targeted",
    )
    assert all(c.working_dir == "backend" for c in scoped.commands)
    assert any(c.argv == ["pytest", "-q", "tests/test_api.py"] for c in scoped.commands)

    overridden = build_repo_verification_plan(
        files,
        repo_commands={
            "unit_tests": "pytest backend/tests -k smoke",
            "lint": "ruff check backend",
            "custom_security": "echo scan",
        },
        budget_verification_level="targeted",
    )
    unit_cmds = [c for c in overridden.commands if c.category is VerificationCategory.UNIT_TESTS]
    assert any(c.command == "pytest backend/tests -k smoke" and c.argv == ["pytest", "backend/tests", "-k", "smoke"] for c in unit_cmds)
    lint_cmds = [c for c in overridden.commands if c.category is VerificationCategory.LINT]
    assert len(lint_cmds) == 1
    assert lint_cmds[0].argv == ["ruff", "check", "backend"]
    assert any(".pragent.yaml" in note for note in overridden.notes)


def test_verification_level_none_and_legacy_compat():
    none_plan = build_repo_verification_plan(
        ["pyproject.toml"],
        risk_band="low",
        budget_verification_level="none",
    )
    assert none_plan.level == "none"
    assert none_plan.commands == []
    assert none_plan.required_isolation == "none"
    assert none_plan.estimated_duration_s == 0

    # Legacy helpers remain 100% compatible.
    legacy = plan_verification(["logic", "security"], risk_band="normal")
    assert "unit" in legacy.required_categories
    assert "security" in legacy.required_categories
    assert classify_test_outcome([{"outcome": "passed"}, {"outcome": "failed"}]) is OutcomeClass.LIKELY_FLAKY
    perf = compare_perf([10.0, 10.2, 10.1, 10.0], [5.0, 5.1, 5.0, 5.2])
    assert perf.verdict == "improved"


# ---------------------------------------------------------------------------
# 2. ExecutionResult evidence, gate fail-closed & safe cleanup
# ---------------------------------------------------------------------------


def test_execution_result_evidence_and_gate_fail_closed(tmp_path):
    # Gate strictly rejects review_only, unavailable, timed_out, non-zero, missing/mismatched sha.
    valid = ExecutionResult(
        provider="local",
        workspace_id="ws-1",
        code_sha_or_candidate_hash=SHA,
        command=["pytest", "-q"],
        exit_code=0,
        execution_status=ExecutionStatus.SUCCEEDED,
        outcome="passed",
        started_at="2026-12-13T00:00:00Z",
        completed_at="2026-12-13T00:00:01Z",
        artifact_hashes={"stdout": "abc123"},
        cleaned_up=True,
    )
    assert execution_gate_satisfied(valid) is True
    assert execution_gate_satisfied(valid, expected_sha=SHA) is True
    assert execution_gate_satisfied(valid, commit_sha=SHA) is True
    assert execution_gate_satisfied(valid, expected_sha="b" * 40) is False
    assert execution_gate_satisfied(valid, commit_sha="b" * 40) is False

    # Review-only provider or outcome must NEVER pass.
    assert execution_gate_satisfied(
        ExecutionResult(
            provider="review_only",
            code_sha_or_candidate_hash=SHA,
            exit_code=0,
            execution_status=ExecutionStatus.SUCCEEDED,
            outcome="review_only",
        )
    ) is False
    assert execution_gate_satisfied(
        {
            "provider": "local",
            "code_sha_or_candidate_hash": SHA,
            "exit_code": 0,
            "execution_status": "succeeded",
            "outcome": "review_only",
        }
    ) is False
    assert execution_gate_satisfied(
        {
            "provider": "local",
            "code_sha_or_candidate_hash": SHA,
            "exit_code": 0,
            "execution_status": "succeeded",
            "outcome": "timed_out",
        }
    ) is False
    assert execution_gate_satisfied(
        {
            "provider": "local",
            "code_sha_or_candidate_hash": SHA,
            "exit_code": 0,
            "execution_status": "succeeded",
            "outcome": "unavailable",
        }
    ) is False
    assert execution_gate_satisfied(
        {
            "provider": "local",
            "code_sha_or_candidate_hash": SHA,
            "commit_sha": "c" * 40,
            "exit_code": 0,
            "execution_status": "succeeded",
        }
    ) is False

    # Real local execution populates timestamps, hashes, outcome, and cleans up.
    async def scenario():
        backend = LocalExecutionBackend()
        await backend.create_workspace()
        ws = backend.workspace_path
        assert ws is not None and ws.is_dir()
        try:
            res = await backend.run(["python", "-c", "print('evidence-check')"], timeout_s=10)
            assert res.started_at is not None
            assert res.completed_at is not None
            assert res.outcome == "passed"
            assert "stdout" in res.artifact_hashes and len(res.artifact_hashes["stdout"]) == 64
            assert "stderr" in res.artifact_hashes and len(res.artifact_hashes["stderr"]) == 64
            d = res.to_dict()
            assert d["outcome"] == "passed"
            assert d["artifact_hashes"]["stdout"] == res.artifact_hashes["stdout"]
        finally:
            removed = await backend.destroy()
            assert removed is True
            assert backend.cleaned_up is True
            assert not ws.exists()

    _run(scenario())


# ---------------------------------------------------------------------------
# 3. Provider selection scoring & review_only fail-closed
# ---------------------------------------------------------------------------


def test_select_execution_provider_scoring_and_review_only_never_returned(monkeypatch):
    # With no cloud credentials and allow_local=False -> fails closed (NEVER review_only).
    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "review_only")
    empty = select_execution_provider(runtime="python", isolation="standard", allow_local=False)
    assert empty["provider"] is None
    assert empty["execution_capable"] is False
    assert empty["provider"] != "review_only"
    assert all(c["provider"] != "review_only" for c in empty["candidates"])

    # With allow_local=True and standard isolation -> selects local when no cloud creds.
    local_sel = select_execution_provider(runtime="python", isolation="standard", allow_local=True)
    assert local_sel["provider"] == "local"
    assert local_sel["execution_capable"] is True

    # Strict isolation refuses unsandboxed local!
    strict_local = select_execution_provider(runtime="python", isolation="strict", allow_local=True)
    assert strict_local["provider"] is None
    assert strict_local["execution_capable"] is False

    # Configure both Vercel and Upstash Box; score by quota + reliability.
    monkeypatch.setenv("VERCEL_TOKEN", "v-tok")
    monkeypatch.setenv("UPSTASH_BOX_API_KEY", "b-key")
    monkeypatch.setitem(sys.modules, "upstash_box", types.ModuleType("upstash_box"))

    # Upstash Box has much higher quota and reliability -> wins.
    picked = select_execution_provider(
        quota_remaining={"vercel_sandbox": 500, "upstash_box": 15000},
        reliability_scores={"vercel_sandbox": 0.4, "upstash_box": 0.98},
        runtime="node",
        isolation="strict",
        estimated_duration_s=120,
        allow_local=True,
    )
    assert picked["provider"] == "upstash_box"
    assert picked["execution_capable"] is True

    # Exhaust upstash_box quota below estimated_duration_s -> vercel_sandbox wins.
    picked2 = select_execution_provider(
        quota_remaining={"vercel_sandbox": 10000, "upstash_box": 30},
        reliability_scores={"vercel_sandbox": 0.9, "upstash_box": 0.99},
        runtime="python",
        isolation="strict",
        estimated_duration_s=120,
    )
    assert picked2["provider"] == "vercel_sandbox"

    # CodeSandbox without HELIOS_CODESANDBOX_EXEC=1 is not execution-capable.
    monkeypatch.delenv("VERCEL_TOKEN", raising=False)
    monkeypatch.delenv("UPSTASH_BOX_API_KEY", raising=False)
    monkeypatch.setenv("CODESANDBOX_API_TOKEN", "csb-tok")
    # Eligibility also requires a node binary; point it at an existing
    # executable so this provider-selection test does not depend on the host
    # PATH having Node installed.
    monkeypatch.setenv("HELIOS_NODE_BIN", sys.executable)
    csb_off = select_execution_provider(runtime="rust", allow_local=False)
    assert csb_off["provider"] is None
    assert csb_off["execution_capable"] is False

    # Enabling HELIOS_CODESANDBOX_EXEC=1 makes codesandbox eligible.
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")
    csb_on = select_execution_provider(runtime="rust", allow_local=False)
    assert csb_on["provider"] == "codesandbox"
    assert csb_on["execution_capable"] is True

    # Router wrapper uses live quota usage.
    router = SandboxRouter(None, limit=1000)
    router._add_usage("codesandbox", 950)  # only 50s remaining
    res = router.select_execution_provider(estimated_duration_s=120, allow_local=False)
    assert res["provider"] is None
    assert res["execution_capable"] is False


def test_router_preferred_chain_falls_back_to_codesandbox(monkeypatch):
    import sandboxes.providers_box as box_mod
    import sandboxes.providers_codesandbox as csb_mod
    import sandboxes.providers_review as review_mod
    import sandboxes.providers_vercel as vercel_mod
    from sandboxes import router as router_mod

    seen: list[str] = []

    async def fake_run(self, agent_config, pr_context):
        seen.append(self.provider_name)
        return {
            "provider": self.provider_name,
            "status": "completed_fallback",
            "logs": [],
            "diff": "",
            "cpu_seconds": 0.0,
            "pr_comment_posted": False,
        }

    for cls in (
        box_mod.UpstashBoxProvider,
        csb_mod.CodeSandboxProvider,
        review_mod.ReviewOnlyProvider,
        vercel_mod.VercelSandboxProvider,
    ):
        monkeypatch.setattr(cls, "run", fake_run)

    monkeypatch.setenv("SANDBOX_DEFAULT_PROVIDER", "vercel_sandbox")
    router = router_mod.SandboxRouter(None, limit=1000)
    router._add_usage("vercel_sandbox", 950)
    router._add_usage("upstash_box", 950)
    out = asyncio.run(router.run_pr_agent({"runtime_mode": "ephemeral", "id": "a1"}, {"repo": "o/r", "pr_number": 1}))
    assert seen == ["codesandbox"]  # nosec B101
    assert out["provider"] == "codesandbox"  # nosec B101


# ---------------------------------------------------------------------------
# 4. Private repo token safety & teardown on failure / timeout / cancellation
# ---------------------------------------------------------------------------


def test_vercel_private_repo_token_safety_and_teardown_on_timeout_and_cancel(monkeypatch):
    ctx = {
        "repo": "private-org/secret-repo",
        "sha": SHA,
        "test_command": "pytest -q",
        "github_token": SECRET_GH_TOKEN,
        "test_timeout_s": 0.05,
    }
    agent = {"id": "a1", "name": "Agent"}

    # Command script NEVER contains the raw token; uses GIT_ASKPASS + env + cleanup.
    cmd_str = vercel_build_command(agent, ctx)
    assert SECRET_GH_TOKEN not in cmd_str
    assert "GIT_ASKPASS" in cmd_str
    assert "unset GH_TOKEN GIT_ASKPASS" in cmd_str
    assert "https://github.com/private-org/secret-repo.git" in cmd_str

    captured_exec_payloads: list[dict] = []
    deleted_ids: list[str] = []

    class _Resp:
        def __init__(self, status: int, data: dict | None = None):
            self.status_code = status
            self._data = data or {}
            self.content = b"{}"
            self.text = json.dumps(self._data)

        def json(self):
            return self._data

    async def fake_review(self, agent_config, pr_context):
        return {
            "provider": "review_only",
            "status": "completed",
            "logs": ["review fallback ok"],
            "diff": "",
            "cpu_seconds": 0.0,
            "pr_comment_posted": False,
        }

    monkeypatch.setattr(review_mod.ReviewOnlyProvider, "run", fake_review)
    monkeypatch.setenv("VERCEL_TOKEN", "vercel-secret-tok")

    # Scenario A: timeout during exec -> teardown DELETE still executes, token not in logs.
    class SlowClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, params=None, json=None):
            if url.endswith("/exec"):
                captured_exec_payloads.append(dict(json or {}))
                await asyncio.sleep(5.0)
                return _Resp(200, {"exitCode": 0, "stdout": f"leaked {SECRET_GH_TOKEN}"})
            return _Resp(201, {"id": "sb-timeout-1"})

        async def delete(self, url, headers=None, params=None):
            deleted_ids.append(url)
            return _Resp(204)

    monkeypatch.setattr(vercel_mod.httpx, "AsyncClient", SlowClient)
    result = _run(VercelSandboxProvider().run(agent, ctx))
    assert result["status"] == "completed_fallback"
    assert any("sb-timeout-1" in url for url in deleted_ids)
    assert captured_exec_payloads[0]["env"] == {"GH_TOKEN": SECRET_GH_TOKEN}
    assert SECRET_GH_TOKEN not in " ".join(captured_exec_payloads[0]["command"])
    assert SECRET_GH_TOKEN not in json.dumps(result)

    # Scenario B: task cancellation during exec -> teardown DELETE still runs!
    deleted_ids.clear()

    async def cancel_scenario():
        task = asyncio.create_task(
            VercelSandboxProvider()._run_ephemeral(
                "vercel-secret-tok", None, None, agent, {**ctx, "test_timeout_s": 10.0}, []
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    _run(cancel_scenario())
    assert any("sb-timeout-1" in url for url in deleted_ids)

    # Scenario C: completing exec that echoes the dummy credential -> scrubbed from logs & diff.
    deleted_ids.clear()

    class CompletingClient(SlowClient):
        async def post(self, url, headers=None, params=None, json=None):
            if url.endswith("/exec"):
                return _Resp(
                    200,
                    {
                        "exitCode": 0,
                        "stdout": f"leaked {SECRET_GH_TOKEN}\nvercel-secret-tok\n---DIFF---\ndiff {SECRET_GH_TOKEN}",
                    },
                )
            return _Resp(201, {"id": "sb-complete-1"})

    monkeypatch.setattr(vercel_mod.httpx, "AsyncClient", CompletingClient)
    ok_result = _run(VercelSandboxProvider().run(agent, {**ctx, "test_timeout_s": 5.0}))
    assert any("sb-complete-1" in url for url in deleted_ids)
    assert SECRET_GH_TOKEN not in json.dumps(ok_result)
    assert "vercel-secret-tok" not in json.dumps(ok_result)


def test_box_private_repo_token_safety_and_teardown_on_timeout_and_cancel(monkeypatch):
    ctx = {
        "repo": "private-org/secret-repo",
        "pr_number": 42,
        "sha": SHA,
        "test_command": "pytest -q",
        "github_token": SECRET_GH_TOKEN,
        "test_timeout_s": 0.05,
    }
    agent = {"id": "a1", "name": "Agent"}

    script = box_build_script(agent, ctx)
    assert SECRET_GH_TOKEN not in script
    assert "GIT_ASKPASS" in script
    assert "unset GH_TOKEN GIT_ASKPASS" in script

    created_kwargs: dict = {}
    exec_commands: list[str] = []
    deleted: list[bool] = []

    class SlowExec:
        async def command(self, cmd: str):
            exec_commands.append(cmd)
            await asyncio.sleep(5.0)
            return SimpleNamespace(status="completed", result=SECRET_GH_TOKEN, exit_code=0)

    class FakeBox:
        def __init__(self):
            self.exec = SlowExec()

        @classmethod
        async def create(cls, **kwargs):
            created_kwargs.clear()
            created_kwargs.update(kwargs)
            return cls()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def delete(self):
            deleted.append(True)

    async def fake_review(self, agent_config, pr_context):
        return {
            "provider": "review_only",
            "status": "completed",
            "logs": ["review ok"],
            "diff": "",
            "cpu_seconds": 0.0,
            "pr_comment_posted": False,
        }

    fake_module = types.ModuleType("upstash_box")
    fake_module.AsyncEphemeralBox = FakeBox
    monkeypatch.setitem(sys.modules, "upstash_box", fake_module)
    monkeypatch.setattr(review_mod.ReviewOnlyProvider, "run", fake_review)
    monkeypatch.setenv("UPSTASH_BOX_API_KEY", "box-secret-key")

    # Timeout triggers teardown and keeps token out of argv/logs.
    res = _run(UpstashBoxProvider().run(agent, ctx))
    assert res["status"] == "completed_fallback"
    assert deleted == [True]
    assert created_kwargs["env"] == {"GH_TOKEN": SECRET_GH_TOKEN}
    assert all(SECRET_GH_TOKEN not in cmd for cmd in exec_commands)
    assert SECRET_GH_TOKEN not in json.dumps(res)

    # Cancellation also triggers teardown.
    deleted.clear()

    async def cancel_scenario():
        task = asyncio.create_task(
            UpstashBoxProvider()._run_via_sdk(
                "box-secret-key", agent, {**ctx, "test_timeout_s": 10.0}, []
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    _run(cancel_scenario())
    assert deleted == [True]

    # Completing exec that echoes the dummy credential -> scrubbed from logs & diff.
    deleted.clear()

    class FastExec:
        async def command(self, cmd: str):
            return SimpleNamespace(
                status="completed",
                result=f"output {SECRET_GH_TOKEN} box-secret-key\n---DIFF---\n+{SECRET_GH_TOKEN}",
                exit_code=0,
            )

    class FastBox(FakeBox):
        def __init__(self):
            self.exec = FastExec()

    fake_module.AsyncEphemeralBox = FastBox
    ok_res = _run(UpstashBoxProvider().run(agent, {**ctx, "test_timeout_s": 5.0}))
    assert deleted == [True]
    assert SECRET_GH_TOKEN not in json.dumps(ok_res)
    assert "box-secret-key" not in json.dumps(ok_res)


def test_codesandbox_passes_git_access_token_safely_and_scrubs_logs(monkeypatch):
    seen_init: dict = {}
    destroyed: list[bool] = []

    class FakeCloudBackend:
        def __init__(self, *, repo=None, git_access_token=None, **kwargs):
            seen_init["repo"] = repo
            seen_init["git_access_token"] = git_access_token
            self.workspace_id = "csb-ws-private"

        async def create_workspace(self):
            return self.workspace_id

        async def checkout_snapshot(self, sha):
            return sha

        async def run_command(self, cmd, timeout_s=120.0):
            return ExecutionResult(
                provider="codesandbox",
                workspace_id=self.workspace_id,
                code_sha_or_candidate_hash=SHA,
                command=[str(cmd)],
                exit_code=0,
                execution_status=ExecutionStatus.SUCCEEDED,
                outcome="passed",
                resource_usage={"note": f"echo {SECRET_GH_TOKEN}"},
            )

        async def destroy_workspace(self):
            destroyed.append(True)
            return True

    async def fake_review(self, agent_config, pr_context):
        return {
            "provider": "review_only",
            "status": "completed",
            "logs": ["review ok"],
            "diff": "diff",
            "cpu_seconds": 0.0,
            "pr_comment_posted": True,
        }

    import sandboxes.providers_codesandbox_cloud as csb_cloud_mod

    monkeypatch.setattr(csb_cloud_mod, "CodeSandboxCloudBackend", FakeCloudBackend)
    monkeypatch.setattr(review_mod.ReviewOnlyProvider, "run", fake_review)
    monkeypatch.setenv("CODESANDBOX_API_TOKEN", "csb-secret-tok")
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")

    ctx = {
        "repo": "private-org/secret-repo",
        "sha": SHA,
        "test_command": "pytest -q",
        "github_token": SECRET_GH_TOKEN,
    }
    res = _run(CodeSandboxProvider().run({"id": "reviewer"}, ctx))
    assert seen_init == {"repo": "private-org/secret-repo", "git_access_token": SECRET_GH_TOKEN}
    assert destroyed == [True]
    assert SECRET_GH_TOKEN not in json.dumps(res)
    assert "csb-secret-tok" not in json.dumps(res)


# ---------------------------------------------------------------------------
# 5. Provider health check honesty
# ---------------------------------------------------------------------------


def test_provider_health_check_never_fabricates_healthy(monkeypatch):
    health = provider_health_check()
    providers = health["providers"]
    expected_keys = {
        "local",
        "local_bwrap",
        "vercel_sandbox",
        "upstash_box",
        "codesandbox",
        "github_actions",
    }
    assert expected_keys.issubset(providers.keys())
    assert providers["local"]["available"] is True
    assert providers["vercel_sandbox"]["available"] is False
    assert providers["upstash_box"]["available"] is False
    assert providers["codesandbox"]["available"] is False
    assert providers["github_actions"]["available"] is False
    assert providers["vercel_sandbox"]["operator_actions"]
    assert providers["upstash_box"]["operator_actions"]
    assert providers["codesandbox"]["operator_actions"]
    assert providers["github_actions"]["operator_actions"]
    assert health["cloud_providers_available"] == []

    # Secret values must never appear in health check output even when configured.
    monkeypatch.setenv("VERCEL_TOKEN", "vercel-ultra-secret-value")
    monkeypatch.setenv("GITHUB_TOKEN", SECRET_GH_TOKEN)
    health2 = provider_health_check()
    serialized = json.dumps(health2)
    assert "vercel-ultra-secret-value" not in serialized
    assert SECRET_GH_TOKEN not in serialized
    assert health2["providers"]["vercel_sandbox"]["available"] is True
    assert health2["providers"]["github_actions"]["available"] is True


# ---------------------------------------------------------------------------
# 6. Real local operator smoke test & honest cloud unavailable responses
# ---------------------------------------------------------------------------


def test_operator_smoke_test_local_and_auto():
    res = _run(run_operator_smoke_test("local"))
    assert res["ok"] is True
    assert res["provider"] == "local"
    assert res["status"] == "passed"
    assert res["exit_code"] == 0
    assert "helios-smoke-ok" in res["stdout"]
    assert len(res["artifact_hashes"]["stdout"]) == 64
    assert res["started_at"] and res["completed_at"]
    assert res["cleaned_up"] is True
    # Without a materialised repo checkout, execution_gate_satisfied stays honestly False.
    assert res["execution_gate_satisfied"] is False

    # Auto with no cloud credentials falls back to real local smoke test.
    auto_res = _run(run_operator_smoke_test("auto"))
    assert auto_res["ok"] is True
    assert auto_res["provider"] == "local"
    assert auto_res["cleaned_up"] is True


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_operator_smoke_test_local_with_real_git_repo_satisfies_gate(tmp_path):
    repo, head_sha = _make_git_repo(tmp_path)
    res = _run(
        run_operator_smoke_test(
            "local",
            repo_path=str(repo),
            command=["python", "-c", "import app; print('sum=' + str(app.add(2, 3)))"],
            timeout_s=20.0,
        )
    )
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert "sum=5" in res["stdout"]
    assert res["commit_sha"] == head_sha
    assert res["execution_gate_satisfied"] is True
    assert res["cleaned_up"] is True
    assert len(res["artifact_hashes"]["stdout"]) == 64


@pytest.mark.parametrize("provider", ["vercel_sandbox", "upstash_box", "codesandbox", "github_actions"])
def test_operator_smoke_test_unconfigured_cloud_returns_unavailable(provider):
    res = _run(run_operator_smoke_test(provider))
    assert res["ok"] is False
    assert res["provider"] == provider
    assert res["status"] == "unavailable"
    assert res["operator_action"]
    assert res["execution_gate_satisfied"] is False


def test_operator_smoke_test_rejects_review_only_and_disallowed_command():
    ro = _run(run_operator_smoke_test("review_only"))
    assert ro["ok"] is False
    assert ro["status"] == "rejected"
    assert ro["execution_gate_satisfied"] is False

    bad_cmd = _run(run_operator_smoke_test("local", command=["bash", "-c", "echo nope"]))
    assert bad_cmd["ok"] is False
    assert bad_cmd["status"] == "rejected"
    assert bad_cmd["cleaned_up"] is True
    assert bad_cmd["execution_gate_satisfied"] is False
