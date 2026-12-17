"""Deterministic signal collection for PR merge-readiness scoring (Phase 4).

Collects objective signals from GitHub REST APIs (PR metadata, check runs,
commit statuses, reviews, compare behind-by, changed files), Redis-stored
review findings and blocking repo memories, `decider.py` safety rules, and
the webhook PR activity log.

Self-check exclusion guarantees that our own Merge Readiness Check Run and
commit status never feed back into the score or trigger a self-blocking loop.
"""
from __future__ import annotations

import logging
import os
import re
import urllib.parse
from typing import Any

import httpx

try:  # cwd=backend
    import gh_http
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import gh_http  # type: ignore[no-redef]

from pydantic import BaseModel, Field

try:  # cwd=backend
    import datamodel as dm
    import events
    import github_app
    import store
    from sandboxes import decider
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import datamodel as dm  # type: ignore[no-redef]
    from backend import events  # type: ignore[no-redef]
    from backend import github_app  # type: ignore[no-redef]
    from backend import store  # type: ignore[no-redef]
    from backend.sandboxes import decider  # type: ignore[no-redef]

log = logging.getLogger("pr-agent.merge.signals")

GITHUB_API = "https://api.github.com"
OWN_CHECK_RUN_NAME = "PR Agent · Merge readiness"
OWN_STATUS_CONTEXT = "pr-agent/merge-readiness"
OWN_VISUAL_CHECK_RUN_NAME = "Helios / Visual Verification"
OWN_VISUAL_STATUS_CONTEXT = "helios/visual-verification"
_MAX_SIGNAL_PAGES = 10
_NEXT_LINK_RE = re.compile(r'<[^>]+>\s*;\s*rel="?next"?', re.IGNORECASE)

FAILING_CHECK_CONCLUSIONS = frozenset({
    "failure",
    "timed_out",
    "action_required",
    "startup_failure",
    "cancelled",
    "stale",
})
_CODE_EXTS = decider._SRC_EXTS | decider._UI_EXTS

# Checks/statuses that report information rather than CI progress. They never
# complete (e.g. Qlty's "qlty usage" status sits at "pending" to show plan
# usage), so counting them as pending CI wrongly marks a PR as "CI running".
# Extend with MERGE_INFORMATIONAL_CHECKS="name one,name two" (case-insensitive).
_INFORMATIONAL_CHECK_RE = re.compile(r"^qlty[\s/:_-]*usage$", re.IGNORECASE)


def is_informational_check(name: str) -> bool:
    """True for checks that never represent CI work (quota/usage indicators)."""
    low = " ".join((name or "").lower().split())
    if not low:
        return False
    if _INFORMATIONAL_CHECK_RE.match(low):
        return True
    extra = os.environ.get("MERGE_INFORMATIONAL_CHECKS", "")
    return low in {" ".join(item.lower().split()) for item in extra.split(",") if item.strip()}


# A check run that failed only because the vendor could not run (plan out of
# minutes / quota exhausted) says nothing about the code, so it must not block.
_QUOTA_EXHAUSTED_RE = re.compile(
    r"out of (?:free )?(?:minutes|credits|quota)"
    r"|(?:minutes|credits|quota|usage limit|plan limit)[^.\n]{0,40}(?:exhausted|exceeded|used up)"
    r"|(?:exceeded|reached)[^.\n]{0,30}(?:usage|plan|quota|minutes)[^.\n]{0,20}limit"
    r"|did not run because",
    re.IGNORECASE,
)


def is_quota_exhausted_run(run: dict[str, Any]) -> bool:
    """True when a failed check run only reports that the vendor is out of quota."""
    output = run.get("output") if isinstance(run.get("output"), dict) else {}
    text = " ".join(str(output.get(k) or "") for k in ("title", "summary"))
    return bool(_QUOTA_EXHAUSTED_RE.search(text))


class MergeSignals(BaseModel):
    """Deterministic inputs consumed by ``compute_readiness``."""

    has_conflicts: bool = False
    failing_checks: list[dict[str, Any]] = Field(default_factory=list)
    pending_checks: list[dict[str, Any]] = Field(default_factory=list)
    # Completed external checks/statuses on head that concluded "success".
    passed_checks: int = Field(default=0, ge=0)
    head_approvals: int = Field(default=0, ge=0)
    open_findings: list[dict[str, Any]] = Field(default_factory=list)
    resolved_findings: list[dict[str, Any]] = Field(default_factory=list)
    unresolved_threads: int = Field(default=0, ge=0)
    resolved_threads: int = Field(default=0, ge=0)
    approvals: int = Field(default=0, ge=0)
    changes_requested: int = Field(default=0, ge=0)
    safety_flagged: bool = False
    safety_human_approved: bool = False
    # Human-readable "why" for safety_flagged, e.g. "`.github/workflows/ci.yml` (CI workflow)".
    safety_reasons: list[str] = Field(default_factory=list)
    source_changed_without_tests: bool = False
    behind_by: int = Field(default=0, ge=0)
    weak_description: bool = False
    blocking_memory_violations: list[dict[str, Any]] = Field(default_factory=list)
    custom_check_failures: list[dict[str, Any]] = Field(default_factory=list)
    pr_title: str = ""
    pr_url: str = ""
    pr_author: str = ""
    pr_state: str = "open"
    base_ref: str = ""
    head_ref: str = ""
    manifest_files: list[str] | None = Field(default=None, exclude=True)
    base_sha: str = Field(default="", exclude=True)
    head_verified: bool = True
    incomplete_signals: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Self-check filters (prevent self-loop / self-block)
# ---------------------------------------------------------------------------


def is_own_check_run(run: dict[str, Any]) -> bool:
    """True when a GitHub Check Run belongs to this PR Agent."""
    if not isinstance(run, dict):
        return False
    app = run.get("app") if isinstance(run.get("app"), dict) else {}
    own_slug = github_app.app_slug().strip().lower()
    own_id = _safe_int(github_app.app_id(), 0)
    run_slug = str(app.get("slug") or "").strip().lower()
    run_id = _safe_int(app.get("id"), 0)

    # 1. Authoritative GitHub App identity check (numeric app id or slug).
    if own_id > 0 and run_id > 0:
        return run_id == own_id
    if own_slug and run_slug:
        return run_slug == own_slug

    # 2. If our app identity is known AND the check run explicitly identifies an
    #    external app, never exclude it by name (prevents name spoofing).
    if (own_id > 0 or own_slug) and (run_id > 0 or run_slug):
        return False

    # 3. Fallback to check-run name only when app identity cannot be compared.
    name = str(run.get("name") or "").strip()
    return name.lower() == OWN_CHECK_RUN_NAME.lower()


def is_own_status(status: dict[str, Any]) -> bool:
    """True when a GitHub commit status is our own merge-readiness status."""
    if not isinstance(status, dict):
        return False
    context = str(status.get("context") or "").strip().lower()
    return context == OWN_STATUS_CONTEXT.lower()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _gh_headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _check_entry(name: str, url: Any = None) -> dict[str, Any]:
    out: dict[str, Any] = {"name": name}
    if isinstance(url, str) and url.strip():
        out["url"] = url.strip()
    return out


def _dedupe_check_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the newest check run per (name, app_slug) so re-runs replace stale runs."""
    latest: dict[tuple[str, str], tuple[int, int, dict[str, Any]]] = {}
    for idx, run in enumerate(runs):
        if not isinstance(run, dict) or is_own_check_run(run):
            continue
        name = str(run.get("name") or "check").strip()
        app = run.get("app") if isinstance(run.get("app"), dict) else {}
        app_slug = str(app.get("slug") or "").strip().lower()
        key = (name.lower(), app_slug)
        run_id = _safe_int(run.get("id"), -1)
        prev = latest.get(key)
        if prev is None:
            latest[key] = (run_id, idx, run)
        else:
            prev_id, prev_idx, _ = prev
            if (run_id > prev_id) or (run_id == prev_id and idx >= prev_idx):
                latest[key] = (run_id, idx, run)
    ordered = sorted(latest.values(), key=lambda item: item[1])
    return [item[2] for item in ordered]


def _classify_checks(
    check_runs: list[dict[str, Any]],
    commit_statuses: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    failing: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    seen_fail: set[str] = set()
    seen_pend: set[str] = set()

    for run in _dedupe_check_runs(check_runs):
        name = str(run.get("name") or "check").strip()
        url = run.get("html_url") or run.get("details_url")
        status = str(run.get("status") or "").strip().lower()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        low = name.lower()
        if is_informational_check(name):
            continue
        if status != "completed":
            if low not in seen_pend:
                seen_pend.add(low)
                pending.append(_check_entry(name, url))
        elif conclusion in FAILING_CHECK_CONCLUSIONS:
            if is_quota_exhausted_run(run):
                continue
            if low not in seen_fail:
                seen_fail.add(low)
                failing.append(_check_entry(name, url))

    for st in commit_statuses:
        if not isinstance(st, dict) or is_own_status(st):
            continue
        name = str(st.get("context") or "status").strip()
        url = st.get("target_url")
        state = str(st.get("state") or "").strip().lower()
        low = name.lower()
        if is_informational_check(name):
            continue
        if state in ("failure", "error"):
            if low not in seen_fail:
                seen_fail.add(low)
                failing.append(_check_entry(name, url))
        elif state == "pending":
            if low not in seen_pend and low not in seen_fail:
                seen_pend.add(low)
                pending.append(_check_entry(name, url))

    return failing, pending


def _count_passed_checks(
    check_runs: list[dict[str, Any]],
    commit_statuses: list[dict[str, Any]],
) -> int:
    """Distinct external CI checks/statuses on head that report success."""
    passed_runs = 0
    for run in _dedupe_check_runs(check_runs):
        if is_informational_check(str(run.get("name") or "check")):
            continue
        if (
            str(run.get("status") or "").strip().lower() == "completed"
            and str(run.get("conclusion") or "").strip().lower() == "success"
        ):
            passed_runs += 1
    status_names: set[str] = set()
    for st in commit_statuses:
        if not isinstance(st, dict) or is_own_status(st):
            continue
        name = str(st.get("context") or "status").strip()
        if not is_informational_check(name) and str(st.get("state") or "").lower() == "success":
            status_names.add("status:" + name.lower())
    return passed_runs + len(status_names)


def _tally_reviews(
    reviews: list[dict[str, Any]],
    *,
    head_sha: str = "",
) -> tuple[int, int, int]:
    """Count effective human approvals, change requests, and approvals for ``head_sha``.

    Returns ``(approvals, changes_requested, head_approvals)`` using each human
    reviewer's latest decisive review state (and its ``commit_id``).
    """
    by_reviewer: dict[str, tuple[str, str]] = {}
    for rev in reviews:
        if not isinstance(rev, dict):
            continue
        user = rev.get("user") if isinstance(rev.get("user"), dict) else {}
        login = str(user.get("login") or rev.get("author") or "").strip().lower()
        if not login:
            continue
        if str(user.get("type") or "") == "Bot" or login.endswith(_BOT_LOGIN_SUFFIX):
            continue
        state = str(rev.get("state") or "").strip().upper()
        if state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            commit_id = str(rev.get("commit_id") or "").strip().lower()
            by_reviewer[login] = (state, commit_id)
    approvals = sum(1 for st, _ in by_reviewer.values() if st == "APPROVED")
    changes_requested = sum(1 for st, _ in by_reviewer.values() if st == "CHANGES_REQUESTED")
    target_sha = head_sha.strip().lower()
    head_approvals = (
        sum(1 for st, cid in by_reviewer.values() if st == "APPROVED" and cid == target_sha)
        if target_sha
        else 0
    )
    return approvals, changes_requested, head_approvals


_BOT_LOGIN_SUFFIX = "[bot]"


def _entry_author_is_bot(entry: dict[str, Any]) -> bool:
    """Bot-stamped activity must never count as human review evidence:
    external bot comments/reviews are collected for context, but they do
    not create unresolved-thread blockers or human approvals."""
    if entry.get("is_bot") is True:
        return True
    if str(entry.get("author_type") or "") == "Bot":
        return True
    author = str(entry.get("author") or entry.get("author_login") or entry.get("login") or "")
    return author.lower().endswith(_BOT_LOGIN_SUFFIX)


def _threads_from_activity(activity: list[dict[str, Any]]) -> tuple[int, int]:
    """Derive ``(unresolved_threads, resolved_threads)`` from newest-first PR activity."""
    thread_states: dict[str, str] = {}
    for entry in reversed(activity):
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or "")
        action = str(entry.get("action") or "").lower()
        if _entry_author_is_bot(entry):
            continue
        if kind == "review_comment":
            cid = _safe_int(entry.get("comment_id"), 0)
            in_reply_to = entry.get("in_reply_to")
            if cid > 0 and not in_reply_to:
                key = f"c:{cid}"
                if action == "created":
                    thread_states[key] = "unresolved"
                elif action == "deleted":
                    thread_states.pop(key, None)
        elif kind == "thread":
            first_cid = _safe_int(entry.get("first_comment_id"), 0)
            node_id = str(entry.get("thread_node_id") or "").strip()
            key = f"c:{first_cid}" if first_cid > 0 else (f"t:{node_id}" if node_id else "")
            if not key:
                continue
            if action == "resolved":
                thread_states[key] = "resolved"
            elif action == "unresolved":
                thread_states[key] = "unresolved"
    unresolved = sum(1 for st in thread_states.values() if st == "unresolved")
    resolved = sum(1 for st in thread_states.values() if st == "resolved")
    return unresolved, resolved


def _reviews_from_activity(
    activity: list[dict[str, Any]],
    *,
    head_sha: str = "",
) -> tuple[int, int, int]:
    """Fallback review tally from PR activity when GitHub reviews API is unavailable."""
    rows: list[dict[str, Any]] = []
    for entry in reversed(activity):
        if isinstance(entry, dict) and entry.get("kind") == "review" and not _entry_author_is_bot(entry):
            rows.append({
                "author": entry.get("author"),
                "state": entry.get("state"),
                "commit_id": entry.get("commit_id"),
            })
    return _tally_reviews(rows, head_sha=head_sha)


def _load_findings_and_blocking_memories(
    repo: str, pr_number: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read stored findings from Redis and resolve any cited ``blocking=True`` memories."""
    prefix = f"finding:{repo.lower()}:{int(pr_number)}:"
    keys = sorted(store.rkeys(f"{prefix}*"))
    if not keys:
        return [], [], []

    raw_items = store.rget_json_many(keys)
    open_findings: list[dict[str, Any]] = []
    resolved_findings: list[dict[str, Any]] = []
    cited_mem_ids: list[str] = []
    seen_mem_ids: set[str] = set()

    for key, item in zip(keys, raw_items):
        if not isinstance(item, dict):
            continue
        fp = str(item.get("fingerprint") or key.rsplit(":", 1)[-1])
        state = str(item.get("state") or "open").strip().lower()
        learning_ids = [str(x).strip() for x in (item.get("learning_ids") or []) if str(x).strip()]
        url = item.get("url") or item.get("html_url") or item.get("comment_url")
        finding_row: dict[str, Any] = {
            "severity": str(item.get("severity") or "minor").strip().lower(),
            "category": str(item.get("category") or "maintainability").strip().lower(),
            "title": str(item.get("title") or "Untitled finding").strip(),
            "file": str(item.get("file") or "").strip(),
            "start_line": max(1, _safe_int(item.get("start_line"), 1)),
            "fingerprint": fp,
            "learning_ids": learning_ids,
        }
        if isinstance(url, str) and url.strip():
            finding_row["url"] = url.strip()

        if state == "open":
            open_findings.append(finding_row)
            for mid in learning_ids:
                if mid not in seen_mem_ids:
                    seen_mem_ids.add(mid)
                    cited_mem_ids.append(mid)
        elif state == "resolved":
            resolved_findings.append(finding_row)

    blocking_violations: list[dict[str, Any]] = []
    if cited_mem_ids:
        mem_keys = [dm.memory_key(repo, mid) for mid in cited_mem_ids]
        mem_rows = store.rget_json_many(mem_keys)
        for mid, mem in zip(cited_mem_ids, mem_rows):
            if not isinstance(mem, dict):
                continue
            status = str(mem.get("status") or "active").strip().lower()
            if mem.get("blocking") is True and status == "active":
                blocking_violations.append({
                    "id": str(mem.get("id") or mid),
                    "text": str(mem.get("text") or f"Blocking rule {mid}").strip(),
                })

    return open_findings, resolved_findings, blocking_violations


_SAFETY_REASON_LIMIT = 5


def _safety_label(path: str, flags: list[str]) -> str:
    """Short reason a changed file trips the safety policy."""
    lowered = path.lower()
    if decider.FLAG_SECRET in flags:
        return "added line looks like a secret or credential"
    if decider.FLAG_SHELL_PIPE in flags:
        return "added line pipes a download into a shell"
    if ".github/workflows/" in lowered or ".github/actions/" in lowered:
        return "CI workflow"
    if "dockerfile" in lowered:
        return "container build"
    if lowered.endswith(("codeowners",)):
        return "code ownership rules"
    if lowered.endswith((".pem", ".key", ".p12", ".pfx")) or "id_rsa" in lowered:
        return "key material"
    if re.search(r"(^|/)\.env", lowered):
        return "environment file"
    return "auth / secrets / crypto-related path"


def _safety_reasons(pr_title: str, files: list[dict[str, Any]]) -> list[str]:
    """List the files/patterns that make a PR safety-sensitive (for the readiness comment)."""
    if not files:
        return []
    facts = decider.extract_facts(pr_title, files)
    reasons: list[str] = []
    for f in facts.get("files", []):
        path = str(f.get("path") or "")
        flags = [str(x) for x in (f.get("flags") or [])]
        flagged = any(fl in flags for fl in decider.SAFETY_FLAGS)
        if flagged or decider._kind(path) == "sensitive":
            # Paths are attacker-controlled: strip anything that could break the code span or inject links/newlines.
            safe_path = re.sub(r"[`\[\]()<>\r\n]", "", path)[:120]
            reasons.append(f"`{safe_path}` ({_safety_label(path, flags)})")
    if len(reasons) > _SAFETY_REASON_LIMIT:
        extra = len(reasons) - _SAFETY_REASON_LIMIT
        reasons = reasons[:_SAFETY_REASON_LIMIT] + [f"and {extra} more"]
    return reasons


def _analyze_diff_files(
    pr_title: str,
    files: list[dict[str, Any]],
) -> tuple[bool, bool]:
    """Return ``(safety_flagged, source_changed_without_tests)`` from PR files."""
    if not files:
        return False, False
    facts = decider.extract_facts(pr_title, files)
    decision = decider.decide(facts)
    safety_flagged = decision.get("reason_code") == "SAFETY_FLAGGED"

    has_source = False
    has_test = False
    tests_unknown = False
    for item in files:
        if not isinstance(item, dict):
            continue
        path = str(item.get("filename") or item.get("path") or "").strip()
        if not path:
            continue
        kind = decider._kind(path)
        ext = decider._ext(path)
        if kind == "test":
            has_test = True
        elif kind in ("source", "ui") or (kind == "other" and ext in _INLINE_TEST_EXTS) or (
            kind == "sensitive" and ext in _CODE_EXTS | _INLINE_TEST_EXTS
        ):
            has_source = True
            # Many languages keep tests in the same file as the code (Rust
            # `#[cfg(test)] mod tests`, Zig `test "..."`, D `unittest`, Python
            # doctests). A path check alone calls those PRs "untested".
            patch = item.get("patch")
            if isinstance(patch, str) and patch:
                if _patch_touches_inline_tests(patch):
                    has_test = True
            elif ext in _INLINE_TEST_EXTS:
                # GitHub omits ``patch`` for large diffs; we cannot tell, so do
                # not assert that tests are missing.
                tests_unknown = True
    return safety_flagged, (has_source and not has_test and not tests_unknown)


# Languages whose tests conventionally live inline in the source file.
_INLINE_TEST_EXTS = frozenset({".rs", ".zig", ".d"})
_RUST_TEST_ATTR_RE = re.compile(
    r"^\s*#\[\s*(?:test|tokio::test|async_std::test|rstest|test_case|proptest|quickcheck)\b"
)
_RUST_FN_RE = re.compile(r"^\s*(?:(?:pub(?:\([^)]*\))?|async|unsafe|const)\s+)*fn\s")
_DOCTEST_RE = re.compile(r"^(\s*)>>>\s")
# Markers of test code inside a source file, matched against changed lines and
# hunk headers (git puts the enclosing scope, e.g. ``mod tests {``, after ``@@``).
_TEST_BLOCK_RE = re.compile(
    r"\bmod\s+tests?\b"
    r"|\bproptest!\s*\{"
    r"|^\s*test\s+\"[^\"]*\"\s*\{"  # Zig
    r"|^\s*unittest\s*\{"  # D
)
_CFG_TEST_RE = re.compile(r"#\[\s*cfg\(\s*test\s*\)\s*\]")
# Ignore braces in ordinary string/character literals and line comments.
_NON_BRACE_CODE_RE = re.compile(r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])'|//.*''')


def _diff_side_touches_inline_tests(lines: list[str], change: str) -> bool:
    in_hunk = False
    depth = 0
    pending_attr = pending_body = False
    doctest_indent = None
    for line in lines:
        if line.startswith("@@"):
            scope = line.split("@@", 2)[-1].strip()
            in_hunk = True
            depth = int(bool(_TEST_BLOCK_RE.search(scope) and "{" in scope and "}" not in scope))
            pending_attr = pending_body = False
            doctest_indent = None
            continue
        if not in_hunk or line[:1] not in (" ", change):
            continue
        code = line[1:]
        stripped = code.strip()
        prompt = _DOCTEST_RE.match(code)
        attr = _RUST_TEST_ATTR_RE.match(code)
        block = _TEST_BLOCK_RE.search(code)
        if prompt:
            doctest_indent = len(prompt[1])
        elif doctest_indent is not None and (
            not stripped or len(code) - len(code.lstrip()) < doctest_indent
            or stripped.startswith(('"""', "'''"))
        ):
            doctest_indent = None
        if line[0] == change and (
            depth or doctest_indent is not None or attr or block or _CFG_TEST_RE.search(code)
        ):
            return True
        if doctest_indent is not None and stripped.endswith(('"""', "'''")):
            doctest_indent = None

        if attr:
            pending_attr = True
        elif pending_attr and stripped and not stripped.startswith(("#[", "//")):
            pending_body = bool(_RUST_FN_RE.match(code))
            pending_attr = False
            if pending_body and line[0] == change:
                return True
        if block:
            pending_body = True
        if depth or pending_body:
            braces = _NON_BRACE_CODE_RE.sub("", code)
            if pending_body and "{" in braces:
                pending_body = False
                if line[0] == change:
                    return True
            elif pending_body and braces.rstrip().endswith(";"):
                pending_body = False
            depth = max(0, depth + braces.count("{") - braces.count("}"))
    return False


def _patch_touches_inline_tests(patch: str) -> bool:
    """Check old and new hunk lines independently so scopes cannot cross sides."""
    lines = patch.splitlines()
    return any(_diff_side_touches_inline_tests(lines, change) for change in ("+", "-"))


def _has_next_link(resp: Any) -> bool | None:
    """Return True if ``Link`` has ``rel="next"``, False if ``Link`` lacks it, else None."""
    headers = getattr(resp, "headers", None)
    if not headers:
        return None
    link = headers.get("link") or headers.get("Link") or ""
    if not isinstance(link, str) or not link.strip():
        return None
    return bool(_NEXT_LINK_RE.search(link))


async def _gh_get_json(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    *,
    params: dict[str, Any] | None = None,
) -> Any | None:
    """Best-effort GET returning decoded JSON on HTTP 200, else None."""
    try:
        resp = await client.get(url, headers=headers, params=params)
        if resp.status_code != 200:
            log.debug("merge.signals: GET %s returned HTTP %s", url, resp.status_code)
            return None
        return resp.json()
    except Exception as exc:
        log.warning("merge.signals: GET %s failed (%s)", url, type(exc).__name__)
        return None


async def _gh_get_paginated_list(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    *,
    max_pages: int = _MAX_SIGNAL_PAGES,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Fetch a paginated GitHub JSON array endpoint.

    Returns ``(items, complete, any_page_ok)``. ``complete`` is False if any
    page fails or the page cap is reached before exhausting results.
    """
    items: list[dict[str, Any]] = []
    any_ok = False
    for page in range(1, max(1, int(max_pages)) + 1):
        try:
            resp = await client.get(
                url, headers=headers, params={"per_page": 100, "page": page}
            )
        except Exception as exc:
            log.warning("merge.signals: GET %s page %d failed (%s)", url, page, type(exc).__name__)
            return items, False, any_ok
        if resp.status_code != 200:
            log.debug("merge.signals: GET %s page %d returned HTTP %s", url, page, resp.status_code)
            return items, False, any_ok
        try:
            batch = resp.json()
        except Exception as exc:
            log.warning("merge.signals: GET %s page %d invalid JSON (%s)", url, page, type(exc).__name__)
            return items, False, any_ok
        if not isinstance(batch, list):
            return items, False, any_ok
        any_ok = True
        items.extend(row for row in batch if isinstance(row, dict))
        has_next = _has_next_link(resp)
        if has_next is False:
            return items, True, any_ok
        if has_next is None and len(batch) < 100:
            return items, True, any_ok
        if page == max_pages:
            log.warning("merge.signals: pagination cap (%d) reached for %s", max_pages, url)
            return items, False, any_ok
    return items, False, any_ok


async def _gh_get_paginated_dict_list(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    *,
    list_key: str,
    max_pages: int = _MAX_SIGNAL_PAGES,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch a paginated GitHub object endpoint whose items live under ``list_key``.

    Returns ``(items, complete)``. ``complete`` is False if any page fails or
    the page cap is reached before exhausting results.
    """
    items: list[dict[str, Any]] = []
    for page in range(1, max(1, int(max_pages)) + 1):
        try:
            resp = await client.get(
                url, headers=headers, params={"per_page": 100, "page": page}
            )
        except Exception as exc:
            log.warning("merge.signals: GET %s page %d failed (%s)", url, page, type(exc).__name__)
            return items, False
        if resp.status_code != 200:
            log.debug("merge.signals: GET %s page %d returned HTTP %s", url, page, resp.status_code)
            return items, False
        try:
            data = resp.json()
        except Exception as exc:
            log.warning("merge.signals: GET %s page %d invalid JSON (%s)", url, page, type(exc).__name__)
            return items, False
        if not isinstance(data, dict) or not isinstance(data.get(list_key), list):
            return items, False
        batch = data[list_key]
        items.extend(row for row in batch if isinstance(row, dict))
        has_next = _has_next_link(resp)
        total_count = _safe_int(data.get("total_count"), -1)
        if has_next is False:
            return items, True
        if has_next is None:
            if total_count >= 0:
                if len(items) >= total_count or not batch:
                    return items, True
            elif len(batch) < 100:
                return items, True
        if page == max_pages:
            log.warning("merge.signals: pagination cap (%d) reached for %s", max_pages, url)
            return items, False
    return items, False


# ---------------------------------------------------------------------------
# Public collector
# ---------------------------------------------------------------------------


async def collect_signals(
    repo: str,
    pr_number: int,
    *,
    github_token: str | None = None,
    pr_data: dict[str, Any] | None = None,
    diff_files: list[dict[str, Any]] | None = None,
    agent_config: dict[str, Any] | None = None,
    custom_check_failures: list[dict[str, Any]] | None = None,
    client: httpx.AsyncClient | None = None,
) -> tuple[str, MergeSignals]:
    """Collect deterministic merge-readiness signals for ``repo`` #``pr_number``.

    Returns ``(head_sha, MergeSignals)``. Optional GitHub endpoints degrade
    gracefully on HTTP/network errors while recording ``incomplete_signals``
    and ``head_verified`` so required gates cannot pass on partial data.
    """
    if not dm.valid_repo(repo):
        raise ValueError("invalid repository name")
    pr_num = int(pr_number)
    if pr_num <= 0:
        raise ValueError("invalid pull request number")

    if github_token is None:
        token, _auth_kind = await github_app.token_for_repo(repo)
    else:
        token = github_token

    activity = events.pr_activity(repo, pr_num, limit=dm.ACTIVITY_CAP)
    pr: dict[str, Any] = dict(pr_data) if isinstance(pr_data, dict) else {}
    files: list[dict[str, Any]] | None = list(diff_files) if diff_files is not None else None

    check_runs: list[dict[str, Any]] = []
    commit_statuses: list[dict[str, Any]] = []
    reviews: list[dict[str, Any]] | None = None
    behind_by = 0
    incomplete_signals: list[str] = []

    def _mark_incomplete(name: str) -> None:
        if name not in incomplete_signals:
            incomplete_signals.append(name)

    own_client = client is None
    if token:
        headers = _gh_headers(token)
        http = client or gh_http.client(timeout=20.0)
        try:
            if not pr:
                fetched_pr = await _gh_get_json(
                    http, f"{GITHUB_API}/repos/{repo}/pulls/{pr_num}", headers
                )
                if isinstance(fetched_pr, dict):
                    pr = fetched_pr
                else:
                    _mark_incomplete("pr_metadata")

            head_obj = pr.get("head") if isinstance(pr.get("head"), dict) else {}
            base_obj = pr.get("base") if isinstance(pr.get("base"), dict) else {}
            head_sha_tmp = str(head_obj.get("sha") or "").strip()
            base_ref_tmp = str(base_obj.get("ref") or "").strip()

            if head_sha_tmp:
                q_sha = urllib.parse.quote(head_sha_tmp, safe="")
                check_runs, runs_complete = await _gh_get_paginated_dict_list(
                    http,
                    f"{GITHUB_API}/repos/{repo}/commits/{q_sha}/check-runs",
                    headers,
                    list_key="check_runs",
                )
                if not runs_complete:
                    _mark_incomplete("check_runs")

                commit_statuses, statuses_complete = await _gh_get_paginated_dict_list(
                    http,
                    f"{GITHUB_API}/repos/{repo}/commits/{q_sha}/status",
                    headers,
                    list_key="statuses",
                )
                if not statuses_complete:
                    _mark_incomplete("commit_statuses")

                if base_ref_tmp:
                    q_base = urllib.parse.quote(base_ref_tmp, safe="")
                    compare_data = await _gh_get_json(
                        http,
                        f"{GITHUB_API}/repos/{repo}/compare/{q_base}...{q_sha}",
                        headers,
                    )
                    if isinstance(compare_data, dict):
                        behind_by = max(0, _safe_int(compare_data.get("behind_by"), 0))
            else:
                _mark_incomplete("pr_metadata")
                _mark_incomplete("check_runs")
                _mark_incomplete("commit_statuses")

            reviews_data, reviews_complete, reviews_any_ok = await _gh_get_paginated_list(
                http,
                f"{GITHUB_API}/repos/{repo}/pulls/{pr_num}/reviews",
                headers,
            )
            if reviews_any_ok:
                reviews = reviews_data
            if not reviews_complete:
                _mark_incomplete("reviews")

            if files is None:
                files_data, files_complete, files_any_ok = await _gh_get_paginated_list(
                    http,
                    f"{GITHUB_API}/repos/{repo}/pulls/{pr_num}/files",
                    headers,
                )
                if files_any_ok:
                    files = files_data
                if not files_complete:
                    _mark_incomplete("files")
        finally:
            if own_client:
                await http.aclose()
    else:
        _mark_incomplete("check_runs")
        _mark_incomplete("commit_statuses")
        _mark_incomplete("reviews")
        if files is None:
            _mark_incomplete("files")

    head_obj = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    base_obj = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    user_obj = pr.get("user") if isinstance(pr.get("user"), dict) else {}

    # Never substitute an activity or review commit SHA for the verified PR head.
    head_sha = str(head_obj.get("sha") or "").strip()
    head_verified = bool(head_sha)
    if not head_verified:
        _mark_incomplete("pr_metadata")
    base_ref = str(base_obj.get("ref") or "")
    head_ref = str(head_obj.get("ref") or "")
    pr_title = str(pr.get("title") or "")
    pr_url = str(pr.get("html_url") or f"https://github.com/{repo}/pull/{pr_num}")
    pr_author = str(user_obj.get("login") or "")
    pr_state = ("merged" if pr.get("merged") else str(pr.get("state") or "")) if pr else ""

    mergeable_state = str(pr.get("mergeable_state") or "").strip().lower()
    has_conflicts = (pr.get("mergeable") is False) or (mergeable_state == "dirty")
    if behind_by == 0 and mergeable_state == "behind":
        behind_by = 1

    if pr:
        body_text = str(pr.get("body") or "").strip()
        weak_description = len(body_text) < 20
    else:
        weak_description = False

    failing_checks, pending_checks = _classify_checks(check_runs, commit_statuses)
    passed_checks = _count_passed_checks(check_runs, commit_statuses)

    if reviews is not None:
        approvals, changes_requested, head_approvals = _tally_reviews(reviews, head_sha=head_sha)
    else:
        approvals, changes_requested, head_approvals = _reviews_from_activity(
            activity, head_sha=head_sha
        )

    unresolved_threads, resolved_threads = _threads_from_activity(activity)

    open_findings, resolved_findings, blocking_memory_violations = (
        _load_findings_and_blocking_memories(repo, pr_num)
    )

    safety_flagged, source_changed_without_tests = _analyze_diff_files(
        pr_title, files or []
    )
    # Fallback to stored triage evaluation if files weren't available.
    if not safety_flagged and not files and head_sha:
        eval_rec = store.eval_get(store.eval_id(repo, pr_num, head_sha))
        if isinstance(eval_rec, dict):
            dec = eval_rec.get("decision") if isinstance(eval_rec.get("decision"), dict) else {}
            if dec.get("reason_code") == "SAFETY_FLAGGED":
                safety_flagged = True

    safety_reasons = _safety_reasons(pr_title, files or []) if safety_flagged else []

    # Safety-sensitive changes require a human approval matching the current head revision.
    safety_human_approved = bool(
        safety_flagged and head_sha and head_approvals > 0 and changes_requested == 0
    )

    custom_failures: list[dict[str, Any]] = []
    if custom_check_failures is not None:
        for row in custom_check_failures:
            if isinstance(row, dict):
                custom_failures.append({
                    "name": str(row.get("name") or "Custom check"),
                    "mode": "error" if str(row.get("mode") or "").lower() == "error" else "warning",
                    "detail": str(row.get("detail") or ""),
                })
    else:
        stored_checks = store.rget_json(dm.custom_checks_key(repo, pr_num))
        if isinstance(stored_checks, dict):
            stored_sha = str(stored_checks.get("head_sha") or "").strip().lower()
            if not head_sha or not stored_sha or stored_sha == head_sha.lower():
                for row in stored_checks.get("checks") or []:
                    if isinstance(row, dict) and row.get("passed") is False:
                        custom_failures.append({
                            "name": str(row.get("name") or "Custom check"),
                            "mode": "error" if str(row.get("mode") or "").lower() == "error" else "warning",
                            "detail": str(row.get("detail") or ""),
                        })
    _ = agent_config

    manifest_files = None
    if files is not None and "files" not in incomplete_signals:
        paths = [row.get("filename") for row in files]
        if (all(isinstance(path, str) and path.strip() for path in paths)
                and len(set(paths)) == len(paths) == pr.get("changed_files", len(paths))):
            manifest_files = paths
        else:
            _mark_incomplete("files")

    signals = MergeSignals(
        manifest_files=manifest_files,
        base_sha=str(base_obj.get("sha") or ""),
        has_conflicts=has_conflicts,
        failing_checks=failing_checks,
        pending_checks=pending_checks,
        passed_checks=passed_checks,
        head_approvals=head_approvals,
        open_findings=open_findings,
        resolved_findings=resolved_findings,
        unresolved_threads=unresolved_threads,
        resolved_threads=resolved_threads,
        approvals=approvals,
        changes_requested=changes_requested,
        safety_flagged=safety_flagged,
        safety_human_approved=safety_human_approved,
        safety_reasons=safety_reasons,
        source_changed_without_tests=source_changed_without_tests,
        behind_by=behind_by,
        weak_description=weak_description,
        blocking_memory_violations=blocking_memory_violations,
        custom_check_failures=custom_failures,
        pr_title=pr_title,
        pr_url=pr_url,
        pr_author=pr_author,
        pr_state=pr_state,
        base_ref=base_ref,
        head_ref=head_ref,
        head_verified=head_verified,
        incomplete_signals=incomplete_signals,
    )
    return head_sha, signals
