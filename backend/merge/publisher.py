"""Merge-readiness publisher: Check Run / Commit Status, sticky checklist, and PR Inbox.

Responsibilities:
  * Persist every computed ``ReadinessReport`` in Redis (``merge:{repo}:{pr}``)
    and clear ``prdirty:{repo}:{pr}``.
  * Maintain the tracked PR Inbox index (``prinbox:{repo}:{pr}``) for the
    Desktop PR Inbox (``GET /prs/inbox``).
  * Render a crisp CodeRabbit/Macroscope-style sticky "Before you merge"
    Markdown checklist (``<!-- pr-agent-control:readiness -->``).
  * Publish either a GitHub App Check Run (``PR Agent · Merge readiness``) or a
    PAT commit status fallback (``pr-agent/merge-readiness``) respecting
    ``merge_gate`` (``off`` | ``advisory`` | ``required``).
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx

try:  # cwd=backend
    import gh_http
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import gh_http  # type: ignore[no-redef]


try:  # cwd=backend
    import datamodel as dm
    import events
    import github_app
    import store
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import datamodel as dm  # type: ignore[no-redef]
    from backend import events  # type: ignore[no-redef]
    from backend import github_app  # type: ignore[no-redef]
    from backend import store  # type: ignore[no-redef]

from .score import compute_readiness, effective_score_threshold
from .signals import collect_signals

log = logging.getLogger("pr-agent.merge.publisher")

GITHUB_API = "https://api.github.com"
CHECK_RUN_NAME = "PR Agent · Merge readiness"
STATUS_CONTEXT = "pr-agent/merge-readiness"
READINESS_MARKER = "<!-- pr-agent-control:readiness -->"

_MAX_COMMENT_PAGES = 10
_CHECK_CACHE_TTL_S = 7 * 24 * 3600
_COMMENT_CACHE_TTL_S = dm.MERGE_REPORT_TTL_S
_PUBLISH_RETRY_TTL_S = 3600
_MAX_PUBLISH_RETRIES = 5
_PAT_LOGIN_TTL_S = 300.0
_NEXT_LINK_RE = re.compile(r'<[^>]+>\s*;\s*rel="?next"?', re.IGNORECASE)
_STATUS_STRICTNESS: dict[str, int] = {
    "success": 0,
    "pending": 1,
    "failure": 2,
    "error": 3,
}
_GATE_OK_ACTIONS = frozenset({"created", "updated", "posted", "unchanged"})
_UNSET: Any = object()

_pat_login_cache: dict[str, tuple[str, float]] = {}
_pat_login_lock = threading.Lock()

_BAND_LABELS: dict[str, str] = {
    "ready": "Ready",
    "ready_with_nits": "Ready with nits",
    "needs_work": "Needs work",
    "blocked": "Blocked",
}

_SECTION_META: tuple[tuple[str, str], ...] = (
    ("blocker", "Blockers"),
    ("should_fix", "Should fix"),
    ("nice_to_have", "Nice to have"),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _gh_headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _safe_url(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    u = url.strip()
    if u.startswith(("https://", "http://")) and not any(c.isspace() for c in u):
        return u.replace(")", "%29")
    return None


def inbox_key(repo: str, pr_number: int) -> str:
    if not dm.valid_repo(repo):
        raise ValueError("invalid repository name")
    return f"prinbox:{repo.lower()}:{int(pr_number)}"


def _check_cache_key(repo: str, pr_number: int, head_sha: str) -> str:
    return f"mergecheck:{repo.lower()}:{int(pr_number)}:{head_sha.lower()}"


def _status_cache_key(repo: str, head_sha: str, context: str = STATUS_CONTEXT) -> str:
    return f"mergestatus:{repo.lower()}:{head_sha.lower()}:{context.lower()}"


def _status_pr_decision_key(repo: str, head_sha: str, pr_number: int) -> str:
    return f"mergestatuspr:{repo.lower()}:{head_sha.lower()}:{int(pr_number)}"


def _comment_cache_key(repo: str, pr_number: int) -> str:
    return f"mergecomment:{repo.lower()}:{int(pr_number)}"


def _pr_state_lock_key(repo: str, pr_number: int) -> str:
    return f"prstate:{repo.lower()}:{int(pr_number)}"


def _pr_publish_lock_key(repo: str, pr_number: int) -> str:
    return f"prpub:{repo.lower()}:{int(pr_number)}"


def _pending_close_key(repo: str, pr_number: int) -> str:
    return f"prclose:{repo.lower()}:{int(pr_number)}"


def _publish_retry_key(repo: str, pr_number: int, dirty_token: str | None = None) -> str:
    base = f"mergretry:{repo.lower()}:{int(pr_number)}"
    tok = str(dirty_token or "").strip()
    if not tok:
        return base
    digest = hashlib.sha256(tok.encode("utf-8")).hexdigest()[:16]
    return f"{base}:{digest}"


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_iso_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _has_next_link(resp: Any) -> bool | None:
    headers = getattr(resp, "headers", None)
    if not headers:
        return None
    link = headers.get("link") or headers.get("Link") or ""
    if not isinstance(link, str) or not link.strip():
        return None
    return bool(_NEXT_LINK_RE.search(link))


def get_stored_readiness(repo: str, pr_number: int) -> dict[str, Any] | None:
    """Read the last persisted ``ReadinessReport`` JSON dict for a PR, or None."""
    if not dm.valid_repo(repo) or int(pr_number) <= 0:
        return None
    raw = store.rget_json(dm.merge_report_key(repo, pr_number))
    return raw if isinstance(raw, dict) else None


# ---------------------------------------------------------------------------
# Markdown renderer
# ---------------------------------------------------------------------------


def _readiness_summary(report: dm.ReadinessReport, *, partial: bool = False) -> str:
    """One-line plain-English verdict so the comment explains the score at a glance."""
    open_items = [i for i in report.items if not i.done]
    blockers = sum(1 for i in open_items if i.kind == "blocker")
    should_fix = sum(1 for i in open_items if i.kind == "should_fix")
    nits = sum(1 for i in open_items if i.kind == "nice_to_have")

    def plural(n: int, word: str) -> str:
        return f"{n} {word}" if n == 1 else f"{n} {word}s"

    if partial and report.band in ("ready", "ready_with_nits"):
        return ""  # never claim readiness while signals are missing
    if report.band == "ready":
        return "> **Ready to merge.**" + (f" {plural(nits, 'optional suggestion')} remaining." if nits else "")
    if report.band == "ready_with_nits":
        return "> **Ready to merge once you've looked at the remaining suggestions.**"
    if blockers:
        rest = []
        if should_fix:
            rest.append(plural(should_fix, "should-fix item"))
        if nits:
            rest.append(plural(nits, "nice-to-have"))
        tail = f" Also open: {', '.join(rest)}." if rest else ""
        return (
            f"> **Not ready to merge:** {plural(blockers, 'blocker')} must be resolved first "
            f"(any open blocker caps the score below 50).{tail}"
        )
    if report.band == "blocked":
        return (
            f"> **Not ready to merge:** the readiness score ({report.score}/100) is below the blocking floor "
            f"({plural(should_fix, 'should-fix item')} and {plural(nits, 'nice-to-have')} open)."
        )
    if should_fix or nits:
        return f"> **Needs work:** {plural(should_fix, 'should-fix item')} and {plural(nits, 'nice-to-have')} open."
    return ""


def render_readiness_comment(
    report: dm.ReadinessReport,
    *,
    incomplete_signals: list[str] | None = None,
) -> str:
    """Render a sticky CodeRabbit/Macroscope-style 'Before you merge' checklist."""
    band_label = _BAND_LABELS.get(report.band, report.band.replace("_", " ").title())
    incomplete = [str(s).strip() for s in (incomplete_signals or []) if str(s).strip()]
    lines: list[str] = [
        READINESS_MARKER,
        f"## PR Agent Merge Readiness: {report.score}/100 · {band_label}",
        "",
    ]

    if incomplete:
        missing = ", ".join(incomplete)
        lines.append(
            f"> **Incomplete signals:** Some GitHub signals could not be fetched (`{missing}`). "
            "Readiness is partial until all signals succeed."
        )
        lines.append("")

    summary = _readiness_summary(report, partial=bool(incomplete))
    if summary:
        lines.append(summary)
        lines.append("")

    if not report.items:
        if not incomplete:
            lines.append("All pre-merge checks passed — no open blockers or issues found.")
        else:
            lines.append(
                "No open blockers were detected in the available signals, "
                "but readiness cannot be confirmed until missing signals are fetched."
            )
    else:
        for kind, heading in _SECTION_META:
            bucket = [item for item in report.items if item.kind == kind]
            if not bucket:
                continue
            lines.append(f"### {heading}")
            for item in bucket:
                mark = "x" if item.done else " "
                text = " ".join(item.text.splitlines()).strip()
                link = _safe_url(item.url)
                if link:
                    lines.append(f"- [{mark}] {text} ([view]({link}))")
                else:
                    lines.append(f"- [{mark}] {text}")
            lines.append("")

    short_sha = report.head_sha[:7] if report.head_sha else "unknown"
    footer_parts = [f"Commit `{short_sha}`", f"Policy `{report.policy_version}`"]
    if report.computed_at:
        footer_parts.append(f"Updated {report.computed_at}")
    lines.append("<sub>" + " · ".join(footer_parts) + "</sub>")
    return "\n".join(lines).rstrip() + "\n"


def _render_check_summary(
    report: dm.ReadinessReport,
    *,
    score_threshold: int,
    merge_gate: str,
    incomplete_signals: list[str] | None = None,
) -> tuple[str, str, str]:
    """Return ``(title, summary, text)`` for a GitHub Check Run output object."""
    band_label = _BAND_LABELS.get(report.band, report.band)
    open_blockers = [i for i in report.items if i.kind == "blocker" and not i.done]
    open_should = [i for i in report.items if i.kind == "should_fix" and not i.done]
    open_nits = [i for i in report.items if i.kind == "nice_to_have" and not i.done]

    title = f"{report.score}/100 · {band_label}"
    summary = (
        f"Score **{report.score}/100** (threshold {score_threshold}, gate `{merge_gate}`) — "
        f"{len(open_blockers)} blocker(s), {len(open_should)} should-fix, {len(open_nits)} nice-to-have."
    )
    if incomplete_signals:
        missing = ", ".join(incomplete_signals)
        if merge_gate == "required":
            summary += f" Incomplete signals ({missing}) — required gate withheld."
        else:
            summary += f" Partial data (incomplete signals: {missing})."
    body = render_readiness_comment(report, incomplete_signals=incomplete_signals)
    if body.startswith(READINESS_MARKER):
        body = body[len(READINESS_MARKER):].lstrip("\n")
    return title, summary, body


# ---------------------------------------------------------------------------
# GitHub publishing helpers
# ---------------------------------------------------------------------------


async def _publish_check_run(
    client: httpx.AsyncClient,
    repo: str,
    pr_number: int,
    report: dm.ReadinessReport,
    *,
    headers: dict[str, str],
    passes_gate: bool,
    merge_gate: str,
    score_threshold: int,
    incomplete_signals: list[str] | None = None,
) -> dict[str, Any]:
    if not report.head_sha:
        return {"action": "skipped", "reason": "missing_head_sha"}

    if passes_gate:
        conclusion = "success"
    elif merge_gate == "required":
        conclusion = "failure"
    else:
        conclusion = "neutral"

    title, summary, text = _render_check_summary(
        report,
        score_threshold=score_threshold,
        merge_gate=merge_gate,
        incomplete_signals=incomplete_signals,
    )
    completed_at = report.computed_at or _now_iso()
    payload: dict[str, Any] = {
        "name": CHECK_RUN_NAME,
        "head_sha": report.head_sha,
        "status": "completed",
        "conclusion": conclusion,
        "completed_at": completed_at,
        "output": {
            "title": title,
            "summary": summary,
            "text": text,
        },
    }

    cache_key = _check_cache_key(repo, pr_number, report.head_sha)
    raw_cached_id = store.rget(cache_key)
    cached_run_id: int | None = None
    if raw_cached_id is not None:
        if raw_cached_id.isascii() and raw_cached_id.isdigit() and int(raw_cached_id) > 0:
            cached_run_id = int(raw_cached_id)
        else:
            store.rdelete(cache_key)

    try:
        if cached_run_id is not None:
            patch_payload = {k: v for k, v in payload.items() if k not in ("name", "head_sha")}
            resp = await client.patch(
                f"{GITHUB_API}/repos/{repo}/check-runs/{cached_run_id}",
                headers=headers,
                json=patch_payload,
            )
            if resp.status_code in (200, 201):
                data = resp.json() if resp.content else {}
                run_id = data.get("id") or cached_run_id
                return {
                    "action": "updated",
                    "id": run_id,
                    "conclusion": conclusion,
                    "status_code": resp.status_code,
                }
            # Cached check run vanished or cannot be patched: fall through to create.
            store.rdelete(cache_key)

        resp = await client.post(
            f"{GITHUB_API}/repos/{repo}/check-runs",
            headers=headers,
            json=payload,
        )
        if resp.status_code in (200, 201):
            data = resp.json() if resp.content else {}
            run_id = data.get("id")
            if run_id:
                store.rset(cache_key, str(run_id), ex=_CHECK_CACHE_TTL_S)
            return {
                "action": "created",
                "id": run_id,
                "conclusion": conclusion,
                "status_code": resp.status_code,
            }
        log.warning("merge.publisher: check-run POST failed HTTP %s for %s#%s", resp.status_code, repo, pr_number)
        return {
            "action": "failed",
            "conclusion": conclusion,
            "status_code": resp.status_code,
        }
    except Exception as exc:
        log.warning("merge.publisher: check-run error (%s) for %s#%s", type(exc).__name__, repo, pr_number)
        return {"action": "error", "conclusion": conclusion, "error": type(exc).__name__}


def open_siblings_for_head(repo: str, head_sha: str, exclude_pr: int) -> list[int]:
    """Return open sibling PR numbers sharing ``head_sha`` (excluding ``exclude_pr``)."""
    sha_low = str(head_sha or "").strip().lower()
    if not sha_low or not dm.valid_repo(repo):
        return []
    siblings: list[int] = []
    for sib_pr in events.prs_for_head(repo, head_sha):
        if sib_pr == int(exclude_pr):
            continue
        sib_inbox = store.rget_json(inbox_key(repo, sib_pr))
        if isinstance(sib_inbox, dict):
            sib_state = str(sib_inbox.get("state") or "open").strip().lower()
            if sib_state in ("closed", "merged"):
                continue
            sib_sha = str(sib_inbox.get("head_sha") or "").strip().lower()
            if sib_sha and sib_sha != sha_low:
                continue
        siblings.append(sib_pr)
    return siblings


def _aggregate_shared_head_status(
    repo: str,
    head_sha: str,
    pr_number: int,
    own_decision: dict[str, Any],
) -> tuple[str, str, str | None]:
    """Aggregate the strictest commit status across open PRs sharing ``head_sha``."""
    store.rset_json(
        _status_pr_decision_key(repo, head_sha, pr_number),
        own_decision,
        ex=_CHECK_CACHE_TTL_S,
    )

    active: list[dict[str, Any]] = [own_decision]
    for sib_pr in open_siblings_for_head(repo, head_sha, pr_number):
        sib_inbox = store.rget_json(inbox_key(repo, sib_pr))

        dec = store.rget_json(_status_pr_decision_key(repo, head_sha, sib_pr))
        if isinstance(dec, dict) and dec.get("state"):
            active.append(dec)
        elif isinstance(sib_inbox, dict):
            sib_gate = str(sib_inbox.get("merge_gate") or "advisory").strip().lower()
            sib_score = _safe_int(sib_inbox.get("score"), 0)
            sib_thresh = effective_score_threshold(_safe_int(sib_inbox.get("score_threshold"), 85))
            sib_blockers = _safe_int(sib_inbox.get("blockers_count"), 0)
            sib_band = str(sib_inbox.get("band") or "blocked")
            sib_band_label = _BAND_LABELS.get(sib_band, sib_band)
            sib_passes = (sib_score >= sib_thresh) and sib_blockers == 0 and sib_band != "blocked"
            if sib_gate == "required" and not sib_passes:
                st = "failure"
                desc = f"Merge readiness: {sib_score}/100 ({sib_band_label}, needs {sib_thresh}+)"
            else:
                st = "success"
                desc = f"Merge readiness: {sib_score}/100 ({sib_band_label})"
            active.append({
                "pr_number": sib_pr,
                "state": st,
                "description": desc,
                "score": sib_score,
                "target_url": _safe_url(sib_inbox.get("url")),
            })

    if len(active) <= 1:
        return (
            str(own_decision["state"]),
            str(own_decision["description"])[:140],
            _safe_url(own_decision.get("target_url")),
        )

    # Pick strictest state first (error > failure > pending > success),
    # then lowest score, then lowest PR number for deterministic payloads.
    strictest = min(
        active,
        key=lambda d: (
            -_STATUS_STRICTNESS.get(str(d.get("state") or "success"), 0),
            _safe_int(d.get("score"), 100),
            _safe_int(d.get("pr_number"), 0),
        ),
    )
    winner_pr = _safe_int(strictest.get("pr_number"), pr_number)
    winner_state = str(strictest.get("state") or "success")
    winner_desc = str(strictest.get("description") or "")
    if winner_pr != pr_number or winner_state != "success":
        winner_desc = f"PR #{winner_pr}: {winner_desc}"
    return winner_state, winner_desc[:140], _safe_url(strictest.get("target_url"))


async def _publish_commit_status(
    client: httpx.AsyncClient,
    repo: str,
    pr_number: int,
    report: dm.ReadinessReport,
    *,
    headers: dict[str, str],
    passes_gate: bool,
    merge_gate: str,
    score_threshold: int,
    target_url: str | None = None,
    incomplete_signals: list[str] | None = None,
) -> dict[str, Any]:
    if not report.head_sha:
        return {"action": "skipped", "reason": "missing_head_sha"}

    band_label = _BAND_LABELS.get(report.band, report.band)
    if passes_gate:
        state = "success"
        description = f"Merge readiness: {report.score}/100 ({band_label})"
    elif merge_gate == "required":
        state = "failure"
        if incomplete_signals:
            missing = ", ".join(incomplete_signals)
            description = f"Merge readiness incomplete ({missing}); required gate withheld"
        else:
            description = f"Merge readiness: {report.score}/100 ({band_label}, needs {score_threshold}+)"
    else:
        state = "success"
        if incomplete_signals:
            missing = ", ".join(incomplete_signals)
            description = f"Advisory · Merge readiness: {report.score}/100 ({band_label}, partial: {missing})"
        else:
            description = f"Advisory · Merge readiness: {report.score}/100 ({band_label})"

    own_decision: dict[str, Any] = {
        "pr_number": int(pr_number),
        "state": state,
        "description": description[:140],
        "score": int(report.score),
        "target_url": _safe_url(target_url),
    }
    agg_state, agg_desc, agg_target = _aggregate_shared_head_status(
        repo, report.head_sha, int(pr_number), own_decision
    )

    payload: dict[str, Any] = {
        "state": agg_state,
        "context": STATUS_CONTEXT,
        "description": agg_desc[:140],
    }
    if agg_target:
        payload["target_url"] = agg_target

    confirmed_record = {
        "sha": report.head_sha.lower(),
        "context": STATUS_CONTEXT,
        "state": payload["state"],
        "description": payload["description"],
        "target_url": payload.get("target_url") or "",
    }
    status_cache_key = _status_cache_key(repo, report.head_sha, STATUS_CONTEXT)
    last_confirmed = store.rget_json(status_cache_key)
    if isinstance(last_confirmed, dict) and last_confirmed == confirmed_record:
        return {
            "action": "unchanged",
            "state": agg_state,
            "context": STATUS_CONTEXT,
            "description": payload["description"],
        }

    q_sha = urllib.parse.quote(report.head_sha, safe="")
    try:
        resp = await client.post(
            f"{GITHUB_API}/repos/{repo}/statuses/{q_sha}",
            headers=headers,
            json=payload,
        )
        if resp.status_code in (200, 201):
            store.rset_json(status_cache_key, confirmed_record, ex=_CHECK_CACHE_TTL_S)
            return {
                "action": "posted",
                "state": agg_state,
                "context": STATUS_CONTEXT,
                "description": payload["description"],
                "status_code": resp.status_code,
            }
        log.warning("merge.publisher: commit status POST failed HTTP %s for %s#%s", resp.status_code, repo, pr_number)
        return {
            "action": "failed",
            "state": agg_state,
            "context": STATUS_CONTEXT,
            "status_code": resp.status_code,
        }
    except Exception as exc:
        log.warning("merge.publisher: commit status error (%s) for %s#%s", type(exc).__name__, repo, pr_number)
        return {"action": "error", "state": agg_state, "context": STATUS_CONTEXT, "error": type(exc).__name__}


async def _authenticated_pat_login(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    token: str,
) -> str:
    """Resolve and briefly cache the GitHub login for a PAT via ``GET /user``."""
    if not token:
        return ""
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    now = time.monotonic()
    with _pat_login_lock:
        cached = _pat_login_cache.get(digest)
        if cached and cached[1] > now:
            return cached[0]
    try:
        resp = await client.get(f"{GITHUB_API}/user", headers=headers)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                login = str(data.get("login") or "").strip().lower()
                if login:
                    with _pat_login_lock:
                        _pat_login_cache[digest] = (login, now + _PAT_LOGIN_TTL_S)
                    return login
    except Exception as exc:
        log.debug("merge.publisher: GET /user login lookup failed (%s)", type(exc).__name__)
    return ""


def _is_own_readiness_comment(
    comment: dict[str, Any],
    *,
    auth_kind: str,
    own_app_slug: str,
    own_app_id: int,
    authenticated_login: str,
) -> bool:
    """Verify a readiness comment was authored by this publisher before updating it."""
    user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
    user_login = str(user.get("login") or "").strip().lower()
    user_type = str(user.get("type") or "").strip()
    via_app = (
        comment.get("performed_via_github_app")
        if isinstance(comment.get("performed_via_github_app"), dict)
        else {}
    )
    via_app_slug = str(via_app.get("slug") or "").strip().lower()
    via_app_id = _safe_int(via_app.get("id"), 0)

    if auth_kind == "app":
        if own_app_id > 0 and via_app_id > 0:
            return via_app_id == own_app_id
        if own_app_slug and via_app_slug:
            return via_app_slug == own_app_slug
        if own_app_slug:
            if user_login:
                return user_login == f"{own_app_slug}[bot]"
            return not user_type
        if user_login or user_type:
            return user_type == "Bot" or user_login.endswith("[bot]")
        return True

    if authenticated_login:
        return user_login == authenticated_login.lower()
    # Without a verified authenticated login, reject comments attributed to another user.
    return not user_login and not user_type


async def _find_readiness_comment(
    client: httpx.AsyncClient,
    comments_url: str,
    headers: dict[str, str],
    *,
    auth_kind: str = "",
    authenticated_login: str = "",
) -> tuple[int | None, bool]:
    """Scan PR comments for our sticky readiness comment.

    Returns ``(comment_id, lookup_complete)``. ``lookup_complete`` is False if
    any page fails or the page cap is hit before exhausting comments.
    """
    found: int | None = None
    own_app_slug = github_app.app_slug().strip().lower()
    own_app_id = _safe_int(github_app.app_id(), 0)
    identity_verified = (auth_kind == "app") or bool(authenticated_login.strip())
    try:
        for page in range(1, _MAX_COMMENT_PAGES + 1):
            resp = await client.get(
                comments_url,
                headers=headers,
                params={"per_page": 100, "page": page},
            )
            if resp.status_code != 200:
                log.warning(
                    "merge.publisher: comment lookup HTTP %s on page %d for %s",
                    resp.status_code,
                    page,
                    comments_url,
                )
                return found, False
            batch = resp.json()
            if not isinstance(batch, list):
                log.warning("merge.publisher: unexpected comment payload on page %d for %s", page, comments_url)
                return found, False
            for comment in batch:
                if (
                    isinstance(comment, dict)
                    and READINESS_MARKER in str(comment.get("body") or "")
                    and _is_own_readiness_comment(
                        comment,
                        auth_kind=auth_kind,
                        own_app_slug=own_app_slug,
                        own_app_id=own_app_id,
                        authenticated_login=authenticated_login,
                    )
                ):
                    with contextlib.suppress(KeyError, TypeError, ValueError):
                        cid = int(comment["id"])
                        if cid > 0:
                            found = cid
            has_next = _has_next_link(resp)
            if has_next is False:
                return found, identity_verified
            if has_next is None and len(batch) < 100:
                return found, identity_verified
            if page == _MAX_COMMENT_PAGES:
                log.warning(
                    "merge.publisher: comment lookup hit page cap (%d) for %s",
                    _MAX_COMMENT_PAGES,
                    comments_url,
                )
                return found, False
    except Exception as exc:
        log.warning("merge.publisher: comment lookup error (%s) for %s", type(exc).__name__, comments_url)
        return found, False
    return found, False


async def _upsert_readiness_comment(
    client: httpx.AsyncClient,
    repo: str,
    pr_number: int,
    report: dm.ReadinessReport,
    *,
    headers: dict[str, str],
    auth_kind: str = "",
    token: str = "",
    incomplete_signals: list[str] | None = None,
) -> dict[str, Any]:
    body = render_readiness_comment(report, incomplete_signals=incomplete_signals)
    comments_url = f"{GITHUB_API}/repos/{repo}/issues/{int(pr_number)}/comments"
    cache_key = _comment_cache_key(repo, pr_number)

    try:
        existing_id: int | None = None
        cached = store.rget(cache_key)
        if cached:
            try:
                existing_id = int(cached)
            except ValueError:
                store.rdelete(cache_key)

        if existing_id is not None:
            resp = await client.patch(
                f"{GITHUB_API}/repos/{repo}/issues/comments/{existing_id}",
                headers=headers,
                json={"body": body},
            )
            if resp.status_code in (200, 201):
                return {"action": "updated", "id": existing_id, "status_code": resp.status_code}
            # Comment deleted or stale cache: fall back to scanning PR comments.
            store.rdelete(cache_key)

        pat_login = (
            await _authenticated_pat_login(client, headers, token)
            if auth_kind != "app" and token
            else ""
        )
        found_id, lookup_complete = await _find_readiness_comment(
            client,
            comments_url,
            headers,
            auth_kind=auth_kind,
            authenticated_login=pat_login,
        )
        if found_id is not None:
            resp = await client.patch(
                f"{GITHUB_API}/repos/{repo}/issues/comments/{found_id}",
                headers=headers,
                json={"body": body},
            )
            if resp.status_code in (200, 201):
                store.rset(cache_key, str(found_id), ex=_COMMENT_CACHE_TTL_S)
                return {"action": "updated", "id": found_id, "status_code": resp.status_code}
            return {"action": "failed", "id": found_id, "status_code": resp.status_code}

        if not lookup_complete:
            log.warning(
                "merge.publisher: skipping sticky comment creation for %s#%s after incomplete lookup",
                repo,
                pr_number,
            )
            return {"action": "skipped", "reason": "comment_lookup_incomplete"}

        resp = await client.post(comments_url, headers=headers, json={"body": body})
        if resp.status_code in (200, 201):
            data = resp.json() if resp.content else {}
            new_id = data.get("id")
            if new_id:
                store.rset(cache_key, str(new_id), ex=_COMMENT_CACHE_TTL_S)
            return {"action": "created", "id": new_id, "status_code": resp.status_code}
        log.warning("merge.publisher: sticky comment POST failed HTTP %s for %s#%s", resp.status_code, repo, pr_number)
        return {"action": "failed", "status_code": resp.status_code}
    except Exception as exc:
        log.warning("merge.publisher: sticky comment error (%s) for %s#%s", type(exc).__name__, repo, pr_number)
        return {"action": "error", "error": type(exc).__name__}


# ---------------------------------------------------------------------------
# Inbox persistence & queries
# ---------------------------------------------------------------------------


def _derive_findings_counts(
    report: dm.ReadinessReport,
    findings_summary: dict[str, Any] | None = None,
) -> dict[str, int]:
    if isinstance(findings_summary, dict):
        crit = int(findings_summary.get("critical") or 0)
        maj = int(findings_summary.get("major") or 0)
        minr = int(findings_summary.get("minor") or 0)
        nit = int(findings_summary.get("nit") or 0)
        total = int(findings_summary.get("total") if findings_summary.get("total") is not None else (crit + maj + minr + nit))
        return {"critical": crit, "major": maj, "minor": minr, "nit": nit, "total": total}

    counts = {"critical": 0, "major": 0, "minor": 0, "nit": 0}
    code_map = {
        "critical_finding": "critical",
        "major_finding": "major",
        "minor_finding": "minor",
        "nit_finding": "nit",
    }
    for item in report.items:
        if item.done:
            continue
        bucket = code_map.get(item.code)
        if bucket:
            counts[bucket] += 1
    counts["total"] = sum(counts.values())
    return counts


def _build_inbox_record(
    repo: str,
    pr_number: int,
    report: dm.ReadinessReport,
    *,
    existing: Any,
    merge_gate: str,
    score_threshold: int,
    pr_meta: dict[str, Any] | None = None,
    findings_summary: dict[str, Any] | None = None,
    snapshot_at: str = "",
) -> dict[str, Any]:
    prev = existing if isinstance(existing, dict) else {}
    meta = pr_meta if isinstance(pr_meta, dict) else {}

    open_blockers = [i for i in report.items if i.kind == "blocker" and not i.done]
    title = str(meta.get("title") or meta.get("pr_title") or prev.get("title") or "")
    url = str(
        meta.get("url")
        or meta.get("pr_url")
        or meta.get("html_url")
        or prev.get("url")
        or f"https://github.com/{repo}/pull/{int(pr_number)}"
    )
    author = str(meta.get("author") or meta.get("pr_author") or prev.get("author") or "")
    state = str(meta.get("state") or meta.get("pr_state") or prev.get("state") or "open")
    base_ref = str(meta.get("base_ref") or prev.get("base_ref") or "")
    head_ref = str(meta.get("head_ref") or prev.get("head_ref") or "")
    updated_at = report.computed_at or _now_iso()

    record: dict[str, Any] = {
        "repo": repo,
        "pr_number": int(pr_number),
        "head_sha": report.head_sha,
        "title": title,
        "url": url,
        "author": author,
        "state": state,
        "base_ref": base_ref,
        "head_ref": head_ref,
        "score": report.score,
        "band": report.band,
        "blockers_count": len(open_blockers),
        "top_blockers": [i.text for i in open_blockers[:3]],
        "findings_counts": _derive_findings_counts(report, findings_summary),
        "updated_at": updated_at,
        "snapshot_at": snapshot_at or updated_at,
        "merge_gate": merge_gate,
        "score_threshold": int(score_threshold),
    }
    if prev.get("closed_at") and state in ("closed", "merged"):
        record["closed_at"] = prev["closed_at"]
    if prev.get("merged") and state == "merged":
        record["merged"] = True
    return record


def _upsert_inbox_record(
    repo: str,
    pr_number: int,
    report: dm.ReadinessReport,
    *,
    merge_gate: str,
    score_threshold: int,
    pr_meta: dict[str, Any] | None = None,
    findings_summary: dict[str, Any] | None = None,
    snapshot_at: str = "",
) -> dict[str, Any]:
    key = inbox_key(repo, pr_number)
    existing = store.rget_json(key)
    record = _build_inbox_record(
        repo,
        pr_number,
        report,
        existing=existing,
        merge_gate=merge_gate,
        score_threshold=score_threshold,
        pr_meta=pr_meta,
        findings_summary=findings_summary,
        snapshot_at=snapshot_at,
    )
    store.rset_json(key, record, ex=dm.MERGE_REPORT_TTL_S)
    return record


def _is_stale_snapshot(
    existing_report: Any,
    existing_inbox: Any,
    *,
    head_sha: str,
    incoming_state: str,
    snapshot_at: str,
) -> bool:
    """True when an incoming refresh snapshot would clobber newer or closed PR state."""
    prev_report = existing_report if isinstance(existing_report, dict) else {}
    prev_inbox = existing_inbox if isinstance(existing_inbox, dict) else {}

    prev_sha = str(prev_report.get("head_sha") or prev_inbox.get("head_sha") or "").strip()
    cur_sha = str(head_sha or "").strip()
    if not cur_sha and prev_sha:
        return True

    snap_ts = _parse_iso_ts(snapshot_at)

    prev_state = str(prev_inbox.get("state") or "").strip().lower()
    inc_state = str(incoming_state or "").strip().lower()
    if prev_state == "merged" and inc_state == "open":
        return True
    if prev_state in ("closed", "merged") and inc_state == "open":
        closed_ts = _parse_iso_ts(prev_inbox.get("closed_at") or prev_inbox.get("updated_at"))
        if closed_ts is not None and (snap_ts is None or snap_ts <= closed_ts):
            return True

    prev_ts = _parse_iso_ts(
        prev_inbox.get("snapshot_at")
        or prev_report.get("computed_at")
        or prev_inbox.get("updated_at")
    )
    return prev_ts is not None and snap_ts is not None and snap_ts < prev_ts


def list_inbox_prs(
    *,
    repo: str | None = None,
    state: str | None = "open",
    band: str | None = None,
) -> list[dict[str, Any]]:
    """List tracked PR Inbox entries for the Desktop PR Inbox (``GET /prs/inbox``)."""
    if repo:
        if not dm.valid_repo(repo):
            raise ValueError("invalid repository name")
        pattern = f"prinbox:{repo.lower()}:*"
    else:
        pattern = "prinbox:*"

    # Best-effort drain of any deferred close markers so lock contention never leaves stale open rows.
    with contextlib.suppress(Exception):
        flush_pending_closes(repo=repo)

    keys = store.rkeys(pattern)
    if not keys:
        return []

    rows = store.rget_json_many(keys)
    wanted_state = (state or "").strip().lower()
    wanted_band = (band or "").strip().lower()

    out: list[dict[str, Any]] = []
    for rec in rows:
        if not isinstance(rec, dict):
            continue
        rec_state = str(rec.get("state") or "open").strip().lower()
        if wanted_state and wanted_state != "all":
            if wanted_state == "closed":
                if rec_state not in ("closed", "merged"):
                    continue
            elif wanted_state == "merged":
                if rec_state != "merged" and not rec.get("merged"):
                    continue
            elif rec_state != wanted_state:
                continue
        if wanted_band and wanted_band != "all":
            if str(rec.get("band") or "").strip().lower() != wanted_band:
                continue
        out.append(rec)

    out.sort(
        key=lambda r: (str(r.get("updated_at") or ""), int(r.get("pr_number") or 0)),
        reverse=True,
    )
    return out


def _schedule_open_siblings_for_head(repo: str, head_sha: str, exclude_pr: int) -> list[int]:
    """Mark open siblings sharing ``head_sha`` dirty and clear their debounce keys."""
    siblings = open_siblings_for_head(repo, head_sha, exclude_pr)
    for sib_pr in siblings:
        events.mark_dirty(repo, sib_pr)
        store.rdelete(f"readinessdebounce:{repo.lower()}:{sib_pr}")
    return siblings


def mark_pr_closed(
    repo: str,
    pr_number: int,
    merged: bool = False,
    *,
    head_sha: str = "",
    closed_at: str = "",
    lock_wait_s: float = 5.0,
    max_attempts: int = 3,
) -> dict[str, Any] | None:
    """Mark a tracked PR closed/merged in the PR Inbox, clear its dirty flag,
    and schedule open sibling PRs sharing its head SHA for recomputation.

    Retries on transient lock contention / lease loss and persists a durable
    pending-close marker (``prclose:{repo}:{pr}``) if the lock remains busy so
    the close update is never permanently dropped.
    """
    if not dm.valid_repo(repo):
        raise ValueError("invalid repository name")
    pr_num = int(pr_number)
    if pr_num <= 0:
        raise ValueError("invalid pull request number")

    now = closed_at or _now_iso()
    lock_key = _pr_state_lock_key(repo, pr_num)
    close_key = _pending_close_key(repo, pr_num)
    dkey = dm.dirty_key(repo, pr_num)
    ikey = inbox_key(repo, pr_num)

    for attempt in range(max(1, int(max_attempts))):
        try:
            with store.key_lock(lock_key, wait_s=lock_wait_s) as lock_token:
                cur_dirty = store.rget(dkey)
                existing = store.rget_json(ikey)
                ops: list[tuple[str, str | None, int | None]] = [
                    (dkey, None, None),
                    (_publish_retry_key(repo, pr_num), None, None),
                    (close_key, None, None),
                ]
                if cur_dirty:
                    ops.append((_publish_retry_key(repo, pr_num, cur_dirty), None, None))

                updated: dict[str, Any] | None = None
                resolved_sha = str(head_sha or "").strip()
                if isinstance(existing, dict):
                    updated = dict(existing)
                    updated["state"] = "merged" if merged else "closed"
                    updated["merged"] = bool(merged)
                    updated["closed_at"] = now
                    updated["updated_at"] = now
                    updated["snapshot_at"] = now
                    if not resolved_sha:
                        resolved_sha = str(existing.get("head_sha") or "").strip()
                    ops.append((ikey, json.dumps(updated), dm.MERGE_REPORT_TTL_S))
                elif not resolved_sha:
                    stored_rep = store.rget_json(dm.merge_report_key(repo, pr_num))
                    if isinstance(stored_rep, dict):
                        resolved_sha = str(stored_rep.get("head_sha") or "").strip()

                if not store.rcommit_if_lock_held(lock_key, lock_token, ops):
                    raise store.LockLostError(f"lease lost while closing {repo}#{pr_num}")

                if resolved_sha:
                    _schedule_open_siblings_for_head(repo, resolved_sha, pr_num)
                return updated
        except (TimeoutError, store.LockLostError) as exc:
            if attempt + 1 < max(1, int(max_attempts)):
                time.sleep(0.05 * (attempt + 1))
                continue
            log.warning(
                "merge.publisher: mark_pr_closed lock busy for %s#%d (%s); persisting pending close marker",
                repo,
                pr_num,
                type(exc).__name__,
            )
            store.rset_json(
                close_key,
                {
                    "repo": repo,
                    "pr_number": pr_num,
                    "merged": bool(merged),
                    "closed_at": now,
                    "head_sha": str(head_sha or "").strip(),
                },
                ex=dm.MERGE_REPORT_TTL_S,
            )
            if head_sha:
                _schedule_open_siblings_for_head(repo, head_sha, pr_num)
            return None
    return None


def flush_pending_closes(repo: str | None = None) -> int:
    """Drain durable ``prclose:*`` markers left behind by lock contention."""
    if repo:
        if not dm.valid_repo(repo):
            return 0
        pattern = f"prclose:{repo.lower()}:*"
    else:
        pattern = "prclose:*"
    keys = store.rkeys(pattern)
    if not keys:
        return 0
    applied = 0
    for key, raw in zip(keys[:50], store.rget_json_many(keys[:50])):
        if not isinstance(raw, dict):
            continue
        rec_repo = str(raw.get("repo") or "").strip()
        rec_pr = _safe_int(raw.get("pr_number"), 0)
        if not dm.valid_repo(rec_repo) or rec_pr <= 0:
            store.rdelete(key)
            continue
        res = mark_pr_closed(
            rec_repo,
            rec_pr,
            merged=bool(raw.get("merged")),
            head_sha=str(raw.get("head_sha") or ""),
            closed_at=str(raw.get("closed_at") or ""),
            lock_wait_s=0.2,
            max_attempts=1,
        )
        if res is not None or store.rget(key) is None:
            applied += 1
    return applied


# ---------------------------------------------------------------------------
# Main publish & end-to-end orchestration
# ---------------------------------------------------------------------------


def _finalize_dirty_flag(
    repo: str,
    pr_num: int,
    captured_dirty_token: str | None,
    *,
    retry_needed: bool,
) -> None:
    """Clear ``prdirty`` atomically on clean completion, or keep it set with bounded per-token retries."""
    dkey = dm.dirty_key(repo, pr_num)
    if not retry_needed:
        if captured_dirty_token is not None:
            store.rdelete(_publish_retry_key(repo, pr_num, captured_dirty_token))
            store.rdelete_if_equal(dkey, captured_dirty_token)
        else:
            store.rdelete(_publish_retry_key(repo, pr_num))
        return

    token_for_retry = captured_dirty_token
    if token_for_retry is None:
        new_tok = f"{_now_iso()}:{uuid.uuid4().hex[:8]}"
        store.rset(dkey, new_tok, ex=dm.DIRTY_TTL_S, nx=True)
        token_for_retry = store.rget(dkey) or new_tok

    rkey = _publish_retry_key(repo, pr_num, token_for_retry)
    attempts = store.rincr(rkey, 1, ex=_PUBLISH_RETRY_TTL_S)
    if attempts <= _MAX_PUBLISH_RETRIES:
        # Keep existing dirty marker intact, or restore it if cleared.
        store.rset(dkey, token_for_retry, ex=dm.DIRTY_TTL_S, nx=True)
        return

    log.warning(
        "merge.publisher: retry budget (%d) exhausted for %s#%d; clearing dirty flag",
        _MAX_PUBLISH_RETRIES,
        repo,
        pr_num,
    )
    store.rdelete(rkey)
    store.rdelete_if_equal(dkey, token_for_retry)


def _persist_pr_state_locked(
    repo: str,
    pr_num: int,
    report: dm.ReadinessReport,
    *,
    gate: str,
    threshold: int,
    pr_meta: dict[str, Any] | None,
    findings_summary: dict[str, Any] | None,
    incoming_state: str,
    effective_snapshot_at: str,
) -> tuple[bool, dict[str, Any] | None, dict[str, Any] | None]:
    """Acquire PR state lock, validate snapshot freshness + pending closes, and commit atomically.

    Runs inside a worker thread via ``asyncio.to_thread`` so lock waits never
    block the asyncio event loop. Uses ``store.rcommit_if_lock_held`` so an
    expired lease holder cannot overwrite state written by a newer owner.
    """
    lock_key = _pr_state_lock_key(repo, pr_num)
    close_key = _pending_close_key(repo, pr_num)
    rep_key = dm.merge_report_key(repo, pr_num)
    ikey = inbox_key(repo, pr_num)

    with store.key_lock(lock_key) as lock_token:
        existing_report = store.rget_json(rep_key)
        existing_inbox = store.rget_json(ikey)
        pending_close = store.rget_json(close_key)

        # Apply any pending close marker durably before evaluating snapshot freshness.
        pending_close_applied = False
        if isinstance(pending_close, dict):
            closed_ts = str(pending_close.get("closed_at") or _now_iso())
            closed_merged = bool(pending_close.get("merged"))
            base_inbox = dict(existing_inbox) if isinstance(existing_inbox, dict) else {
                "repo": repo,
                "pr_number": pr_num,
                "head_sha": str(pending_close.get("head_sha") or report.head_sha or ""),
            }
            base_inbox["state"] = "merged" if closed_merged else "closed"
            base_inbox["merged"] = closed_merged
            base_inbox["closed_at"] = closed_ts
            base_inbox["updated_at"] = closed_ts
            base_inbox["snapshot_at"] = closed_ts
            existing_inbox = base_inbox
            pending_close_applied = True

        if _is_stale_snapshot(
            existing_report,
            existing_inbox,
            head_sha=report.head_sha,
            incoming_state=incoming_state,
            snapshot_at=effective_snapshot_at,
        ):
            if pending_close_applied and isinstance(existing_inbox, dict):
                close_ops: list[tuple[str, str | None, int | None]] = [
                    (ikey, json.dumps(existing_inbox), dm.MERGE_REPORT_TTL_S),
                    (close_key, None, None),
                    (dm.dirty_key(repo, pr_num), None, None),
                ]
                if not store.rcommit_if_lock_held(lock_key, lock_token, close_ops):
                    raise store.LockLostError(f"lease lost while applying pending close for {repo}#{pr_num}")
            return (
                True,
                existing_report if isinstance(existing_report, dict) else report.model_dump(),
                existing_inbox if isinstance(existing_inbox, dict) else None,
            )

        report_dump = report.model_dump()
        inbox_record = _build_inbox_record(
            repo,
            pr_num,
            report,
            existing=existing_inbox,
            merge_gate=gate,
            score_threshold=threshold,
            pr_meta=pr_meta,
            findings_summary=findings_summary,
            snapshot_at=effective_snapshot_at,
        )
        ops: list[tuple[str, str | None, int | None]] = [
            (rep_key, json.dumps(report_dump), dm.MERGE_REPORT_TTL_S),
            (ikey, json.dumps(inbox_record), dm.MERGE_REPORT_TTL_S),
        ]
        if pending_close_applied:
            ops.append((close_key, None, None))
        if not store.rcommit_if_lock_held(lock_key, lock_token, ops):
            raise store.LockLostError(f"lease lost while committing PR state for {repo}#{pr_num}")

        if report.head_sha:
            events.remember_head(repo, pr_num, report.head_sha)
        return False, report_dump, inbox_record


async def publish_readiness(
    repo: str,
    pr_number: int,
    report: dm.ReadinessReport,
    *,
    merge_gate: str = "advisory",
    score_threshold: int = 85,
    github_token: str | None = None,
    auth_kind: str | None = None,
    pr_meta: dict[str, Any] | None = None,
    findings_summary: dict[str, int] | None = None,
    client: httpx.AsyncClient | None = None,
    dirty_token: Any = _UNSET,
    snapshot_at: str | None = None,
    incomplete_signals: list[str] | None = None,
    workflow_gate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist ``report`` + PR Inbox entry and optionally publish Check Run/Status + comment.

    ``workflow_gate`` (``{"mode": "enforce", "status": ..., "blockers": [...]}``)
    is only passed when Helios gate enforcement is opted in; the published
    conclusion then also requires ``MERGE_READY`` (stricter, never looser).
    """
    if not dm.valid_repo(repo):
        raise ValueError("invalid repository name")
    pr_num = int(pr_number)
    if pr_num <= 0:
        raise ValueError("invalid pull request number")

    gate = str(merge_gate or "advisory").strip().lower()
    if gate not in ("off", "advisory", "required"):
        gate = "advisory"
    threshold = effective_score_threshold(score_threshold)
    incomplete = [str(s).strip() for s in (incomplete_signals or []) if str(s).strip()]
    if (gate != "off" and workflow_gate and workflow_gate.get("mode") == "enforce"
            and workflow_gate.get("status") != "MERGE_READY"):
        gate = "required"
        reason = f"workflow_gate:{workflow_gate.get('status') or 'unknown'}"
        if reason not in incomplete:
            incomplete.append(reason)

    dkey = dm.dirty_key(repo, pr_num)
    captured_dirty_token: str | None = (
        await asyncio.to_thread(store.rget, dkey)
        if dirty_token is _UNSET
        else (str(dirty_token) if dirty_token is not None else None)
    )
    effective_snapshot_at = str(snapshot_at or report.computed_at or _now_iso())
    meta = pr_meta if isinstance(pr_meta, dict) else {}
    incoming_state = str(meta.get("state") or meta.get("pr_state") or "")

    # Serialize local state updates and GitHub writes (Check Run / Commit Status /
    # sticky comment) per PR without blocking the event loop so a superseded
    # refresh can never overwrite a newer refresh's GitHub publication.
    async with store.akey_lock(_pr_publish_lock_key(repo, pr_num), lease_s=60, wait_s=15.0):
        # 1. Guard report + PR inbox persistence in a worker thread (no event-loop lock waits).
        is_stale, report_dump, inbox_record = await asyncio.to_thread(
            _persist_pr_state_locked,
            repo,
            pr_num,
            report,
            gate=gate,
            threshold=threshold,
            pr_meta=pr_meta,
            findings_summary=findings_summary,
            incoming_state=incoming_state,
            effective_snapshot_at=effective_snapshot_at,
        )
        if is_stale:
            log.info("merge.publisher: ignoring stale readiness snapshot for %s#%d", repo, pr_num)
            return {
                "report": report_dump if isinstance(report_dump, dict) else report.model_dump(),
                "inbox": inbox_record,
                "published": False,
                "gate_published": False,
                "stale": True,
                "merge_gate": gate,
                "auth_kind": auth_kind or "none",
                "check_run": None,
                "commit_status": None,
                "comment": None,
            }

        check_result: dict[str, Any] | None = None
        status_result: dict[str, Any] | None = None
        comment_result: dict[str, Any] | None = None
        resolved_kind = auth_kind or "none"
        token = ""
        effective_publish_gate = gate

        # 2. Publish to GitHub when enabled, head SHA is verified, and credentials exist.
        if gate != "off" and report.head_sha:
            if github_token is None:
                token, detected_kind = await github_app.token_for_repo(repo)
                resolved_kind = auth_kind or detected_kind
            else:
                token = github_token
                if auth_kind:
                    resolved_kind = auth_kind
                elif token:
                    resolved_kind = "app" if github_app.app_configured() else "pat"
                else:
                    resolved_kind = "none"

            if token:
                headers = _gh_headers(token)
                has_open_blockers = any(i.kind == "blocker" and not i.done for i in report.items)
                passes_gate = (
                    (report.score >= threshold)
                    and not has_open_blockers
                    and report.band != "blocked"
                    and not incomplete
                )
                workflow_gate_enforced_fail = (
                    isinstance(workflow_gate, dict)
                    and workflow_gate.get("mode") == "enforce"
                    and workflow_gate.get("status") != "MERGE_READY"
                )
                if workflow_gate_enforced_fail:
                    passes_gate = False
                effective_publish_gate = "required" if workflow_gate_enforced_fail else gate

                own_client = client is None
                http = client or gh_http.client(timeout=20.0)
                try:
                    if resolved_kind == "app":
                        check_result = await _publish_check_run(
                            http,
                            repo,
                            pr_num,
                            report,
                            headers=headers,
                            passes_gate=passes_gate,
                            merge_gate=effective_publish_gate,
                            score_threshold=threshold,
                            incomplete_signals=incomplete or None,
                        )
                    else:
                        status_result = await _publish_commit_status(
                            http,
                            repo,
                            pr_num,
                            report,
                            headers=headers,
                            passes_gate=passes_gate,
                            merge_gate=effective_publish_gate,
                            score_threshold=threshold,
                            target_url=inbox_record.get("url") if isinstance(inbox_record, dict) else None,
                            incomplete_signals=incomplete or None,
                        )

                    comment_result = await _upsert_readiness_comment(
                        http,
                        repo,
                        pr_num,
                        report,
                        headers=headers,
                        auth_kind=resolved_kind,
                        token=token,
                        incomplete_signals=incomplete or None,
                    )
                finally:
                    if own_client:
                        await http.aclose()

        gate_result = check_result if resolved_kind == "app" else status_result
        gate_published = isinstance(gate_result, dict) and gate_result.get("action") in _GATE_OK_ACTIONS
        comment_published = isinstance(comment_result, dict) and comment_result.get("action") in (
            "created",
            "updated",
        )

        if effective_publish_gate == "off":
            published = False
            retry_needed = False
        elif effective_publish_gate == "required":
            # A required gate is only considered published when the Check Run / Commit Status succeeded.
            published = gate_published
            retry_needed = bool(token and (not gate_published or bool(incomplete)))
        else:
            published = gate_published or comment_published
            retry_needed = bool(token and not published)

        # 3. Clear dirty marker ONLY after publishing finishes cleanly (or keep set for bounded retry).
        await asyncio.to_thread(_finalize_dirty_flag, repo, pr_num, captured_dirty_token, retry_needed=retry_needed)

        return {
            "report": report_dump,
            "inbox": inbox_record,
            "published": published,
            "gate_published": gate_published,
            "merge_gate": gate,
            "auth_kind": resolved_kind,
            "check_run": check_result,
            "commit_status": status_result,
            "comment": comment_result,
        }


async def recompute_pr_readiness(
    repo: str,
    pr_number: int,
    *,
    agent_config: dict[str, Any] | None = None,
    diff_files: list[dict[str, Any]] | None = None,
    publish: bool = True,
    github_token: str | None = None,
    auth_kind: str | None = None,
    pr_data: dict[str, Any] | None = None,
    weights: dict[str, int] | None = None,
    custom_check_failures: list[dict[str, Any]] | None = None,
    require_approval: bool | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """End-to-end helper: ``collect_signals`` -> ``compute_readiness`` -> ``publish_readiness``."""
    if not dm.valid_repo(repo):
        raise ValueError("invalid repository name")
    pr_num = int(pr_number)
    if pr_num <= 0:
        raise ValueError("invalid pull request number")

    cfg = agent_config if isinstance(agent_config, dict) else {}
    merge_gate = str(cfg.get("merge_gate") or "advisory").strip().lower()
    raw_threshold = cfg.get("score_threshold")
    score_threshold = 85 if raw_threshold is None else effective_score_threshold(raw_threshold)
    effective_weights = weights if weights is not None else cfg.get("merge_weights")
    policy_cfg = cfg.get("merge_gate_policy") if isinstance(cfg.get("merge_gate_policy"), dict) else {}
    raw_req_approvals = policy_cfg.get("require_approvals")
    if raw_req_approvals is None:
        raw_req_approvals = cfg.get("required_approvals")
    try:
        configured_req_approvals = max(0, int(raw_req_approvals)) if raw_req_approvals is not None and not isinstance(raw_req_approvals, bool) else 0
    except (TypeError, ValueError):
        configured_req_approvals = 0
    effective_require_approval = (
        bool(cfg.get("require_approval", False) or configured_req_approvals > 0)
        if require_approval is None
        else bool(require_approval)
    )
    effective_required_approvals = (
        max(configured_req_approvals, 1 if effective_require_approval else 0)
    )

    # Capture dirty token & snapshot timestamp BEFORE collecting signals so concurrent
    # webhook deliveries arriving mid-refresh are never silently dropped.
    dirty_token = store.rget(dm.dirty_key(repo, pr_num))
    snapshot_at = _now_iso()

    if github_token is None:
        token, detected_kind = await github_app.token_for_repo(repo)
        resolved_kind = auth_kind or detected_kind
    else:
        token = github_token
        resolved_kind = auth_kind

    head_sha, signals = await collect_signals(
        repo,
        pr_num,
        github_token=token,
        pr_data=pr_data,
        diff_files=diff_files,
        agent_config=cfg,
        custom_check_failures=custom_check_failures,
        client=client,
    )

    report = compute_readiness(
        repo,
        pr_num,
        head_sha,
        signals,
        weights=effective_weights if isinstance(effective_weights, dict) else None,
        score_threshold=score_threshold,
        require_approval=effective_require_approval,
    )

    # Never overwrite a verified report or publish for an unverified / missing PR head SHA.
    if not signals.head_verified or not head_sha:
        log.warning("merge.publisher: unverified PR head for %s#%d; preserving existing state", repo, pr_num)
        existing_report = get_stored_readiness(repo, pr_num)
        raw_inbox = store.rget_json(inbox_key(repo, pr_num))
        existing_inbox = raw_inbox if isinstance(raw_inbox, dict) else None
        effective_gate = merge_gate if publish else "off"
        if effective_gate != "off":
            _finalize_dirty_flag(repo, pr_num, dirty_token, retry_needed=True)
        return {
            "report": existing_report if isinstance(existing_report, dict) else report.model_dump(),
            "inbox": existing_inbox,
            "published": False,
            "gate_published": False,
            "skipped": "unverified_head",
            "merge_gate": effective_gate,
            "auth_kind": resolved_kind or "none",
            "check_run": None,
            "commit_status": None,
            "comment": None,
            "signals": signals.model_dump(),
        }

    findings_summary: dict[str, int] = {"critical": 0, "major": 0, "minor": 0, "nit": 0}
    for finding in signals.open_findings:
        sev = str(finding.get("severity") or "minor").strip().lower()
        if sev in findings_summary:
            findings_summary[sev] += 1
        else:
            findings_summary["nit"] += 1
    findings_summary["total"] = sum(findings_summary.values())

    pr_meta = {
        "title": signals.pr_title,
        "url": signals.pr_url,
        "author": signals.pr_author,
        "state": signals.pr_state,
        "base_ref": signals.base_ref,
        "head_ref": signals.head_ref,
    }

    combined_incomplete = list(signals.incomplete_signals)
    if cfg.get("_policy_incomplete") and "repo_policy" not in combined_incomplete:
        combined_incomplete.append("repo_policy")

    workflow_gate = await asyncio.to_thread(
        _enforced_workflow_gate,
        repo,
        pr_num,
        head_sha,
        signals,
        cfg,
        effective_require_approval,
        effective_required_approvals,
    )

    result = await publish_readiness(
        repo,
        pr_num,
        report,
        workflow_gate=workflow_gate,
        merge_gate=merge_gate if publish else "off",
        score_threshold=score_threshold,
        github_token=token,
        auth_kind=resolved_kind,
        pr_meta=pr_meta,
        findings_summary=findings_summary,
        client=client,
        dirty_token=dirty_token,
        snapshot_at=snapshot_at,
        incomplete_signals=combined_incomplete,
    )
    result["signals"] = signals.model_dump()
    if workflow_gate is not None:
        result["workflow_gate"] = workflow_gate
    return result


def _persist_enumerated_manifest(repo: str, pr_num: int, head_sha: str, signals: Any) -> None:
    paths = getattr(signals, "manifest_files", None)
    if paths is None or not head_sha or "files" in signals.incomplete_signals:
        return
    try:
        from workflow.context import SHADOW_FILES_GAP, Ledger, StoreAdapter, build_manifest, manifest_key
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow.context import SHADOW_FILES_GAP, Ledger, StoreAdapter, build_manifest, manifest_key

    ledger = Ledger(StoreAdapter(store))
    raw = store.rget_json(manifest_key(repo, pr_num, head_sha))
    base_sha = signals.base_sha
    if raw is not None:
        # File enumeration repairs only the webhook placeholder, never other gaps.
        previous = ledger.load_manifest(repo, pr_num, head_sha)
        prev_cov = getattr(previous, "coverage", None)
        is_shadow_cov = prev_cov is None or (
            not getattr(prev_cov, "truncated", False)
            and getattr(prev_cov, "indexed_files", 0) == 0
            and list(getattr(prev_cov, "omitted", None) or []) in ([], [SHADOW_FILES_GAP])
        )
        if previous.coverage_gaps != [SHADOW_FILES_GAP] or not is_shadow_cov:
            return
        base_sha = base_sha or previous.base_sha
    ledger.persist_manifest(build_manifest(
        repo=repo, pr_number=pr_num, head_sha=head_sha, base_sha=base_sha, changed_files=paths,
    ))


def _manifest_complete(repo: str, pr_num: int, head_sha: str) -> bool:
    """True only when a stored, hash-valid manifest for ``head_sha`` reports no gaps."""
    try:
        try:
            from workflow.context import Ledger, StoreAdapter, manifest_key
        except ImportError:  # pragma: no cover - repo-root import layout
            from backend.workflow.context import Ledger, StoreAdapter, manifest_key  # type: ignore[no-redef]
        manifest = Ledger(StoreAdapter(store)).load_manifest(repo, pr_num, head_sha)
    except Exception:
        return False
    if list(getattr(manifest, "coverage_gaps", None) or []):
        return False
    coverage = getattr(manifest, "coverage", None)
    if coverage is not None:
        return bool(getattr(coverage, "complete", False))
    raw = store.rget_json(manifest_key(repo, pr_num, head_sha))
    if not isinstance(raw, dict) or raw.get("context_hash") != manifest.context_hash:
        return False
    if (manifest.repo.lower(), manifest.pr_number, manifest.head_sha.lower()) != (repo.lower(), pr_num, head_sha.lower()):
        return False
    if isinstance(raw.get("coverage"), dict):
        return bool(raw["coverage"].get("complete"))
    return True


def _resolve_workflow_gate_context(
    repo: str,
    pr_num: int,
    head_sha: str,
    cfg: dict[str, Any],
) -> tuple[str, bool | None, bool, bool]:
    """Best-effort resolution of ``(risk_band, external_collection_complete, required_threads_resolved, sandbox_verification_passed)``."""
    risk_band = str(cfg.get("risk_band") or "").strip().lower()
    if not risk_band:
        try:
            try:
                from workflow.context import Ledger, StoreAdapter
                from workflow.specialists import classify_paths
            except ImportError:  # pragma: no cover - repo-root import layout
                from backend.workflow.context import Ledger, StoreAdapter  # type: ignore[no-redef]
                from backend.workflow.specialists import classify_paths  # type: ignore[no-redef]
            manifest = Ledger(StoreAdapter(store)).load_manifest(repo, pr_num, head_sha)
            risk_band = str(getattr(manifest, "risk_band", "") or "").strip().lower()
            if not risk_band and manifest is not None:
                m_files = [
                    str(getattr(f, "path", f) if not isinstance(f, dict) else f.get("path") or "")
                    for f in (getattr(manifest, "changed_files", None) or [])
                ]
                m_files = [p for p in m_files if p]
                if m_files:
                    risk_band, _ = classify_paths(m_files)
        except Exception:
            risk_band = ""
    if not risk_band:
        risk_band = "normal"

    policy_cfg = cfg.get("merge_gate_policy") if isinstance(cfg.get("merge_gate_policy"), dict) else {}
    require_ext = bool(policy_cfg.get("require_external_reviews"))
    external_collection_complete: bool | None = None
    try:
        try:
            from workflow import scheduler as wf_scheduler
        except ImportError:  # pragma: no cover - repo-root import layout
            from backend.workflow import scheduler as wf_scheduler  # type: ignore[no-redef]
        ext_required = require_ext or wf_scheduler.enabled()
        coll = wf_scheduler.load_result(repo, pr_num, head_sha)
        if isinstance(coll, dict):
            external_collection_complete = bool(coll.get("complete"))
        elif ext_required:
            # Fail closed when external review collection is enabled or required by policy
            # and no completed result exists (including after pending-key TTL expiry).
            external_collection_complete = False
    except Exception:
        external_collection_complete = False if require_ext else False

    sandbox_verification_passed = False
    try:
        raw_sb = store.rget_json(f"wfsandbox:{repo.lower()}:{pr_num}:{head_sha.lower()}")
        if isinstance(raw_sb, dict):
            sandbox_verification_passed = bool(
                raw_sb.get("ok")
                and raw_sb.get("execution_gate_satisfied") is True
                and not raw_sb.get("smoke_test")
            )
    except Exception:
        sandbox_verification_passed = False

    required_threads_resolved = bool(
        cfg.get("required_threads_resolved")
        or cfg.get("require_conversation_resolution")
        or policy_cfg.get("require_all_threads_resolved")
    )
    return risk_band, external_collection_complete, required_threads_resolved, sandbox_verification_passed


def _resolve_visual_gate_inputs(
    repo: str,
    pr_num: int,
    head_sha: str,
    signals: Any,
    cfg: dict[str, Any],
) -> tuple[Any, str, str | None]:
    """Load effective visual verification policy mode, evidence report, and live base SHA."""
    visual_policy_mode = "advisory"
    base_ref = str(
        (getattr(signals, "base_ref", None) if not isinstance(signals, dict) else signals.get("base_ref"))
        or cfg.get("base_ref")
        or ""
    ).strip()
    current_base_sha = (
        str(
            (getattr(signals, "base_sha", None) if not isinstance(signals, dict) else signals.get("base_sha"))
            or cfg.get("base_sha")
            or ""
        ).strip()
        or None
    )
    try:
        saved_vis = store.rget_json(f"viscfg:{repo.lower()}")
        if isinstance(saved_vis, dict):
            if saved_vis.get("enabled") is False:
                visual_policy_mode = "off"
            elif str(saved_vis.get("mode") or "").strip().lower() in ("off", "advisory", "enforce"):
                visual_policy_mode = str(saved_vis["mode"]).strip().lower()
        else:
            cached_rc = store.rget_json(dm.repo_config_key(repo))
            rc_inner = cached_rc.get("config") if isinstance(cached_rc, dict) else None
            rc_ref = str(cached_rc.get("ref") or "").strip() if isinstance(cached_rc, dict) else ""
            ref_ok = not base_ref or not rc_ref or rc_ref == base_ref
            if ref_ok and isinstance(cached_rc, dict) and cached_rc.get("invalid_visual"):
                # Surface invalid visual policy in base-branch YAML by failing closed instead of treating it as absent.
                return None, "enforce", current_base_sha
            if isinstance(rc_inner, dict) and ref_ok:
                vis_sec = rc_inner.get("visual_verification")
                if isinstance(vis_sec, dict):
                    if vis_sec.get("enabled") is False:
                        visual_policy_mode = "off"
                    elif str(vis_sec.get("mode") or "").strip().lower() in ("off", "advisory", "enforce"):
                        visual_policy_mode = str(vis_sec["mode"]).strip().lower()
            elif isinstance(cfg.get("visual_verification"), dict):
                vis_sec = cfg["visual_verification"]
                if vis_sec.get("enabled") is False:
                    visual_policy_mode = "off"
                elif str(vis_sec.get("mode") or "").strip().lower() in ("off", "advisory", "enforce"):
                    visual_policy_mode = str(vis_sec["mode"]).strip().lower()
    except Exception:
        pass

    visual_report: Any = None
    if visual_policy_mode != "off":
        try:
            try:
                from design import visual as vmod
            except ImportError:  # pragma: no cover
                from backend.design import visual as vmod  # type: ignore[no-redef]
            tenant_id = str(cfg.get("tenant_id") or "default").strip() or "default"
            visual_report = vmod.load_visual_report(
                store, repo, pr_num, head_sha=head_sha, tenant_id=tenant_id
            )
            if visual_report is None:
                visual_report = vmod.load_visual_report(store, repo, pr_num, tenant_id=tenant_id)
        except Exception:
            visual_report = None

    return visual_report, visual_policy_mode, current_base_sha


def _enforced_workflow_gate(
    repo: str,
    pr_num: int,
    head_sha: str,
    signals: Any,
    cfg: dict[str, Any],
    require_approval: bool,
    required_approvals: int | None = None,
) -> dict[str, Any] | None:
    """Evaluate the Helios gate when enforcement is opted in; ``None`` in shadow mode.

    Any evaluation error fails closed with canonical ``BLOCKED`` status (never
    inventing an unlisted status), so enforcement cannot be bypassed by a crash.
    """
    try:
        from workflow.gate import gate_from_merge_signals, gate_mode
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow.gate import gate_from_merge_signals, gate_mode  # type: ignore[no-redef]
    try:
        if gate_mode(cfg.get("workflow_gate")) != "enforce":
            return None
        _persist_enumerated_manifest(repo, pr_num, head_sha, signals)
        review_complete = _reviewed_head_matches(repo, pr_num, head_sha)
        (
            risk_band,
            external_collection_complete,
            required_threads_resolved,
            sandbox_verification_passed,
        ) = _resolve_workflow_gate_context(repo, pr_num, head_sha, cfg)
        visual_report, visual_policy_mode, current_base_sha = _resolve_visual_gate_inputs(
            repo, pr_num, head_sha, signals, cfg
        )
        policy_cfg = cfg.get("merge_gate_policy") if isinstance(cfg.get("merge_gate_policy"), dict) else {}
        if required_approvals is None:
            raw_ra = policy_cfg.get("require_approvals")
            if raw_ra is None:
                raw_ra = cfg.get("required_approvals")
            try:
                parsed_ra = max(0, int(raw_ra)) if raw_ra is not None and not isinstance(raw_ra, bool) else 0
            except (TypeError, ValueError):
                parsed_ra = 0
            eff_req_approvals = max(parsed_ra, 1 if require_approval else 0)
        else:
            eff_req_approvals = max(0, int(required_approvals))
        gate_kwargs: dict[str, Any] = dict(
            head_sha=head_sha,
            manifest_complete=_manifest_complete(repo, pr_num, head_sha),
            review_complete=review_complete,
            require_approval=bool(require_approval or eff_req_approvals > 0),
            required_threads_resolved=required_threads_resolved,
            risk_band=risk_band,
            external_collection_complete=external_collection_complete,
            sandbox_verification_passed=sandbox_verification_passed,
            visual_verification=visual_report,
            visual_policy_mode=visual_policy_mode,
            current_base_sha=current_base_sha,
        )
        try:
            decision = gate_from_merge_signals(signals, required_approvals=eff_req_approvals, **gate_kwargs)
        except TypeError:
            decision = gate_from_merge_signals(signals, **gate_kwargs)
        return {
            "mode": "enforce",
            "status": str(getattr(decision.status, "value", decision.status)),
            "blockers": [{"code": b.code, "text": b.text} for b in decision.blockers],
            "incomplete": list(decision.incomplete),
            "policy_version": decision.policy_version,
        }
    except Exception as exc:
        log.warning("merge.publisher: enforced workflow gate failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)
        return {
            "mode": "enforce",
            "status": "BLOCKED",
            "blockers": [
                {
                    "code": "gate_evaluation_error",
                    "text": f"Workflow gate evaluation failed ({type(exc).__name__})",
                }
            ],
            "incomplete": ["gate_evaluation_error"],
        }


def _reviewed_head_matches(repo: str, pr_num: int, head_sha: str) -> bool:
    """PR Agent's own review is recorded for exactly ``head_sha`` (and not partial)."""
    try:
        try:
            from review.publisher import _review_checkpoint
        except ImportError:  # pragma: no cover - repo-root import layout
            from backend.review.publisher import _review_checkpoint  # type: ignore[no-redef]
        reviewed, partial, _base_ref, _base_sha = _review_checkpoint(repo, pr_num)
    except Exception:
        return False
    return bool(reviewed) and not partial and str(reviewed).lower() == head_sha.lower()
