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
import time
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Awaitable, Callable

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
    source_url: str | None = None
    observed_head_sha: str | None = None
    file: str | None = None
    line_range: dict[str, int] | None = None
    symbol: str | None = None
    severity: str | None = None
    root_cause: str | None = None
    failure_scenario: str | None = None
    suggested_fix: str | None = None
    evidence: list[str] = Field(default_factory=list)
    validation_status: str = "UNVERIFIED"
    action: str | None = None  # created | edited | deleted | submitted
    untrusted: bool = True


KNOWN_SEVERITIES = frozenset({"critical", "high", "major", "minor", "low", "warning", "error"})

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


def normalize_review(raw: dict[str, Any]) -> ExternalFinding:
    """Normalize a GitHub review / review-comment payload into an ExternalFinding.

    Defensive over both shapes: ``pull_request_review`` payloads carry
    ``id``/``state``/``commit_id``; review comments additionally carry
    ``path``/``line``/``pull_request_review_id``. All text is sanitized.
    """
    if not isinstance(raw, dict):
        raw = {}
    login = _author_login(raw)
    provider = sanitize_external_text(raw.get("provider")) or detect_provider(login)
    rid = raw.get("id")
    is_comment = any(k in raw for k in ("path", "line", "start_line", "in_reply_to_id"))
    review_id = raw.get("review_id") or raw.get("pull_request_review_id")
    if review_id is None and not is_comment:
        review_id = rid
    comment_id = raw.get("comment_id") or (rid if is_comment else None)
    if review_id is None and comment_id is None:
        review_id = rid
    thread_id = raw.get("thread_id") or raw.get("in_reply_to_id") or review_id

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
        def _norm_path(p: Any) -> str:
            s = str(p or "")
            return s[2:] if s.startswith("./") else s

        for mention in mentions:  # finding 6: same-file mention only
            parsed = _FILE_MENTION_PARSE_RE.match(str(mention))
            if not parsed:
                continue
            mention_file = sanitize_external_text(parsed.group(1))
            if file_value:
                if _norm_path(mention_file) != _norm_path(file_value):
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

    action_text = sanitize_external_text(raw.get("action"))
    action = action_text.lower() if action_text else None

    return ExternalFinding(
        provider=provider,
        author_login=login,
        external_review_id=review_id,
        external_comment_id=comment_id,
        thread_id=thread_id,
        source_url=sanitize_external_text(raw.get("html_url") or raw.get("source_url") or raw.get("url")),
        observed_head_sha=sanitize_external_text(
            raw.get("observed_head_sha") or raw.get("commit_id") or raw.get("head_sha")
        ),
        file=file_value,
        line_range=line_range,
        symbol=sanitize_external_text(raw.get("symbol")),
        severity=severity,
        root_cause=sanitize_external_text(raw.get("root_cause")),
        failure_scenario=sanitize_external_text(raw.get("failure_scenario")),
        suggested_fix=sanitize_external_text(raw.get("suggested_fix") or raw.get("suggestion")),
        evidence=_capped_evidence(evidence, body),
        action=action,
    )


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
                update={"action": "deleted", "validation_status": "DELETED"}
            )
        return normalize_review(raw).model_copy(update={"validation_status": "DELETED"})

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
        updates: dict[str, Any] = {"evidence": evidence, "action": "edited"}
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

    Returns ``("LATE", needs_revalidation)``. A late credible *blocking*
    finding (critical/major/high severity) always needs revalidation;
    minor late findings do not force it on their own.
    """
    severity = str(f.severity or "").strip().lower()
    return "LATE", severity in BLOCKING_SEVERITIES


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
    """Finding 4: (provider, kind, id) — review ids != comment ids."""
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
        classify_late_finding(f, current_head)[1]
        and current_head is not None
        and f.observed_head_sha is not None
        and f.observed_head_sha != current_head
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
