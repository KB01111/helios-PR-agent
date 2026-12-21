"""Vercel Sandbox provider: ephemeral sandboxes for one-shot agent runs.

Best-effort implementation against the Vercel Sandbox API. Creates an
ephemeral sandbox, runs the agent steps, then tears it down. Requires
``VERCEL_TOKEN`` (``VERCEL_API_TOKEN`` also accepted). On missing token
or API error, degrades gracefully to review-only logic attributed to
``vercel_sandbox`` and never raises.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import re
from typing import Any

import httpx

from .safety import CAPTURE_OUTPUT, safe_git_ref, safe_label, safe_repo, shell_quote

log = logging.getLogger(__name__)

SANDBOX_API = "https://api.vercel.com/v1/sandboxes"
DIFF_TRUNCATE = 24000
_SANDBOX_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


class VercelSandboxProvider:
    provider_name = "vercel_sandbox"

    async def run(self, agent_config: dict, pr_context: dict) -> dict:
        logs: list[str] = []
        token = os.environ.get("VERCEL_TOKEN") or os.environ.get("VERCEL_API_TOKEN")
        team_id = os.environ.get("VERCEL_TEAM_ID")
        project_id = os.environ.get("VERCEL_PROJECT_ID")

        if not token:
            logs.append("vercel_sandbox: VERCEL_TOKEN missing — review fallback.")
            return await self._review_fallback(agent_config, pr_context, logs)

        import time
        started = time.monotonic()
        try:
            result = await self._run_ephemeral(
                token, team_id, project_id, agent_config, pr_context, logs
            )
            elapsed = time.monotonic() - started
            result["cpu_seconds"] = round(elapsed, 2)  # ~1 vCPU
            return result
        except Exception as exc:
            elapsed = time.monotonic() - started
            logs.append(f"vercel_sandbox: API error ({type(exc).__name__}) — review fallback.")
            return await self._review_fallback(agent_config, pr_context, logs)

    async def _run_ephemeral(self, token: str, team_id: str | None, project_id: str | None,
                             agent_config: dict, pr_context: dict,
                             logs: list[str]) -> dict:
        params: dict[str, str] = {}
        if team_id:
            params["teamId"] = team_id
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

        # Validate/build first so bad webhook input never leaves a sandbox behind.
        script = _build_command(agent_config, pr_context)
        github_token = str(pr_context.get("github_token") or "").strip()

        def _scrub(text: object) -> str:
            out = str(text or "")
            for secret in (token, github_token):
                if secret:
                    out = out.replace(secret, "[redacted]")
            out = re.sub(r"Bearer\s+\S+", "Bearer [redacted]", out, flags=re.IGNORECASE)
            return out

        try:
            raw_timeout = float(pr_context.get("test_timeout_s") or 120.0)
            exec_timeout = min(600.0, max(0.01, raw_timeout)) if math.isfinite(raw_timeout) else 120.0
        except (TypeError, ValueError):
            exec_timeout = 120.0

        sandbox_id = ""
        output = ""
        # 1. Create sandbox (dedicated 60s timeout so create never inherits long exec timeouts).
        async with httpx.AsyncClient(timeout=60.0) as create_client:
            payload: dict[str, Any] = {"command": ["sleep", "600"]}
            if project_id:
                payload["projectId"] = project_id
            resp = await create_client.post(SANDBOX_API, headers=headers, params=params, json=payload)
            if resp.status_code not in (200, 201, 202):
                logs.append(f"vercel_sandbox: create failed HTTP {resp.status_code}.")
                raise RuntimeError(f"sandbox create HTTP {resp.status_code}")
            try:
                raw_data = resp.json() if resp.content else {}
            except ValueError:
                raw_data = {}
            data = raw_data if isinstance(raw_data, dict) else {}
            sandbox_id = str(data.get("id") or data.get("sandboxId") or "").strip()
            if not sandbox_id or not _SANDBOX_ID_RE.fullmatch(sandbox_id) or sandbox_id in (".", ".."):
                logs.append("vercel_sandbox: create returned invalid sandbox id.")
                raise RuntimeError("sandbox create returned invalid id")
            logs.append(f"vercel_sandbox: ephemeral sandbox created id={sandbox_id[:12] or '?'}.")

        # 2. Exec agent steps — teardown is guaranteed in finally on failure/timeout/cancel.
        try:
            exec_payload: dict[str, Any] = {"command": ["sh", "-c", script]}
            if github_token:
                # Pass GitHub token strictly via env (never interpolated into argv/URLs).
                exec_payload["env"] = {"GH_TOKEN": github_token}
            async with httpx.AsyncClient(timeout=max(60.0, exec_timeout + 10.0)) as exec_client:
                exec_resp = await asyncio.wait_for(
                    exec_client.post(
                        f"{SANDBOX_API}/{sandbox_id}/exec",
                        headers=headers,
                        params=params,
                        json=exec_payload,
                    ),
                    timeout=exec_timeout,
                )
            if exec_resp.status_code in (200, 201):
                try:
                    raw_edata = exec_resp.json() if exec_resp.content else {}
                except ValueError:
                    raw_edata = {}
                edata = raw_edata if isinstance(raw_edata, dict) else {}
                exit_code = edata.get("exitCode", edata.get("exit_code"))
                valid_exit = isinstance(exit_code, int) and not isinstance(exit_code, bool)
                if not valid_exit or exit_code != 0:
                    logs.append(f"vercel_sandbox: exec exit code {exit_code if valid_exit else 'unavailable'}.")
                    raise RuntimeError("sandbox exec did not succeed")
                output = _scrub(edata.get("output") or edata.get("stdout") or "")
                logs.append("vercel_sandbox: exec ok.")
            else:
                logs.append(f"vercel_sandbox: exec HTTP {exec_resp.status_code}.")
                output = _scrub(exec_resp.text)
                # Honest failure: caller (run) falls back to review-only
                # instead of reporting a failed exec as completed.
                raise RuntimeError(f"sandbox exec HTTP {exec_resp.status_code}")
        except asyncio.TimeoutError:
            logs.append("vercel_sandbox: exec timed out.")
            raise RuntimeError("sandbox exec timed out")
        except RuntimeError:
            raise
        except Exception as exc:
            logs.append(f"vercel_sandbox: exec error ({type(exc).__name__}).")
            raise
        finally:
            # 3. Teardown always runs, on its own client and task, so
            # cancellation/timeout/error (or closing this client) can't interrupt it.
            if sandbox_id:
                task = asyncio.ensure_future(
                    _teardown(sandbox_id, headers, params, logs)
                )
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    await asyncio.wait({task}, timeout=20)
                    raise

        logs.extend(output.splitlines()[:50])
        return {
            "provider": "vercel_sandbox",
            "status": "completed",
            "logs": [_scrub(line) for line in logs],
            "diff": output[:DIFF_TRUNCATE],
            "executed_sha": pr_context.get("sha"),
            "cpu_seconds": 0.0,  # filled in by caller with elapsed
            "pr_comment_posted": False,
        }

    async def _review_fallback(self, agent_config: dict, pr_context: dict,
                               logs: list[str]) -> dict:
        from .providers_review import ReviewOnlyProvider

        review = ReviewOnlyProvider()
        result = await review.run(agent_config, pr_context)
        result["provider"] = "vercel_sandbox"
        # No sandbox was provisioned: never bill quota for the fallback.
        result["cpu_seconds"] = 0.0
        result["logs"] = logs + result.get("logs", [])
        if result.get("status") == "completed":
            result["status"] = "completed_fallback"
        return result


async def _teardown(sandbox_id: str, headers: dict, params: dict, logs: list[str]) -> None:
    try:
        async with httpx.AsyncClient(timeout=15.0) as c:
            r = await c.delete(f"{SANDBOX_API}/{sandbox_id}", headers=headers, params=params)
        logs.append(f"vercel_sandbox: teardown HTTP {r.status_code}.")
    except Exception as exc:
        logs.append(f"vercel_sandbox: teardown error ({type(exc).__name__}).")


_GIT_ASKPASS_SETUP = """
git_askpass_file=$(mktemp) || exit $?
chmod 700 "$git_askpass_file"
cat <<'__HELIOS_ASKPASS__' >"$git_askpass_file"
#!/bin/sh
case "$1" in
    *Username*) printf '%s\\n' "x-access-token" ;;
    *Password*) printf '%s\\n' "${GH_TOKEN:-}" ;;
esac
__HELIOS_ASKPASS__
trap 'rm -f "$capture_status_file" "$git_askpass_file"' 0
export GIT_ASKPASS="$git_askpass_file" GIT_TERMINAL_PROMPT=0
"""

_GIT_ASKPASS_CLEANUP = '{ unset GH_TOKEN GIT_ASKPASS; rm -f "$git_askpass_file"; } && '


def _build_command(agent_config: dict, pr_context: dict) -> str:
    repo = safe_repo(pr_context.get("repo", ""))
    sha = safe_git_ref(pr_context.get("sha", ""))
    agent_id = safe_label(agent_config.get("id") or agent_config.get("name"))
    clone_url = f"https://github.com/{repo}.git"
    has_token = bool(str(pr_context.get("github_token") or "").strip())
    # test_command is server-derived from the repo profile (see
    # main._repo_test_command), never webhook input; only a stripped
    # single-line value is interpolated.
    test_command = str(pr_context.get("test_command") or "").strip()
    test_segment = (
        test_command if test_command and "\n" not in test_command and "\r" not in test_command
        else "npm run lint || npm test"
    )
    prefix = CAPTURE_OUTPUT + (_GIT_ASKPASS_SETUP if has_token else "")
    post_checkout = _GIT_ASKPASS_CLEANUP if has_token else ""
    return (
        prefix
        + f"capture 5 git clone --depth 50 {shell_quote(clone_url)} work && "
        f"cd work && capture 20 git fetch --depth 1 origin {shell_quote(sha)} && "
        "capture 5 git checkout --detach FETCH_HEAD && "
        f"{post_checkout}"
        f"capture 40 sh -c {shell_quote(test_segment)} && "
        f"echo {shell_quote(f'agent={agent_id} done')}"
    )
