"""CodeSandbox cloud backend: fake Node helper, no live network.

The fake helper speaks the same JSON-lines protocol as the real
``codesandbox_exec.mjs`` and records every action (plus whether
``CSB_API_KEY`` was present in its env, as a boolean) to a log file so tests
can assert the token travelled via env only.
"""
import asyncio
import json
import shutil
from pathlib import Path

import pytest

import sandboxes.providers_codesandbox as csb
import sandboxes.providers_review as review_mod
from sandboxes.execution import ExecutionStatus, execution_gate_satisfied
from sandboxes.providers_codesandbox import CodeSandboxProvider
from sandboxes.providers_codesandbox_cloud import CodeSandboxCloudBackend, is_configured

TOKEN = "test-token-not-real"  # nosec B105 - fake test credential, not a real secret
SHA = "a" * 40

FAKE_HELPER = r"""
import fs from "node:fs";
import readline from "node:readline";

const logPath = process.env.HELIOS_CODESANDBOX_ENV_FAKE_CSB_ACTIONS_LOG || "";
const scenario = process.env.HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO || "ok";
const hasKey = Boolean(process.env.CSB_API_KEY);

function record(obj) {
  if (logPath) fs.appendFileSync(logPath, JSON.stringify(obj) + "\n");
}
function reply(obj) { process.stdout.write(JSON.stringify(obj) + "\n"); }
function withMarker(output, code) {
  const raw = output + "\n__HELIOS_EXIT__:" + code + "\n";
  const idx = raw.lastIndexOf("__HELIOS_EXIT__:");
  const parsedCode = parseInt(raw.slice(idx + "__HELIOS_EXIT__:".length), 10);
  let parsedOut = raw.slice(0, idx);
  if (parsedOut.endsWith("\n")) parsedOut = parsedOut.slice(0, -1);
  return { exit_code: parsedCode, output: parsedOut };
}
const delay = (ms) => new Promise((r) => setTimeout(r, ms));

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of rl) {
  if (!line.trim()) continue;
  let req = {};
  try { req = JSON.parse(line); } catch { reply({ ok: false, error: "invalid_json" }); continue; }
  const action = String(req.action || "");
  record({
    action,
    has_csb_key: hasKey,
    command: String(req.command || ""),
    cwd: String(req.cwd || ""),
    node_extra_ca_certs: process.env.NODE_EXTRA_CA_CERTS || "",
    prefixed_node_extra_ca_certs: Boolean(process.env.HELIOS_CODESANDBOX_ENV_NODE_EXTRA_CA_CERTS),
  });
  if (action === "create") {
    if (scenario === "frozen") {
      reply({ ok: false, error: "Failed to start VM: Your workspace has been frozen. Please upgrade or increase your spending limit" });
    } else if (scenario === "connect_timeout") {
      reply({ ok: false, error: "connect_timeout: connect timed out after 60000ms", id: "fake-ws-connect-timeout" });
    } else {
      reply({ ok: true, id: "fake-ws-1", workspacePath: "/workspace", state: "running" });
    }
  } else if (action === "checkout") {
    reply({ ok: true, ...withMarker("checked out " + String(req.ref || ""), 0) });
  } else if (action === "run") {
    const cmd = String(req.command || "");
    if (cmd.includes("HELPER_ERROR")) {
      reply({ ok: false, error: "helper boom" });
    } else if (scenario === "slow") {
      await delay(3000);
      reply({ ok: true, ...withMarker("slow done", 0) });
    } else if (scenario === "big") {
      reply({ ok: true, ...withMarker("x".repeat(200000), 0) });
    } else if (cmd.includes("exit 3")) {
      reply({ ok: true, ...withMarker("failing as requested", 3) });
    } else {
      reply({ ok: true, ...withMarker("hello from fake", 0) });
    }
  } else if (action === "read_file") {
    const content = scenario === "big" ? "y".repeat(200000) : "fake file content";
    reply({ ok: true, path: req.path || "", content });
  } else if (action === "apply_patch") {
    reply({ ok: true, ...withMarker("patched", 0) });
  } else if (action === "pause") {
    reply({ ok: true, id: "fake-ws-1", paused: true });
  } else if (action === "resume") {
    reply({ ok: true, id: String(req.id || "fake-ws-1"), workspacePath: "/workspace", state: "running" });
  } else if (action === "destroy") {
    if (scenario === "destroy_fail") {
      reply({ ok: false, error: "delete failed: boom", id: String(req.id || "fake-ws-1") });
    } else if (scenario === "destroy_not_found") {
      reply({ ok: false, error: "sandbox not found: 404", id: String(req.id || "fake-ws-1") });
    } else {
      reply({ ok: true, id: String(req.id || "fake-ws-1") });
    }
  } else {
    reply({ ok: false, error: "unknown_action" });
  }
}
"""


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (
        "CODESANDBOX_API_TOKEN", "CODESANDBOX_TOKEN", "CSB_API_KEY",
        "HELIOS_CODESANDBOX_EXEC", "HELIOS_CODESANDBOX_HELPER", "HELIOS_NODE_BIN",
        "HELIOS_CODESANDBOX_ENV_FAKE_CSB_ACTIONS_LOG", "HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def fake_helper(tmp_path, monkeypatch):
    if shutil.which("node") is None:
        pytest.skip("node not available")
    helper = tmp_path / "fake_codesandbox_exec.mjs"
    helper.write_text(FAKE_HELPER, encoding="utf-8")
    actions_log = tmp_path / "actions.jsonl"
    monkeypatch.setenv("HELIOS_CODESANDBOX_HELPER", str(helper))
    monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_ACTIONS_LOG", str(actions_log))
    monkeypatch.setenv("CODESANDBOX_API_TOKEN", TOKEN)
    return helper, actions_log


@pytest.fixture()
def fake_review(monkeypatch):
    async def fake_run(self, agent_config, pr_context):
        return {
            "provider": "review_only", "status": "completed", "logs": ["review ok"],
            "diff": "diff", "cpu_seconds": 0.0, "pr_comment_posted": True,
        }

    monkeypatch.setattr(review_mod.ReviewOnlyProvider, "run", fake_run)
    return fake_run


def _actions(actions_log: Path) -> list[dict]:
    if not actions_log.exists():
        return []
    return [json.loads(line) for line in actions_log.read_text(encoding="utf-8").splitlines() if line.strip()]


def _run(coro):
    return asyncio.run(coro)


def test_token_helper_includes_csb_api_key(monkeypatch):
    monkeypatch.setenv("CSB_API_KEY", "csb-env-token")
    assert csb.codesandbox_token() == "csb-env-token"  # nosec B101
    monkeypatch.setenv("CODESANDBOX_API_TOKEN", "primary-token")
    assert csb.codesandbox_token() == "primary-token"  # nosec B101


def test_create_checkout_run_success_gate_and_destroy(fake_helper):
    _helper, actions_log = fake_helper

    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        assert backend.is_configured() is True  # nosec B101
        assert backend.capabilities.supports_network is True  # nosec B101
        assert backend.capabilities.supports_persistent_workspace is True  # nosec B101
        assert backend.capabilities.supports_pause is True  # nosec B101
        try:
            workspace_id = await backend.create_workspace()
            assert workspace_id == "fake-ws-1"  # nosec B101
            ref = await backend.checkout_snapshot(SHA)
            assert ref == SHA  # nosec B101
            result = await backend.run_command(["echo", "hello"], timeout_s=10)
            assert result.execution_status is ExecutionStatus.SUCCEEDED  # nosec B101
            assert result.exit_code == 0  # nosec B101
            assert result.provider == "codesandbox"  # nosec B101
            assert result.workspace_id == "fake-ws-1"  # nosec B101
            assert result.code_sha_or_candidate_hash == SHA  # nosec B101
            assert result.stdout_reference and Path(result.stdout_reference).is_file()  # nosec B101
            assert "hello from fake" in Path(result.stdout_reference).read_text(encoding="utf-8")  # nosec B101
            assert "__HELIOS_EXIT__" not in Path(result.stdout_reference).read_text(encoding="utf-8")  # nosec B101
            assert execution_gate_satisfied(result) is True  # nosec B101
            assert TOKEN not in json.dumps(result.to_dict())  # nosec B101
        finally:
            assert await backend.destroy_workspace() is True  # nosec B101

    _run(scenario())
    records = _actions(actions_log)
    actions = [r["action"] for r in records]
    assert actions == ["create", "checkout", "run", "destroy"]  # nosec B101
    assert all(r["has_csb_key"] is True for r in records)  # nosec B101
    assert TOKEN not in actions_log.read_text(encoding="utf-8")  # nosec B101


def test_exit_code_3_is_failed_and_gate_false(fake_helper):
    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        try:
            await backend.create_workspace()
            await backend.checkout_snapshot(SHA)
            result = await backend.run_command("exit 3", timeout_s=10)
            assert result.exit_code == 3  # nosec B101
            assert result.execution_status is ExecutionStatus.FAILED  # nosec B101
            assert execution_gate_satisfied(result) is False  # nosec B101
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_helper_error_reply_is_failed_never_success(fake_helper):
    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        try:
            await backend.create_workspace()
            await backend.checkout_snapshot(SHA)
            result = await backend.run_command("HELPER_ERROR", timeout_s=10)
            assert result.execution_status is ExecutionStatus.FAILED  # nosec B101
            assert result.exit_code is None  # nosec B101
            assert execution_gate_satisfied(result) is False  # nosec B101
            assert "helper boom" in Path(result.stdout_reference).read_text(encoding="utf-8")  # nosec B101
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_missing_token_unavailable_and_no_spawn(tmp_path, monkeypatch):
    helper = tmp_path / "fake_codesandbox_exec.mjs"
    helper.write_text(FAKE_HELPER, encoding="utf-8")
    actions_log = tmp_path / "actions.jsonl"
    monkeypatch.setenv("HELIOS_CODESANDBOX_HELPER", str(helper))
    monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_ACTIONS_LOG", str(actions_log))

    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        assert backend.is_configured() is False  # nosec B101
        assert is_configured() is False  # nosec B101
        assert await backend.create_workspace() == ""  # nosec B101
        assert backend._unavailable_reason == "missing_token"  # nosec B101
        result = await backend.run_command(["echo", "hi"], timeout_s=5)
        assert result.execution_status is ExecutionStatus.UNAVAILABLE  # nosec B101
        assert result.exit_code is None  # nosec B101
        assert execution_gate_satisfied(result) is False  # nosec B101
        assert await backend.destroy_workspace() is False  # nosec B101

    _run(scenario())
    assert not actions_log.exists()  # nosec B101


def test_frozen_create_error_is_honest_unavailable(fake_helper, monkeypatch):
    monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO", "frozen")

    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        assert await backend.create_workspace() == ""  # nosec B101
        assert "frozen" in backend._unavailable_reason  # nosec B101
        result = await backend.run_command(["echo", "hi"], timeout_s=5)
        assert result.execution_status is ExecutionStatus.UNAVAILABLE  # nosec B101
        assert execution_gate_satisfied(result) is False  # nosec B101
        await backend.destroy_workspace()

    _run(scenario())


def test_read_file_apply_patch_snapshot_pause_resume(fake_helper):
    _helper, actions_log = fake_helper

    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        try:
            await backend.create_workspace()
            await backend.checkout_snapshot(SHA)
            assert await backend.read_file("hello.txt") == "fake file content"  # nosec B101
            patched = await backend.apply_patch("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n")
            assert patched.execution_status is ExecutionStatus.SUCCEEDED  # nosec B101
            assert patched.exit_code == 0  # nosec B101
            snapshot = await backend.snapshot_workspace()
            assert snapshot == "fake-ws-1"  # nosec B101
            assert await backend.pause_workspace() is True  # nosec B101
            assert await backend.restore_workspace(snapshot) == "fake-ws-1"  # nosec B101
            # After resume the workspace is usable again.
            result = await backend.run_command(["echo", "again"], timeout_s=10)
            assert result.execution_status is ExecutionStatus.SUCCEEDED  # nosec B101
            refs = await backend.collect_artifacts()
            assert any("fake-ws-1" in ref for ref in refs)  # nosec B101
        finally:
            await backend.destroy_workspace()

    _run(scenario())
    actions = [r["action"] for r in _actions(actions_log)]
    assert "pause" in actions and "resume" in actions and "destroy" in actions  # nosec B101


def test_run_timeout_is_timed_out(fake_helper, monkeypatch):
    monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO", "slow")

    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        try:
            await backend.create_workspace()
            await backend.checkout_snapshot(SHA)
            result = await backend.run_command(["echo", "slow"], timeout_s=0.2)
            assert result.execution_status is ExecutionStatus.TIMED_OUT  # nosec B101
            assert result.exit_code is None  # nosec B101
            assert execution_gate_satisfied(result) is False  # nosec B101
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_checkout_unsafe_ref_rejected_before_rpc(fake_helper):
    _helper, actions_log = fake_helper

    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        try:
            await backend.create_workspace()
            with pytest.raises(ValueError):
                await backend.checkout_snapshot("; rm -rf /")
        finally:
            await backend.destroy_workspace()

    _run(scenario())
    assert "checkout" not in [r["action"] for r in _actions(actions_log)]  # nosec B101


def test_provider_flag_on_completed_with_gate_satisfied(fake_helper, fake_review, monkeypatch):
    _helper, actions_log = fake_helper
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")
    ctx = {"repo": "octo/api", "pr_number": 7, "sha": SHA, "test_command": "echo cloud-hello"}
    result = asyncio.run(CodeSandboxProvider().run({"id": "reviewer"}, ctx))
    assert result["provider"] == "codesandbox"  # nosec B101
    # Verified success still runs the review (sandbox = verification only):
    # honest completed_fallback with the review diff and execution attached.
    assert result["status"] == "completed_fallback"  # nosec B101
    assert result["diff"] == "diff"  # nosec B101
    assert result["pr_comment_posted"] is True  # nosec B101
    assert result["cpu_seconds"] >= 0  # nosec B101
    execution = result["execution"]
    assert execution_gate_satisfied(execution) is True  # nosec B101
    assert execution["exit_code"] == 0  # nosec B101
    assert "hello from fake" in execution.get("output", "")  # nosec B101
    assert TOKEN not in " ".join(result["logs"])  # nosec B101
    assert TOKEN not in json.dumps(execution)  # nosec B101
    actions = [r["action"] for r in _actions(actions_log)]
    assert actions == ["create", "checkout", "run", "destroy"]  # nosec B101


def test_provider_flag_on_frozen_falls_back_honestly(fake_helper, fake_review, monkeypatch):
    _helper, actions_log = fake_helper
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")
    monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO", "frozen")
    ctx = {"repo": "octo/api", "pr_number": 7, "sha": SHA, "test_command": "echo hi"}
    result = asyncio.run(CodeSandboxProvider().run({"id": "reviewer"}, ctx))
    assert result["provider"] == "codesandbox"  # nosec B101
    assert result["status"] == "completed_fallback"  # nosec B101
    assert result["cpu_seconds"] == 0.0  # nosec B101
    assert any("cloud exec unavailable" in line and "frozen" in line for line in result["logs"])  # nosec B101
    assert TOKEN not in " ".join(result["logs"])  # nosec B101
    # destroy is still attempted in the finally block.
    assert "destroy" in [r["action"] for r in _actions(actions_log)]  # nosec B101


def test_provider_flag_off_preserves_legacy_fallback(fake_helper, fake_review):
    _helper, actions_log = fake_helper
    ctx = {"repo": "octo/api", "pr_number": 7, "sha": SHA, "test_command": "echo hi"}
    result = asyncio.run(CodeSandboxProvider().run({"id": "reviewer"}, ctx))
    assert result["status"] == "completed_fallback"  # nosec B101
    assert result["cpu_seconds"] == 0.0  # nosec B101
    assert any("preview creation skipped" in line for line in result["logs"])  # nosec B101
    assert not actions_log.exists()  # nosec B101


def test_provider_checkout_only_is_not_completed_execution(fake_helper, fake_review, monkeypatch):
    # Flag on but NO test_command: the precheck fires BEFORE provisioning,
    # so no sandbox is created at all (checkout alone is not execution
    # evidence) and the result is a plain review fallback with no execution.
    _helper, actions_log = fake_helper
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")
    ctx = {"repo": "octo/api", "pr_number": 7, "sha": SHA}  # no test_command
    result = asyncio.run(CodeSandboxProvider().run({"id": "reviewer"}, ctx))
    assert result["status"] == "completed_fallback"  # nosec B101
    assert "execution" not in result  # nosec B101
    assert not actions_log.exists()  # nosec B101


def test_provider_failing_test_command_falls_back_not_completed(fake_helper, fake_review, monkeypatch):
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")
    ctx = {"repo": "octo/api", "pr_number": 7, "sha": SHA, "test_command": "make test # exit 3"}
    result = asyncio.run(CodeSandboxProvider().run({"id": "reviewer"}, ctx))
    assert result["status"] == "completed_fallback"  # nosec B101
    assert result["execution"]["exit_code"] == 3  # nosec B101


def test_real_helper_static_guards():
    # Cheap static assertions on the real helper (the fake helper above
    # only mirrors the wire protocol, it does not build shell commands).
    helper = Path(__file__).resolve().parents[1] / "sandboxes" / "codesandbox_exec.mjs"
    text = helper.read_text(encoding="utf-8")
    assert 'privacy: "private"' in text  # nosec B101
    assert "|| exit 99" in text  # nosec B101
    assert "{ git fetch --depth 50 origin" in text  # nosec B101
    assert "git checkout FETCH_HEAD; }" in text  # nosec B101
    assert "connect_timeout" in text  # nosec B101
    assert "checkoutDest" in text  # nosec B101


def test_connect_timeout_id_retained_for_destroy(fake_helper, monkeypatch):
    monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO", "connect_timeout")

    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        assert await backend.create_workspace() == ""  # nosec B101
        assert "connect_timeout" in backend._unavailable_reason  # nosec B101
        # Recoverable id is stored even though connect failed.
        assert backend.workspace_id == "fake-ws-connect-timeout"  # nosec B101
        assert await backend.destroy_workspace() is True  # nosec B101
        assert backend.workspace_id == ""  # nosec B101

    _run(scenario())


def test_destroy_fail_retains_id_then_retry_succeeds(fake_helper, monkeypatch):
    monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO", "destroy_fail")

    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        try:
            await backend.create_workspace()
            await backend.checkout_snapshot(SHA)
            assert await backend.destroy_workspace() is False  # nosec B101
            assert backend.workspace_id == "fake-ws-1"  # nosec B101
            # Fresh helper spawn reads the updated scenario env.
            monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO", "ok")
            assert await backend.destroy_workspace() is True  # nosec B101
            assert backend.workspace_id == ""  # nosec B101
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_destroy_not_found_clears_id(fake_helper, monkeypatch):
    monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO", "destroy_not_found")

    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        await backend.create_workspace()
        assert await backend.destroy_workspace() is False  # nosec B101
        # Not-found means already gone: id is cleared, not retained.
        assert backend.workspace_id == ""  # nosec B101

    _run(scenario())


def test_cancelled_rpc_kills_helper_next_call_succeeds(fake_helper, monkeypatch):
    monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO", "slow")

    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        try:
            await backend.create_workspace()
            await backend.checkout_snapshot(SHA)
            task = asyncio.create_task(backend.run_command(["echo", "slow"], timeout_s=30))
            await asyncio.sleep(0.5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # Helper was killed; a fresh helper resumes and runs fine.
            monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO", "ok")
            result = await backend.run_command(["echo", "again"], timeout_s=10)
            assert result.execution_status is ExecutionStatus.SUCCEEDED  # nosec B101
            assert result.exit_code == 0  # nosec B101
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_big_reply_over_64k_succeeds_with_stream_limit(fake_helper, monkeypatch):
    monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO", "big")

    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        try:
            await backend.create_workspace()
            await backend.checkout_snapshot(SHA)
            result = await backend.run_command(["echo", "big"], timeout_s=10)
            assert result.execution_status is ExecutionStatus.SUCCEEDED  # nosec B101
            assert len(Path(result.stdout_reference).read_text(encoding="utf-8")) >= 200000  # nosec B101
            content = await backend.read_file("big.txt")
            assert len(content) >= 200000  # nosec B101
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_precheck_no_test_command_spawns_no_helper(fake_helper, fake_review, monkeypatch):
    _helper, actions_log = fake_helper
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")
    ctx = {"repo": "octo/api", "pr_number": 7, "sha": SHA}  # no test_command
    result = asyncio.run(CodeSandboxProvider().run({"id": "reviewer"}, ctx))
    assert result["status"] == "completed_fallback"  # nosec B101
    assert "execution" not in result  # nosec B101
    assert not actions_log.exists()  # nosec B101


def test_verified_success_preserves_review_with_execution(fake_helper, fake_review, monkeypatch):
    _helper, actions_log = fake_helper
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")
    ctx = {"repo": "octo/api", "pr_number": 7, "sha": SHA, "test_command": "echo cloud-hello"}
    result = asyncio.run(CodeSandboxProvider().run({"id": "reviewer"}, ctx))
    assert result["status"] == "completed_fallback"  # nosec B101
    assert result["diff"] == "diff"  # review ran and is preserved  # nosec B101
    assert execution_gate_satisfied(result["execution"]) is True  # nosec B101
    assert result["execution"]["exit_code"] == 0  # nosec B101
    assert result["cpu_seconds"] >= 0  # nosec B101
    assert [r["action"] for r in _actions(actions_log)] == ["create", "checkout", "run", "destroy"]  # nosec B101


def test_provider_destroy_fail_logs_unconfirmed(fake_helper, fake_review, monkeypatch):
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")
    monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO", "destroy_fail")
    ctx = {"repo": "octo/api", "pr_number": 7, "sha": SHA, "test_command": "echo cloud-hello"}
    result = asyncio.run(CodeSandboxProvider().run({"id": "reviewer"}, ctx))
    assert result["status"] == "completed_fallback"  # nosec B101
    assert result["execution"]["exit_code"] == 0  # nosec B101
    assert any(  # nosec B101
        "sandbox deletion unconfirmed (id retained for retry)" in line
        for line in result["logs"]
    )


def test_restore_different_id_resets_attribution(fake_helper):
    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        try:
            await backend.create_workspace()
            await backend.checkout_snapshot(SHA)
            assert backend.code_sha_or_candidate_hash == SHA  # nosec B101
            assert await backend.restore_workspace("other-ws") == "other-ws"  # nosec B101
            assert backend.workspace_id == "other-ws"  # nosec B101
            assert backend.code_sha_or_candidate_hash == ""  # nosec B101
            assert backend._artifacts == []  # nosec B101
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_env_node_extra_ca_certs_mapping(fake_helper, monkeypatch):
    _helper, actions_log = fake_helper
    monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_NODE_EXTRA_CA_CERTS", "/fake/ca.pem")
    monkeypatch.setenv("HELIOS_CODESANDBOX_ENV_FAKE_CSB_SCENARIO", "ok")

    async def scenario():
        backend = CodeSandboxCloudBackend(repo="octo/api")
        try:
            await backend.create_workspace()
        finally:
            await backend.destroy_workspace()

    _run(scenario())
    records = _actions(actions_log)
    assert records  # nosec B101
    # HELIOS_CODESANDBOX_ENV_NODE_* is stripped to NODE_* for the child.
    assert all(r["node_extra_ca_certs"] == "/fake/ca.pem" for r in records)  # nosec B101
    assert all(r["prefixed_node_extra_ca_certs"] is False for r in records)  # nosec B101
