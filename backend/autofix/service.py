"""AI Coding Agent Fix engine ("Fix-It-For-Me").

Generates verified code fixes for PR review findings (or explicit user fix
instructions) and delivers them safely via:
- ``preview`` / ``suggest``: returns a verified unified diff without mutating GitHub
- ``stacked``: creates a fix branch + atomic commit + stacked PR targeting the PR head branch
- ``push``: creates an atomic commit directly on the PR head branch (same-repo PRs only)

Safety invariants:
- Never mutates fork PRs (``head.repo.full_name != repo`` is rejected for push/stacked).
- Never modifies ``.github/workflows/`` or path-traversal targets.
- LLM edits use exact ``old_text`` -> ``new_text`` replacements verified against
  the live file at ``head_sha`` so unrelated code is never corrupted.
"""
from __future__ import annotations

import base64
import contextlib
import difflib
import html
import logging
import re
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

import httpx

try:  # cwd=backend
    import gh_http
    import llm_router
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import gh_http  # type: ignore[no-redef]
    from backend import llm_router  # type: ignore[no-redef]


try:  # cwd=backend
    import datamodel as dm
    import github_app
    import store
    from memory import service as memory_service
    from redaction import redact_text
    from review.pipeline import extract_json, strip_code_fences
    from workflow.repair import RepairLoop, RepairOutcome
    from sandboxes.providers_review import (
        llm_key_for,
    )
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import datamodel as dm  # type: ignore[no-redef]
    from backend import github_app  # type: ignore[no-redef]
    from backend import store  # type: ignore[no-redef]
    from backend.memory import service as memory_service  # type: ignore[no-redef]
    from backend.redaction import redact_text  # type: ignore[no-redef]
    from backend.review.pipeline import extract_json, strip_code_fences  # type: ignore[no-redef]
    from backend.workflow.repair import RepairLoop, RepairOutcome  # type: ignore[no-redef]
    from backend.sandboxes.providers_review import (  # type: ignore[no-redef]
        llm_key_for,
    )

log = logging.getLogger("pr-agent.autofix")

GITHUB_API = "https://api.github.com"

_MAX_FILE_BYTES = 200_000
_MAX_FILES_PER_FIX = 8
#: Generate -> verify -> retry attempts per file for LLM-authored edits (the
#: default RepairLoop bound). Two is enough to act on verifier objections without
#: turning one fix into a long loop on a free-tier model.
_MAX_FIX_ITERATIONS = 2

_FIX_SYSTEM_PROMPT = (
    "You are PR Agent's AI Coding Agent. Given a source file and one or more review findings "
    "(or a fix instruction), produce minimal, exact, surgical code edits that resolve the issue "
    "without breaking surrounding logic or style.\n"
    "Respond ONLY with a valid JSON object of the form:\n"
    '{"summary": "short 1-sentence explanation of the fix", '
    '"edits": [{"old_text": "exact verbatim snippet from the file", "new_text": "replacement snippet"}]}\n'
    "Rules:\n"
    "- Every `old_text` MUST match the provided file verbatim (including indentation).\n"
    "- Keep edits minimal and localized to the finding(s).\n"
    "- Do not add unrelated refactors, comments, or formatting churn.\n"
    "- If no safe fix can be made, return {\"summary\": \"...\", \"edits\": []}."
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _gh_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _is_safe_repo_path(path: str) -> bool:
    raw = str(path or "").strip()
    if not raw or "\x00" in raw or any(ord(ch) < 32 for ch in raw):
        return False
    norm = raw.replace("\\", "/").lstrip("/")
    if not norm or norm.startswith("/") or ".." in norm.split("/"):
        return False
    low = norm.lower()
    if low == ".git" or low.startswith(".git/"):
        return False
    if low.startswith((".github/workflows/", ".github/actions/")):
        return False
    return True


def _contains_redacted_marker(value: Any) -> bool:
    """True when ``value`` carries a redaction placeholder (``[REDACTED``).

    Such text must never be committed: it means a secret was redacted on the
    way to the model and the placeholder leaked back as committable code.
    """
    return isinstance(value, str) and "[REDACTED" in value


def apply_line_suggestion(
    content: str,
    start_line: int,
    end_line: int,
    suggestion_patch: str,
) -> str | None:
    """Replace 1-indexed inclusive ``start_line..end_line`` in ``content`` with
    the cleaned ``suggestion_patch``. Returns updated content or ``None`` if out of bounds."""
    cleaned = strip_code_fences(suggestion_patch)
    if cleaned is None or _contains_redacted_marker(cleaned):
        return None
    # Guard against unified-diff-formatted patches (starting with @@ / --- / +++)
    first_line = cleaned.splitlines()[0] if cleaned.splitlines() else ""
    if first_line.startswith(("@@", "--- ", "+++ ", "diff --git ")):
        return None
    lines = content.splitlines(keepends=True)
    n = len(lines)
    if start_line < 1 or end_line < start_line or end_line > n:
        return None
    # Detect dominant line ending
    eol = "\r\n" if "\r\n" in content else "\n"
    replacement_lines = [ln + eol for ln in cleaned.split("\n")]
    # Preserve lack of trailing newline if original file lacked one at end_line
    if end_line == n and not lines[-1].endswith(("\n", "\r\n")) and replacement_lines:
        replacement_lines[-1] = replacement_lines[-1].rstrip("\r\n")
    updated = "".join(lines[: start_line - 1] + replacement_lines + lines[end_line:])
    return updated if updated != content else None


def apply_text_edits(content: str, edits: list[dict[str, Any]]) -> tuple[str, int]:
    """Apply exact ``old_text`` -> ``new_text`` replacements sequentially.
    Skips ambiguous (non-unique) or missing ``old_text`` anchors to avoid corrupting files.
    Returns ``(updated_content, applied_count)``."""
    updated = content
    applied = 0
    for edit in edits or []:
        if not isinstance(edit, dict):
            continue
        old_text = edit.get("old_text")
        new_text = edit.get("new_text")
        if not isinstance(old_text, str) or not isinstance(new_text, str) or not old_text:
            continue
        if _contains_redacted_marker(old_text) or _contains_redacted_marker(new_text):
            log.warning("autofix: skipping generated edit containing a redacted placeholder")
            continue
        count = updated.count(old_text)
        if count != 1:
            continue
        if old_text == new_text:
            continue
        updated = updated.replace(old_text, new_text, 1)
        applied += 1
    return updated, applied


def _norm_code_span(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _unified_diff(path: str, old: str, new: str) -> str:
    records = difflib.unified_diff(
        old.splitlines(keepends=True),
        new.splitlines(keepends=True),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        n=3,
    )
    out: list[str] = []
    for record in records:
        if record.endswith("\n"):
            out.append(record)
            continue
        # A record without a line terminator would otherwise concatenate with
        # the next record. Terminate it and mark the missing final newline so
        # the preview remains a valid patch.
        out.append(record + "\n")
        out.append("\\ No newline at end of file\n")
    return "".join(out)


# ---------------------------------------------------------------------------
# Fix Run persistence
# ---------------------------------------------------------------------------


def list_fix_runs(repo: str, pr_number: int) -> list[dict[str, Any]]:
    prefix = dm.fix_run_prefix(repo, pr_number)
    keys = store.rkeys(f"{prefix}*")
    if not keys:
        return []
    runs = [r for r in store.rget_json_many(keys) if isinstance(r, dict) and r.get("id")]
    runs.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")), reverse=True)
    return runs


def get_fix_run(repo: str, pr_number: int, run_id: str) -> dict[str, Any] | None:
    try:
        key = dm.fix_run_key(repo, pr_number, run_id)
    except ValueError:
        return None
    raw = store.rget_json(key)
    return raw if isinstance(raw, dict) else None


def _save_fix_run(run: dm.FixRun) -> dict[str, Any]:
    data = run.model_dump()
    store.rset_json(
        dm.fix_run_key(run.repo, run.pr_number, run.id),
        data,
        ex=dm.FIX_RUN_TTL_S,
    )
    return data


def _load_open_findings(repo: str, pr_number: int) -> list[tuple[str, dict[str, Any]]]:
    prefix = f"finding:{repo.lower()}:{int(pr_number)}:"
    keys = store.rkeys(f"{prefix}*")
    if not keys:
        return []
    out: list[tuple[str, dict[str, Any]]] = []
    for key, raw in zip(keys, store.rget_json_many(keys)):
        if not isinstance(raw, dict):
            continue
        if raw.get("state", "open") != "open":
            continue
        fp = str(raw.get("fingerprint") or key[len(prefix):]).strip()
        if fp:
            out.append((fp, dict(raw)))
    return out


# ---------------------------------------------------------------------------
# LLM Coding Agent edit generation
# ---------------------------------------------------------------------------


def _numbered_context(
    file_content: str,
    findings: list[dict[str, Any]],
    *,
    head_lines: int = 80,
    radius: int = 30,
) -> str:
    """Return line-numbered file excerpts covering the head of the file and a
    window around every finding, with explicit omission markers."""
    lines = file_content.splitlines()
    if not lines:
        return ""
    ranges: list[tuple[int, int]] = [(1, min(len(lines), head_lines))]
    for finding in findings:
        start = int(finding.get("start_line") or 0)
        if start < 1:
            continue
        end = int(finding.get("end_line") or start)
        ranges.append((max(1, start - radius), min(len(lines), max(start, end) + radius)))
    ranges.sort()
    merged: list[tuple[int, int]] = []
    for start, end in ranges:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    out: list[str] = []
    previous = 0
    for start, end in merged:
        if start > previous + 1:
            out.append(f"... {start - previous - 1} line(s) omitted ...")
        for line_no in range(start, end + 1):
            out.append(f"{line_no}: {lines[line_no - 1]}")
        previous = end
    if previous < len(lines):
        out.append(f"... {len(lines) - previous} line(s) omitted ...")
    return "\n".join(out)


def _omit_redacted_lines(numbered: str) -> str:
    """Replace lines carrying a ``[REDACTED`` placeholder with an omission note.

    The line-number prefix (``"<n>: "``) is preserved so line references stay
    usable, but the placeholder itself is removed so the model cannot copy it
    back as ``old_text``/``new_text``.
    """
    out: list[str] = []
    for line in numbered.splitlines():
        if "[REDACTED" not in line:
            out.append(line)
            continue
        head, sep, _ = line.partition(": ")
        if sep and head.isdigit():
            out.append(f"{head}: [redacted line omitted]")
        else:
            out.append("[redacted line omitted]")
    return "\n".join(out)


async def _generate_llm_edits(
    repo: str,
    pr_number: int,
    file_path: str,
    file_content: str,
    findings: list[dict[str, Any]],
    instruction: str,
    memories: list[dict[str, Any]],
    *,
    objections: list[str] | None = None,
    client: httpx.AsyncClient | None = None,
    route_out: list[str] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    chain = llm_router.route_chain()
    if not any(llm_key_for(r.provider)[0] for r in chain):
        _, llm_key_env = llm_key_for(chain[0].provider)
        return [], f"{llm_key_env} not configured for AI fix generation"

    # Add line numbers for reference while telling model old_text must be raw verbatim code.
    # Include windows around every finding so high-line findings still get context.
    # Redact each part individually BEFORE joining (never re-redact the whole
    # prompt): redacted file lines are then omitted outright and suggestion
    # blocks carrying a placeholder are dropped, so the model cannot copy
    # ``[REDACTED]`` back into committable old_text/new_text anchors.
    numbered = _omit_redacted_lines(
        redact_text(_numbered_context(file_content, findings, head_lines=600 if not findings else 80))
    )
    finding_lines: list[str] = []
    for f in findings:
        patch_block = ""
        if f.get("suggestion_patch"):
            patch_text = redact_text(str(f.get("suggestion_patch")))
            patch_block = (
                "\n  Suggested patch:\n[suggestion omitted: contained secrets]"
                if _contains_redacted_marker(patch_text)
                else f"\n  Suggested patch:\n{patch_text}"
            )
        finding_lines.append(
            f"- [{f.get('severity', 'major')}/{f.get('category', 'bug')}] "
            f"lines {f.get('start_line')}-{f.get('end_line')}: {redact_text(str(f.get('title') or ''))}\n"
            f"  Detail: {redact_text(str(f.get('body', '') or ''))}"
            + patch_block
        )
    mem_lines = [f"- {redact_text(str(m.get('text', '') or ''))}" for m in memories[:6]]

    parts = [
        redact_text(f"Repository: {repo} (PR #{pr_number})"),
        redact_text(f"File: {file_path}"),
    ]
    if finding_lines:
        parts.append("Findings to fix:\n" + llm_router.untrusted_block("findings", "\n".join(finding_lines)))
    if instruction.strip():
        parts.append(f"Additional fix instruction:\n{redact_text(instruction.strip())}")
    if mem_lines:
        parts.append("Repository conventions to respect:\n" + "\n".join(mem_lines))
    if objections:
        parts.append(
            "An independent verifier rejected the previous attempt for this file. "
            "Address every objection or return {\"summary\": \"...\", \"edits\": []} if no safe fix exists:\n"
            + llm_router.untrusted_block(
                "verifier-objections",
                "\n".join(f"- {redact_text(str(item))[:400]}" for item in objections[:6]),
            )
        )
    parts.append(
        "Current file content (with line numbers for reference only; omit line numbers in old_text/new_text). "
        "Decode &lt; and &gt; to < and >, then &amp; to &, exactly once to recover the literal source "
        "for old_text. Preserve whitespace and return unescaped source in both fields:\n"
        + llm_router.untrusted_block("file-content", f"```\n{html.escape(numbered, quote=False)}\n```")
    )

    messages = [
        {"role": "system", "content": llm_router.with_untrusted_policy(_FIX_SYSTEM_PROMPT)},
        # Each part was redacted individually above (secrets in file content,
        # finding bodies, instruction and memories); the router's own
        # redaction pass is idempotent on already-redacted text.
        {"role": "user", "content": "\n\n".join(parts)},
    ]
    try:
        result = await llm_router.chat_completion(
            messages, repo=repo, pr_number=pr_number, json_mode=True, client=client,
            timeout_s=85.0, routes=chain,
        )
    except llm_router.LLMRouteError as exc:
        return [], f"LLM fix generation failed (HTTP {exc.status_code})" if exc.status_code else (
            f"LLM fix generation failed ({(exc.attempts[-1].get('outcome') if exc.attempts else 'unavailable')})"
        )
    except Exception as exc:
        return [], f"LLM fix generation failed ({type(exc).__name__})"
    if route_out is not None and result.provider and result.model:
        route_out.append(f"{result.provider}:{result.model}")
    raw = result.content

    parsed = extract_json(raw)
    if not isinstance(parsed, dict):
        return [], "LLM returned non-JSON fix output"
    edits = parsed.get("edits") if isinstance(parsed.get("edits"), list) else []
    summary = str(parsed.get("summary") or "").strip()
    return edits, summary


async def _llm_fix_with_verification(
    *,
    repo: str,
    pr_num: int,
    file_path: str,
    original: str,
    base_content: str,
    findings: list[dict[str, Any]],
    instruction: str,
    memories: list[dict[str, Any]],
    verifications: list[dict[str, Any]],
    client: httpx.AsyncClient,
) -> tuple[str, bool, list[str], list[str]]:
    """Generate LLM edits, verify them independently, and retry on objections.

    Returns ``(content, applied, summaries, errors)``. Verification never decides
    whether a finding is resolved -- findings stay open until a later review
    confirms the fix -- it decides whether the produced change is reported as
    verified, and supplies objections for one bounded retry.
    """
    try:  # local import keeps the fix engine importable without the verifier
        from .verify import verify_fix, verification_enabled
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.autofix.verify import verify_fix, verification_enabled  # type: ignore[no-redef]

    loop = RepairLoop(max_iterations=_MAX_FIX_ITERATIONS)
    loop.start(file_path)
    content = base_content
    summaries: list[str] = []
    errors: list[str] = []
    objections: list[str] = []
    applied = False
    verifier_on = verification_enabled()

    for attempt in range(1, _MAX_FIX_ITERATIONS + 1):
        gen_routes: list[str] = []
        edits, llm_summary = await _generate_llm_edits(
            repo,
            pr_num,
            file_path,
            content,
            findings,
            instruction,
            memories,
            objections=objections,
            client=client,
            route_out=gen_routes,
        )
        if not edits:
            if llm_summary:
                errors.append(f"{file_path}: {llm_summary}")
            break
        patched, count = apply_text_edits(content, edits)
        if count <= 0 or patched == content:
            errors.append(f"Generated edits for {file_path} did not match verbatim file content")
            break
        content = patched
        applied = True
        if llm_summary:
            summaries.append(llm_summary)

        if not verifier_on:
            verifications.append({
                "file": file_path,
                "verdict": "unverified",
                "confidence": 0.0,
                "objections": ["independent verification disabled (REVIEW_FIX_VERIFICATION=0)"],
                "attempts": attempt,
                "available": False,
            })
            return content, applied, summaries, errors

        verdict = await verify_fix(
            repo=repo,
            pr_number=pr_num,
            file_path=file_path,
            findings=findings,
            original=original,
            proposed=content,
            instruction=instruction,
            generator_route=gen_routes[-1] if gen_routes else None,
            client=client,
        )
        verifications.append({
            "file": file_path,
            "verdict": verdict.verdict,
            "confidence": verdict.confidence,
            "objections": list(verdict.objections),
            "attempts": attempt,
            "available": verdict.available,
            "reason": verdict.reason,
        })
        if verdict.verified:
            return content, applied, summaries, errors

        decision = loop.record(
            RepairOutcome(
                iteration=attempt,
                head_sha=file_path,
                verified=False,
                progress=True,
                ci_state="unavailable",
                # A verifier that could not answer is unknown evidence (None),
                # never a rejection: only a real verdict drives a retry.
                independent_verification=False if verdict.available else None,
                failure_signature=" | ".join(verdict.objections) or verdict.verdict,
                remaining_open=1,
            )
        )
        if decision.action.value != "CONTINUE":
            if not verdict.available:
                errors.append(
                    f"{file_path}: change left unverified ({verdict.reason or 'verifier unavailable'})"
                )
            elif not verdict.objections:
                errors.append(f"{file_path}: fix not independently verified ({verdict.verdict})")
            break
        objections = list(verdict.objections)

    return content, applied, summaries, errors


# ---------------------------------------------------------------------------
# GitHub atomic commit & stacked PR helpers
# ---------------------------------------------------------------------------


def _decode_repo_file(raw: bytes) -> tuple[str | None, str | None]:
    if len(raw) > _MAX_FILE_BYTES:
        return None, "file too large"
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "file is not valid UTF-8"


async def _load_tree_index(
    http: httpx.AsyncClient,
    repo: str,
    commit_sha: str,
    headers: dict[str, str],
) -> dict[str, dict[str, Any]]:
    """Return ``path -> tree entry`` for the reviewed commit, or ``{}`` if
    unavailable. Used to reject symlinks/submodules before generating edits."""
    try:
        c_resp = await http.get(f"{GITHUB_API}/repos/{repo}/git/commits/{commit_sha}", headers=headers)
        if c_resp.status_code != 200:
            return {}
        c_data = c_resp.json() if isinstance(c_resp.json(), dict) else {}
        tree_sha = str((c_data.get("tree") or {}).get("sha") or "")
        if not tree_sha:
            return {}
        t_resp = await http.get(
            f"{GITHUB_API}/repos/{repo}/git/trees/{tree_sha}",
            params={"recursive": "1"},
            headers=headers,
        )
        if t_resp.status_code != 200:
            return {}
        t_data = t_resp.json() if isinstance(t_resp.json(), dict) else {}
        return {
            str(item["path"]): item
            for item in (t_data.get("tree") or [])
            if isinstance(item, dict) and item.get("path")
        }
    except Exception:
        return {}


async def _fetch_blob_text(
    http: httpx.AsyncClient,
    repo: str,
    blob_sha: str,
    headers: dict[str, str],
) -> tuple[str | None, str | None]:
    if not blob_sha:
        return None, "missing blob sha"
    resp = await http.get(f"{GITHUB_API}/repos/{repo}/git/blobs/{blob_sha}", headers=headers)
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code}"
    data = resp.json() if isinstance(resp.json(), dict) else {}
    if data.get("encoding") != "base64":
        return None, "not base64"
    raw = base64.b64decode(str(data.get("content") or ""), validate=False)
    return _decode_repo_file(raw)


async def _fetch_file_at_ref(
    http: httpx.AsyncClient,
    repo: str,
    path: str,
    ref: str,
    headers: dict[str, str],
) -> tuple[str | None, str | None]:
    resp = await http.get(
        f"{GITHUB_API}/repos/{repo}/contents/{path}",
        params={"ref": ref},
        headers=headers,
    )
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code}"
    data = resp.json() if isinstance(resp.json(), dict) else {}
    if data.get("type") not in (None, "file"):
        return None, "not a regular file"
    if data.get("encoding") != "base64":
        return None, "not base64"
    raw = base64.b64decode(str(data.get("content") or ""), validate=False)
    return _decode_repo_file(raw)


async def _create_atomic_commit(
    http: httpx.AsyncClient,
    repo: str,
    base_commit_sha: str,
    updated_files: dict[str, str],
    message: str,
    headers: dict[str, str],
) -> str:
    """Create an atomic multi-file Git commit on GitHub using the Git Data API."""
    c_resp = await http.get(f"{GITHUB_API}/repos/{repo}/git/commits/{base_commit_sha}", headers=headers)
    if c_resp.status_code != 200:
        raise ValueError(f"Could not read base commit {base_commit_sha[:8]} (HTTP {c_resp.status_code})")
    base_tree_sha = str(((c_resp.json() or {}).get("tree") or {}).get("sha") or "")
    if not base_tree_sha:
        raise ValueError("Base commit has no tree SHA")

    # Preserve executable bits and refuse to turn symlinks/submodules into
    # regular files by learning each path's mode from the base tree.
    file_modes: dict[str, str] = {}
    tree_meta_resp = await http.get(
        f"{GITHUB_API}/repos/{repo}/git/trees/{base_tree_sha}",
        params={"recursive": "1"},
        headers=headers,
    )
    if tree_meta_resp.status_code == 200:
        meta = tree_meta_resp.json() if isinstance(tree_meta_resp.json(), dict) else {}
        for item in meta.get("tree") or []:
            if isinstance(item, dict) and item.get("type") == "blob" and item.get("path"):
                file_modes[str(item["path"])] = str(item.get("mode") or "")

    tree_entries: list[dict[str, Any]] = []
    for path, content in updated_files.items():
        mode = file_modes.get(path, "100644")
        if mode in ("120000", "160000"):
            raise ValueError(f"Refusing to replace symlink or submodule path {path}")
        if mode not in ("100644", "100755"):
            mode = "100644"
        b_resp = await http.post(
            f"{GITHUB_API}/repos/{repo}/git/blobs",
            headers=headers,
            json={"content": content, "encoding": "utf-8"},
        )
        if b_resp.status_code not in (200, 201):
            raise ValueError(f"Failed to create blob for {path} (HTTP {b_resp.status_code})")
        blob_sha = str((b_resp.json() or {}).get("sha") or "")
        tree_entries.append({
            "path": path,
            "mode": mode,
            "type": "blob",
            "sha": blob_sha,
        })

    t_resp = await http.post(
        f"{GITHUB_API}/repos/{repo}/git/trees",
        headers=headers,
        json={"base_tree": base_tree_sha, "tree": tree_entries},
    )
    if t_resp.status_code not in (200, 201):
        raise ValueError(f"Failed to create git tree (HTTP {t_resp.status_code})")
    new_tree_sha = str((t_resp.json() or {}).get("sha") or "")

    nc_resp = await http.post(
        f"{GITHUB_API}/repos/{repo}/git/commits",
        headers=headers,
        json={
            "message": message,
            "tree": new_tree_sha,
            "parents": [base_commit_sha],
        },
    )
    if nc_resp.status_code not in (200, 201):
        raise ValueError(f"Failed to create git commit (HTTP {nc_resp.status_code})")
    new_commit_sha = str((nc_resp.json() or {}).get("sha") or "")
    if not new_commit_sha:
        raise ValueError("GitHub returned empty commit SHA")
    return new_commit_sha


# ---------------------------------------------------------------------------
# Main entrypoint
# ---------------------------------------------------------------------------


async def run_pr_fix(
    repo: str,
    pr_number: int,
    *,
    fingerprints: list[str] | None = None,
    scope: str = "single",
    instruction: str = "",
    mode: dm.FixMode = "preview",
    author: str | None = None,
    token: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Run the AI Coding Agent to fix finding(s) on ``repo`` PR ``pr_number``.

    ``scope`` can be:
    - ``"single"`` (uses ``fingerprints``)
    - ``"all-critical"`` (all open critical findings)
    - ``"all-major"`` (all open critical + major findings)
    - ``"all"`` (all open findings)
    - ``"instruction"`` (custom instruction targeting ``fingerprints`` or PR files)
    """
    dm.wiki_settings_key(repo)  # validates repo
    pr_num = int(pr_number)
    if pr_num <= 0:
        raise ValueError("invalid pr_number")

    run_id = f"fix_{uuid.uuid4().hex[:10]}"
    now_iso = _now_iso()

    if token is None:
        token, _ = await github_app.token_for_repo(repo)
    if not token:
        run = dm.FixRun(
            id=run_id,
            repo=repo,
            pr_number=pr_num,
            mode=mode,
            status="failed",
            target=scope,
            error="No GitHub token configured for this repository.",
            author=author,
            created_at=now_iso,
        )
        return _save_fix_run(run)

    # 1. Select target findings
    open_findings = _load_open_findings(repo, pr_num)
    fp_set = {f.strip().lower() for f in (fingerprints or []) if f and f.strip()}

    selected: list[tuple[str, dict[str, Any]]] = []
    if fp_set:
        selected_by_fp: dict[str, tuple[str, dict[str, Any]]] = {}
        ambiguous_prefixes: list[tuple[str, int]] = []
        # NOTE: the loop variable must NOT be named ``token`` — that would
        # shadow the GitHub token above and later ``_gh_headers(token)``
        # would send a fingerprint as the Bearer credential.
        for fp_token in sorted(fp_set):
            exact = [(fp, item) for fp, item in open_findings if fp.lower() == fp_token]
            if exact:
                for fp, item in exact:
                    selected_by_fp[fp.lower()] = (fp, item)
                continue
            prefixed = [(fp, item) for fp, item in open_findings if fp.lower().startswith(fp_token)]
            if len(prefixed) == 1:
                fp, item = prefixed[0]
                selected_by_fp[fp.lower()] = (fp, item)
            elif len(prefixed) > 1:
                ambiguous_prefixes.append((fp_token, len(prefixed)))
        if ambiguous_prefixes:
            detail = "; ".join(f"`{tok}` matches {count}" for tok, count in ambiguous_prefixes)
            run = dm.FixRun(
                id=run_id,
                repo=repo,
                pr_number=pr_num,
                mode=mode,
                status="failed",
                target=scope,
                error=f"Ambiguous fingerprint prefix: {detail}. Use a longer prefix or the exact fingerprint.",
                author=author,
                created_at=now_iso,
            )
            return _save_fix_run(run)
        selected = list(selected_by_fp.values())
    elif scope == "all-critical":
        selected = [(fp, item) for fp, item in open_findings if item.get("severity") == "critical"]
    elif scope == "all-major":
        selected = [(fp, item) for fp, item in open_findings if item.get("severity") in ("critical", "major")]
    elif scope == "all":
        selected = list(open_findings)

    if not selected and not instruction.strip():
        run = dm.FixRun(
            id=run_id,
            repo=repo,
            pr_number=pr_num,
            mode=mode,
            status="no_changes",
            target=scope,
            summary="No matching open findings to fix on this PR.",
            author=author,
            created_at=now_iso,
        )
        return _save_fix_run(run)

    headers = _gh_headers(token)
    client_cm = contextlib.nullcontext(client) if client is not None else gh_http.client(timeout=60.0)
    async with client_cm as http:
        # 2. Fetch PR metadata & enforce fork safety
        pr_resp = await http.get(f"{GITHUB_API}/repos/{repo}/pulls/{pr_num}", headers=headers)
        if pr_resp.status_code != 200:
            run = dm.FixRun(
                id=run_id,
                repo=repo,
                pr_number=pr_num,
                mode=mode,
                status="failed",
                target=scope,
                finding_fingerprints=[fp for fp, _ in selected],
                error=f"Failed to read PR #{pr_num} metadata (HTTP {pr_resp.status_code})",
                author=author,
                created_at=now_iso,
            )
            return _save_fix_run(run)

        pr_meta = pr_resp.json() if isinstance(pr_resp.json(), dict) else {}
        head = pr_meta.get("head") if isinstance(pr_meta.get("head"), dict) else {}
        head_sha = str(head.get("sha") or "")
        head_ref = str(head.get("ref") or "")
        head_repo_full = str(((head.get("repo") or {}) if isinstance(head.get("repo"), dict) else {}).get("full_name") or "")
        # Fail closed: missing head-repo metadata (deleted fork, restricted
        # visibility) must never be treated as a same-repository PR.
        same_repo_head = bool(head_repo_full) and head_repo_full.lower() == repo.lower()

        if not same_repo_head and mode in ("push", "stacked"):
            run = dm.FixRun(
                id=run_id,
                repo=repo,
                pr_number=pr_num,
                mode=mode,
                status="failed",
                target=scope,
                finding_fingerprints=[fp for fp, _ in selected],
                error=(
                    "Autofix push/stacked PR is disabled for fork PRs or missing head repository "
                    "metadata for security reasons. Use preview mode instead."
                ),
                author=author,
                created_at=now_iso,
            )
            return _save_fix_run(run)

        # Group selected findings by file
        by_file: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for fp, item in selected:
            fpath = str(item.get("file") or item.get("path") or "").strip().replace("\\", "/").lstrip("/")
            if fpath and _is_safe_repo_path(fpath):
                by_file[fpath].append((fp, item))

        # If custom instruction with no findings, look up changed PR files
        if not by_file and instruction.strip():
            files_resp = await http.get(f"{GITHUB_API}/repos/{repo}/pulls/{pr_num}/files", headers=headers)
            if files_resp.status_code == 200 and isinstance(files_resp.json(), list):
                for fobj in files_resp.json()[:3]:
                    fname = str((fobj or {}).get("filename") or "").strip()
                    if fname and _is_safe_repo_path(fname):
                        by_file[fname] = []

        if not by_file:
            run = dm.FixRun(
                id=run_id,
                repo=repo,
                pr_number=pr_num,
                mode=mode,
                status="no_changes",
                target=scope,
                finding_fingerprints=[fp for fp, _ in selected],
                summary="No safe editable files matched the target findings.",
                author=author,
                created_at=now_iso,
            )
            return _save_fix_run(run)

        # 3. Generate verified file updates
        updated_files: dict[str, str] = {}
        diff_chunks: list[str] = []
        summaries: list[str] = []
        fixed_fps: list[str] = []
        errors: list[str] = []
        verifications: list[dict[str, Any]] = []
        tree_index = await _load_tree_index(http, repo, head_sha, headers)

        for file_path, file_findings in list(by_file.items())[:_MAX_FILES_PER_FIX]:
            entry = tree_index.get(file_path)
            if entry is not None:
                if entry.get("type") != "blob" or entry.get("mode") not in ("100644", "100755"):
                    errors.append(f"Skipped {file_path}: not a regular file")
                    continue
                original, fetch_error = await _fetch_blob_text(
                    http, repo, str(entry.get("sha") or ""), headers
                )
            else:
                original, fetch_error = await _fetch_file_at_ref(
                    http, repo, file_path, head_sha, headers
                )
            if original is None:
                detail = f": {fetch_error}" if fetch_error else ""
                errors.append(f"Could not fetch {file_path} at {head_sha[:8]}{detail}")
                continue

            current_content = original
            applied_here = False
            needs_llm: list[tuple[str, dict[str, Any]]] = []
            applied_suggestions: list[tuple[str, str]] = []

            # Sort findings bottom-to-top so line-number suggestions don't shift earlier lines
            ordered = sorted(
                file_findings,
                key=lambda pair: int(pair[1].get("start_line") or 0),
                reverse=True,
            )
            for fp, fitem in ordered:
                sugg = fitem.get("suggestion_patch")
                s_line = int(fitem.get("start_line") or 0)
                e_line = int(fitem.get("end_line") or s_line)
                if sugg and s_line >= 1 and not instruction.strip() and fitem.get("side") != "LEFT":
                    reviewed_span = str(fitem.get("code_span") or "")
                    if reviewed_span:
                        current_span = "\n".join(current_content.splitlines()[s_line - 1:e_line])
                        if _norm_code_span(current_span) != _norm_code_span(reviewed_span):
                            errors.append(
                                f"Skipped stale suggestion for `{fitem.get('title', fp[:8])}` in `{file_path}`; "
                                "reviewed lines changed, regenerating against current code"
                            )
                            needs_llm.append((fp, fitem))
                            continue
                    patched = apply_line_suggestion(current_content, s_line, e_line, str(sugg))
                    if patched is not None:
                        current_content = patched
                        applied_here = True
                        fixed_fps.append(fp)
                        applied_suggestions.append((fp, str(sugg)))
                        summaries.append(f"Applied suggestion for `{fitem.get('title', fp[:8])}` in `{file_path}`")
                        continue
                needs_llm.append((fp, fitem))

            if needs_llm or (not ordered and instruction.strip()):
                retrieved = memory_service.retrieve_for_diff(repo, [file_path], current_content[:4000], max_chars=1500)
                # LLM edits are not attributable to individual findings, so those
                # findings stay open for the next review pass either way. The
                # verifier decides whether this change is reported as verified
                # and supplies the objections for one bounded retry.
                patched, llm_applied, llm_summaries, llm_errors = await _llm_fix_with_verification(
                    repo=repo,
                    pr_num=pr_num,
                    file_path=file_path,
                    original=original,
                    base_content=current_content,
                    findings=[f for _, f in needs_llm],
                    instruction=instruction,
                    memories=retrieved.get("rules") or [],
                    verifications=verifications,
                    client=http,
                )
                if llm_applied and patched != current_content:
                    current_content = patched
                    applied_here = True
                    # Drop attribution for any line suggestion overwritten by the LLM/retry edit.
                    norm_final = _norm_code_span(current_content)
                    for s_fp, s_patch in applied_suggestions:
                        norm_sugg = _norm_code_span(s_patch)
                        if norm_sugg and norm_sugg not in norm_final and s_fp in fixed_fps:
                            fixed_fps.remove(s_fp)
                summaries.extend(llm_summaries)
                errors.extend(llm_errors)

            if applied_here and current_content != original:
                updated_files[file_path] = current_content
                diff_chunks.append(_unified_diff(file_path, original, current_content))

        if not updated_files:
            run = dm.FixRun(
                id=run_id,
                repo=repo,
                pr_number=pr_num,
                mode=mode,
                status="no_changes" if not errors else "failed",
                target=scope,
                finding_fingerprints=[fp for fp, _ in selected],
                summary="No verifiable code changes could be generated.",
                error="; ".join(errors)[:500] if errors else None,
                author=author,
                created_at=now_iso,
                verification=verifications,
                iterations=max((int(v.get("attempts") or 0) for v in verifications), default=0),
            )
            return _save_fix_run(run)

        full_diff = "\n".join(diff_chunks)[:32000]
        summary_text = "; ".join(summaries[:4]) or f"AI fix for {len(updated_files)} file(s)"

        # 4. Preview / suggest mode returns without mutating GitHub
        if mode in ("preview", "suggest"):
            run = dm.FixRun(
                id=run_id,
                repo=repo,
                pr_number=pr_num,
                mode=mode,
                status="preview",
                target=scope,
                finding_fingerprints=fixed_fps or [fp for fp, _ in selected],
                files_changed=sorted(updated_files.keys()),
                summary=summary_text[:2000],
                diff=full_diff,
                author=author,
                created_at=now_iso,
                verification=verifications,
                iterations=max((int(v.get("attempts") or 0) for v in verifications), default=0),
            )
            return _save_fix_run(run)

        # 4b. Fail-closed verification gate for mutating modes (push / stacked):
        # never commit or push LLM-authored patches that failed independent verification.
        if verifications:
            latest_by_file: dict[str, dict[str, Any]] = {}
            for v in verifications:
                v_file = str(v.get("file") or "")
                if v_file:
                    latest_by_file[v_file] = v
            unverified_files = [
                f"{fname} ({rec.get('verdict') or 'unverified'})"
                for fname, rec in sorted(latest_by_file.items())
                if not (rec.get("available") is True and rec.get("verdict") == "fixed")
            ]
            if unverified_files:
                run = dm.FixRun(
                    id=run_id,
                    repo=repo,
                    pr_number=pr_num,
                    mode=mode,
                    status="failed",
                    target=scope,
                    finding_fingerprints=fixed_fps or [fp for fp, _ in selected],
                    files_changed=sorted(updated_files.keys()),
                    summary=summary_text[:2000],
                    diff=full_diff,
                    error=(
                        "Refusing to commit unverified or rejected AI fix in "
                        f"{mode} mode: {', '.join(unverified_files)}. Inspect the diff in preview mode."
                    )[:500],
                    author=author,
                    created_at=now_iso,
                    verification=verifications,
                    iterations=max((int(v.get("attempts") or 0) for v in verifications), default=0),
                )
                return _save_fix_run(run)

        # 5. Deliver via atomic commit (push or stacked PR)
        commit_msg = (
            f"fix(pr-agent): {summary_text[:72]}\n\n"
            f"Automated AI coding agent fix for PR #{pr_num} (run {run_id})."
        )
        stacked_branch_to_cleanup: str | None = None
        pr_open_confirmed_rejected = False
        try:
            new_commit_sha = await _create_atomic_commit(
                http, repo, head_sha, updated_files, commit_msg, headers
            )
            created_branch: str | None = None
            created_pr_url: str | None = None
            created_pr_number: int | None = None

            if mode == "push":
                ref_resp = await http.patch(
                    f"{GITHUB_API}/repos/{repo}/git/refs/heads/{head_ref}",
                    headers=headers,
                    json={"sha": new_commit_sha, "force": False},
                )
                if ref_resp.status_code not in (200, 201):
                    raise ValueError(
                        f"Failed to push fix commit to branch `{head_ref}` (HTTP {ref_resp.status_code}). "
                        "Ensure the GitHub App has `contents: write` permission."
                    )
                created_branch = head_ref
            elif mode == "stacked":
                created_branch = f"pr-agent/fix-pr-{pr_num}-{uuid.uuid4().hex[:6]}"
                stacked_branch_to_cleanup = created_branch
                ref_resp = await http.post(
                    f"{GITHUB_API}/repos/{repo}/git/refs",
                    headers=headers,
                    json={"ref": f"refs/heads/{created_branch}", "sha": new_commit_sha},
                )
                if ref_resp.status_code not in (200, 201):
                    raise ValueError(
                        f"Failed to create stacked branch `{created_branch}` (HTTP {ref_resp.status_code}). "
                        "Ensure the GitHub App has `contents: write` permission."
                    )
                pr_body = (
                    f"### AI Coding Agent Fix for #{pr_num}\n\n"
                    f"{summary_text}\n\n"
                    f"**Files updated:** {', '.join(f'`{f}`' for f in sorted(updated_files.keys()))}\n"
                    f"**Fix run:** `{run_id}`"
                )
                open_resp = await http.post(
                    f"{GITHUB_API}/repos/{repo}/pulls",
                    headers=headers,
                    json={
                        "title": f"fix: AI agent fix for PR #{pr_num}",
                        "head": created_branch,
                        "base": head_ref,
                        "body": pr_body,
                    },
                )
                if open_resp.status_code not in (200, 201):
                    pr_open_confirmed_rejected = True
                    raise ValueError(f"Branch created, but opening stacked PR failed (HTTP {open_resp.status_code})")
                opened = open_resp.json() if isinstance(open_resp.json(), dict) else {}
                created_pr_url = str(opened.get("html_url") or "") or None
                created_pr_number = int(opened["number"]) if opened.get("number") else None
        except Exception as exc:
            # A confirmed PR-opening rejection leaves an orphan branch behind.
            # Clean it up; on a transport timeout leave it because GitHub may
            # have created the PR before the response was lost.
            if pr_open_confirmed_rejected and stacked_branch_to_cleanup:
                try:
                    await http.delete(
                        f"{GITHUB_API}/repos/{repo}/git/refs/heads/{stacked_branch_to_cleanup}",
                        headers=headers,
                    )
                except Exception as cleanup_exc:
                    log.warning(
                        "autofix: could not delete orphan stacked branch %s (%s)",
                        stacked_branch_to_cleanup,
                        type(cleanup_exc).__name__,
                    )
            run = dm.FixRun(
                id=run_id,
                repo=repo,
                pr_number=pr_num,
                mode=mode,
                status="failed",
                target=scope,
                finding_fingerprints=fixed_fps or [fp for fp, _ in selected],
                files_changed=sorted(updated_files.keys()),
                summary=summary_text[:2000],
                diff=full_diff,
                error=str(exc)[:500],
                author=author,
                created_at=now_iso,
                verification=verifications,
                iterations=max((int(v.get("attempts") or 0) for v in verifications), default=0),
            )
            return _save_fix_run(run)

        # 6. Record the pushed fix & dirty readiness. A patch being applied
        # and pushed is NOT proof the finding is resolved (the fix may be
        # incomplete), and FindingState has no applied/pushed state, so the
        # prior state (``open``) is intentionally kept: the next review pass
        # verifies the fix before anything is marked resolved. A stacked fix
        # lives on another branch, so it records nothing here either.
        if mode != "stacked":
            for fp in set(fixed_fps):
                if not dm._FINGERPRINT_RE.fullmatch(fp):
                    continue
                fkey = dm.finding_key(repo, pr_num, fp)
                existing_f = store.rget_json(fkey)
                if isinstance(existing_f, dict):
                    existing_f["fix_run_id"] = run_id
                    existing_f["fix_commit_sha"] = new_commit_sha
                    existing_f["fix_applied_at"] = now_iso
                    if created_pr_url:
                        existing_f["fix_pr_url"] = created_pr_url
                    store.rset_json(fkey, existing_f, ex=dm.FINDING_TTL_S)

            store.rset(dm.dirty_key(repo, pr_num), f"{now_iso}:{run_id}", ex=dm.DIRTY_TTL_S)

        run = dm.FixRun(
            id=run_id,
            repo=repo,
            pr_number=pr_num,
            mode=mode,
            status="completed",
            target=scope,
            finding_fingerprints=list(set(fixed_fps)),
            files_changed=sorted(updated_files.keys()),
            summary=summary_text[:2000],
            diff=full_diff,
            branch=created_branch,
            commit_sha=new_commit_sha,
            pr_url=created_pr_url,
            pr_number_created=created_pr_number,
            author=author,
            created_at=now_iso,
            verification=verifications,
            iterations=max((int(v.get("attempts") or 0) for v in verifications), default=0),
        )
        return _save_fix_run(run)
