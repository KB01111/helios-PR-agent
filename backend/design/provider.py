"""Orchestrates one design review: files -> optional screenshots -> LLM -> comment."""
from __future__ import annotations

import asyncio
import re
import time
from typing import Any

import httpx

try:  # cwd=backend
    import gh_http
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import gh_http  # type: ignore[no-redef]


try:  # cwd=backend
    import github_app
    import store
    from review.pipeline import LLMCallError, call_llm
    from sandboxes.providers_review import _find_previous_review_comment
    from sandboxes.safety import safe_repo, UnsafeSandboxInput
except ImportError:  # pragma: no cover - repo-root layout
    from backend import store
    from backend import github_app  # type: ignore[no-redef]
    from backend.review.pipeline import LLMCallError, call_llm  # type: ignore[no-redef]
    from backend.sandboxes.providers_review import _find_previous_review_comment  # type: ignore[no-redef]
    from backend.sandboxes.safety import safe_repo, UnsafeSandboxInput

from .config import changed_ui_files, settings_from
from .prompt import (
    DESIGN_SYSTEM_PROMPT,
    build_design_prompt,
    build_review_messages,
    design_marker,
    parse_review,
    render_design_comment,
)
from .capture import CaptureUnavailable, capture_plan, fetch_archive, preview_origin, run_capture
from .screenshots import upload_screenshots

GITHUB_API = "https://api.github.com"
DESIGN_CHECK_NAME = "PR Agent · Design review"
_MAX_FILE_PAGES = 4
_CAPTURE_PROVIDERS = ("vercel_sandbox", "upstash_box")


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _result(
    *,
    status: str,
    logs: list[str],
    review: dict[str, Any] | None = None,
    screenshots: list[dict[str, Any]] | None = None,
    posted: bool = False,
    cpu_seconds: float = 0.0,
) -> dict[str, Any]:
    return {
        "provider": "review_only",
        "status": status,
        "logs": logs,
        "diff": "",
        "cpu_seconds": cpu_seconds,
        "pr_comment_posted": posted,
        "review_posted": posted,
        "design_review": review,
        "screenshots": screenshots or [],
        "findings": [],
        "new_findings": [],
    }


def _auto_capture_provider(agent_config: dict[str, Any], settings: Any) -> str:
    choice = str(getattr(settings, "sandbox", "auto") or "auto").lower()
    if choice == "none":
        return "review_only"
    if choice == "vercel":
        return "vercel_sandbox"
    if choice == "box":
        return "upstash_box"
    mode = str(agent_config.get("runtime_mode") or "review_only").lower()
    if mode == "ephemeral":
        return "vercel_sandbox"
    if mode == "interactive":
        return "upstash_box"
    return "review_only"


async def _fetch_pr(client: httpx.AsyncClient, repo: str, pr_number: int,
                    headers: dict[str, str], logs: list[str]) -> dict[str, Any] | None:
    resp = await client.get(f"{GITHUB_API}/repos/{repo}/pulls/{pr_number}", headers=headers)
    if resp.status_code != 200:
        logs.append(f"design: PR metadata HTTP {resp.status_code}.")
        return None
    data = resp.json() if resp.content else {}
    return data if isinstance(data, dict) else None


async def _fetch_files(client: httpx.AsyncClient, repo: str, pr_number: int,
                       headers: dict[str, str], logs: list[str]) -> list[dict[str, Any]] | None:
    files: list[dict[str, Any]] = []
    for page in range(1, _MAX_FILE_PAGES + 1):
        resp = await client.get(
            f"{GITHUB_API}/repos/{repo}/pulls/{pr_number}/files",
            headers=headers,
            params={"per_page": 100, "page": page},
        )
        if resp.status_code != 200:
            logs.append(f"design: PR files HTTP {resp.status_code}.")
            return None
        batch = resp.json() if resp.content else []
        if not isinstance(batch, list):
            logs.append("design: PR files returned an invalid response.")
            return None
        files.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < 100:
            break
    return files


async def _head_is_current(client: httpx.AsyncClient, repo: str, pr_number: int,
                           sha: str, headers: dict[str, str]) -> bool | None:
    if not sha:
        return None
    try:
        resp = await client.get(f"{GITHUB_API}/repos/{repo}/pulls/{pr_number}", headers=headers)
        if resp.status_code != 200:
            return None
        data = resp.json() if resp.content else {}
        head = (data.get("head") or {}).get("sha") if isinstance(data, dict) else None
        if not head:
            return None
        return str(head) == str(sha)
    except Exception:
        return None


async def _upsert_comment(client: httpx.AsyncClient, repo: str, pr_number: int,
                          headers: dict[str, str], marker: str, body: str,
                          logs: list[str], *, sha: str, auth_kind: str) -> str:
    key = f"design-publish:{repo.lower()}:{pr_number}:{marker}"
    try:
        async with store.akey_lock(key, lease_s=300, wait_s=15):
            # Bound GitHub calls to less than the shared lease.
            async with asyncio.timeout(240):
                return await _publish_comment(client, repo, pr_number, headers, marker, body, logs,
                                              sha=sha, auth_kind=auth_kind)
    except Exception as exc:
        logs.append(f"design: sticky comment publication failed ({type(exc).__name__}).")
        return ""


async def _publish_comment(client: httpx.AsyncClient, repo: str, pr_number: int,
                           headers: dict[str, str], marker: str, body: str,
                           logs: list[str], *, sha: str, auth_kind: str) -> str:
    comments_url = f"{GITHUB_API}/repos/{repo}/issues/{pr_number}/comments"
    try:
        app_id = str(github_app.app_id() or "") if auth_kind == "app" else ""
        login = ""
        if auth_kind == "pat":
            principal = await client.get(f"{GITHUB_API}/user", headers=headers)
            if principal.status_code == 200:
                login = str(principal.json().get("login") or "").casefold()

        def matches_comment(comment):
            if not str(comment.get("body") or "").startswith(marker + "\n"):
                return False
            actor_app = comment.get("performed_via_github_app") or {}
            actor_login = str((comment.get("user") or {}).get("login") or "").casefold()
            return bool((app_id and str(actor_app.get("id")) == app_id) or (login and actor_login == login))

        existing = await _find_previous_review_comment(
            client, comments_url, headers, marker, strict=True, matches_comment=matches_comment,
        )
    except Exception:
        logs.append("design: could not look up the sticky comment.")
        return ""
    if await _head_is_current(client, repo, pr_number, sha, headers) is not True:
        logs.append("design: could not confirm the PR head during comment publication.")
        return ""
    if existing:
        comment_id, _ = existing
        resp = await client.patch(
            f"{GITHUB_API}/repos/{repo}/issues/comments/{comment_id}",
            headers=headers,
            json={"body": body},
        )
        if resp.status_code in (200, 201):
            logs.append(f"design: updated sticky comment {comment_id}.")
            return str((resp.json() or {}).get("html_url") or "")
        logs.append(f"design: comment update HTTP {resp.status_code}.")
        return ""
    resp = await client.post(comments_url, headers=headers, json={"body": body})
    if resp.status_code in (200, 201):
        data = resp.json() if resp.content else {}
        logs.append("design: posted sticky comment.")
        return str(data.get("html_url") or "") if isinstance(data, dict) else ""
    logs.append(f"design: comment post HTTP {resp.status_code}.")
    return ""


async def _post_check_run(client: httpx.AsyncClient, repo: str, head_sha: str,
                          headers: dict[str, str], review: dict[str, Any],
                          details_url: str, logs: list[str]) -> None:
    """Best-effort non-blocking Check Run (needs the App's checks:write)."""
    if not head_sha:
        return
    conclusion = "success" if review.get("verdict") == "pass" else "neutral"
    summary = str(review.get("summary") or "Design review completed.")
    observations = review.get("observations") or []
    if observations:
        summary += "\n\n" + "\n".join(
            f"- [{item['severity']}] {item['area']}: {item['message']}" for item in observations[:8]
        )
    body: dict[str, Any] = {
        "name": DESIGN_CHECK_NAME,
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": conclusion,
        "output": {
            "title": f"Design score {review.get('score', 0)}/100 — {review.get('verdict', 'warn')}",
            "summary": summary[:65000],
        },
    }
    if details_url:
        body["details_url"] = details_url
    try:
        resp = await client.post(f"{GITHUB_API}/repos/{repo}/check-runs", headers=headers, json=body)
        if resp.status_code in (200, 201):
            logs.append("design: posted non-blocking check run.")
        else:
            logs.append(f"design: check run HTTP {resp.status_code} (non-blocking).")
    except Exception as exc:
        logs.append(f"design: check run error ({type(exc).__name__}).")


async def run_design_review(
    agent_config: dict[str, Any],
    pr_context: dict[str, Any],
    *,
    capture_provider: str | None = None,
    github_client: httpx.AsyncClient | None = None,
    llm_client: Any = None,
    llm_call: Any = None,
) -> dict[str, Any]:
    logs: list[str] = []
    settings = settings_from(agent_config)
    if not settings.enabled:
        logs.append("design: disabled in agent settings; skipped.")
        return _result(status="completed_no_comment", logs=logs)

    try:
        repo = safe_repo(pr_context.get("repo"))
    except UnsafeSandboxInput:
        return _result(status="failed", logs=["design: invalid repository."])
    try:
        pr_number = int(pr_context.get("pr_number") or 0)
    except (TypeError, ValueError):
        pr_number = 0
    sha = str(pr_context.get("sha") or "")
    if pr_number <= 0:
        return _result(status="failed", logs=["design: missing repo or PR number."])

    token, auth_kind = await github_app.token_for_repo(repo)
    if not token:
        return _result(status="failed", logs=["design: no GitHub token (App or GITHUB_TOKEN)."])

    provider = capture_provider or _auto_capture_provider(agent_config, settings)
    if provider not in _CAPTURE_PROVIDERS:
        provider = "review_only"
    headers = _headers(token)
    own_client = github_client is None
    client = github_client or gh_http.client(timeout=45.0)
    cpu_seconds = 0.0
    screenshots: list[dict[str, Any]] = []
    try:
        meta = await _fetch_pr(client, repo, pr_number, headers, logs)
        if not meta:
            return _result(status="failed", logs=logs)
        current_sha = str((meta.get("head") or {}).get("sha") or "")
        if not re.fullmatch(r"[a-fA-F0-9]{40}", current_sha):
            return _result(status="failed", logs=logs + ["design: GitHub returned no valid PR head."])
        if sha and sha != current_sha:
            return _result(status="completed_stale", logs=logs + ["design: the PR head changed before review."])
        sha = current_sha
        files = await _fetch_files(client, repo, pr_number, headers, logs)
        if files is None:
            return _result(status="failed", logs=logs)
        ui_files = changed_ui_files(files, settings.ui_globs)
        logs.append(f"design: {len(ui_files)} UI file(s) of {len(files)} changed ({auth_kind} auth).")

        truncated = isinstance(meta.get("changed_files"), int) and meta["changed_files"] > len(files)
        if not ui_files and truncated:
            return _result(status="failed", logs=logs + ["design: file list exceeded the review limit."])
        if not ui_files:
            review = {
                "verdict": "skip",
                "summary": "No UI, theme or design files changed in this PR.",
                "score": 100,
                "scores": {"consistency": 100, "accessibility": 100, "responsiveness": 100},
                "observations": [],
                "wins": [],
            }
            logs.append("design: nothing visual to review; no comment posted.")
            return _result(status="completed_no_comment", logs=logs, review=review)

        pr_ctx = {
            **pr_context,
            "sha": sha,
            "title": str(meta.get("title") or pr_context.get("title") or ""),
            "body": str(meta.get("body") or pr_context.get("body") or ""),
            "base_sha": str((meta.get("base") or {}).get("sha") or ""),
        }

        plan = capture_plan(settings) if settings.screenshots and settings.sandbox != "none" else []
        views = plan[:settings.max_screenshots]
        coverage: dict[str, Any] = {
            "planned": len(views), "configured": len(plan), "captured": 0, "attached": 0,
            "model_images": 0, "failures": [], "reason": "", "files_truncated": truncated,
        }
        raw_shots: list[dict] = []
        attempted = False
        if views and provider in _CAPTURE_PROVIDERS:
            logs.append(f"design: capturing screenshots in {provider}.")
            try:
                preview_origin(settings.preview_url)
                archive = await fetch_archive(client, repo, sha, headers)
                started = time.monotonic()
                attempted = True
                try:
                    raw_shots, coverage["failures"], coverage["reason"] = await run_capture(
                        provider, settings, views, archive, logs,
                    )
                finally:
                    cpu_seconds = round(time.monotonic() - started, 2)
            except CaptureUnavailable as exc:
                coverage["reason"] = str(exc)
            except TimeoutError:
                coverage["reason"] = "Screenshot capture reached the sandbox time limit."
            except Exception as exc:
                coverage["reason"] = f"Screenshot capture failed ({type(exc).__name__})."
        elif views:
            coverage["reason"] = "No screenshot sandbox was available."
        coverage["captured"] = len(raw_shots)
        if coverage["reason"]:
            logs.append(f"design: {coverage['reason']}")

        custom = str(agent_config.get("system_prompt") or "").strip()
        system = DESIGN_SYSTEM_PROMPT
        if custom:
            system += "\n\nRepository-specific design guidance (follow it when it does not conflict with the rules above):\n" + custom[:2000]
        async def analyze(shots: list[dict], *, retry: bool = False):
            prompt, patches = build_design_prompt(pr_ctx, ui_files, settings, screenshots=shots)
            coverage["prompt_files_omitted"] = len(ui_files) - len(patches)
            if retry:
                prompt += "\nYour previous answer could not be parsed. Return the required JSON object only."
            messages = build_review_messages(system, prompt, shots)
            text = await call_llm(
                messages,
                repo=repo,
                pr_number=pr_number,
                json_mode=True,
                client=llm_client,
                llm_call=llm_call,
                logs=logs,
            )
            return parse_review(text, patches=patches, screenshots=shots)

        review = None
        model_shots = raw_shots[:4] if settings.analyze_images else []
        if model_shots:
            try:
                review = await analyze(model_shots)
            except (LLMCallError, ValueError, httpx.HTTPError):
                pass
            if review is not None:
                coverage["model_images"] = len(model_shots)
            else:
                coverage["analysis_reason"] = "Image analysis was unavailable. The model reviewed the diff."
                logs.append("design: image analysis returned no usable review; trying the diff.")
        if review is None:
            try:
                review = await analyze([])
                if review is None:
                    review = await analyze([], retry=True)
            except (LLMCallError, ValueError, httpx.HTTPError) as exc:
                logs.append(f"design: model unavailable ({type(exc).__name__}).")

        model_failed = review is None
        if model_failed and not raw_shots:
            return {**_result(status="failed", logs=logs, cpu_seconds=cpu_seconds),
                    "design_coverage": coverage, "capture_attempted": attempted}

        agent_key = str(agent_config.get("id") or agent_config.get("name") or "design")
        marker = design_marker(agent_key)
        current = await _head_is_current(client, repo, pr_number, sha, headers)
        if current is not True:
            logs.append("design: could not confirm the reviewed commit is still the PR head.")
            return {**_result(status="completed_stale" if current is False else "failed",
                              logs=logs, review=review, cpu_seconds=cpu_seconds),
                    "design_coverage": coverage, "capture_attempted": attempted}

        if raw_shots:
            try:
                base_repo = (meta.get("base") or {}).get("repo") or {}
                screenshots = await upload_screenshots(
                    client, repo=repo, base_sha=pr_ctx["base_sha"], head_sha=sha,
                    pr_number=pr_number, agent_key=agent_key,
                    private=base_repo.get("private") is not False,
                    shots=raw_shots, headers=headers, logs=logs,
                )
            except Exception as exc:
                logs.append(f"design: screenshot upload failed ({type(exc).__name__}).")
            coverage["attached"] = len(screenshots)
            if len(screenshots) < len(raw_shots):
                coverage["upload_reason"] = "Some captures could not be attached. Check repository contents permissions and branch rules."
            if model_failed and not screenshots:
                logs.append("design: no usable model review or attached screenshots.")
                return {**_result(status="failed", logs=logs, cpu_seconds=cpu_seconds),
                        "design_coverage": coverage, "capture_attempted": attempted}
            if await _head_is_current(client, repo, pr_number, sha, headers) is not True:
                logs.append("design: PR head changed or could not be verified after screenshot upload.")
                return {**_result(status="completed_stale", logs=logs, review=review, cpu_seconds=cpu_seconds),
                        "design_coverage": coverage, "capture_attempted": attempted}

        body = render_design_comment(
            agent_name=str(agent_config.get("name") or agent_config.get("id") or "design agent"),
            pr_context=pr_ctx,
            review=review or {},
            screenshots=screenshots,
            marker=marker,
            coverage=coverage,
            model_failed=model_failed,
        )

        comment_url = await _upsert_comment(
            client, repo, pr_number, headers, marker, body, logs, sha=sha, auth_kind=auth_kind,
        )
        posted = bool(comment_url) or any("posted sticky comment" in line or "updated sticky comment" in line for line in logs)
        if review and posted:
            await _post_check_run(client, repo, sha, headers, review, comment_url, logs)
        return {**_result(
            status="completed" if posted else "failed",
            logs=logs,
            review=review,
            screenshots=screenshots,
            posted=posted,
            cpu_seconds=cpu_seconds,
        ), "design_coverage": coverage, "capture_attempted": attempted, "design_comment_url": comment_url}
    finally:
        if own_client:
            await client.aclose()


class DesignReviewProvider:
    """SandboxRouter-compatible adapter for design agents."""

    provider_name = "review_only"

    async def run(self, agent_config: dict, pr_context: dict, *,
                  capture_provider: str | None = None) -> dict:
        return await run_design_review(agent_config, pr_context, capture_provider=capture_provider)
