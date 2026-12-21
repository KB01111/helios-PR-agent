"""Hardening regression tests for backend/sandboxes/ (Wave 2)."""
from __future__ import annotations

import asyncio
import warnings

import httpx
import pytest

from sandboxes import (
    decider,
    execution,
    providers_codesandbox_cloud,
    providers_review,
    providers_vercel,
    router,
)


# ===========================================================================
# 1. providers_review: FutureWarning fix, binary diff accuracy, malformed JSON
# ===========================================================================


def test_glob_matches_escaped_brackets_without_future_warning():
    with warnings.catch_warnings():
        warnings.simplefilter("error", FutureWarning)
        assert providers_review._glob_matches("src/app/[id]/page.tsx", "src/app/[[]id]/page.tsx") is True  # nosec B101
        assert providers_review._glob_matches("src/app/id/page.tsx", "src/app/[[]id]/page.tsx") is False  # nosec B101
        assert providers_review._glob_matches("a]b", "a[]]b") is True  # nosec B101
        assert providers_review._glob_matches("a]b", "a[!]]b") is False  # nosec B101


def test_prepare_diff_keeps_source_file_mentioning_binary_files_literal():
    diff = (
        "diff --git a/backend/parser.py b/backend/parser.py\n"
        "--- a/backend/parser.py\n"
        "+++ b/backend/parser.py\n"
        "@@ -1,2 +1,3 @@\n"
        " def is_binary(chunk: str) -> bool:\n"
        '+    return "Binary files" in chunk\n'
        "diff --git a/assets/logo.png b/assets/logo.png\n"
        "Binary files a/assets/logo.png and b/assets/logo.png differ\n"
    )
    prepared, notes = providers_review.prepare_diff(diff, budget=10000)
    assert "backend/parser.py" in prepared  # nosec B101
    assert "assets/logo.png" not in prepared  # nosec B101
    assert any("assets/logo.png" in n for n in notes)  # nosec B101
    assert not any("backend/parser.py" in n for n in notes)  # nosec B101


def test_extract_choice_content_handles_malformed_choices():
    assert providers_review._extract_choice_content({"choices": "not-a-list"}) == ""  # nosec B101
    assert providers_review._extract_choice_content({"choices": [123]}) == ""  # nosec B101
    assert providers_review._extract_choice_content({"choices": [{"message": "bad"}]}) == ""  # nosec B101
    assert providers_review._extract_choice_content("not-a-dict") == ""  # nosec B101


# ===========================================================================
# 2. decider: Windows path normalization, bool/NaN/malformed safety
# ===========================================================================


def test_decider_windows_sensitive_paths_and_malformed_inputs():
    # Backslash path to GitHub workflow must still trigger SAFETY_FLAGGED
    win_facts = {
        "title": "CI tweak",
        "files": [{"path": r".github\workflows\deploy.yml", "additions": 2, "deletions": 1, "flags": []}],
        "truncated": False,
    }
    res = decider.decide(win_facts)
    assert res["decision"] == decider.ESCALATE_HUMAN  # nosec B101
    assert res["reason_code"] == "SAFETY_FLAGGED"  # nosec B101

    # Malformed non-dict facts or NaN conf_floor fail closed cleanly
    bad = decider.decide(None)  # type: ignore[arg-type]
    assert bad["decision"] == decider.ESCALATE_HUMAN  # nosec B101
    nan_floor = decider.decide(
        {"title": "Small change", "files": [{"path": "src/a.py", "additions": 1, "deletions": 0}], "truncated": False},
        conf_floor=float("nan"),
    )
    assert nan_floor["decision"] in decider.DECISIONS  # nosec B101

    # disposition rejects non-finite / bool / invalid confidence fail-closed -> ASK
    assert decider.disposition({"decision": decider.FAST_REVIEW, "confidence": float("nan")}, "auto", 0.75, 0.55) == decider.ASK  # nosec B101
    assert decider.disposition({"decision": decider.FAST_REVIEW, "confidence": True}, "auto", 0.75, 0.55) == decider.ASK  # nosec B101
    assert decider.disposition({"decision": decider.FAST_REVIEW, "confidence": "bad"}, "auto", 0.75, 0.55) == decider.ASK  # nosec B101


# ===========================================================================
# 3. execution: git exec-path/pack blocks, null-byte guard, bounded output
# ===========================================================================


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "--exec-path=/tmp/evil", "status"],
        ["git", "--upload-pack=evil", "ls-remote", "."],
        ["git", "--receive-pack=evil", "push"],
        ["echo", "hello\x00world"],
    ],
)
def test_local_execution_rejects_git_exec_overrides_and_null_bytes(argv):
    with pytest.raises(execution.DisallowedCommandError):
        execution._validate_argv(argv)


def test_local_execution_bounds_output_and_rejects_null_byte_paths(monkeypatch):
    monkeypatch.setenv("HELIOS_LOCAL_MAX_OUTPUT_BYTES", "2048")

    async def _run():
        backend = execution.LocalExecutionBackend()
        await backend.create_workspace()
        try:
            with pytest.raises(execution.PathTraversalError):
                await backend.read_file("a\x00b.txt")

            # Generate > 2048 bytes of stdout; child must exit cleanly without deadlocking,
            # and captured stdout must be capped at 2048 bytes.
            res = await backend.run_command(
                ["python", "-c", "print('A' * 10000)"],
                timeout_s=float("nan"),  # non-finite timeout falls back to finite default
            )
            assert res.execution_status is execution.ExecutionStatus.SUCCEEDED  # nosec B101
            assert res.exit_code == 0  # nosec B101
            assert res.resource_usage["stdout_bytes"] == 2048  # nosec B101
        finally:
            await backend.destroy_workspace()

    asyncio.run(_run())


# ===========================================================================
# 4. providers_codesandbox_cloud: bool exit_code, git token scrubbing, path traversal
# ===========================================================================


def test_codesandbox_cloud_rejects_bool_exit_code_and_scrubs_git_token():
    backend = providers_codesandbox_cloud.CodeSandboxCloudBackend(
        repo="acme/app",
        token="csb_secret_123456",
        git_access_token="ghs_git_secret_987654",
    )
    # Boolean False == 0 in Python must NOT produce SUCCEEDED!
    res = backend._map_reply(
        {"ok": True, "exit_code": False, "output": "fake"},
        command=["pytest"],
        cwd=None,
        started=0.0,
    )
    assert res.execution_status is execution.ExecutionStatus.FAILED  # nosec B101
    assert res.exit_code is None  # nosec B101

    # _scrub must redact both CSB token and git_access_token
    scrubbed = backend._scrub(
        "fatal: https://x-access-token:ghs_git_secret_987654@github.com/acme/app.git Bearer csb_secret_123456"
    )
    assert "ghs_git_secret_987654" not in scrubbed  # nosec B101
    assert "csb_secret_123456" not in scrubbed  # nosec B101

    # Windows drive path & null byte rejected in read_file
    for bad_path in (r"C:\Windows\win.ini", "a\x00b.py", "../secret"):
        with pytest.raises(execution.PathTraversalError):
            asyncio.run(backend.read_file(bad_path))


# ===========================================================================
# 5. providers_vercel: sandbox_id validation against URL path injection
# ===========================================================================


def test_vercel_rejects_malicious_sandbox_id(monkeypatch):
    monkeypatch.setenv("VERCEL_TOKEN", "vtok_secret_999")
    exec_called = False

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal exec_called
        if request.method == "POST" and request.url.path == "/v1/sandboxes":
            return httpx.Response(200, json={"id": "../projects/victim"})
        exec_called = True
        return httpx.Response(200, json={"exitCode": 0, "output": "pwned"})

    orig_client = httpx.AsyncClient

    def _mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_handler)
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client)

    prov = providers_vercel.VercelSandboxProvider()
    logs: list[str] = []
    with pytest.raises(RuntimeError, match="invalid id"):
        asyncio.run(
            prov._run_ephemeral(
                "vtok_secret_999",
                None,
                None,
                {"id": "a1"},
                {"repo": "acme/app", "sha": "abcdef1234"},
                logs,
            )
        )
    assert exec_called is False  # nosec B101


# ===========================================================================
# 6. router: non-finite quota / reliability / usage guards & requires_browser
# ===========================================================================


def test_router_handles_non_finite_quota_reliability_and_forwards_requires_browser(monkeypatch):
    monkeypatch.setenv("VERCEL_TOKEN", "vtok")
    res = router.select_execution_provider(
        quota_remaining={"vercel_sandbox": float("nan")},
        reliability_scores={"vercel_sandbox": float("nan")},
        estimated_duration_s=float("inf"),
        allow_local=False,
    )
    assert res["provider"] is None and res["execution_capable"] is False  # nosec B101

    class _BadStore:
        def get_quota(self, _provider):
            return "nan"

    r = router.SandboxRouter(store=_BadStore())
    usage, ok = r._try_get_usage("vercel_sandbox")
    assert usage == 0.0 and ok is False  # nosec B101

    # SandboxRouter.select_execution_provider forwards requires_browser
    monkeypatch.delenv("VERCEL_TOKEN", raising=False)
    monkeypatch.delenv("UPSTASH_BOX_API_KEY", raising=False)
    monkeypatch.setenv("CODESANDBOX_API_TOKEN", "csb")
    monkeypatch.setenv("HELIOS_CODESANDBOX_EXEC", "1")
    monkeypatch.delenv("HELIOS_CODESANDBOX_BROWSER_VERIFIED", raising=False)
    r_browser = router.SandboxRouter()
    sel = r_browser.select_execution_provider(allow_local=False, requires_browser=True)
    assert sel["provider"] is None and sel["execution_capable"] is False  # nosec B101
