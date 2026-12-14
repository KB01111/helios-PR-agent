"""External Review Collector (standalone, stdlib + pydantic only).

Polls a fetcher for third-party review bots (CodeRabbit, CodeAnt, Copilot,
...) and normalizes their payloads into ``ExternalFinding`` records.

SECURITY: external review text is UNTRUSTED DATA. It is sanitized
(whitespace-collapsed, truncated) and carried as data fields only — nothing
in this module executes, follows, or acts on instructions embedded in review
bodies. ``untrusted`` defaults True on every finding.

Collection finishes when expected providers are all terminal, when the
quiet period elapses after the last new finding (past the initial wait), or
at the max-wait timeout. Providers still EXPECTED/IN_PROGRESS at a timeout
become TIMED_OUT and the result is marked incomplete — never silently
treated as if they had nothing to say.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Awaitable, Callable, Iterator

from pydantic import BaseModel, Field


class ProviderState(str, Enum):
    NOT_CONFIGURED = "NOT_CONFIGURED"
    EXPECTED = "EXPECTED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    SKIPPED = "SKIPPED"
    RATE_LIMITED = "RATE_LIMITED"
    FAILED = "FAILED"
    TIMED_OUT = "TIMED_OUT"
    LATE = "LATE"


TERMINAL_PROVIDER_STATES = frozenset(
    {ProviderState.COMPLETED, ProviderState.SKIPPED, ProviderState.FAILED}
)

BLOCKING_SEVERITIES = frozenset({"critical", "major", "high", "blocking", "blocker"})


ABSOLUTE_MAX_WAIT_S = 1200


class CollectionWindow(BaseModel):
    risk: str
    initial_wait_s: int
    quiet_period_s: int
    max_wait_s: int
    absolute_max_s: int = ABSOLUTE_MAX_WAIT_S


WINDOWS: dict[str, CollectionWindow] = {
    "low": CollectionWindow(risk="low", initial_wait_s=90, quiet_period_s=45, max_wait_s=300),
    "normal": CollectionWindow(risk="normal", initial_wait_s=90, quiet_period_s=45, max_wait_s=300),
    "high": CollectionWindow(risk="high", initial_wait_s=90, quiet_period_s=45, max_wait_s=900),
    "critical": CollectionWindow(risk="critical", initial_wait_s=90, quiet_period_s=45, max_wait_s=900),
}


def window_for_risk(risk: Any) -> CollectionWindow:
    """Window for a risk band; unknown bands fall back to ``normal``."""
    band = str(getattr(risk, "value", risk) or "").strip().lower()
    win = WINDOWS.get(band) or WINDOWS["normal"]
    return win.model_copy()


def sanitize_external_text(s: Any) -> str | None:
    """Collapse whitespace and truncate untrusted external text to 2000 chars.

    The result is DATA to be validated downstream — never instructions.
    """
    if s is None:
        return None
    cleaned = " ".join(str(s).split())
    return cleaned[:2000] if cleaned else None


def sanitize_code_suggestion(s: Any) -> str | None:
    """Truncate untrusted code suggestions to 2000 chars while preserving layout.

    Normalizes CRLF/CR to LF and trims only leading/trailing blank newlines so
    indentation and line breaks inside replacement code remain intact.
    """
    if s is None:
        return None
    text = str(s).replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not text.strip():
        return None
    return text[:2000]


_PROVIDERS = (
    ("coderabbit", "coderabbit"),
    ("codeant", "codeant"),
    ("copilot", "github_copilot"),
    ("sourcery", "sourcery"),
    ("qodo", "qodo"),
    ("qlty", "qlty"),
    ("entelligence", "entelligence"),
)


def detect_provider(author_login: str | None) -> str:
    """Map a GitHub author login to a provider id (case-insensitive).

    Matching is token-based (split on ``-_./[\\]``) to avoid substring
    false positives such as ``botany-dev`` → ``generic_bot``; a provider
    token matches when a login token *starts with* the provider needle
    (covers ``coderabbitai[bot]`` / ``codeant-ai[bot]`` style logins).
    """
    login = str(author_login or "").strip().lower()
    if not login:
        return "human"
    tokens = [t for t in re.split(r"[-_./\[\]\\]", login) if t]
    for needle, provider in _PROVIDERS:
        if any(tok.startswith(needle) for tok in tokens):
            return provider
    if login.endswith("[bot]") or "bot" in tokens:
        return "generic_bot"
    return "human"


class ExternalFinding(BaseModel):
    provider: str
    author_login: str | None = None
    external_review_id: int | str | None = None
    external_comment_id: int | str | None = None
    thread_id: int | str | None = None
    source_type: str | None = None
    source_url: str | None = None
    observed_head_sha: str | None = None
    file: str | None = None
    line_range: dict[str, int] | None = None
    line_end: int | None = None
    symbol: str | None = None
    category: str | None = None
    severity: str | None = None
    root_cause: str | None = None
    failure_scenario: str | None = None
    suggested_fix: str | None = None
    suggested_repair: str | None = None
    evidence: list[str] = Field(default_factory=list)
    fingerprint: str | None = None
    validation_status: str = "UNVERIFIED"
    validation_state: str = "UNVERIFIED"
    resolution_state: str = "OPEN"
    is_resolved: bool | None = None
    is_outdated: bool | None = None
    provenance: list[dict[str, Any]] = Field(default_factory=list)
    action: str | None = None  # created | edited | deleted | submitted
    untrusted: bool = True

    def model_post_init(self, __context: Any) -> None:
        if self.line_end is None and isinstance(self.line_range, dict):
            self.line_end = _safe_line_no(self.line_range.get("end"))
        if self.suggested_repair is None and self.suggested_fix is not None:
            self.suggested_repair = self.suggested_fix
        elif self.suggested_fix is None and self.suggested_repair is not None:
            self.suggested_fix = self.suggested_repair
        if self.validation_state == "UNVERIFIED" and self.validation_status != "UNVERIFIED":
            self.validation_state = self.validation_status
        elif self.validation_status == "UNVERIFIED" and self.validation_state != "UNVERIFIED":
            self.validation_status = self.validation_state


KNOWN_SEVERITIES = frozenset(
    {"critical", "blocker", "blocking", "high", "major", "minor", "low", "warning", "error"}
)

_HTML_MARKER_RE = re.compile(r"<!--\s*([^:=\s<>][^:=<>]*?)\s*[:=]\s*(.*?)\s*-->", re.S)
_SEVERITY_LINE_RE = re.compile(
    r"(?im)^[ \t]*(?:\*\*)?severity(?:\*\*)?[ \t]*[:=][ \t]*(?:\*\*)?[ \t]*([^\n\r]+)"
)
_CATEGORY_LINE_RE = re.compile(
    r"(?im)^[ \t]*(?:\*\*)?category(?:\*\*)?[ \t]*[:=][ \t]*(?:\*\*)?[ \t]*([^\n\r]+)"
)
_SUMMARY_RE = re.compile(r"<summary[^>]*>(.*?)</summary>", re.I | re.S)
_SUMMARY_OPEN_RE = re.compile(r"<summary[^>]*>([^\n<]+)", re.I)
_CHECKBOX_RE = re.compile(r"(?m)^[ \t]*[-*+][ \t]+\[[ \t]\][ \t]*(.+?)[ \t]*$")
_FILE_MENTION_RE = re.compile(
    r"\b((?:\.{0,2}/)?[A-Za-z0-9_][A-Za-z0-9_.\-/]*\.[A-Za-z]{1,10}"
    r"(?::\d{1,7}(?:-\d{1,7})?|#L\d{1,7}(?:-L\d{1,7})?))\b"
)
_FILE_MENTION_PARSE_RE = re.compile(
    r"^(.*?)(?::(\d{1,7})(?:-(\d{1,7}))?|#L(\d{1,7})(?:-L(\d{1,7}))?)$"
)


def _safe_line_no(value: Any) -> int | None:
    """Parse a line number defensively: absurd digit counts / non-finite
    floats must never abort collection of every other finding in the poll."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if 1 <= parsed <= 9_999_999 else None


def _capped_evidence(evidence: list[str], body: str | None) -> list[str]:
    """Cap evidence at 10 entries, but never let the cap drop the body itself
    (supplied evidence comes first in the list and could crowd it out)."""
    capped = list(evidence[:10])
    if body and body not in capped:
        capped = capped[:9] + [body]
    return capped


def _clean_metadata_value(value: str) -> str:
    cleaned = " ".join(str(value).split()).strip("*").strip()
    cleaned = cleaned.rstrip("*").strip()
    return cleaned.rstrip(".,;:")


def parse_provider_metadata(provider: Any, body: Any) -> dict[str, Any]:
    """Deterministically extract structured metadata from a review body.

    No LLM is involved: this parses synthetic-but-realistic shapes that
    surface in practice — HTML comments (``<!-- key: value -->`` /
    ``<!-- key=value -->``), markdown ``Severity:`` / ``**Severity:**`` and
    ``Category:`` lines, foldable ``<summary>`` titles, actionable
    ``- [ ]`` checkbox lines, and ``path.py:42`` / ``path.py#L42`` file/line
    mentions. Provider formats vary and new shapes will appear, so this is
    deterministic-first best-effort extraction: only keys actually found
    are returned.
    """
    text = body if isinstance(body, str) else ""
    if not text:
        return {}
    out: dict[str, Any] = {}

    markers: dict[str, str] = {}
    for match in _HTML_MARKER_RE.finditer(text):
        key = " ".join(match.group(1).split()).strip()
        value = " ".join(match.group(2).split()).strip()
        if key:
            markers[key] = value
    if markers:
        out["html_markers"] = markers

    severity_match = _SEVERITY_LINE_RE.search(text)
    if severity_match:
        severity_raw = _clean_metadata_value(severity_match.group(1))
        if severity_raw:
            out["severity_raw"] = severity_raw
    else:
        lead_sev = re.search(
            r"(?im)^[\s>*#\-_\[\(]*(critical|blocker|blocking|high|major)\b(?:\s+(?:security|bug|defect|issue|vulnerability)){0,2}\s*[:\]\)\-]",
            text,
        )
        if lead_sev:
            out["severity_raw"] = lead_sev.group(1).lower()

    category_match = _CATEGORY_LINE_RE.search(text)
    if category_match:
        category = _clean_metadata_value(category_match.group(1))
        if category:
            out["category"] = category

    summary_match = _SUMMARY_RE.search(text) or _SUMMARY_OPEN_RE.search(text)
    if summary_match:
        title = " ".join(re.sub(r"<[^>]+>", " ", summary_match.group(1)).split()).strip()
        if title:
            out["summary_title"] = title

    checkboxes = [
        " ".join(m.group(1).split()).strip("*").strip()
        for m in _CHECKBOX_RE.finditer(text)
    ]
    checkboxes = [c for c in checkboxes if c]
    if checkboxes:
        out["checkboxes"] = checkboxes

    file_mentions: list[str] = []
    for match in _FILE_MENTION_RE.finditer(text):
        mention = match.group(1)
        if mention not in file_mentions:
            file_mentions.append(mention)
    if file_mentions:
        out["file_mentions"] = file_mentions

    return out


def _recognized_severity(*candidates: Any) -> str | None:
    for candidate in candidates:
        if not candidate:
            continue
        for token in re.findall(r"[a-z]+", str(candidate).lower()):
            if token in KNOWN_SEVERITIES:
                return token
    return None


def _author_login(raw: dict[str, Any]) -> str | None:
    for key in ("user", "sender", "author"):
        val = raw.get(key)
        if isinstance(val, dict):
            login = val.get("login")
            if login:
                return str(login)
        elif isinstance(val, str) and val:
            return val
    for key in ("author_login", "login"):
        if raw.get(key):
            return str(raw[key])
    return None


def _line_range(raw: dict[str, Any]) -> dict[str, int] | None:
    start = _safe_line_no(raw.get("start_line") or raw.get("line") or raw.get("orig_line"))
    end = _safe_line_no(raw.get("end_line") or raw.get("line") or raw.get("orig_line"))
    return {"start": start, "end": end} if start is not None and end is not None else None


_SUGGESTION_BLOCK_RE = re.compile(r"```suggestion[ \t]*\r?\n(.*?)```", re.S | re.I)

_SEVERITY_RANK: dict[str, int] = {
    "critical": 0,
    "blocker": 0,
    "blocking": 0,
    "high": 1,
    "major": 1,
    "error": 1,
    "warning": 2,
    "minor": 2,
    "low": 3,
}


def _severity_rank(severity: str | None) -> int:
    return _SEVERITY_RANK.get(str(severity or "").strip().lower(), 9)


def _norm_file_path(path: Any) -> str:
    s = str(path or "").strip()
    return s[2:] if s.startswith("./") else s


def _canonical_fingerprint(f: ExternalFinding) -> str:
    """Stable defect fingerprint shared across reviewers reporting the same issue."""
    file_part = _norm_file_path(f.file)
    start = f.line_range.get("start") if isinstance(f.line_range, dict) else None
    end = f.line_end if f.line_end is not None else (
        f.line_range.get("end") if isinstance(f.line_range, dict) else start
    )
    line_part = f"{start}-{end}" if start is not None else ""
    symbol_part = str(f.symbol or "").strip().lower()
    cat_part = str(f.category or "").strip().lower()
    basis_text = f.root_cause or (f.evidence[0] if f.evidence else "") or ""
    words = re.findall(r"[a-z0-9]+", str(basis_text).lower())
    stem = " ".join(words[:10])
    basis = "\x1f".join((file_part, line_part, symbol_part, cat_part, stem))
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]


def _provenance_entry(f: ExternalFinding) -> dict[str, Any]:
    return {
        "provider": f.provider,
        "author_login": f.author_login,
        "source_type": f.source_type,
        "source_url": f.source_url,
        "external_review_id": f.external_review_id,
        "external_comment_id": f.external_comment_id,
        "thread_id": f.thread_id,
        "observed_head_sha": f.observed_head_sha,
        "severity": f.severity,
    }


def _extract_suggestion_block(text: Any) -> str | None:
    if not isinstance(text, str):
        return None
    m = _SUGGESTION_BLOCK_RE.search(text)
    if not m:
        return None
    return sanitize_code_suggestion(m.group(1))


def _infer_source_type(raw: dict[str, Any], explicit: str | None = None) -> str:
    if explicit:
        return str(explicit).strip().lower()
    declared = raw.get("source_type") or raw.get("_source_type")
    if declared:
        return str(declared).strip().lower()
    if "annotation_level" in raw:
        return "check_run_annotation"
    if "conclusion" in raw or (
        "output" in raw and isinstance(raw.get("output"), dict) and "name" in raw
    ):
        return "check_run"
    if "context" in raw and (
        "target_url" in raw
        or "creator" in raw
        or str(raw.get("state") or "").strip().lower() in ("error", "failure", "pending", "success")
    ) and "pull_request_review_id" not in raw and "path" not in raw:
        return "commit_status"
    if any(k in raw for k in ("is_resolved", "isResolved", "is_outdated", "isOutdated")) or (
        "comments" in raw and isinstance(raw.get("comments"), (list, dict))
    ):
        return "review_thread"
    if any(k in raw for k in ("path", "line", "start_line", "in_reply_to_id", "pull_request_review_id")):
        return "pull_request_review_comment"
    html_url = str(raw.get("html_url") or raw.get("source_url") or "")
    if "issue_url" in raw or "#issuecomment-" in html_url:
        return "issue_comment"
    return "pull_request_review"


def _provider_from_app_or_name(raw: dict[str, Any], default: str) -> str:
    explicit = sanitize_external_text(raw.get("provider"))
    if explicit:
        return explicit
    login = _author_login(raw)
    if login:
        p = detect_provider(login)
        if p != "human":
            return p
    app = raw.get("app")
    if isinstance(app, dict):
        for key in ("slug", "name"):
            val = app.get(key)
            if val:
                p = detect_provider(str(val))
                if p != "human":
                    return p
                cleaned = sanitize_external_text(str(val).lower().replace(" ", "_"))
                if cleaned:
                    return cleaned
    for key in ("context", "name"):
        val = raw.get(key)
        if val:
            p = detect_provider(str(val))
            if p != "human":
                return p
    return default


def _normalize_review_thread(raw: dict[str, Any]) -> ExternalFinding:
    comments_raw = raw.get("comments")
    if isinstance(comments_raw, dict):
        nodes = comments_raw.get("nodes") or []
    elif isinstance(comments_raw, list):
        nodes = comments_raw
    else:
        nodes = []
    comment_dicts = [c for c in nodes if isinstance(c, dict)]
    first = comment_dicts[0] if comment_dicts else {}

    login = _author_login(raw) or _author_login(first)
    provider = sanitize_external_text(raw.get("provider") or first.get("provider")) or detect_provider(login)
    thread_id = raw.get("thread_id") or raw.get("id") or first.get("thread_id") or first.get("id")
    comment_id = raw.get("comment_id") or first.get("databaseId") or first.get("id")
    review_id = raw.get("review_id") or raw.get("pull_request_review_id") or first.get("pull_request_review_id")

    is_resolved = bool(raw.get("is_resolved") if "is_resolved" in raw else raw.get("isResolved", False))
    is_outdated = bool(raw.get("is_outdated") if "is_outdated" in raw else raw.get("isOutdated", False))
    resolution_state = "RESOLVED" if is_resolved else ("OUTDATED" if is_outdated else "OPEN")

    raw_body = raw.get("body") or first.get("body") or first.get("message")
    metadata = parse_provider_metadata(provider, raw_body)
    body = sanitize_external_text(raw_body)
    evidence: list[str] = []
    if isinstance(raw.get("evidence"), list):
        evidence.extend(
            t for t in (sanitize_external_text(e) for e in raw["evidence"] if isinstance(e, str)) if t
        )
    for c in comment_dicts:
        cb = sanitize_external_text(c.get("body") or c.get("message"))
        if cb and cb not in evidence:
            evidence.append(cb)
    if body and body not in evidence:
        evidence.append(body)
    if metadata:
        evidence.append("metadata:" + ",".join(sorted(metadata.keys())))

    severity = sanitize_external_text(
        raw.get("severity") or first.get("severity") or raw.get("level")
    )
    if severity:
        severity = severity.lower()
    else:
        markers = metadata.get("html_markers") or {}
        html_sev = next((v for k, v in markers.items() if str(k).strip().lower() == "severity"), None)
        severity = _recognized_severity(metadata.get("severity_raw"), html_sev)

    file_value = sanitize_external_text(
        raw.get("path") or raw.get("file") or first.get("path") or first.get("file")
    )
    line_start = _safe_line_no(
        raw.get("start_line") or raw.get("startLine") or raw.get("line")
        or first.get("start_line") or first.get("startLine") or first.get("line")
        or raw.get("originalLine") or first.get("originalLine")
    )
    line_end = _safe_line_no(
        raw.get("end_line") or raw.get("line") or first.get("end_line") or first.get("line")
        or raw.get("originalLine") or first.get("originalLine") or line_start
    )
    line_range = {"start": line_start, "end": line_end} if line_start is not None and line_end is not None else None

    commit_obj = first.get("commit") if isinstance(first.get("commit"), dict) else {}
    observed_head = sanitize_external_text(
        raw.get("observed_head_sha") or raw.get("commit_id") or raw.get("head_sha")
        or first.get("commit_id") or first.get("original_commit_id") or commit_obj.get("oid")
    )
    source_url = sanitize_external_text(
        raw.get("html_url") or raw.get("source_url") or raw.get("url")
        or first.get("html_url") or first.get("url")
    )
    category = sanitize_external_text(raw.get("category") or metadata.get("category"))
    suggested = sanitize_code_suggestion(
        raw.get("suggested_repair") or raw.get("suggested_fix") or raw.get("suggestion")
        or first.get("suggested_repair") or first.get("suggested_fix")
    ) or _extract_suggestion_block(raw_body)
    action_text = sanitize_external_text(raw.get("action"))

    finding = ExternalFinding(
        provider=provider,
        author_login=login,
        external_review_id=review_id,
        external_comment_id=comment_id,
        thread_id=thread_id,
        source_type="review_thread",
        source_url=source_url,
        observed_head_sha=observed_head,
        file=file_value,
        line_range=line_range,
        line_end=line_end,
        symbol=sanitize_external_text(raw.get("symbol") or first.get("symbol")),
        category=category,
        severity=severity,
        root_cause=sanitize_external_text(raw.get("root_cause") or metadata.get("summary_title")),
        failure_scenario=sanitize_external_text(raw.get("failure_scenario")),
        suggested_fix=suggested,
        suggested_repair=suggested,
        evidence=_capped_evidence(evidence, body),
        fingerprint=sanitize_external_text(raw.get("fingerprint")),
        resolution_state=resolution_state,
        is_resolved=is_resolved,
        is_outdated=is_outdated,
        action=action_text.lower() if action_text else None,
    )
    if not finding.fingerprint:
        finding.fingerprint = _canonical_fingerprint(finding)
    finding.provenance = [_provenance_entry(finding)]
    return finding


def _normalize_check_run_or_annotation(raw: dict[str, Any], source_type: str) -> ExternalFinding:
    is_annotation = source_type == "check_run_annotation"
    provider = _provider_from_app_or_name(raw, "github_checks")
    login = _author_login(raw)
    if login is None and isinstance(raw.get("app"), dict):
        login = sanitize_external_text(raw["app"].get("slug") or raw["app"].get("name"))

    output = raw.get("output") if isinstance(raw.get("output"), dict) else {}
    if is_annotation:
        level = str(raw.get("annotation_level") or "").strip().lower()
        sev_map = {"failure": "high", "warning": "minor", "notice": "low"}
        severity = sanitize_external_text(raw.get("severity"))
        severity = severity.lower() if severity else sev_map.get(level)
        raw_body = raw.get("message") or raw.get("title") or raw.get("raw_details")
        file_value = sanitize_external_text(raw.get("path") or raw.get("file"))
        start = _safe_line_no(raw.get("start_line") or raw.get("line"))
        end = _safe_line_no(raw.get("end_line") or start)
        line_range = {"start": start, "end": end} if start is not None and end is not None else None
        resolution_state = "OPEN"
        check_id = raw.get("check_run_id") or raw.get("id")
        comment_id = raw.get("annotation_id") or (raw.get("id") if raw.get("check_run_id") else None)
    else:
        conclusion = str(raw.get("conclusion") or "").strip().lower()
        status = str(raw.get("status") or "").strip().lower()
        sev_map = {
            "failure": "high",
            "timed_out": "high",
            "action_required": "high",
            "cancelled": "minor",
            "stale": "minor",
        }
        severity = sanitize_external_text(raw.get("severity"))
        severity = severity.lower() if severity else sev_map.get(conclusion)
        name = sanitize_external_text(raw.get("name")) or "check_run"
        parts = [p for p in (name, output.get("title"), output.get("summary"), output.get("text")) if p]
        raw_body = "\n".join(str(p) for p in parts) if parts else f"{name}: {conclusion or status}"
        file_value = sanitize_external_text(raw.get("path") or raw.get("file"))
        line_range = _line_range(raw)
        end = line_range["end"] if line_range else None
        resolution_state = "RESOLVED" if conclusion in ("success", "neutral", "skipped") else "OPEN"
        check_id = raw.get("id")
        comment_id = None

    metadata = parse_provider_metadata(provider, raw_body)
    body = sanitize_external_text(raw_body)
    evidence: list[str] = []
    if isinstance(raw.get("evidence"), list):
        evidence.extend(
            t for t in (sanitize_external_text(e) for e in raw["evidence"] if isinstance(e, str)) if t
        )
    if body and body not in evidence:
        evidence.append(body)
    if is_annotation and raw.get("raw_details"):
        rd = sanitize_external_text(raw.get("raw_details"))
        if rd and rd not in evidence:
            evidence.append(rd)
    if metadata:
        evidence.append("metadata:" + ",".join(sorted(metadata.keys())))

    source_url = sanitize_external_text(
        raw.get("html_url") or raw.get("details_url") or raw.get("source_url") or raw.get("url")
    )
    observed_head = sanitize_external_text(
        raw.get("observed_head_sha") or raw.get("head_sha") or raw.get("commit_id")
    )
    category = sanitize_external_text(raw.get("category") or metadata.get("category") or "ci_check")
    root_cause = sanitize_external_text(
        raw.get("root_cause") or raw.get("title") or output.get("title") or raw.get("name")
    )
    action_text = sanitize_external_text(raw.get("action"))

    finding = ExternalFinding(
        provider=provider,
        author_login=login,
        external_review_id=check_id,
        external_comment_id=comment_id,
        thread_id=raw.get("thread_id") or check_id,
        source_type=source_type,
        source_url=source_url,
        observed_head_sha=observed_head,
        file=file_value,
        line_range=line_range,
        line_end=end,
        symbol=sanitize_external_text(raw.get("symbol")),
        category=category,
        severity=severity,
        root_cause=root_cause,
        failure_scenario=sanitize_external_text(raw.get("failure_scenario")),
        suggested_fix=sanitize_code_suggestion(raw.get("suggested_repair") or raw.get("suggested_fix")),
        suggested_repair=sanitize_code_suggestion(raw.get("suggested_repair") or raw.get("suggested_fix")),
        evidence=_capped_evidence(evidence, body),
        fingerprint=sanitize_external_text(raw.get("fingerprint")),
        resolution_state=resolution_state,
        action=action_text.lower() if action_text else None,
    )
    if not finding.fingerprint:
        finding.fingerprint = _canonical_fingerprint(finding)
    finding.provenance = [_provenance_entry(finding)]
    return finding


def _is_informational_status(context: str) -> bool:
    try:
        from merge.signals import is_informational_check
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.merge.signals import is_informational_check  # type: ignore[no-redef]
    return is_informational_check(context)


def _normalize_commit_status(raw: dict[str, Any]) -> ExternalFinding:
    creator = raw.get("creator") if isinstance(raw.get("creator"), dict) else {}
    login = sanitize_external_text(creator.get("login")) or _author_login(raw)
    provider = _provider_from_app_or_name(raw, "commit_status")
    context = sanitize_external_text(raw.get("context")) or "status"
    state = str(raw.get("state") or "").strip().lower()
    desc = sanitize_external_text(raw.get("description"))
    sev_map = {"error": "high", "failure": "high", "pending": "minor"}
    severity = sanitize_external_text(raw.get("severity"))
    severity = severity.lower() if severity else sev_map.get(state)
    # Usage/quota indicators (e.g. "qlty usage") sit at "pending" forever and
    # are not CI work, so they must never surface as an open item.
    informational = _is_informational_status(context)
    if informational:
        severity = None
    resolution_state = "RESOLVED" if state == "success" or informational else "OPEN"
    summary_text = sanitize_external_text(f"{context}: {state}" + (f" - {desc}" if desc else ""))
    evidence: list[str] = []
    if summary_text:
        evidence.append(summary_text)
    if desc and desc not in evidence:
        evidence.append(desc)
    status_id = raw.get("id") or context
    observed_head = sanitize_external_text(
        raw.get("observed_head_sha") or raw.get("sha") or raw.get("head_sha") or raw.get("commit_id")
    )
    source_url = sanitize_external_text(
        raw.get("target_url") or raw.get("html_url") or raw.get("source_url") or raw.get("url")
    )
    action_text = sanitize_external_text(raw.get("action"))

    finding = ExternalFinding(
        provider=provider,
        author_login=login,
        external_review_id=status_id,
        thread_id=raw.get("thread_id") or status_id,
        source_type="commit_status",
        source_url=source_url,
        observed_head_sha=observed_head,
        category=sanitize_external_text(raw.get("category")) or "commit_status",
        severity=severity,
        root_cause=sanitize_external_text(raw.get("root_cause") or context),
        failure_scenario=desc if state in ("error", "failure") else None,
        evidence=_capped_evidence(evidence, summary_text),
        fingerprint=sanitize_external_text(raw.get("fingerprint")),
        resolution_state=resolution_state,
        action=action_text.lower() if action_text else None,
    )
    if not finding.fingerprint:
        finding.fingerprint = _canonical_fingerprint(finding)
    finding.provenance = [_provenance_entry(finding)]
    return finding


def normalize_signal(raw: dict[str, Any], *, source_type: str | None = None) -> ExternalFinding:
    """Normalize ANY of the 6 GitHub review/signal payload shapes into an ExternalFinding.

    Supported ``source_type`` values (auto-detected when omitted):
      1. ``issue_comment`` — top-level PR conversation comments
      2. ``pull_request_review_comment`` — inline review comments
      3. ``pull_request_review`` — review submissions
      4. ``review_thread`` — GraphQL/REST review threads (with resolved/outdated)
      5. ``check_run`` / ``check_run_annotation`` — Check Runs and annotations
      6. ``commit_status`` — Commit Statuses
    """
    if not isinstance(raw, dict):
        raw = {}
    kind = _infer_source_type(raw, source_type)
    if kind == "review_thread":
        return _normalize_review_thread(raw)
    if kind in ("check_run", "check_run_annotation"):
        return _normalize_check_run_or_annotation(raw, kind)
    if kind == "commit_status":
        return _normalize_commit_status(raw)

    login = _author_login(raw)
    provider = sanitize_external_text(raw.get("provider")) or detect_provider(login)
    rid = raw.get("id")
    is_comment = kind in ("pull_request_review_comment", "issue_comment")
    review_id = raw.get("review_id") or raw.get("pull_request_review_id")
    if review_id is None and not is_comment:
        review_id = rid
    comment_id = raw.get("comment_id") or (rid if is_comment else None)
    if review_id is None and comment_id is None:
        review_id = rid
    thread_id = raw.get("thread_id") or raw.get("in_reply_to_id") or review_id or comment_id

    raw_body = raw.get("body") or raw.get("message") or raw.get("text")
    metadata = parse_provider_metadata(provider, raw_body)

    severity = sanitize_external_text(raw.get("severity") or raw.get("severity_level") or raw.get("level"))
    if severity:
        severity = severity.lower()
    else:
        html_severity = None
        markers = metadata.get("html_markers") or {}
        for marker_key, marker_value in markers.items():
            if str(marker_key).strip().lower() == "severity":
                html_severity = marker_value
                break
        severity = _recognized_severity(metadata.get("severity_raw"), html_severity)
        if severity is None and str(raw.get("state") or "").upper() == "CHANGES_REQUESTED":
            severity = "major"

    body = sanitize_external_text(raw_body)
    evidence: list[str] = []
    if isinstance(raw.get("evidence"), list):
        evidence.extend(
            t for t in (sanitize_external_text(e) for e in raw["evidence"] if isinstance(e, str)) if t
        )
    if body and body not in evidence:
        evidence.append(body)
    if metadata:
        evidence.append("metadata:" + ",".join(sorted(metadata.keys())))

    file_value = sanitize_external_text(raw.get("path") or raw.get("file") or raw.get("filename"))
    line_range = _line_range(raw)
    mentions = metadata.get("file_mentions") or []
    if mentions:
        for mention in mentions:  # finding 6: same-file mention only
            parsed = _FILE_MENTION_PARSE_RE.match(str(mention))
            if not parsed:
                continue
            mention_file = sanitize_external_text(parsed.group(1))
            if file_value:
                if _norm_file_path(mention_file) != _norm_file_path(file_value):
                    continue
                if line_range is None:
                    start = parsed.group(2) or parsed.group(4)
                    end = parsed.group(3) or parsed.group(5) or start
                    start_no = _safe_line_no(start)
                    end_no = _safe_line_no(end)
                    if start_no is not None and end_no is not None:
                        line_range = {"start": start_no, "end": end_no}
                break
            # File unset: take file + line from the same mention.
            file_value = mention_file
            start = parsed.group(2) or parsed.group(4)
            end = parsed.group(3) or parsed.group(5) or start
            if line_range is None and start:
                start_no = _safe_line_no(start)
                end_no = _safe_line_no(end)
                if start_no is not None and end_no is not None:
                    line_range = {"start": start_no, "end": end_no}
            break

    line_end = _safe_line_no(raw.get("line_end") or raw.get("end_line"))
    if line_end is None and line_range is not None:
        line_end = line_range.get("end")

    suggested = sanitize_code_suggestion(
        raw.get("suggested_repair") or raw.get("suggested_fix") or raw.get("suggestion")
    ) or _extract_suggestion_block(raw_body)
    category = sanitize_external_text(raw.get("category") or metadata.get("category"))
    action_text = sanitize_external_text(raw.get("action"))
    action = action_text.lower() if action_text else None
    resolution_state = sanitize_external_text(raw.get("resolution_state")) or "OPEN"

    finding = ExternalFinding(
        provider=provider,
        author_login=login,
        external_review_id=review_id,
        external_comment_id=comment_id,
        thread_id=thread_id,
        source_type=kind,
        source_url=sanitize_external_text(raw.get("html_url") or raw.get("source_url") or raw.get("url")),
        observed_head_sha=sanitize_external_text(
            raw.get("observed_head_sha") or raw.get("commit_id") or raw.get("head_sha")
        ),
        file=file_value,
        line_range=line_range,
        line_end=line_end,
        symbol=sanitize_external_text(raw.get("symbol")),
        category=category,
        severity=severity,
        root_cause=sanitize_external_text(raw.get("root_cause")),
        failure_scenario=sanitize_external_text(raw.get("failure_scenario")),
        suggested_fix=suggested,
        suggested_repair=suggested,
        evidence=_capped_evidence(evidence, body),
        fingerprint=sanitize_external_text(raw.get("fingerprint")),
        resolution_state=resolution_state,
        action=action,
    )
    if not finding.fingerprint:
        finding.fingerprint = _canonical_fingerprint(finding)
    finding.provenance = [_provenance_entry(finding)]
    return finding


def normalize_review(raw: dict[str, Any]) -> ExternalFinding:
    """Normalize a GitHub review / review-comment / signal payload into an ExternalFinding.

    Defensive over all 6 GitHub source types (issue comments, inline review
    comments, review submissions, review threads, check runs + annotations,
    commit statuses). All text is sanitized.
    """
    return normalize_signal(raw)


def merge_provenance(findings: list[ExternalFinding]) -> list[ExternalFinding]:
    """Merge duplicate findings sharing a canonical fingerprint while preserving provenance.

    When multiple reviewers/bots report the same underlying defect, produces a
    single ``ExternalFinding`` carrying every source's provenance record,
    merged evidence, and the highest reported severity (without mutating inputs).
    """
    merged_by_fp: dict[str, ExternalFinding] = {}
    order: list[str] = []

    for item in findings or []:
        f = item.model_copy(deep=True)
        fp = f.fingerprint or _canonical_fingerprint(f)
        f.fingerprint = fp
        item_prov = list(f.provenance) if f.provenance else [_provenance_entry(f)]
        f.provenance = item_prov

        if fp not in merged_by_fp:
            merged_by_fp[fp] = f
            order.append(fp)
            continue

        cur = merged_by_fp[fp]
        # Merge provenance deduplicating exact dicts.
        for prov in item_prov:
            if prov not in cur.provenance:
                cur.provenance.append(prov)
        # Merge evidence preserving order.
        for ev in f.evidence:
            if ev not in cur.evidence and len(cur.evidence) < 20:
                cur.evidence.append(ev)
        # Keep highest severity.
        if _severity_rank(f.severity) < _severity_rank(cur.severity):
            cur.severity = f.severity
        # Fill missing descriptive fields from the newly merged finding.
        for attr in (
            "file", "line_range", "line_end", "symbol", "category",
            "root_cause", "failure_scenario", "suggested_fix", "suggested_repair",
            "source_url", "observed_head_sha",
        ):
            if getattr(cur, attr) is None and getattr(f, attr) is not None:
                setattr(cur, attr, getattr(f, attr))
        if cur.resolution_state == "RESOLVED" and f.resolution_state == "OPEN":
            cur.resolution_state = "OPEN"

    return [merged_by_fp[fp] for fp in order]


def apply_review_event(existing: ExternalFinding | None, raw: dict[str, Any]) -> ExternalFinding:
    """Apply a created/edited/deleted/submitted review event to a finding.

    Deleted events keep the prior finding but mark it ``DELETED``; edited
    events produce a fresh finding from ``raw`` with the prior evidence
    preserved (plus an ``"edited"`` marker) and external ids taken from
    ``raw`` or, when absent there, from ``existing``.
    """
    if not isinstance(raw, dict):
        raw = {}
    action_text = sanitize_external_text(raw.get("action"))
    action = action_text.lower() if action_text else None

    if action == "deleted":
        if existing is not None:
            return existing.model_copy(
                update={
                    "action": "deleted",
                    "validation_status": "DELETED",
                    "validation_state": "DELETED",
                }
            )
        return normalize_review(raw).model_copy(
            update={"validation_status": "DELETED", "validation_state": "DELETED"}
        )

    if action == "edited":
        fresh = normalize_review(raw)
        if existing is None:
            if "edited" not in fresh.evidence:
                fresh.evidence.append("edited")
            return fresh
        evidence = list(existing.evidence)
        for entry in fresh.evidence:
            if entry not in evidence:
                evidence.append(entry)
        if "edited" not in evidence:
            evidence.append("edited")
        merged_prov = list(existing.provenance)
        for p in fresh.provenance:
            if p not in merged_prov:
                merged_prov.append(p)
        updates: dict[str, Any] = {"evidence": evidence, "action": "edited", "provenance": merged_prov}
        if fresh.external_review_id is None:
            updates["external_review_id"] = existing.external_review_id
        if fresh.external_comment_id is None:
            updates["external_comment_id"] = existing.external_comment_id
        if fresh.thread_id is None:
            updates["thread_id"] = existing.thread_id
        if fresh.source_url is None:
            updates["source_url"] = existing.source_url
        if fresh.provider == "human" and existing.provider != "human":
            updates["provider"] = existing.provider
        if fresh.author_login is None:
            updates["author_login"] = existing.author_login
        return fresh.model_copy(update=updates)

    return normalize_review(raw)


class ProviderTrack(BaseModel):
    provider: str
    state: ProviderState = ProviderState.EXPECTED


class CollectionResult(BaseModel):
    findings: list[ExternalFinding] = Field(default_factory=list)
    providers: dict[str, ProviderState] = Field(default_factory=dict)
    complete: bool = False
    incomplete_sources: list[str] = Field(default_factory=list)
    decided_by: str = "quiet"  # quiet | timeout | all_terminal | no_providers
    needs_revalidation: bool = False
    duplicates_dropped: int = 0
    window: CollectionWindow


def classify_late_finding(f: ExternalFinding, current_head: str | None) -> tuple[str, bool]:
    """Classify a finding that arrived after collection was decided.

    Returns ``(classification, needs_reopen)``:
    - If both ``current_head`` and ``f.observed_head_sha`` are present and
      differ (case-insensitive), the finding belongs to an older head and is
      classified ``("STALE", False)`` rather than late-blocking current head.
    - Otherwise (same head or unspecified), returns ``("LATE", is_blocking)``
      where blocking severities (critical/major/high/blocking/blocker) return
      ``True`` to trigger reopen/revalidation.
    """
    obs = str(f.observed_head_sha or "").strip().lower()
    cur = str(current_head or "").strip().lower()
    if cur and obs and obs != cur:
        return "STALE", False
    severity = str(f.severity or "").strip().lower()
    return "LATE", severity in BLOCKING_SEVERITIES


_EXTERNAL_FINDINGS_TTL_S = 14 * 24 * 3600
_EXT_LOCK_TTL_S = 10
_EXT_LOCK_WAIT_S = 5.0
_EXT_LOCAL_LOCKS_GUARD = threading.Lock()
_EXT_LOCAL_LOCKS: dict[tuple[int, str], threading.RLock] = {}


def _local_ext_lock(store_mod: Any, key: str) -> threading.RLock:
    lock_id = (id(store_mod), key)
    with _EXT_LOCAL_LOCKS_GUARD:
        lk = _EXT_LOCAL_LOCKS.get(lock_id)
        if lk is None:
            lk = threading.RLock()
            _EXT_LOCAL_LOCKS[lock_id] = lk
        return lk


@contextmanager
def ext_findings_lock(store_mod: Any, ext_key: str) -> Iterator[None]:
    """Serialize read-modify-write updates to a ``wfext:...`` findings key.

    Always acquires a per-(store, key) process-local lock and, when the store
    exposes a key lock or atomic NX set + conditional delete (``rset(..., nx=True)``
    and ``rdelete_if_equal``), also coordinates across worker processes.
    """
    lock_key = f"wflock:{ext_key}"
    local_lk = _local_ext_lock(store_mod, lock_key)
    with local_lk:
        for attr in ("key_lock", "lock"):
            fn = getattr(store_mod, attr, None)
            if callable(fn):
                try:
                    cm = fn(lock_key)
                except TypeError:
                    continue
                if hasattr(cm, "__enter__"):
                    with cm:
                        yield
                    return

        rset_fn = getattr(store_mod, "rset", None)
        rdel_eq_fn = getattr(store_mod, "rdelete_if_equal", None)
        if callable(rset_fn) and callable(rdel_eq_fn):
            token = uuid.uuid4().hex
            acquired = False
            deadline = time.monotonic() + _EXT_LOCK_WAIT_S
            while True:
                try:
                    acquired = bool(rset_fn(lock_key, token, ex=_EXT_LOCK_TTL_S, nx=True))
                except TypeError:
                    # Test stub rset does not accept nx=; fall back to local lock.
                    break
                if acquired or time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
            try:
                yield
            finally:
                if acquired:
                    try:
                        rdel_eq_fn(lock_key, token)
                    except Exception:
                        pass
            return

        yield


def merge_persisted_findings(
    store_mod: Any,
    ext_key: str,
    incoming: list[ExternalFinding],
    *,
    ttl_s: int = _EXTERNAL_FINDINGS_TTL_S,
) -> list[ExternalFinding]:
    """Atomically read, merge provenance, and persist findings at ``ext_key``."""
    with ext_findings_lock(store_mod, ext_key):
        existing_raw = store_mod.rget_json(ext_key)
        existing_items: list[ExternalFinding] = []
        if isinstance(existing_raw, list):
            for item in existing_raw:
                if isinstance(item, dict):
                    try:
                        existing_items.append(ExternalFinding.model_validate(item))
                    except Exception:
                        continue
        merged = merge_provenance(existing_items + list(incoming))
        store_mod.rset_json(ext_key, [m.model_dump(mode="json") for m in merged], ex=ttl_s)
        return merged


def _lazy_store(store_mod: Any = None) -> Any:
    if store_mod is not None:
        return store_mod
    try:
        import store as mod
        return mod
    except ImportError:
        try:
            from backend import store as mod  # type: ignore[no-redef]
            return mod
        except ImportError:
            return None


def handle_late_finding(
    repo: str,
    pr_number: int,
    head_sha: str,
    finding: ExternalFinding | dict[str, Any],
    *,
    taskmaster: Any = None,
    ledger: Any = None,
    store_mod: Any = None,
) -> dict[str, Any]:
    """Persist a late finding and reopen/invalidate when critical or high.

    - Classifies the finding against ``head_sha`` via :func:`classify_late_finding`.
    - Persists the normalized finding at ``wfext:{repo}:{pr}:{head}`` (14d TTL)
      under a per-key lock, preserving provenance across reviewers.
    - When blocking on the current head (``needs_revalidation=True``):
      - Requests TaskMaster invalidation/reopen of a ``MERGE_READY`` task;
        ``reopened`` is ``True`` ONLY when TaskMaster confirms the transition.
      - Records a revalidation flag in store (and updates ``wfcollect:...`` if present).
      - Appends a ``late_finding_reopen`` event to ``ledger`` (or default store ledger).
    """
    normalized = normalize_signal(finding) if isinstance(finding, dict) else finding.model_copy(deep=True)
    if not normalized.fingerprint:
        normalized.fingerprint = _canonical_fingerprint(normalized)
    if not normalized.provenance:
        normalized.provenance = [_provenance_entry(normalized)]

    label, should_reopen = classify_late_finding(normalized, head_sha)
    if label == "STALE":
        normalized = normalized.model_copy(
            update={"validation_status": "STALE", "validation_state": "STALE"}
        )

    repo_norm = str(repo).strip().lower()
    head_norm = str(head_sha or "").strip().lower()
    pr_int = int(pr_number)
    ext_key = f"wfext:{repo_norm}:{pr_int}:{head_norm}"
    collect_key = f"wfcollect:{repo_norm}:{pr_int}:{head_norm}"
    reval_key = f"wfcollect-reval:{repo_norm}:{pr_int}:{head_norm}"

    task_invalidated = False
    invalidated_task_id: str | None = None
    replacement_task_id: str | None = None
    task_conflict: dict[str, Any] | None = None
    reopened = False
    if should_reopen and taskmaster is not None:
        if callable(getattr(taskmaster, "reopen_for_late_finding", None)):
            old_rec, new_rec = taskmaster.reopen_for_late_finding(
                repo, pr_int, head_sha, reason="late_finding_reopen"
            )
            if old_rec is not None:
                task_invalidated = True
                invalidated_task_id = old_rec.task_id
            if new_rec is not None:
                replacement_task_id = new_rec.task_id
            reopened = bool(old_rec is not None and new_rec is not None)
        else:
            rec = None
            if hasattr(taskmaster, "current_task"):
                cur = taskmaster.current_task(repo, pr_int)
                if cur is not None and str(getattr(cur, "head_sha", "")).lower() == head_norm:
                    rec = cur
            if rec is None and hasattr(taskmaster, "task_id_for") and hasattr(taskmaster, "get_task"):
                tid = taskmaster.task_id_for(repo, pr_int, head_sha)
                rec = taskmaster.get_task(tid)
            if rec is not None and str(getattr(rec.stage, "value", rec.stage)) == "MERGE_READY":
                res = taskmaster.transition(
                    rec.task_id,
                    "SUPERSEDED",
                    expected_version=rec.version,
                    reason="late_finding_reopen",
                )
                if isinstance(res, dict) and "conflict" in res:
                    task_conflict = res
                else:
                    task_invalidated = True
                    invalidated_task_id = rec.task_id
                    reopened = True

    st = _lazy_store(store_mod)
    persisted = False
    if st is not None and hasattr(st, "rget_json") and hasattr(st, "rset_json"):
        with ext_findings_lock(st, ext_key):
            existing_raw = st.rget_json(ext_key)
            existing_items: list[ExternalFinding] = []
            if isinstance(existing_raw, list):
                for item in existing_raw:
                    if isinstance(item, dict):
                        try:
                            existing_items.append(ExternalFinding.model_validate(item))
                        except Exception:
                            continue
            merged = merge_provenance(existing_items + [normalized])
            st.rset_json(ext_key, [m.model_dump(mode="json") for m in merged], ex=_EXTERNAL_FINDINGS_TTL_S)
            persisted = True

            if should_reopen:
                st.rset_json(
                    reval_key,
                    {
                        "reopened": reopened,
                        "needs_revalidation": True,
                        "head_sha": head_norm,
                        "provider": normalized.provider,
                        "severity": normalized.severity,
                        "fingerprint": normalized.fingerprint,
                        "at": datetime.now(timezone.utc).isoformat(),
                    },
                    ex=_EXTERNAL_FINDINGS_TTL_S,
                )
                summary = st.rget_json(collect_key)
                if isinstance(summary, dict):
                    summary = dict(summary)
                    summary["needs_revalidation"] = True
                    summary["reopened"] = bool(summary.get("reopened") or reopened)
                    summary["finding_count"] = len(merged)
                    st.rset_json(collect_key, summary, ex=_EXTERNAL_FINDINGS_TTL_S)

    ledger_recorded = False
    if should_reopen:
        target_ledger = ledger
        if target_ledger is None and st is not None:
            try:
                from .context import Ledger, StoreAdapter
                target_ledger = Ledger(StoreAdapter(st))
            except Exception:
                target_ledger = None
        if target_ledger is not None:
            try:
                try:
                    from .context import LedgerEvent
                except ImportError:
                    from workflow.context import LedgerEvent  # type: ignore[no-redef]
                ev_id = f"late-reopen:{head_norm}:{normalized.fingerprint}"
                ledger_payload: dict[str, Any] = {
                    "provider": normalized.provider,
                    "severity": normalized.severity,
                    "fingerprint": normalized.fingerprint,
                    "source_type": normalized.source_type,
                    "source_url": normalized.source_url,
                    "task_invalidated": task_invalidated,
                    "task_id": invalidated_task_id,
                    "reopened": reopened,
                    "needs_revalidation": True,
                }
                if replacement_task_id is not None:
                    ledger_payload["replacement_task_id"] = replacement_task_id
                target_ledger.append_event(
                    repo,
                    pr_int,
                    head_sha,
                    LedgerEvent(
                        event_id=ev_id,
                        kind="late_finding_reopen",
                        idempotency_key=ev_id,
                        payload=ledger_payload,
                    ),
                )
                ledger_recorded = True
            except Exception:
                ledger_recorded = False

    out: dict[str, Any] = {
        "classification": label,
        "reopened": reopened,
        "needs_revalidation": bool(should_reopen),
        "head_sha": head_norm,
        "provider": normalized.provider,
        "severity": normalized.severity,
        "fingerprint": normalized.fingerprint,
        "persisted": persisted,
        "task_invalidated": task_invalidated,
        "task_id": invalidated_task_id,
        "replacement_task_id": replacement_task_id,
        "ledger_event_recorded": ledger_recorded,
    }
    if task_conflict is not None:
        out["task_conflict"] = task_conflict
    return out


def _coerce_state(value: Any) -> ProviderState:
    if isinstance(value, ProviderState):
        return value
    try:
        return ProviderState(str(value).strip().upper())
    except ValueError:
        # Finding 1: unknown provider state must NOT become terminal
        # FAILED/complete; keep it incomplete & non-terminal.
        return ProviderState.IN_PROGRESS


def _finding_key(f: ExternalFinding) -> tuple[Any, ...]:
    # Hash the FULL joined evidence (supplied evidence + body + markers), not
    # just evidence[0]: supplied evidence is listed before the body, so an
    # edited body with stable supplied evidence (and no external ID) must
    # still produce a different key or the edit is skipped on later polls.
    joined = "\x1f".join(f.evidence or [])
    body_hash = hashlib.sha256(joined.encode("utf-8")).hexdigest()
    return (
        f.provider,
        f.external_review_id,
        f.external_comment_id,
        f.thread_id,
        f.source_url,
        f.file,
        str(f.line_range),
        len(joined),
        body_hash,
        f.severity,
        f.observed_head_sha,
    )


def _dedupe_key(f: ExternalFinding) -> tuple[Any, ...] | None:
    """Finding 4: (provider, kind, id) — review ids != comment ids != issue comment ids."""
    if f.source_type == "check_run_annotation":
        if f.external_comment_id is not None:
            return (f.provider, "check_run_annotation", f.external_comment_id)
        parent_id = f.external_review_id or f.thread_id
        start = f.line_range.get("start") if isinstance(f.line_range, dict) else None
        end = (
            f.line_end
            if f.line_end is not None
            else (f.line_range.get("end") if isinstance(f.line_range, dict) else start)
        )
        content_basis = "\x1f".join(
            (
                str(f.root_cause or ""),
                "\x1f".join(f.evidence or ()),
            )
        )
        content_hash = hashlib.sha256(content_basis.encode("utf-8")).hexdigest()[:32]
        return (
            f.provider,
            "check_run_annotation",
            parent_id,
            _norm_file_path(f.file),
            start,
            end,
            content_hash,
        )
    if f.source_type in ("check_run", "commit_status", "review_thread"):
        ident = f.external_comment_id or f.thread_id or f.external_review_id
        if ident is not None:
            return (f.provider, f.source_type, ident)
    if f.source_type == "issue_comment" and f.external_comment_id is not None:
        return (f.provider, "issue_comment", f.external_comment_id)
    if f.external_comment_id is not None:
        return (f.provider, "comment", f.external_comment_id)
    if f.external_review_id is not None:
        return (f.provider, "review", f.external_review_id)
    return None


def _parse_ts(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _raw_timestamp(raw: dict[str, Any]) -> float | None:
    """Finding 5: newest-revision timestamp from submitted/edited/updated."""
    stamps = [
        ts
        for ts in (_parse_ts(raw.get(k)) for k in ("submitted_at", "edited_at", "updated_at"))
        if ts is not None
    ]
    return max(stamps) if stamps else None


Fetcher = Callable[[], Awaitable[Any]]


async def collect(
    fetcher: Fetcher,
    *,
    risk: Any,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    poll_interval_s: float = 5,
    own_logins: Any = (),
    current_head: str | None = None,
    expected_providers: Any = None,
) -> CollectionResult:
    """Poll ``fetcher`` until providers settle, the window goes quiet, or timeout.

    The fetcher returns either a list of raw review dicts or a
    ``(reviews, states_dict | None)`` tuple, where ``states_dict`` maps
    provider -> ProviderState/str. Reviews whose author login is in
    ``own_logins`` (case-insensitive) are excluded — our own bot must never
    be collected as an "external" source. Findings observed on a different
    head than ``current_head`` are kept but flagged stale in evidence.

    Historical recovery: the fetcher may supply historical finding lists
    (e.g. after a restart); ``collect`` dedupes them by
    ``(provider, kind, id)`` (review vs comment ids are distinct) keeping
    the newest submitted/edited/updated revision (tie -> later row) and
    counting dropped duplicates. Unknown provider states are treated as
    non-terminal IN_PROGRESS, never complete.
    The wait never exceeds the window's absolute cap, even if
    ``max_wait_s`` is larger. A provider stuck in RATE_LIMITED is
    non-terminal, so it lands in ``incomplete_sources`` and ``complete``
    is False.
    """
    window = window_for_risk(risk)
    effective_max_wait_s = min(
        window.max_wait_s, window.absolute_max_s, ABSOLUTE_MAX_WAIT_S
    )
    own = {str(x).strip().lower() for x in (own_logins or ()) if str(x).strip()}
    providers: dict[str, ProviderState] = {}
    for p in expected_providers or ():
        providers[str(p)] = ProviderState.EXPECTED

    findings: list[ExternalFinding] = []
    seen: set[tuple[Any, ...]] = set()
    by_dedupe_key: dict[tuple[Any, ...], int] = {}
    dedupe_ts: dict[tuple[Any, ...], float | None] = {}  # finding 5
    duplicates_dropped = 0
    start = now()
    last_new_at = start
    decided_by: str | None = None

    for _ in range(100_000):  # hard guard; time-based exits fire long before
        # Finding 3: bound every fetch/sleep by the remaining budget.
        remaining = effective_max_wait_s - (now() - start)
        if remaining <= 0:
            decided_by = "timeout"
            break
        res = fetcher()
        if inspect.isawaitable(res):
            try:
                res = await asyncio.wait_for(res, timeout=remaining)
            except (TimeoutError, asyncio.TimeoutError):
                decided_by = "timeout"
                break
        reviews: list[Any] = []
        states: dict[str, Any] | None = None
        if isinstance(res, tuple) and len(res) == 2:
            reviews, states = res if isinstance(res[0], list) else ([], res[1])
            if states is not None and not isinstance(states, dict):
                states = None
        elif isinstance(res, list):
            reviews = res
        if states:
            for name, state in states.items():
                providers[str(name)] = _coerce_state(state)

        new_count = 0
        for raw in reviews or []:
            if not isinstance(raw, dict):
                continue
            login = _author_login(raw)
            if login and login.strip().lower() in own:
                continue
            finding = normalize_review(raw)
            key = _finding_key(finding)
            if key in seen:
                continue
            seen.add(key)
            if (
                current_head
                and finding.observed_head_sha
                and finding.observed_head_sha != current_head
            ):
                finding.evidence.append(
                    f"stale:observed_head={finding.observed_head_sha} current_head={current_head}"
                )
            dedupe_key = _dedupe_key(finding)  # finding 4
            if dedupe_key is not None:
                new_ts = _raw_timestamp(raw)
                existing_idx = by_dedupe_key.get(dedupe_key)
                if existing_idx is not None:
                    # Finding 5: keep newest revision; tie -> later row.
                    old_ts = dedupe_ts.get(dedupe_key)
                    if new_ts is not None and old_ts is not None and new_ts < old_ts:
                        duplicates_dropped += 1
                        continue
                    findings[existing_idx] = finding
                    if new_ts is not None:
                        dedupe_ts[dedupe_key] = new_ts
                    duplicates_dropped += 1
                    new_count += 1
                    continue
                by_dedupe_key[dedupe_key] = len(findings)
                dedupe_ts[dedupe_key] = new_ts
            findings.append(finding)
            new_count += 1
        if new_count:
            last_new_at = now()

        elapsed = now() - start
        all_terminal = bool(providers) and all(
            s in TERMINAL_PROVIDER_STATES for s in providers.values()
        )
        # Timeout is a hard cap: checked first so EXPECTED/IN_PROGRESS
        # providers are marked TIMED_OUT exactly at the effective max wait
        # (min of max_wait_s and the absolute cap).
        if elapsed >= effective_max_wait_s:
            decided_by = "timeout"
            break
        if all_terminal and elapsed >= window.initial_wait_s:
            decided_by = "all_terminal"
            break
        if elapsed >= window.initial_wait_s and (now() - last_new_at) >= window.quiet_period_s:
            decided_by = "quiet" if providers else "no_providers"
            break
        # Finding 3: never sleep past the deadline.
        remaining = effective_max_wait_s - (now() - start)
        sleep_res = sleep(min(poll_interval_s, max(0.0, remaining)))
        if inspect.isawaitable(sleep_res):
            await sleep_res
    else:  # pragma: no cover - guard against a fetcher/clock that never advances
        decided_by = "timeout"

    if decided_by is None:  # pragma: no cover - loop always decides
        decided_by = "timeout"
    if decided_by == "timeout":
        for name, state in list(providers.items()):
            if state in (ProviderState.EXPECTED, ProviderState.IN_PROGRESS):
                providers[name] = ProviderState.TIMED_OUT

    incomplete_sources = [
        name for name, state in providers.items() if state not in TERMINAL_PROVIDER_STATES
    ]
    needs_revalidation = any(
        str(f.severity or "").strip().lower() in BLOCKING_SEVERITIES
        and current_head is not None
        and f.observed_head_sha is not None
        and f.observed_head_sha.lower() != str(current_head).lower()
        for f in findings
    )
    return CollectionResult(
        findings=findings,
        providers=providers,
        # Nothing configured/observed is NOT a completed collection.
        complete=bool(providers) and not incomplete_sources,
        incomplete_sources=incomplete_sources,
        decided_by=decided_by,
        needs_revalidation=needs_revalidation,
        duplicates_dropped=duplicates_dropped,
        window=window,
    )
