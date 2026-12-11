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
It best-effort creates a preview sandbox from the PR's git repo/ref via the
define endpoint (sending the SDK-style git-source shape), records
``sandbox_url`` when one comes back, best-effort DELETEs the sandbox, then
falls through to the review-only logic attributed to ``codesandbox`` with
``cpu_seconds=0.0`` (preview creation is not billed as review CPU) and
status ``completed_fallback`` when the review completed. It never raises
and never logs the token.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from .safety import safe_git_ref, safe_repo

log = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://codesandbox.io/api/v1"
DIFF_TRUNCATE = 24000


def codesandbox_token() -> str:
    """API token from ``CODESANDBOX_API_TOKEN`` (``CODESANDBOX_TOKEN`` accepted)."""
    return (os.environ.get("CODESANDBOX_API_TOKEN") or os.environ.get("CODESANDBOX_TOKEN") or "").strip()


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


def _sandbox_id(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    for key in ("sandbox_id", "sandboxId", "id"):
        value = data.get(key)
        if value:
            return str(value)
    nested = data.get("sandbox")
    if isinstance(nested, dict):
        return _sandbox_id(nested)
    return ""


def _sandbox_url(data: Any) -> str:
    """Extract a sandbox editor URL defensively; ``""`` when none is present."""
    if not isinstance(data, dict):
        return ""
    for key in ("sandboxUrl", "sandbox_url", "url", "editorUrl", "editor_url"):
        value = data.get(key)
        if isinstance(value, str) and value.strip().startswith(("http://", "https://")):
            return value.strip()
    nested = data.get("sandbox")
    if isinstance(nested, dict):
        nested_url = _sandbox_url(nested)
        if nested_url:
            return nested_url
    sandbox_id = _sandbox_id(data)
    return f"https://codesandbox.io/s/{sandbox_id}" if sandbox_id else ""


class CodeSandboxProvider:
    provider_name = "codesandbox"

    async def run(self, agent_config: dict, pr_context: dict) -> dict:
        logs: list[str] = []
        token = codesandbox_token()
        if not token:
            logs.append("codesandbox: CODESANDBOX_API_TOKEN missing — review fallback.")
            return await self._review_fallback(agent_config, pr_context, logs)

        sandbox_url = ""
        try:
            # Validate/build first so bad webhook input never reaches the API.
            payload = _build_create_payload(
                pr_context.get("repo", ""), pr_context.get("sha", ""), codesandbox_team_id()
            )
            sandbox_url = await self._create_preview(token, payload, logs)
        except Exception as exc:
            logs.append(f"codesandbox: API error ({type(exc).__name__}) — review fallback.")
            return await self._review_fallback(agent_config, pr_context, logs, sandbox_url=sandbox_url)

        logs.append(
            "codesandbox: CodeSandbox REST API has no documented remote-exec "
            "endpoint (SDK-only commands.run) — review fallback for the actual review."
        )
        return await self._review_fallback(agent_config, pr_context, logs, sandbox_url=sandbox_url)

    async def _create_preview(self, token: str, payload: dict, logs: list[str]) -> str:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        api_base = codesandbox_api_base()
        sandbox_id = ""
        sandbox_url = ""
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                f"{api_base}/sandboxes/define?json=1", headers=headers, json=payload
            )
            if resp.status_code not in (200, 201, 202):
                logs.append(f"codesandbox: create failed HTTP {resp.status_code}.")
                raise RuntimeError(f"sandbox create HTTP {resp.status_code}")
            data = resp.json() if resp.content else {}
            sandbox_id = _sandbox_id(data)
            sandbox_url = _sandbox_url(data)
            logs.append(
                f"codesandbox: preview sandbox created id={sandbox_id[:12] or '?'}"
                + (f" url={sandbox_url}" if sandbox_url else "")
                + "."
            )
            # Best-effort teardown: no REST delete is documented for the
            # define API (the SDK exposes sandboxes.delete), so failures
            # here are logged and swallowed rather than trusted.
            if sandbox_id:
                await self._try_teardown(client, api_base, sandbox_id, headers, logs)
        return sandbox_url

    async def _try_teardown(self, client: Any, api_base: str, sandbox_id: str,
                            headers: dict, logs: list[str]) -> None:
        try:
            r = await client.delete(f"{api_base}/sandboxes/{sandbox_id}", headers=headers)
            logs.append(f"codesandbox: teardown HTTP {r.status_code}.")
        except Exception as exc:
            logs.append(f"codesandbox: teardown error ({type(exc).__name__}).")

    async def _review_fallback(self, agent_config: dict, pr_context: dict,
                               logs: list[str], *, sandbox_url: str = "") -> dict:
        try:
            from .providers_review import ReviewOnlyProvider

            review = ReviewOnlyProvider()
            result = await review.run(agent_config, pr_context)
        except Exception as exc:
            result = {
                "provider": "codesandbox",
                "status": "failed",
                "logs": logs + [f"codesandbox: review fallback error ({type(exc).__name__})."],
                "diff": "",
                "cpu_seconds": 0.0,
                "pr_comment_posted": False,
            }
            if sandbox_url:
                result["sandbox_url"] = sandbox_url
            return result
        result["provider"] = "codesandbox"
        # Preview creation is not review execution: never bill quota here.
        result["cpu_seconds"] = 0.0
        result["logs"] = logs + result.get("logs", [])
        if result.get("status") == "completed":
            result["status"] = "completed_fallback"
        if sandbox_url:
            result["sandbox_url"] = sandbox_url
        return result
