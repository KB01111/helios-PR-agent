"""CodeSandbox provider: best-effort preview sandbox creation + review fallback.

Researched CodeSandbox API surface (2026-12, docs/sdk + docs/importing):

* Legacy REST: ``POST https://codesandbox.io/api/v1/sandboxes/define?json=1``
  with a JSON body creates a sandbox and returns ``{"sandbox_id": ...}``;
  the editor URL is ``https://codesandbox.io/s/{sandbox_id}``
  (https://codesandbox.io/docs/importing, https://codesandbox.io/docs/api,
  sandpack-client ``runtime/index.ts``). That endpoint is documented for
  file/template definitions, not for importing a git repo at a commit.
* Modern SDK (``@codesandbox/sdk``): ``sdk.sandboxes.create({source: "git",
  url, branch})`` / ``sdk.sandboxes.create({id: templateId})`` with a
  ``CSB_API_KEY`` token from https://codesandbox.io/t/api, then
  ``sandbox.connect()`` gives ``commands.run`` / ``shells.run`` /
  ``terminals`` exec surfaces and ``sdk.sandboxes.delete(id)`` teardown
  (https://codesandbox.io/docs/sdk/create,
  https://codesandbox.io/docs/sdk/commands,
  https://codesandbox.io/docs/sdk/delete,
  https://github.com/codesandbox/codesandbox-sdk README).

There is **no documented plain-REST exec endpoint** on
``codesandbox.io/api/v1``: command execution is SDK-only (over CodeSandbox's
internal Pitcher transport), so this provider never fabricates an exec call.
Git import is likewise SDK-only: the REST define endpoint takes a ``files``
map, not a git source, so posting a git-source payload there would either be
rejected or create a sandbox that does not contain the PR — this provider
therefore does **not** call define and never reports a preview URL. It
validates the repo/ref, logs that preview creation is skipped, and falls
through to the review-only logic attributed to ``codesandbox`` with
``cpu_seconds=0.0`` and status ``completed_fallback`` when the review
completed. It never raises and never logs the token.
"""
from __future__ import annotations

import logging
import math
import os
import time
from typing import Any

from .safety import safe_git_ref, safe_repo

log = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://codesandbox.io/api/v1"
DIFF_TRUNCATE = 24000


def codesandbox_token() -> str:
    """API token from ``CODESANDBOX_API_TOKEN`` (``CODESANDBOX_TOKEN``/``CSB_API_KEY`` accepted)."""
    return (
        os.environ.get("CODESANDBOX_API_TOKEN")
        or os.environ.get("CODESANDBOX_TOKEN")
        or os.environ.get("CSB_API_KEY")
        or ""
    ).strip()


def codesandbox_team_id() -> str | None:
    value = (os.environ.get("CODESANDBOX_TEAM_ID") or "").strip()
    return value or None


def codesandbox_api_base() -> str:
    value = (os.environ.get("CODESANDBOX_API_BASE") or "").strip().rstrip("/") or DEFAULT_API_BASE
    return value


def _build_create_payload(repo: object, sha: object, team_id: str | None = None) -> dict[str, Any]:
    """SDK-style git-source create payload for a repo at a validated ref.

    Raises ``UnsafeSandboxInput`` (via safety helpers) for an invalid
    repo/ref — callers must not build URLs/payloads from unvalidated input.
    """
    safe = safe_repo(repo)
    ref = safe_git_ref(sha)
    url = f"https://github.com/{safe}.git"
    payload: dict[str, Any] = {
        "source": "git",
        "url": url,
        "git": {"url": url, "ref": ref},
        "ref": ref,
        "commit": ref,
        "sha": ref,
    }
    if team_id:
        payload["teamId"] = str(team_id)
        payload["team_id"] = str(team_id)
    return payload


class CodeSandboxProvider:
    provider_name = "codesandbox"

    async def run(self, agent_config: dict, pr_context: dict) -> dict:
        logs: list[str] = []
        token = codesandbox_token()
        if not token:
            logs.append("codesandbox: CODESANDBOX_API_TOKEN missing — review fallback.")
            return await self._review_fallback(agent_config, pr_context, logs)

        try:
            # Validate/build first so bad webhook input is rejected before
            # anything else — the payload is validation-only (see docstring).
            _build_create_payload(
                pr_context.get("repo", ""), pr_context.get("sha", ""), codesandbox_team_id()
            )
        except Exception as exc:
            logs.append(f"codesandbox: invalid repo/ref ({type(exc).__name__}) — review fallback.")
            return await self._review_fallback(agent_config, pr_context, logs)

        if (os.environ.get("HELIOS_CODESANDBOX_EXEC") or "").strip() == "1":
            if pr_context.get("repo") and pr_context.get("sha"):
                if not pr_context.get("test_command"):
                    # Precheck BEFORE provisioning a VM: checkout alone is
                    # not execution evidence, so never create a sandbox that
                    # cannot verify anything. Legacy review fallback instead.
                    logs.append(
                        "codesandbox: HELIOS_CODESANDBOX_EXEC=1 but pr_context lacks "
                        "test_command — review fallback (no sandbox provisioned)."
                    )
                    return await self._review_fallback(agent_config, pr_context, logs)
                return await self._run_cloud_exec(agent_config, pr_context, logs, token)
            logs.append("codesandbox: HELIOS_CODESANDBOX_EXEC=1 but pr_context lacks repo/sha — review fallback.")

        logs.append(
            "codesandbox: preview creation skipped — the CodeSandbox define API "
            "is files-based and cannot import this repo at a commit (git import "
            "and exec are SDK-only), so no preview sandbox was created. "
            "Review fallback for the actual review."
        )
        return await self._review_fallback(agent_config, pr_context, logs)

    async def _run_cloud_exec(self, agent_config: dict, pr_context: dict,
                              logs: list[str], token: str) -> dict:
        """Real cloud execution via the Node SDK helper (opt-in, flag-gated).

        Any failure/unavailable outcome falls back to the review path with a
        log line naming only the failure class/message (never the token).
        The VM is always destroyed in ``finally``.
        """
        try:
            from .providers_codesandbox_cloud import CodeSandboxCloudBackend
        except ImportError:  # pragma: no cover - repo-root layout
            from backend.sandboxes.providers_codesandbox_cloud import CodeSandboxCloudBackend  # type: ignore[no-redef]

        from .execution import ExecutionStatus, execution_gate_satisfied

        github_token = str(pr_context.get("github_token") or "").strip() or None

        def _scrub(text: object, limit: int | None = 200) -> str:
            out = str(text or "")
            for secret in (token, github_token):
                if secret:
                    out = out.replace(secret, "[redacted]")
            return out[:limit] if limit is not None else out

        def _scrub_obj(val: Any) -> Any:
            if isinstance(val, str):
                return _scrub(val, limit=None)
            if isinstance(val, dict):
                return {k: _scrub_obj(v) for k, v in val.items()}
            if isinstance(val, list):
                return [_scrub_obj(v) for v in val]
            return val

        repo = str(pr_context.get("repo", ""))
        sha = str(pr_context.get("sha", ""))
        backend = CodeSandboxCloudBackend(repo=repo, git_access_token=github_token)
        started = time.monotonic()
        # Tracked so the finally block can append the deletion-unconfirmed
        # log line to the exact dict being returned (fallback dicts copy the
        # logs list, so appending to ``logs`` alone would not surface).
        pending_result: dict[str, Any] | None = None
        try:
            workspace_id = await backend.create_workspace()
            if not workspace_id:
                reason = _scrub(getattr(backend, "_unavailable_reason", "") or "unavailable")
                logs.append(f"codesandbox: cloud exec unavailable ({reason}) — review fallback.")
                pending_result = await self._review_fallback(agent_config, pr_context, logs)
                return pending_result
            ref = await backend.checkout_snapshot(sha)
            logs.append(f"codesandbox: cloud workspace {workspace_id} checked out {ref}.")
            test_command = pr_context.get("test_command")
            execution: dict[str, Any]
            output_text = ""
            if test_command:
                try:
                    raw_timeout = float(pr_context.get("test_timeout_s") or 120.0)
                    timeout_s = min(600.0, max(0.01, raw_timeout)) if math.isfinite(raw_timeout) else 120.0
                except (TypeError, ValueError):
                    timeout_s = 120.0
                result = await backend.run_command(test_command, timeout_s=timeout_s)
                execution = _scrub_obj(result.to_dict())
                # Capture output before destroy removes the local artifact dir.
                stdout_ref = result.stdout_reference
                if stdout_ref:
                    try:
                        from pathlib import Path as _Path

                        output_text = _Path(stdout_ref).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        output_text = ""
                if output_text:
                    # Redact the full text first, then truncate the excerpt.
                    execution["output"] = _scrub(output_text, limit=4000)
                if (
                    result.execution_status in (ExecutionStatus.UNAVAILABLE, ExecutionStatus.TIMED_OUT)
                    or result.exit_code is None
                ):
                    reason = _scrub(
                        (result.resource_usage or {}).get("error")
                        or (result.resource_usage or {}).get("reason")
                        or result.execution_status.value
                    )
                    logs.append(
                        f"codesandbox: cloud exec {result.execution_status.value} ({reason}) — review fallback."
                    )
                    fallback = await self._review_fallback(agent_config, pr_context, logs)
                    fallback["execution"] = execution
                    pending_result = fallback
                    return fallback
                logs.append(
                    "codesandbox: cloud test command finished "
                    f"exit_code={result.exit_code} status={result.execution_status.value}."
                )
                if result.exit_code != 0 or not execution_gate_satisfied(result, expected_sha=sha or None):
                    # A completed cloud run with failing/unverified tests is
                    # NOT a completed review: never suppress the review (or
                    # claim success) on exit_code != 0 / unverified evidence.
                    logs.append(
                        "codesandbox: cloud test command did not verify "
                        f"(exit_code={result.exit_code}) — review fallback."
                    )
                    fallback = await self._review_fallback(agent_config, pr_context, logs)
                    fallback["execution"] = execution
                    pending_result = fallback
                    return fallback
            else:
                logs.append(
                    "codesandbox: no test_command in pr_context; checkout only, "
                    "no verification run — review fallback (checkout alone is "
                    "not execution evidence)."
                )
                execution = {
                    "provider": "codesandbox",
                    "workspace_id": workspace_id,
                    "code_sha_or_candidate_hash": ref,
                    "command": [],
                    "working_directory": "",
                    "exit_code": None,
                    "stdout_reference": None,
                    "stderr_reference": None,
                    "duration_s": round(time.monotonic() - started, 6),
                    "resource_usage": {"checkout_only": True},
                    "environment_fingerprint": backend.environment_fingerprint(),
                    "artifact_references": [],
                    "execution_status": ExecutionStatus.UNAVAILABLE.value,
                    "status": ExecutionStatus.UNAVAILABLE.value,
                }
                fallback = await self._review_fallback(agent_config, pr_context, logs)
                fallback["execution"] = execution
                pending_result = fallback
                return fallback
            # Verified success: still run the review (the sandbox was
            # verification evidence, not the review itself) and attach the
            # execution dict. Status stays completed_fallback (honest: the
            # review ran via the fallback path) with real cloud cpu time.
            elapsed = round(time.monotonic() - started, 2)
            pending_result = await self._review_fallback(agent_config, pr_context, logs)
            pending_result["execution"] = execution
            pending_result["cpu_seconds"] = elapsed
            return pending_result
        except Exception as exc:  # noqa: BLE001 - honest fallback, class/message only
            logs.append(f"codesandbox: cloud exec failed ({_scrub(f'{type(exc).__name__}: {exc}')}) — review fallback.")
            pending_result = await self._review_fallback(agent_config, pr_context, logs)
            return pending_result
        finally:
            destroyed = False
            had_workspace = bool(getattr(backend, "workspace_id", "") or "")
            try:
                import asyncio as _asyncio

                destroy_task = _asyncio.ensure_future(backend.destroy_workspace())
                try:
                    destroyed = bool(await _asyncio.shield(destroy_task))
                except _asyncio.CancelledError:
                    await _asyncio.wait({destroy_task}, timeout=15)
                    destroyed = bool(destroy_task.done() and not destroy_task.cancelled() and destroy_task.exception() is None and destroy_task.result())
                    raise
            except Exception:  # noqa: BLE001 - teardown must never mask the result
                destroyed = False
            if not destroyed and had_workspace:
                line = "codesandbox: sandbox deletion unconfirmed (id retained for retry)"
                logs.append(line)
                if pending_result is not None:
                    result_logs = pending_result.get("logs")
                    if isinstance(result_logs, list):
                        if line not in result_logs:
                            result_logs.append(line)
                    else:
                        pending_result["logs"] = [line]

    async def _review_fallback(self, agent_config: dict, pr_context: dict,
                               logs: list[str]) -> dict:
        try:
            from .providers_review import ReviewOnlyProvider

            review = ReviewOnlyProvider()
            result = await review.run(agent_config, pr_context)
        except Exception as exc:
            return {
                "provider": "codesandbox",
                "status": "failed",
                "logs": logs + [f"codesandbox: review fallback error ({type(exc).__name__})."],
                "diff": "",
                "cpu_seconds": 0.0,
                "pr_comment_posted": False,
            }
        result["provider"] = "codesandbox"
        # No sandbox execution happened: never bill quota here.
        result["cpu_seconds"] = 0.0
        result["logs"] = logs + result.get("logs", [])
        if result.get("status") == "completed":
            result["status"] = "completed_fallback"
        return result
