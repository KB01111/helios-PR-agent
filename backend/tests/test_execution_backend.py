"""LocalExecutionBackend: real exec, gate, policy, traversal, fingerprint.

No network, no remote clone: checkout is exercised only via marker refs and
(local, skipped-if-git-missing) a local-path clone.
"""
import asyncio
import os
import shutil
import sys
from pathlib import Path

import pytest

from sandboxes.execution import (
    DisallowedCommandError,
    ExecutionResult,
    ExecutionStatus,
    LocalExecutionBackend,
    PathTraversalError,
    UnavailableExecutionBackend,
    environment_fingerprint,
    execution_gate_satisfied,
)


def _run(coro):
    return asyncio.run(coro)


async def _make_backend(sha=None):
    backend = LocalExecutionBackend()
    await backend.create_workspace()
    if sha is not None:
        await backend.checkout_snapshot(sha)
    return backend


# ---------------------------------------------------------------------------
# Real execution + gate
# ---------------------------------------------------------------------------

def test_real_python_print_succeeds_and_gate_passes():
    async def scenario():
        backend = await _make_backend("a" * 40)
        try:
            result = await backend.run_command(["python", "-c", "print('hello-exec')"], timeout_s=10)
            assert result.execution_status is ExecutionStatus.SUCCEEDED
            assert result.exit_code == 0
            assert result.provider == "local"
            assert result.workspace_id
            assert result.code_sha_or_candidate_hash == "a" * 40
            assert result.stdout_reference and Path(result.stdout_reference).is_file()
            assert "hello-exec" in Path(result.stdout_reference).read_text(encoding="utf-8")
            assert result.stderr_reference and Path(result.stderr_reference).is_file()
            assert result.artifact_references
            assert result.environment_fingerprint
            assert execution_gate_satisfied(result) is True
            # Artifacts are collectable and read_file stays inside the workspace.
            assert result.stdout_reference in await backend.collect_artifacts()
            assert "hello-exec" in await backend.read_file(
                str(Path(result.stdout_reference).relative_to(backend.workspace_path))
            )
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_failing_command_exit_nonzero_gate_false():
    async def scenario():
        backend = await _make_backend()
        try:
            result = await backend.run_command(
                ["python", "-c", "import sys; sys.exit(3)"], timeout_s=10
            )
            assert result.exit_code == 3
            assert result.execution_status is ExecutionStatus.FAILED
            assert execution_gate_satisfied(result) is False
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_timeout_is_timed_out_and_gate_false():
    async def scenario():
        backend = await _make_backend()
        try:
            result = await backend.run_command(
                ["python", "-c", "import time; time.sleep(30)"], timeout_s=0.5
            )
            assert result.execution_status is ExecutionStatus.TIMED_OUT
            assert result.exit_code is None
            assert execution_gate_satisfied(result) is False
            assert result.duration_s < 10
        finally:
            await backend.destroy_workspace()

    _run(scenario())


# ---------------------------------------------------------------------------
# Policy: disallowed commands + path traversal
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "cmd",
    [
        ["env"],
        ["printenv", "PATH"],
        ["sh", "-c", "echo hi"],
        ["bash", "-c", "echo hi"],
        ["python", "-c", "print(1)", ";", "echo", "hi"],
        ["python", "-c", "$(echo hi)"],
        ["cat", ".env"],
        ["cat", "config/secrets.txt"],
        ["rm", "-rf", "."],
        "echo hi; rm -rf .",
        "echo hi && cat .env",
    ],
)
def test_disallowed_commands_rejected(cmd):
    async def scenario():
        backend = await _make_backend()
        try:
            with pytest.raises(DisallowedCommandError):
                await backend.run_command(cmd, timeout_s=5)
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_path_traversal_read_rejected():
    async def scenario():
        backend = await _make_backend()
        try:
            (backend.workspace_path / "inside.txt").write_text("inside", encoding="utf-8")
            assert await backend.read_file("inside.txt") == "inside"
            for bad in ("../secret.txt", "..\\secret.txt", "/etc/passwd", str(Path.home() / "secret.txt")):
                with pytest.raises((PathTraversalError, ValueError)):
                    await backend.read_file(bad)
            with pytest.raises((PathTraversalError, ValueError)):
                await backend.run_command(["python", "-c", "print(1)"], cwd="../outside")
        finally:
            await backend.destroy_workspace()

    _run(scenario())


# ---------------------------------------------------------------------------
# Gate honesty: review_only + unavailable never pass
# ---------------------------------------------------------------------------

def test_review_only_result_never_satisfies_gate():
    result = ExecutionResult(
        provider="review_only",
        workspace_id="none",
        code_sha_or_candidate_hash="a" * 40,
        command=["python", "-c", "print(1)"],
        working_directory="",
        exit_code=0,
        stdout_reference=None,
        stderr_reference=None,
        duration_s=0.0,
        resource_usage={},
        environment_fingerprint=environment_fingerprint(),
        artifact_references=[],
        execution_status=ExecutionStatus.SUCCEEDED,
    )
    assert result.succeeded is True  # looks successful...
    assert execution_gate_satisfied(result) is False  # ...but gate says no
    # Dict form (e.g. a deserialised result) is gated identically.
    assert execution_gate_satisfied({
        "provider": "review_only", "execution_status": "succeeded", "exit_code": 0,
    }) is False
    assert execution_gate_satisfied({
        "provider": "local", "execution_status": "timed_out", "exit_code": 0,
    }) is False
    assert execution_gate_satisfied({
        "provider": "local", "execution_status": "unavailable", "exit_code": 0,
    }) is False


def test_unavailable_backend_returns_unavailable_never_success():
    async def scenario():
        backend = UnavailableExecutionBackend()
        assert backend.capabilities.supports_network is False
        result = await backend.run_command(["python", "-c", "print(1)"], timeout_s=5)
        assert result.execution_status is ExecutionStatus.UNAVAILABLE
        assert result.exit_code is None
        assert execution_gate_satisfied(result) is False
        # Even a "successful-looking" invocation shape cannot pass the gate.
        assert (await backend.apply_patch("patch")).execution_status is ExecutionStatus.UNAVAILABLE
        assert await backend.collect_artifacts() == []
        assert await backend.pause_workspace() is False
        assert await backend.destroy_workspace() is False

    _run(scenario())


# ---------------------------------------------------------------------------
# Lifecycle: destroy, capabilities, fingerprint, local checkout/patch
# ---------------------------------------------------------------------------

def test_destroy_cleans_workspace():
    async def scenario():
        backend = await _make_backend()
        workspace = backend.workspace_path
        assert workspace is not None and workspace.is_dir()
        assert await backend.pause_workspace() is False  # documented local no-op
        assert await backend.destroy_workspace() is True
        assert not workspace.exists()
        assert backend.workspace_path is None
        assert await backend.destroy_workspace() is False  # idempotent

    _run(scenario())


def test_capabilities_advertised():
    local = LocalExecutionBackend()
    assert local.capabilities.supports_persistent_workspace is True
    assert local.capabilities.supports_network is False
    assert local.capabilities.supports_gpu is False
    assert local.supports("gpu") is False
    assert UnavailableExecutionBackend().capabilities.supports_persistent_workspace is False


def test_fingerprint_stable_and_contains_no_env_values(monkeypatch):
    monkeypatch.setenv("EXEC_TEST_SECRET", "s3cr3t-value-12345")
    first = environment_fingerprint()
    second = environment_fingerprint()
    assert first == second
    assert len(first) == 64 and all(c in "0123456789abcdef" for c in first)
    assert "s3cr3t-value-12345" not in first
    # Value changes do not change the fingerprint; key changes do.
    monkeypatch.setenv("EXEC_TEST_SECRET", "a-different-value")
    assert environment_fingerprint() == first
    monkeypatch.setenv("EXEC_TEST_EXTRA_KEY", "x")
    assert environment_fingerprint() != first
    # Backend method agrees with the module helper.
    assert LocalExecutionBackend().environment_fingerprint() == environment_fingerprint()


def test_checkout_marker_and_unsafe_ref(tmp_path):
    async def scenario():
        backend = await _make_backend()
        try:
            revision = await backend.checkout_snapshot("b" * 40)
            assert revision == "b" * 40
            marker = backend.workspace_path / ".execution_checkout.json"
            assert marker.is_file()
            assert "b" * 40 in marker.read_text(encoding="utf-8")
            with pytest.raises(ValueError):
                await backend.checkout_snapshot("; rm -rf /")
            with pytest.raises(ValueError):
                await backend.checkout_snapshot("https://example.com/repo.git")
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_apply_patch_rejected_honestly_without_git(tmp_path):
    async def scenario():
        backend = await _make_backend()
        try:
            with pytest.raises(RuntimeError):
                await backend.apply_patch("diff --git a/x b/x\n")
        finally:
            await backend.destroy_workspace()

    _run(scenario())


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_local_clone_and_apply_patch_run_real_git(tmp_path):
    async def scenario():
        src = tmp_path / "srcrepo"
        src.mkdir()
        (src / "hello.txt").write_text("old\n", encoding="utf-8")

        def git(*args):
            import subprocess

            subprocess.run(["git", *args], cwd=str(src), check=True, capture_output=True)

        git("init", "-q")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "t")
        git("add", ".")
        git("commit", "-qm", "init")

        backend = LocalExecutionBackend()
        await backend.create_workspace()
        try:
            await backend.checkout_snapshot(source=str(src))
            assert await backend.read_file("hello.txt") == "old\n"
            patch = (
                "diff --git a/hello.txt b/hello.txt\n"
                "--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-old\n+new\n"
            )
            result = await backend.apply_patch(patch)
            assert result.execution_status is ExecutionStatus.SUCCEEDED
            assert await backend.read_file("hello.txt") == "new\n"
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_snapshot_restore_roundtrip():
    async def scenario():
        backend = await _make_backend()
        try:
            workspace = backend.workspace_path
            (workspace / "a.txt").write_text("one", encoding="utf-8")
            ref = await backend.snapshot_workspace()
            assert ref
            (workspace / "a.txt").write_text("two", encoding="utf-8")
            assert await backend.restore_workspace(ref) == ref
            assert (workspace / "a.txt").read_text(encoding="utf-8") == "one"
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_sys_executable_available_for_relative_imports():
    # Guard against accidental dependence on a `python` shim in helpers above.
    assert Path(sys.executable).is_file() or os.path.exists(sys.executable)
