"""Upstash Box provider: ephemeral box (via the ``upstash_box`` SDK) for agent runs.

Execution goes through ``AsyncEphemeralBox`` (``upstash_box`` 0.4.x): create
an ephemeral box, ``await box.exec.command(...)``, then delete it (bounded,
with a deferred-cleanup log line on failure; the sandbox TTL is the
backstop). This is the same proven pattern as ``backend/design/capture.py``.

Fail-soft: if ``UPSTASH_BOX_API_KEY`` is missing or the SDK/exec fails, it
degrades gracefully to review-only logic (marked as provider
``upstash_box`` with status ``completed_fallback`` and 0 CPU) and never
raises. There is no warm-box reuse.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import time

from .safety import CAPTURE_OUTPUT, safe_git_ref, safe_label, safe_repo, shell_quote

log = logging.getLogger(__name__)

DIFF_TRUNCATE = 24000


class UpstashBoxProvider:
    provider_name = "upstash_box"

    async def run(self, agent_config: dict, pr_context: dict) -> dict:
        logs: list[str] = []
        api_key = os.environ.get("UPSTASH_BOX_API_KEY")

        if not api_key:
            logs.append("upstash_box: UPSTASH_BOX_API_KEY missing — review fallback.")
            return await self._review_fallback(agent_config, pr_context, logs)

        logs.append("upstash_box: creating ephemeral box via SDK.")
        try:
            result = await self._run_via_sdk(api_key, agent_config, pr_context, logs)
            return result
        except Exception as exc:
            logs.append(f"upstash_box: SDK error ({type(exc).__name__}) — review fallback.")
            return await self._review_fallback(agent_config, pr_context, logs)

    async def _run_via_sdk(self, api_key: str, agent_config: dict, pr_context: dict,
                           logs: list[str]) -> dict:
        """Execute agent steps inside an ephemeral box via the Python SDK."""
        from upstash_box import AsyncEphemeralBox

        # Validate/build first so bad webhook input never leaves a box behind.
        script = _build_script(agent_config, pr_context)
        github_token = str(pr_context.get("github_token") or "").strip()

        def _scrub(text: object) -> str:
            out = str(text or "")
            for secret in (api_key, github_token):
                if secret:
                    out = out.replace(secret, "[redacted]")
            return out

        try:
            raw_timeout = float(pr_context.get("test_timeout_s") or 120.0)
            exec_timeout = min(600.0, max(0.01, raw_timeout)) if math.isfinite(raw_timeout) else 120.0
        except (TypeError, ValueError):
            exec_timeout = 120.0

        create_kwargs: dict[str, object] = {"api_key": api_key, "runtime": "node", "ttl": 600}
        if github_token:
            # Pass GitHub token strictly via box env (never interpolated into command/URLs).
            create_kwargs["env"] = {"GH_TOKEN": github_token}

        started = time.monotonic()
        box = await AsyncEphemeralBox.create(**create_kwargs)
        text = ""
        elapsed = 0.0
        async with box:
            try:
                try:
                    result = await asyncio.wait_for(
                        box.exec.command("bash -c " + shell_quote(script)),
                        timeout=exec_timeout,
                    )
                except asyncio.TimeoutError:
                    logs.append("upstash_box: exec timed out.")
                    raise RuntimeError("upstash_box exec timed out")
                text = _scrub(result.result or "")
                if result.status != "completed" or result.exit_code != 0:
                    logs.append(f"upstash_box: exec {result.status} (exit code {result.exit_code}).")
                    raise RuntimeError("upstash_box exec did not succeed")
                elapsed = time.monotonic() - started
                logs.append(f"upstash_box: exec ok ({len(text)} chars output).")
                logs.extend(text.splitlines()[:50])
            finally:
                delete_task = asyncio.ensure_future(box.delete())
                try:
                    async with asyncio.timeout(10):
                        await asyncio.shield(delete_task)
                except asyncio.CancelledError:
                    await asyncio.wait({delete_task}, timeout=10)
                    raise
                except Exception:
                    logs.append("upstash_box: Box cleanup deferred to the sandbox TTL.")
        return {
            "provider": "upstash_box",
            "status": "completed",
            "logs": [_scrub(line) for line in logs],
            "diff": text[:DIFF_TRUNCATE],
            "executed_sha": pr_context.get("sha"),
            "cpu_seconds": round(elapsed, 2),
            "pr_comment_posted": False,
        }

    async def _review_fallback(self, agent_config: dict, pr_context: dict,
                               logs: list[str]) -> dict:
        """Run review-only logic but attribute it to upstash_box."""
        from .providers_review import ReviewOnlyProvider

        review = ReviewOnlyProvider()
        result = await review.run(agent_config, pr_context)
        result["provider"] = "upstash_box"
        # No sandbox was provisioned: never bill quota for the fallback.
        result["cpu_seconds"] = 0.0
        result["logs"] = logs + result.get("logs", [])
        if result.get("status") == "completed":
            result["status"] = "completed_fallback"
        return result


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


def _build_script(agent_config: dict, pr_context: dict) -> str:
    repo = safe_repo(pr_context.get("repo", ""))
    try:
        pr_number = int(pr_context.get("pr_number") or 0)
    except (TypeError, ValueError):
        pr_number = 0
    # Older jobs without a SHA can still fetch GitHub's PR ref, including fork PRs.
    ref = safe_git_ref(pr_context.get("sha") or (f"pull/{pr_number}/head" if pr_number > 0 else ""))
    prompt = (agent_config.get("system_prompt", "") or "")[:2000]
    agent_id = safe_label(agent_config.get("id") or agent_config.get("name"))
    echo_line = f"agent={agent_id} prompt={prompt[:200]}"
    clone_url = f"https://github.com/{repo}.git"
    has_token = bool(str(pr_context.get("github_token") or "").strip())
    # test_command is server-derived from the repo profile (see
    # main._repo_test_command), never webhook input; only a stripped
    # single-line value is interpolated.
    test_command = str(pr_context.get("test_command") or "").strip()
    if test_command and "\n" not in test_command and "\r" not in test_command:
        tail = f"capture 40 bash -c {shell_quote(test_command)}"
    else:
        tail = f"capture 5 echo {shell_quote(echo_line)}"
    prefix = CAPTURE_OUTPUT + (_GIT_ASKPASS_SETUP if has_token else "")
    post_checkout = _GIT_ASKPASS_CLEANUP if has_token else ""
    return (
        prefix
        + f"capture 20 git clone --depth 50 {shell_quote(clone_url)} work && "
        f"cd work && capture 20 git fetch origin {shell_quote(ref)} && capture 5 git checkout FETCH_HEAD && "
        f"{post_checkout}"
        f"{tail}"
    )
