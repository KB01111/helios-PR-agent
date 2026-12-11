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
    Capability,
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


def _make_src_repo(tmp_path, name="srcrepo", files=None):
    """Create a tiny local git repo; return (path, HEAD sha)."""
    import subprocess  # nosec B404 - test-only git scaffolding on a local temp repo

    src = tmp_path / name
    src.mkdir(parents=True)
    for rel, content in (files or {"hello.txt": "old\n"}).items():
        target = src / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def git(*args):
        return subprocess.run(  # nosec B603,B607 - fixed "git" argv on a local temp repo
            ["git", *args], cwd=str(src), check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    git("add", ".")
    git("commit", "-qm", "init")
    return src, git("rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# Real execution + gate
# ---------------------------------------------------------------------------

@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_real_python_print_succeeds_and_gate_passes(tmp_path):
    async def scenario():
        src, head_sha = _make_src_repo(tmp_path)
        backend = LocalExecutionBackend()
        await backend.create_workspace()
        try:
            # Gate-true path requires a *materialised* checkout (local clone),
            # not a marker ref — see test_checkout_marker_and_unsafe_ref.
            await backend.checkout_snapshot(source=str(src))
            result = await backend.run_command(["python", "-c", "print('hello-exec')"], timeout_s=10)
            assert result.execution_status is ExecutionStatus.SUCCEEDED  # nosec B101
            assert result.exit_code == 0  # nosec B101
            assert result.provider == "local"  # nosec B101
            assert result.workspace_id  # nosec B101
            assert result.code_sha_or_candidate_hash == head_sha  # nosec B101
            assert result.stdout_reference and Path(result.stdout_reference).is_file()  # nosec B101
            assert "hello-exec" in Path(result.stdout_reference).read_text(encoding="utf-8")  # nosec B101
            assert result.stderr_reference and Path(result.stderr_reference).is_file()  # nosec B101
            assert result.artifact_references  # nosec B101
            assert result.environment_fingerprint  # nosec B101
            assert execution_gate_satisfied(result) is True  # nosec B101
            # Artifacts are collectable and read_file stays inside the workspace.
            assert result.stdout_reference in await backend.collect_artifacts()  # nosec B101
            assert "hello-exec" in await backend.read_file(  # nosec B101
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
            assert result.exit_code == 3  # nosec B101
            assert result.execution_status is ExecutionStatus.FAILED  # nosec B101
            assert execution_gate_satisfied(result) is False  # nosec B101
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
            assert result.execution_status is ExecutionStatus.TIMED_OUT  # nosec B101
            assert result.exit_code is None  # nosec B101
            assert execution_gate_satisfied(result) is False  # nosec B101
            assert result.duration_s < 10  # nosec B101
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
            sub = backend.workspace_path / "sub"
            sub.mkdir()
            (sub / "inner.txt").write_text("inner", encoding="utf-8")
            assert await backend.read_file("inside.txt") == "inside"  # nosec B101
            assert await backend.read_file("sub/inner.txt") == "inner"  # legit relative subpath  # nosec B101
            for bad in (
                "../secret.txt",
                "..\\secret.txt",  # CI repro: backslash traversal on Linux
                "sub\\..\\secret.txt",
                "C:\\secret.txt",
                "/etc/passwd",
                str(Path.home() / "secret.txt"),
            ):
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
    assert result.succeeded is True  # looks successful...  # nosec B101
    assert execution_gate_satisfied(result) is False  # ...but gate says no  # nosec B101
    # Dict form (e.g. a deserialised result) is gated identically.
    assert execution_gate_satisfied({  # nosec B101
        "provider": "review_only", "execution_status": "succeeded", "exit_code": 0,
    }) is False
    assert execution_gate_satisfied({  # nosec B101
        "provider": "local", "execution_status": "timed_out", "exit_code": 0,
    }) is False
    assert execution_gate_satisfied({  # nosec B101
        "provider": "local", "execution_status": "unavailable", "exit_code": 0,
    }) is False


def test_gate_rejects_bool_exit_code_and_missing_sha():
    base = {
        "provider": "local",
        "execution_status": "succeeded",
        "code_sha_or_candidate_hash": "a" * 40,
    }
    # False == 0 in Python, but a bool exit code is never real evidence.
    assert execution_gate_satisfied({**base, "exit_code": False}) is False  # nosec B101
    assert execution_gate_satisfied({**base, "exit_code": True}) is False  # nosec B101
    assert execution_gate_satisfied({**base, "exit_code": 0}) is True  # nosec B101
    # Evidence must bind to a materialised revision.
    assert execution_gate_satisfied({**base, "exit_code": 0, "code_sha_or_candidate_hash": ""}) is False  # nosec B101
    assert execution_gate_satisfied({  # nosec B101
        "provider": "local", "execution_status": "succeeded", "exit_code": 0,
    }) is False


def test_unavailable_backend_returns_unavailable_never_success():
    async def scenario():
        backend = UnavailableExecutionBackend()
        assert backend.capabilities.supports_network is False  # nosec B101
        result = await backend.run_command(["python", "-c", "print(1)"], timeout_s=5)
        assert result.execution_status is ExecutionStatus.UNAVAILABLE  # nosec B101
        assert result.exit_code is None  # nosec B101
        assert execution_gate_satisfied(result) is False  # nosec B101
        # Even a "successful-looking" invocation shape cannot pass the gate.
        assert (await backend.apply_patch("patch")).execution_status is ExecutionStatus.UNAVAILABLE  # nosec B101
        assert await backend.collect_artifacts() == []  # nosec B101
        assert await backend.pause_workspace() is False  # nosec B101
        assert await backend.destroy_workspace() is False  # nosec B101

    _run(scenario())


# ---------------------------------------------------------------------------
# Lifecycle: destroy, capabilities, fingerprint, local checkout/patch
# ---------------------------------------------------------------------------

def test_destroy_cleans_workspace():
    async def scenario():
        backend = await _make_backend()
        workspace = backend.workspace_path
        assert workspace is not None and workspace.is_dir()  # nosec B101
        assert await backend.pause_workspace() is False  # documented local no-op  # nosec B101
        assert await backend.destroy_workspace() is True  # nosec B101
        assert not workspace.exists()  # nosec B101
        assert backend.workspace_path is None  # nosec B101
        assert await backend.destroy_workspace() is False  # idempotent  # nosec B101

    _run(scenario())


def test_capabilities_advertised():
    local = LocalExecutionBackend()
    assert local.capabilities.supports_persistent_workspace is True  # nosec B101
    assert local.capabilities.supports_network is False  # nosec B101
    assert local.capabilities.supports_gpu is False  # nosec B101
    assert local.supports("gpu") is False  # nosec B101
    # Capability enum members are accepted directly, not only strings.
    assert local.supports(Capability.GPU) is False  # nosec B101
    assert local.supports(Capability.SNAPSHOT) is True  # nosec B101
    assert local.supports(Capability.PERSISTENT_WORKSPACE) is True  # nosec B101
    assert local.capabilities.supports(Capability.NETWORK) is False  # nosec B101
    assert UnavailableExecutionBackend().capabilities.supports_persistent_workspace is False  # nosec B101


def test_fingerprint_stable_and_contains_no_env_values(monkeypatch):
    monkeypatch.setenv("EXEC_TEST_SECRET", "s3cr3t-value-12345")
    first = environment_fingerprint()
    second = environment_fingerprint()
    assert first == second  # nosec B101
    assert len(first) == 64 and all(c in "0123456789abcdef" for c in first)  # nosec B101
    assert "s3cr3t-value-12345" not in first  # nosec B101
    # Value changes do not change the fingerprint; key changes do.
    monkeypatch.setenv("EXEC_TEST_SECRET", "a-different-value")
    assert environment_fingerprint() == first  # nosec B101
    monkeypatch.setenv("EXEC_TEST_EXTRA_KEY", "x")
    assert environment_fingerprint() != first  # nosec B101
    # Backend method agrees with the module helper.
    assert LocalExecutionBackend().environment_fingerprint() == environment_fingerprint()  # nosec B101


def test_checkout_marker_and_unsafe_ref(tmp_path):
    async def scenario():
        backend = await _make_backend()
        try:
            revision = await backend.checkout_snapshot("b" * 40)
            # Marker-only: nothing materialised, so no sha is attributed.
            assert revision == ""  # nosec B101
            assert backend.code_sha_or_candidate_hash == ""  # nosec B101
            assert backend._requested_ref == "b" * 40  # nosec B101
            marker = backend.workspace_path / ".execution_checkout.json"
            assert marker.is_file()  # nosec B101
            assert "b" * 40 in marker.read_text(encoding="utf-8")  # nosec B101
            # A succeeding run on a marker checkout still fails the gate.
            result = await backend.run_command(["python", "-c", "print('marker-run')"], timeout_s=10)
            assert result.execution_status is ExecutionStatus.SUCCEEDED  # nosec B101
            assert result.code_sha_or_candidate_hash == ""  # nosec B101
            assert execution_gate_satisfied(result) is False  # nosec B101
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
            import subprocess  # nosec B404 - test-only git scaffolding on a local temp repo

            subprocess.run(["git", *args], cwd=str(src), check=True, capture_output=True)  # nosec B603,B607 - fixed "git" argv on a local temp repo

        git("init", "-q")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "t")
        git("add", ".")
        git("commit", "-qm", "init")

        backend = LocalExecutionBackend()
        await backend.create_workspace()
        try:
            await backend.checkout_snapshot(source=str(src))
            assert await backend.read_file("hello.txt") == "old\n"  # nosec B101
            patch = (
                "diff --git a/hello.txt b/hello.txt\n"
                "--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-old\n+new\n"
            )
            result = await backend.apply_patch(patch)
            assert result.execution_status is ExecutionStatus.SUCCEEDED  # nosec B101
            assert await backend.read_file("hello.txt") == "new\n"  # nosec B101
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
            assert ref  # nosec B101
            first_snapshot_dir = backend._snapshot_path
            (workspace / "a.txt").write_text("two", encoding="utf-8")
            assert await backend.restore_workspace(ref) == ref  # nosec B101
            assert (workspace / "a.txt").read_text(encoding="utf-8") == "one"  # nosec B101
            # A newer snapshot supersedes (and removes) the previous copy.
            ref2 = await backend.snapshot_workspace()
            assert ref2 == ref  # same content -> same copy hash  # nosec B101
            assert backend._snapshot_path != first_snapshot_dir  # nosec B101
            assert not first_snapshot_dir.exists()  # nosec B101
        finally:
            await backend.destroy_workspace()

    _run(scenario())


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_clone_failure_into_existing_dest_raises_and_records_no_sha(tmp_path):
    async def scenario():
        src, _head = _make_src_repo(tmp_path)
        backend = LocalExecutionBackend()
        await backend.create_workspace()
        try:
            workspace = backend.workspace_path
            (workspace / "seed.txt").write_text("seed", encoding="utf-8")  # forces dest=checkout/
            stale = workspace / "checkout"
            stale.mkdir()
            (stale / ".git").mkdir()
            (stale / ".git" / "HEAD").write_text("ref: refs/heads/stale\n", encoding="utf-8")
            (stale / "stale.txt").write_text("stale", encoding="utf-8")
            with pytest.raises(RuntimeError):
                await backend.checkout_snapshot(source=str(src))
            # Clone exit code was checked before any HEAD read: the stale
            # .git in dest must not be trusted/recorded.
            assert backend.code_sha_or_candidate_hash == ""  # nosec B101
        finally:
            await backend.destroy_workspace()

    _run(scenario())


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_checkout_failure_does_not_record_ref_and_success_does(tmp_path):
    async def scenario():
        src, head_sha = _make_src_repo(tmp_path)
        backend = LocalExecutionBackend()
        await backend.create_workspace()
        try:
            with pytest.raises(RuntimeError):
                await backend.checkout_snapshot("no-such-branch-xyz", source=str(src))
            assert backend.code_sha_or_candidate_hash == ""  # nosec B101
            assert backend._requested_ref == "no-such-branch-xyz"  # nosec B101
            # Cleanup not needed: a fresh backend materialises the HEAD ref.
            backend2 = await _make_backend()
            try:
                await backend2.checkout_snapshot(head_sha, source=str(src))
                assert backend2.code_sha_or_candidate_hash == head_sha  # nosec B101
            finally:
                await backend2.destroy_workspace()
        finally:
            await backend.destroy_workspace()

    _run(scenario())


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_default_cwd_is_checkout_root(tmp_path):
    async def scenario():
        src, _head = _make_src_repo(tmp_path)
        backend = LocalExecutionBackend()
        await backend.create_workspace()
        try:
            # Non-empty workspace -> clone lands in workspace/checkout.
            (backend.workspace_path / "seed.txt").write_text("seed", encoding="utf-8")
            await backend.checkout_snapshot(source=str(src))
            assert await backend.read_file("checkout/hello.txt") == "old\n"  # nosec B101
            result = await backend.run_command(
                ["python", "-c", "import os; print(os.getcwd())"], timeout_s=10
            )
            assert result.execution_status is ExecutionStatus.SUCCEEDED  # nosec B101
            assert result.working_directory.endswith("checkout")  # nosec B101
            assert "checkout" in Path(result.stdout_reference).read_text(encoding="utf-8")  # nosec B101
            assert execution_gate_satisfied(result) is True  # nosec B101
        finally:
            await backend.destroy_workspace()

    _run(scenario())


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_restore_restores_snapshot_code_sha(tmp_path):
    async def scenario():
        src_a, sha_a = _make_src_repo(tmp_path, "repo-a", {"hello.txt": "A\n"})
        src_b, sha_b = _make_src_repo(tmp_path, "repo-b", {"hello.txt": "B\n"})
        backend = LocalExecutionBackend()
        await backend.create_workspace()
        try:
            await backend.checkout_snapshot(source=str(src_a))
            assert backend.code_sha_or_candidate_hash == sha_a  # nosec B101
            ref = await backend.snapshot_workspace()
            await backend.checkout_snapshot(source=str(src_b))  # lands in checkout/
            assert backend.code_sha_or_candidate_hash == sha_b  # nosec B101
            await backend.restore_workspace(ref)
            assert backend.code_sha_or_candidate_hash == sha_a  # nosec B101
            result = await backend.run_command(["python", "-c", "print('after-restore')"], timeout_s=10)
            assert result.code_sha_or_candidate_hash == sha_a  # nosec B101
            assert execution_gate_satisfied(result) is True  # nosec B101
        finally:
            await backend.destroy_workspace()

    _run(scenario())


def test_sys_executable_available_for_relative_imports():
    # Guard against accidental dependence on a `python` shim in helpers above.
    assert Path(sys.executable).is_file() or os.path.exists(sys.executable)  # nosec B101
