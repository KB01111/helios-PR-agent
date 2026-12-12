"""Orchestrates one Impeccable UI review: PR files -> detector -> sticky comment."""
from __future__ import annotations

import re
import shutil
import time
from typing import Any

import httpx

try:  # cwd=backend
    import gh_http
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import gh_http  # type: ignore[no-redef]


try:  # cwd=backend
    import github_app
    from design.config import changed_ui_files
    from design.capture import CaptureUnavailable, fetch_archive
    from design.provider import (
        GITHUB_API, _fetch_files, _fetch_pr, _head_is_current, _headers, _upsert_comment,
    )
    from sandboxes.safety import safe_repo, UnsafeSandboxInput
    from datamodel import ImpeccableSettings
except ImportError:  # pragma: no cover - repo-root layout
    from backend import github_app  # type: ignore[no-redef]
    from backend.design.config import changed_ui_files  # type: ignore[no-redef]
    from backend.design.capture import CaptureUnavailable, fetch_archive  # type: ignore[no-redef]
    from backend.design.provider import (  # type: ignore[no-redef]
        GITHUB_API, _fetch_files, _fetch_pr, _head_is_current, _headers, _upsert_comment,
    )
    from backend.sandboxes.safety import safe_repo, UnsafeSandboxInput  # type: ignore[no-redef]
    from backend.datamodel import ImpeccableSettings  # type: ignore[no-redef]

from .report import build_review, impeccable_marker, normalize_findings, render_comment
from .runner import ScanUnavailable, run_scan, scan_paths

CHECK_NAME = "PR Agent · Impeccable UI scan"
_SCAN_PROVIDERS = ("vercel_sandbox", "upstash_box", "local")


def settings_from(agent_config: dict[str, Any]) -> ImpeccableSettings:
    raw = agent_config.get("impeccable") if isinstance(agent_config, dict) else None
    if isinstance(raw, ImpeccableSettings):
        return raw
    if isinstance(raw, dict):
        try:
            return ImpeccableSettings(**raw)
        except Exception:
            pass
    return ImpeccableSettings()


def auto_scan_provider(agent_config: dict[str, Any], settings: ImpeccableSettings) -> str:
    choice = str(settings.sandbox or "auto").lower()
    if choice == "none":
        return "none"
    if choice == "vercel":
        return "vercel_sandbox"
    if choice == "box":
        return "upstash_box"
    if choice == "codesandbox":
        # The scan runner has no CodeSandbox exec runtime (SDK-only commands);
        # SandboxRouter maps this to "local", and run_impeccable_review also
        # downgrades unknown scan providers to "local".
        return "codesandbox"
    if choice == "local":
        return "local"
    mode = str(agent_config.get("runtime_mode") or "review_only").lower()
    if mode == "ephemeral":
        return "vercel_sandbox"
    if mode == "interactive":
        return "upstash_box"
    return "local"


def _result(*, status: str, logs: list[str], review: dict[str, Any] | None = None, posted: bool = False,
            cpu_seconds: float = 0.0, comment_url: str = "", attempted: bool = False) -> dict[str, Any]:
    out = {
        "provider": "review_only",
        "status": status,
        "logs": logs,
        "diff": "",
        "cpu_seconds": cpu_seconds,
        "pr_comment_posted": posted,
        "review_posted": posted,
        "impeccable_review": ({k: review[k] for k in ("verdict", "summary", "scanned", "new_total",
                                                       "existing_total", "elsewhere", "rules")}
                              if review else None),
        "findings": [],
        "new_findings": [],
        "capture_attempted": attempted,
    }
    if comment_url:
        out["design_comment_url"] = comment_url
    return out


async def _post_check_run(client: httpx.AsyncClient, repo: str, head_sha: str, headers: dict[str, str],
                          review: dict[str, Any], details_url: str, logs: list[str]) -> None:
    body: dict[str, Any] = {
        "name": CHECK_NAME,
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": "success" if review.get("verdict") == "pass" else "neutral",
        "output": {
            "title": (f"{review['new_total']} new UI finding(s)" if review["new_total"]
                      else "No new UI findings"),
            "summary": "\n".join([review["summary"], "", *(
                f"- `{f['rule']}` {f['file']}:{f['line']} — {f['name']}" for f in review["new"][:10])])[:65000],
        },
    }
    if details_url:
        body["details_url"] = details_url
    try:
        resp = await client.post(f"{GITHUB_API}/repos/{repo}/check-runs", headers=headers, json=body)
        logs.append("impeccable: posted non-blocking check run." if resp.status_code in (200, 201)
                    else f"impeccable: check run HTTP {resp.status_code} (non-blocking).")
    except Exception as exc:
        logs.append(f"impeccable: check run error ({type(exc).__name__}).")


async def run_impeccable_review(
    agent_config: dict[str, Any],
    pr_context: dict[str, Any],
    *,
    scan_provider: str | None = None,
    github_client: httpx.AsyncClient | None = None,
    scanner: Any = None,
) -> dict[str, Any]:
    logs: list[str] = []
    settings = settings_from(agent_config)
    if not settings.enabled:
        return _result(status="completed_no_comment", logs=["impeccable: disabled in agent settings; skipped."])
    try:
        repo = safe_repo(pr_context.get("repo"))
    except UnsafeSandboxInput:
        return _result(status="failed", logs=["impeccable: invalid repository."])
    try:
        pr_number = int(pr_context.get("pr_number") or 0)
    except (TypeError, ValueError):
        pr_number = 0
    if pr_number <= 0:
        return _result(status="failed", logs=["impeccable: missing repo or PR number."])
    sha = str(pr_context.get("sha") or "")

    provider = scan_provider or auto_scan_provider(agent_config, settings)
    if provider == "none":
        return _result(status="completed_no_comment", logs=["impeccable: sandbox is set to none; skipped."])
    if provider not in _SCAN_PROVIDERS:
        provider = "local"

    token, auth_kind = await github_app.token_for_repo(repo)
    if not token:
        return _result(status="failed", logs=["impeccable: no GitHub token (App or GITHUB_TOKEN)."])
    headers = _headers(token)
    own_client = github_client is None
    client = github_client or gh_http.client(timeout=45.0)
    cpu_seconds = 0.0
    attempted = False
    try:
        meta = await _fetch_pr(client, repo, pr_number, headers, logs)
        if not meta:
            return _result(status="failed", logs=logs)
        current_sha = str((meta.get("head") or {}).get("sha") or "")
        if not re.fullmatch(r"[a-fA-F0-9]{40}", current_sha):
            return _result(status="failed", logs=logs + ["impeccable: GitHub returned no valid PR head."])
        if sha and sha != current_sha:
            return _result(status="completed_stale", logs=logs + ["impeccable: the PR head changed before review."])
        sha = current_sha
        files = await _fetch_files(client, repo, pr_number, headers, logs)
        if files is None:
            return _result(status="failed", logs=logs)
        ui_files = changed_ui_files(files, settings.ui_globs)
        truncated = isinstance(meta.get("changed_files"), int) and meta["changed_files"] > len(files)
        logs.append(f"impeccable: {len(ui_files)} UI file(s) of {len(files)} changed ({auth_kind} auth).")
        if not ui_files and truncated:
            return _result(status="failed", logs=logs + ["impeccable: file list exceeded the review limit."])

        paths = scan_paths(ui_files, settings)
        if not paths:
            logs.append("impeccable: no scannable UI files changed; no comment posted.")
            return _result(status="completed_no_comment", logs=logs)

        notes: list[str] = []
        if len(paths) < len([f for f in ui_files if f.get("status") != "removed"]):
            notes.append(f"Scanned the first {len(paths)} UI files; others were outside the file limit or project directory.")
        if provider == "local" and not (scanner or shutil.which("npx")):
            return _result(status="failed", logs=logs + [
                "impeccable: npx is not available on this host. Choose a Vercel or Box sandbox for this agent."])

        try:
            archive = b"" if scanner else await fetch_archive(client, repo, sha, headers)
            started = time.monotonic()
            attempted = provider != "local"
            try:
                raw = await (scanner(provider, settings, paths, archive, logs) if scanner
                             else run_scan(provider, settings, paths, archive, logs))
            finally:
                cpu_seconds = round(time.monotonic() - started, 2)
        except (ScanUnavailable, CaptureUnavailable) as exc:
            return _result(status="failed", logs=logs + [f"impeccable: {exc}"], cpu_seconds=cpu_seconds,
                           attempted=attempted)
        except TimeoutError:
            return _result(status="failed", logs=logs + ["impeccable: the scan reached its time limit."],
                           cpu_seconds=cpu_seconds, attempted=attempted)
        except Exception as exc:
            return _result(status="failed", logs=logs + [f"impeccable: scan failed ({type(exc).__name__})."],
                           cpu_seconds=cpu_seconds, attempted=attempted)

        prefix = settings.project_dir.rstrip("/") + "/" if settings.project_dir else ""
        findings = normalize_findings(raw, known=paths, prefix=prefix, ignore_rules=settings.ignore_rules)
        review = build_review(findings, ui_files, scanned=len(paths), max_listed=settings.max_listed)
        logs.append(f"impeccable: {review['new_total']} new, {review['existing_total']} existing, "
                    f"{review['elsewhere']} elsewhere.")

        if await _head_is_current(client, repo, pr_number, sha, headers) is not True:
            logs.append("impeccable: could not confirm the reviewed commit is still the PR head.")
            return _result(status="completed_stale", logs=logs, review=review, cpu_seconds=cpu_seconds,
                           attempted=attempted)

        agent_key = str(agent_config.get("id") or agent_config.get("name") or "impeccable")
        marker = impeccable_marker(agent_key)
        body = render_comment(
            agent_name=str(agent_config.get("name") or agent_config.get("id") or "Impeccable agent"),
            repo=repo, sha=sha, review=review, marker=marker, notes=notes,
        )
        comment_url = await _upsert_comment(
            client, repo, pr_number, headers, marker, body, logs, sha=sha, auth_kind=auth_kind,
        )
        posted = bool(comment_url) or any("sticky comment" in line and "failed" not in line for line in logs)
        if posted:
            await _post_check_run(client, repo, sha, headers, review, comment_url, logs)
        return _result(status="completed" if posted else "failed", logs=logs, review=review, posted=posted,
                       cpu_seconds=cpu_seconds, comment_url=comment_url, attempted=attempted)
    finally:
        if own_client:
            await client.aclose()


class ImpeccableReviewProvider:
    """SandboxRouter-compatible adapter for Impeccable agents."""

    provider_name = "review_only"

    async def run(self, agent_config: dict, pr_context: dict, *, scan_provider: str | None = None) -> dict:
        return await run_impeccable_review(agent_config, pr_context, scan_provider=scan_provider)
