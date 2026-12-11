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
import os
from typing import Any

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

        logs.append(
            "codesandbox: preview creation skipped — the CodeSandbox define API "
            "is files-based and cannot import this repo at a commit (git import "
            "and exec are SDK-only), so no preview sandbox was created. "
            "Review fallback for the actual review."
        )
        return await self._review_fallback(agent_config, pr_context, logs)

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
