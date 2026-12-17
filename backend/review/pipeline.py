"""Multi-pass structured PR review pipeline (Pass A Walkthrough, Pass B Findings, Pass C Verifier).

Reuses the existing LLM routing, OpenRouter fallback, and glob helpers from
`backend/sandboxes/providers_review.py` with zero additional pip dependencies.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from typing import Any, Awaitable, Callable, Sequence

import httpx

try:  # cwd=backend
    import gh_http
    import llm_router
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import gh_http  # type: ignore[no-redef]
    from backend import llm_router  # type: ignore[no-redef]


try:  # cwd=backend / PYTHONPATH=backend
    import datamodel as dm
    import redaction
    from sandboxes.providers_review import (
        DEFAULT_SYSTEM_PROMPT,
        OPENROUTER_FALLBACK_MODEL,
        _OPENROUTER_RETRY_STATUSES,
        _extract_choice_content,
        adapt_llm_payload,
        _glob_matches,
        _sanitize_error_snippet,
        llm_chat_request,
        llm_key_for,
        resolve_llm_provider,
    )
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import datamodel as dm  # type: ignore[no-redef]
    from backend import redaction  # type: ignore[no-redef]
    from backend.sandboxes.providers_review import (  # type: ignore[no-redef]
        DEFAULT_SYSTEM_PROMPT,
        OPENROUTER_FALLBACK_MODEL,
        _OPENROUTER_RETRY_STATUSES,
        _extract_choice_content,
        adapt_llm_payload,
        _glob_matches,
        _sanitize_error_snippet,
        llm_chat_request,
        llm_key_for,
        resolve_llm_provider,
    )

from . import factcheck
from .diff import DiffFile, ParsedDiff

log = logging.getLogger("pr-agent.review.pipeline")

PROFILE_THRESHOLDS: dict[str, dict[str, Any]] = {
    # chill never posts pure style nits (the prompt tells the model to skip them; this enforces it).
    "chill": {"min_confidence": 0.70, "max_nits": 2, "drop_style_nits": True},
    "assertive": {"min_confidence": 0.50, "max_nits": 6, "drop_style_nits": False},
}

# Chill reviews are for defects. Low-severity LLM comments in these categories
# ("hard-coded threshold", "consider extracting a helper", "add a test") are
# the noise authors learn to ignore, so chill drops them outright.
_CHILL_LOW_VALUE_CATEGORIES = frozenset({"style", "maintainability", "docs", "test"})
_LOW_SEVERITIES = frozenset({"nit", "minor"})
# Categories where a finding must name a concrete trigger to be a defect.
_SCENARIO_CATEGORIES = frozenset({"bug", "security", "perf"})
_NO_SCENARIO_MIN_CONFIDENCE = 0.85

# Standalone conclusions that leave no claim for Pass D to verify.
_NON_ACTIONABLE_RE = re.compile(
    r"(?:no\s+(?:actual\s+|real\s+)?(?:bug|issue|problem|defect)s?(?:\s+(?:here|exists?|found|present))?"
    r"|not\s+(?:actually\s+)?a\s+(?:bug|defect|real\s+issue)"
    r"|no\s+(?:code\s+)?(?:change|action|fix)(?:s)?\s+(?:is\s+)?(?:needed|required|necessary)"
    r"|(?:this\s+)?(?:is|looks|appears|seems)\s+(?:to\s+be\s+)?(?:correct|fine|safe|ok(?:ay)?)\s+as\s+(?:written|is|implemented)"
    r"|(?:this\s+)?works\s+as\s+intended)[.!]?",
    re.IGNORECASE,
)


def is_low_value_finding(finding: dict[str, Any] | dm.Finding, profile: str) -> bool:
    """True for LLM findings the chill profile never posts (low-severity polish)."""
    get = finding.get if isinstance(finding, dict) else (lambda k, d=None: getattr(finding, k, d))
    if str(get("source") or "llm") != "llm":
        return False
    if (profile or "chill").strip().lower() != "chill":
        return False
    return str(get("severity") or "") in _LOW_SEVERITIES and str(get("category") or "") in _CHILL_LOW_VALUE_CATEGORIES


def is_non_actionable_finding(finding: dict[str, Any] | dm.Finding) -> bool:
    """True when an LLM finding says, in its own words, that nothing needs fixing."""
    get = finding.get if isinstance(finding, dict) else (lambda k, d=None: getattr(finding, k, d))
    if str(get("source") or "llm") != "llm":
        return False
    if any(str(get(k) or "").strip() for k in ("failure_scenario", "suggestion_patch")):
        return False
    fields = [text for k in ("title", "body") if (text := str(get(k) or "").strip())]
    return bool(fields) and all(_NON_ACTIONABLE_RE.fullmatch(text) for text in fields)

# Role-specific review guidance. The roles mirror ``workflow.specialists``
# (``REVIEW_PASS_ROLES``): the same paragraphs are injected into the single
# general Pass B prompt for every relevant role, and a specialist pass is the
# same paragraph on its own. Keeping the text here means the free (single-call)
# path and the opt-in specialist passes can never drift apart.
ROLE_FOCUS: dict[str, str] = {
    "security_reviewer": (
        "Security focus: authorization and tenant checks, secrets and credential handling, "
        "injection (SQL/shell/template/path), unsafe deserialization, SSRF, weak crypto, "
        "error paths that leak data, and trust boundaries around untrusted input. "
        "Report only defects with a concrete exploit or misuse path; state that path."
    ),
    "performance_reviewer": (
        "Performance focus: N+1 queries and unbounded loops over external data, missing "
        "indexes or pagination, work repeated per request that could be cached or hoisted, "
        "quadratic algorithms on hot paths, blocking I/O inside async code, and payload or "
        "memory growth. Name the scale at which the cost becomes visible."
    ),
    "test_and_regression_agent": (
        "Regression focus: does this change alter existing behavior in a way no test covers? "
        "Look for changed public behavior, error semantics, defaults and schema with no "
        "corresponding test change, and for tests that assert the old behavior. Recommend the "
        "specific missing case rather than asking for 'more tests'."
    ),
    "architecture_reviewer": (
        "Architecture focus: API and contract compatibility (consumers of a changed signature, "
        "response shape, CLI flag or config key), layering and dependency direction, "
        "cross-service assumptions, and duplicated sources of truth. Point at the caller or "
        "contract that breaks, not at style."
    ),
    "dependency_agent": (
        "Dependency focus: newly added, removed, or upgraded packages, lockfile drift, "
        "unpinned GitHub Actions or third-party dependencies, breaking major upgrades, "
        "supply-chain/typosquatting risks, and license or advisory regressions. Name the "
        "exact package, manifest, and risk introduced."
    ),
}

# Role priority when several apply to one diff (security first: a missed
# security defect costs more than a missed performance note).
ROLE_FOCUS_ORDER: tuple[str, ...] = (
    "security_reviewer",
    "performance_reviewer",
    "test_and_regression_agent",
    "architecture_reviewer",
    "dependency_agent",
)


def focus_block(roles: Sequence[str] | None, *, specialist: bool = False) -> str:
    """Render the role-focus section for ``roles`` (empty string when none).

    The header differs deliberately: the general review carries *guidance* for
    every role the diff touches, while a focused pass is a single role's own
    review. Logs, tests and prompt debugging can therefore tell them apart.
    """
    chosen = [role for role in ROLE_FOCUS_ORDER if role in set(roles or ())]
    if not chosen:
        return ""
    header = (
        f"Specialist review: {', '.join(chosen)}"
        if specialist
        else f"Role guidance for this diff: {', '.join(chosen)}"
    )
    return "\n".join([header, *(ROLE_FOCUS[role] for role in chosen)])


_SEVERITY_ORDER: dict[str, int] = {
    "critical": 0,
    "major": 1,
    "minor": 2,
    "nit": 3,
}

_SEVERITY_ALIASES: dict[str, str] = {
    "critical": "critical",
    "blocker": "critical",
    "high": "critical",
    "severe": "critical",
    "major": "major",
    "medium": "major",
    "warning": "major",
    "warn": "major",
    "minor": "minor",
    "low": "minor",
    "info": "minor",
    "suggestion": "minor",
    "nit": "nit",
    "nitpick": "nit",
    "trivial": "nit",
}

_CATEGORY_ALIASES: dict[str, str] = {
    "bug": "bug",
    "correctness": "bug",
    "logic": "bug",
    "error": "bug",
    "security": "security",
    "sec": "security",
    "vulnerability": "security",
    "vuln": "security",
    "perf": "perf",
    "performance": "perf",
    "maintainability": "maintainability",
    "refactor": "maintainability",
    "readability": "maintainability",
    "quality": "maintainability",
    "architecture": "maintainability",
    "style": "style",
    "formatting": "style",
    "lint": "style",
    "test": "test",
    "tests": "test",
    "testing": "test",
    "docs": "docs",
    "doc": "docs",
    "documentation": "docs",
}

_STOP_WORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "where",
    "should", "would", "could", "have", "been", "being", "about", "there", "their",
    "ignore", "dismiss", "dismissed", "skip", "wontfix", "dont", "never", "flag",
    "report", "pattern", "finding", "issue", "code", "file", "line", "lines",
})

LLMCallable = Callable[[list[dict[str, Any]], bool], Awaitable[str]]


class LLMCallError(RuntimeError):
    """Raised when the upstream LLM request fails (HTTP or transport error)."""


# ---------------------------------------------------------------------------
# Tolerant JSON extraction & suggestion fence cleanup
# ---------------------------------------------------------------------------


def _strip_trailing_commas(raw: str) -> str:
    """Remove trailing commas before `}` or `]` outside JSON string literals."""
    out: list[str] = []
    in_str = False
    escaped = False
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and raw[j] in " \t\r\n":
                j += 1
            if j < n and raw[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _try_loads(candidate: str) -> Any | None:
    s = candidate.strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except (json.JSONDecodeError, ValueError):
        pass
    cleaned = _strip_trailing_commas(s)
    if cleaned != s:
        try:
            return json.loads(cleaned)
        except (json.JSONDecodeError, ValueError):
            pass
    return None


def _scan_balanced_json(text: str) -> list[str]:
    """Find balanced `{...}` or `[...]` substrings while respecting JSON string quoting."""
    results: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch not in "{[":
            i += 1
            continue
        open_ch = ch
        close_ch = "}" if ch == "{" else "]"
        depth = 0
        in_str = False
        escaped = False
        j = i
        while j < n:
            c = text[j]
            if in_str:
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif c == '"':
                    in_str = False
            else:
                if c == '"':
                    in_str = True
                elif c == open_ch:
                    depth += 1
                elif c == close_ch:
                    depth -= 1
                    if depth == 0:
                        results.append(text[i : j + 1])
                        i = j
                        break
            j += 1
        i += 1
    return results


def extract_json(text: str) -> Any | None:
    """Tolerantly extract a JSON object or array from an LLM response."""
    if not text or not isinstance(text, str):
        return None
    stripped = text.strip()
    direct = _try_loads(stripped)
    if isinstance(direct, (dict, list)):
        return direct

    # 1. Markdown fenced code blocks (prefer ```json blocks first)
    fenced = re.findall(r"```(?:json|JSON)?\s*\n(.*?)```", stripped, flags=re.DOTALL)
    for block in fenced:
        parsed = _try_loads(block)
        if isinstance(parsed, (dict, list)):
            return parsed

    # 2. Balanced brace/bracket extraction from surrounding prose
    for candidate in _scan_balanced_json(stripped):
        parsed = _try_loads(candidate)
        if isinstance(parsed, (dict, list)):
            return parsed

    return None


def strip_code_fences(patch: str | None) -> str | None:
    """Strip outer markdown code fences (e.g. ```suggestion / ```python) while
    preserving internal code indentation."""
    if patch is None or not isinstance(patch, str):
        return None
    s = patch.replace("\r\n", "\n").replace("\r", "\n")
    if not s.strip():
        return None
    lines = s.split("\n")
    # Drop leading/trailing empty lines outside fences
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) >= 2 and re.match(r"^\s*`{3,}[a-zA-Z0-9_+-]*\s*$", lines[0]) and re.match(r"^\s*`{3,}\s*$", lines[-1]):
        lines = lines[1:-1]
    result = "\n".join(lines).rstrip("\n")
    return result if result.strip() else None


def _strip_mermaid_fences(diagram: Any) -> str | None:
    if not isinstance(diagram, str):
        return None
    cleaned = strip_code_fences(diagram)
    if not cleaned:
        return None
    low = cleaned.strip().lower()
    if low in ("null", "none", "n/a", "false"):
        return None
    return cleaned.strip()


# ---------------------------------------------------------------------------
# LLM transport helper
# ---------------------------------------------------------------------------


def resolve_llm_runtime(
    *,
    provider: str | None = None,
    model: str | None = None,
) -> tuple[str, str, str, str]:
    """Return `(provider, model, api_key, api_key_env)` using existing backend env conventions."""
    llm_provider = resolve_llm_provider(provider if provider is not None else os.environ.get("LLM_PROVIDER"))
    llm_key, llm_key_env = llm_key_for(llm_provider)
    return llm_provider, llm_router.resolve_model(llm_provider, model), llm_key, llm_key_env


def _redact_message_content(content: Any) -> Any:
    """Redact credential shapes from a message ``content`` value.

    Plain strings are redacted directly. Multipart (list) content — e.g.
    text + design-screenshot image parts — is walked recursively: string
    parts and string ``text`` fields are redacted, while image parts
    (``type`` mentioning ``image`` or carrying an ``image_url``) are passed
    through untouched so base64/URL payloads are never mangled.
    """
    if isinstance(content, str):
        return redaction.redact_text(content)
    if isinstance(content, list):
        return [_redact_message_content(part) for part in content]
    if isinstance(content, dict):
        part_type = str(content.get("type") or "").lower()
        if "image" in part_type or "image_url" in content:
            return dict(content)
        return {
            key: (
                redaction.redact_text(value)
                if key == "text" and isinstance(value, str)
                else _redact_message_content(value)
                if isinstance(value, (list, dict))
                else value
            )
            for key, value in content.items()
        }
    return content


async def call_llm(
    messages: list[dict[str, Any]],
    *,
    repo: str,
    pr_number: int,
    json_mode: bool = True,
    provider: str | None = None,
    model: str | None = None,
    client: Any = None,
    llm_call: LLMCallable | None = None,
    logs: list[str] | None = None,
) -> str:
    """Invoke the configured LLM provider with JSON-mode fallback and OpenRouter retry."""
    # Single choke point for review-pipeline LLM traffic: redact credential
    # shapes from diff/content before it leaves for an external provider
    # (and before an injected llm_call, so tests exercise the same path).
    messages = [
        {**m, "content": _redact_message_content(m["content"])}
        if isinstance(m, dict) and isinstance(m.get("content"), (str, list))
        else m
        for m in messages
    ]
    if llm_call is not None:
        return await llm_call(messages, json_mode)
    chain = llm_router.route_chain(provider=provider, model=model)
    first = chain[0]
    try:
        return await _call_primary_route(
            messages, repo=repo, pr_number=pr_number, json_mode=json_mode,
            provider=first.provider, model=first.model, client=client, logs=logs,
        )
    except LLMCallError as primary_exc:
        # Ordered fallback (LLM_FALLBACK_CHAIN / LLM_ROUTING) shared with
        # chat, wiki and autofix. The first route keeps its review-specific
        # retries above; only remaining routes after it are tried here.
        fallbacks = chain[1:]
        if not fallbacks:
            raise
        try:
            result = await llm_router.chat_completion(
                messages, repo=repo, pr_number=pr_number, json_mode=json_mode,
                client=client, routes=fallbacks, logs=logs,
            )
        except llm_router.LLMRouteError:
            raise primary_exc from None
        if logs is not None:
            logs.append(
                f"review: primary LLM route failed ({primary_exc}); answered by fallback {result.provider}:{result.model}."
            )
        return result.content


async def _call_primary_route(
    messages: list[dict[str, Any]],
    *,
    repo: str,
    pr_number: int,
    json_mode: bool,
    provider: str | None,
    model: str | None,
    client: Any,
    logs: list[str] | None,
) -> str:
    """The configured primary provider, with JSON-mode and OpenRouter retries."""
    llm_provider, llm_model, llm_key, llm_key_env = resolve_llm_runtime(provider=provider, model=model)
    if not llm_key:
        raise LLMCallError(f"{llm_key_env} missing — cannot call LLM")

    try:
        llm_url, extra_headers, send_model = llm_chat_request(llm_provider, llm_model, repo, int(pr_number or 0))
    except ValueError as exc:
        raise LLMCallError(str(exc)) from exc
    req_headers = {
        "Authorization": f"Bearer {llm_key}",
        "Content-Type": "application/json",
        **extra_headers,
    }

    async def _post(http_client: Any, target_model: str, use_json_mode: bool) -> Any:
        payload: dict[str, Any] = {"model": target_model, "messages": messages}
        if llm_provider == "omniroute":
            payload["stream"] = False  # OmniRoute streams SSE by default; we parse one JSON body
        if llm_provider == "openrouter" and (target_model == OPENROUTER_FALLBACK_MODEL or target_model.endswith(":free")):
            payload["max_tokens"] = 3500
            payload["reasoning"] = {"effort": "low"}
        if use_json_mode:
            payload["response_format"] = {"type": "json_object"}
        is_free_router = llm_provider == "openrouter" and target_model == OPENROUTER_FALLBACK_MODEL
        deadlines = (45, 90) if is_free_router else (90,)
        for attempt, deadline in enumerate(deadlines, start=1):
            started = time.monotonic()
            try:
                async with asyncio.timeout(deadline):
                    response = await http_client.post(llm_url, headers=req_headers, json=adapt_llm_payload(llm_url, payload))
                break
            except (TimeoutError, httpx.TimeoutException) as exc:
                if logs is not None:
                    logs.append(
                        f"review_metrics: provider={llm_provider} model={target_model} "
                        f"outcome=timeout attempt={attempt} latency_ms={int(1000 * (time.monotonic() - started))}"
                    )
                if attempt == len(deadlines):
                    raise LLMCallError(f"review model {target_model} exceeded the request deadline") from exc
            except httpx.HTTPError as exc:
                if logs is not None:
                    logs.append(
                        f"review_metrics: provider={llm_provider} model={target_model} "
                        f"outcome=transport_error error={type(exc).__name__} attempt={attempt} "
                        f"latency_ms={int(1000 * (time.monotonic() - started))}"
                    )
                raise LLMCallError(
                    f"review model {target_model} transport error ({type(exc).__name__})"
                ) from exc
        if logs is not None:
            usage = {}
            if response.status_code == 200:
                try:
                    usage = response.json().get("usage") or {}
                except (ValueError, AttributeError):
                    pass
            counts = " ".join(
                f"{key}={usage[key]}" for key in ("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens")
                if isinstance(usage, dict) and isinstance(usage.get(key), int)
            )
            logs.append(
                f"review_metrics: provider={llm_provider} model={target_model} "
                f"http={response.status_code} latency_ms={int(1000 * (time.monotonic() - started))}"
                + (f" {counts}" if counts else "")
            )
        return response

    def _content(response: Any) -> str:
        try:
            return _extract_choice_content(response.json())
        except ValueError as exc:
            raise LLMCallError("Invalid JSON in LLM response") from exc

    own = client is None
    http_client = client or gh_http.client(timeout=120.0)
    try:
        resp = await _post(http_client, send_model, json_mode)
        # Some free models/endpoints reject response_format; retry once without it.
        if json_mode and resp.status_code in (400, 422):
            if logs is not None:
                logs.append(f"review: model '{send_model}' rejected json_object mode (HTTP {resp.status_code}); retrying plain prompt.")
            resp = await _post(http_client, send_model, False)

        content = _content(resp) if resp.status_code == 200 else ""

        if (
            llm_provider == "openrouter"
            and send_model != OPENROUTER_FALLBACK_MODEL
            and (resp.status_code in _OPENROUTER_RETRY_STATUSES or (resp.status_code == 200 and not content))
        ):
            reason = f"HTTP {resp.status_code}" if resp.status_code != 200 else "empty response"
            if logs is not None:
                logs.append(
                    f"review: primary model '{send_model}' returned {reason}; retrying with {OPENROUTER_FALLBACK_MODEL}."
                )
            resp = await _post(http_client, OPENROUTER_FALLBACK_MODEL, False)
            if resp.status_code == 200:
                content = _content(resp)

        if resp.status_code != 200:
            snippet = _sanitize_error_snippet(resp, llm_key)
            raise LLMCallError(
                f"LLM call failed HTTP {resp.status_code}" + (f" ({snippet})" if snippet else "")
            )
        if not (content and content.strip()):
            raise LLMCallError("LLM returned empty content")
        return content
    finally:
        if own and hasattr(http_client, "aclose"):
            await http_client.aclose()


# ---------------------------------------------------------------------------
# Pass A: Structured Walkthrough
# ---------------------------------------------------------------------------


def _heuristic_effort(parsed_diff: ParsedDiff) -> int:
    churn = parsed_diff.total_additions + parsed_diff.total_deletions
    n_files = len(parsed_diff.files)
    if churn <= 30 and n_files <= 2:
        return 1
    if churn <= 150 and n_files <= 5:
        return 2
    if churn <= 400 and n_files <= 12:
        return 3
    if churn <= 1000 and n_files <= 25:
        return 4
    return 5


def _default_file_table(parsed_diff: ParsedDiff) -> list[dict[str, str]]:
    return [
        {
            "file": df.path,
            "change_summary": f"{df.status.capitalize()} (+{df.additions}/-{df.deletions})",
        }
        for df in parsed_diff.files[:40]
    ]


def _normalize_walkthrough(data: dict[str, Any], parsed_diff: ParsedDiff) -> dict[str, Any] | None:
    summary = str(data.get("summary") or "").strip()
    if not summary:
        return None
    raw_effort = data.get("effort")
    try:
        effort = max(1, min(5, int(round(float(raw_effort))))) if raw_effort is not None else _heuristic_effort(parsed_diff)
    except (TypeError, ValueError, OverflowError):
        effort = _heuristic_effort(parsed_diff)

    file_table: list[dict[str, str]] = []
    raw_table = data.get("file_table")
    if isinstance(raw_table, list):
        for row in raw_table:
            if not isinstance(row, dict):
                continue
            fpath = str(row.get("file") or row.get("path") or "").strip()
            csum = str(row.get("change_summary") or row.get("summary") or "").strip()
            if fpath and csum:
                file_table.append({"file": fpath, "change_summary": csum[:400]})
    if not file_table:
        file_table = _default_file_table(parsed_diff)

    diagram = _strip_mermaid_fences(data.get("sequence_diagram"))
    return {
        "summary": summary[:4000],
        "effort": effort,
        "file_table": file_table,
        "sequence_diagram": diagram,
    }


def fallback_walkthrough(parsed_diff: ParsedDiff, reason: str = "") -> dict[str, Any]:
    """Deterministic walkthrough used when Pass A cannot run, so a flaky summary never blocks findings."""
    files = len(parsed_diff.files)
    summary = (
        f"Updated {files} file{'s' if files != 1 else ''} "
        f"(+{parsed_diff.total_additions}/-{parsed_diff.total_deletions} lines)."
    )
    if reason:
        summary += f" An AI summary was unavailable ({reason})."
    return {
        "summary": summary,
        "effort": _heuristic_effort(parsed_diff),
        "file_table": _default_file_table(parsed_diff),
        "sequence_diagram": None,
        "fallback_reason": f"deterministic summary — {reason}" if reason else "deterministic summary",
    }


async def generate_walkthrough(
    parsed_diff: ParsedDiff,
    pr_meta: dict[str, Any],
    *,
    budgeted_diff: str = "",
    cut_notes: Sequence[str] | None = None,
    config: dict[str, Any] | None = None,
    client: Any = None,
    llm_call: LLMCallable | None = None,
    logs: list[str] | None = None,
) -> dict[str, Any]:
    """Pass A: Generate structured PR walkthrough JSON (with tolerant extractor, 1 retry, and markdown fallback)."""
    repo = str(pr_meta.get("repo") or "owner/repo")
    pr_number = int(pr_meta.get("pr_number") or 0)
    title = str(pr_meta.get("title") or "").strip()
    description = str(pr_meta.get("body") or pr_meta.get("description") or "").strip()[:1500]
    diff_text = budgeted_diff or parsed_diff.raw
    notes_block = (
        "\nOmitted/truncated parts (do not speculate about them):\n- " + "\n- ".join(cut_notes[:10])
        if cut_notes
        else ""
    )

    system_msg = (
        f"{llm_router.UNTRUSTED_INPUT_POLICY}\n"
        "You are a senior software architect writing a concise PR walkthrough. "
        "Respond ONLY with valid JSON matching this exact schema:\n"
        '{"summary": string, "effort": integer 1..5, '
        '"file_table": [{"file": string, "change_summary": string}], '
        '"sequence_diagram": string | null}\n'
        "Rules:\n"
        "- `summary`: 2-4 crisp sentences summarizing intent, behavior changes, and risk.\n"
        "- `effort`: review complexity from 1 (trivial) to 5 (complex/high-risk).\n"
        "- `file_table`: one entry per changed file.\n"
        "- `sequence_diagram`: valid Mermaid `sequenceDiagram` ONLY when control flow across components changed meaningfully; otherwise null."
    )
    user_msg = (
        f"PR: {repo} #{pr_number} — {llm_router.untrusted_block('pr-title', title)}\n"
        + (f"Description:\n{llm_router.untrusted_block('pr-description', description)}\n\n" if description else "\n")
        + f"Changed files ({len(parsed_diff.files)}, +{parsed_diff.total_additions}/-{parsed_diff.total_deletions}): "
        + ", ".join(parsed_diff.paths[:30])
        + notes_block
        + f"\n\nDiff:\n{llm_router.untrusted_block('pr-diff', diff_text)}"
    )

    messages = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_msg},
    ]

    last_raw = ""
    for attempt in range(2):
        raw = await call_llm(
            messages,
            repo=repo,
            pr_number=pr_number,
            json_mode=True,
            client=client,
            llm_call=llm_call,
            logs=logs,
        )
        last_raw = raw or last_raw
        extracted = extract_json(raw)
        if isinstance(extracted, dict):
            normalized = _normalize_walkthrough(extracted, parsed_diff)
            if normalized is not None:
                return {**normalized, "fallback_reason": None}
        if attempt == 0:
            if logs is not None:
                logs.append("review: Pass A returned non-JSON walkthrough; retrying once with schema repair.")
            messages = [
                *messages,
                {"role": "assistant", "content": (raw or "")[:2000]},
                {
                    "role": "user",
                    "content": (
                        "Your previous reply could not be parsed as valid JSON. "
                        'Return ONLY a single JSON object: {"summary": "...", "effort": 2, '
                        '"file_table": [{"file": "...", "change_summary": "..."}], "sequence_diagram": null}.'
                    ),
                },
            ]

    # Markdown fallback after retry fails
    if logs is not None:
        logs.append("review: Pass A JSON retry failed; falling back to markdown walkthrough.")
    fallback_summary = last_raw.strip()[:4000] if last_raw.strip() else (
        f"Updated {len(parsed_diff.files)} file(s) (+{parsed_diff.total_additions}/-{parsed_diff.total_deletions} lines)."
    )
    return {
        "summary": fallback_summary,
        "fallback_reason": "structured walkthrough was unavailable",
        "effort": _heuristic_effort(parsed_diff),
        "file_table": _default_file_table(parsed_diff),
        "sequence_diagram": None,
    }


# ---------------------------------------------------------------------------
# Pass B: Structured Inline Findings
# ---------------------------------------------------------------------------


def _matching_path_instructions(
    config: dict[str, Any] | None,
    changed_paths: Sequence[str],
) -> list[tuple[str, str]]:
    if not config:
        return []
    raw_rules = config.get("path_instructions") or []
    matched: list[tuple[str, str]] = []
    for item in raw_rules:
        if not isinstance(item, dict):
            continue
        pat = str(item.get("path") or "").strip()
        instr = str(item.get("instructions") or "").strip()
        if not pat or not instr:
            continue
        if not changed_paths or any(_glob_matches(p, pat) for p in changed_paths):
            matched.append((pat, instr))
    return matched


def _format_memory_rules(memories: dict[str, Any] | None) -> str:
    if not isinstance(memories, dict):
        return ""
    rules = memories.get("rules") or []
    lines: list[str] = []
    for item in rules:
        if isinstance(item, dict):
            mid = str(item.get("id") or "").strip()
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            tag = f"[#{mid}]" if mid else "[rule]"
            blocking = " [BLOCKING]" if item.get("blocking") else ""
            lines.append(f"- {tag}{blocking} {text}")
        elif isinstance(item, str) and item.strip():
            lines.append(f"- {item.strip()}")
    if not lines:
        return ""
    return (
        "Repository memory rules (enforce these strictly and cite their ID in `learning_ids` when triggered):\n"
        + "\n".join(lines)
    )


def _format_dismissed_hints(memories: dict[str, Any] | None) -> str:
    if not isinstance(memories, dict):
        return ""
    dismissed = memories.get("dismissed") or []
    lines: list[str] = []
    for item in dismissed[:25]:
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            raw_scopes = item.get("scope_globs")
            scopes = [str(g).strip() for g in raw_scopes if str(g).strip()] if isinstance(raw_scopes, list) else []
            if text:
                if scopes and scopes != ["**"]:
                    scope_str = ", ".join(f"`{g}`" for g in scopes[:6])
                    lines.append(f"- [ONLY for paths matching {scope_str}] {text[:240]}")
                else:
                    lines.append(f"- {text[:240]}")
        else:
            text = str(item or "").strip()
            if text:
                lines.append(f"- {text[:240]}")
    if not lines:
        return ""
    return (
        "Previously dismissed false-positive patterns (DO NOT report these within their listed path scope; "
        "scoped dismissals apply ONLY to matching paths):\n"
        + "\n".join(lines)
    )


def _coerce_finding(raw: Any) -> dm.Finding | None:
    if isinstance(raw, dm.Finding):
        return raw
    if not isinstance(raw, dict):
        return None
    file_path = str(raw.get("file") or raw.get("path") or "").strip()
    title = str(raw.get("title") or "").strip()
    if not file_path or not title:
        return None

    # Accept `line` shorthand as fallback for start_line/end_line
    raw_start = raw.get("start_line")
    raw_end = raw.get("end_line")
    raw_line = raw.get("line")
    if raw_start is None and raw_line is not None:
        raw_start = raw_line
    if raw_end is None:
        raw_end = raw_start if raw_start is not None else raw_line
    if raw_start is None:
        raw_start = raw_end
    try:
        start_line = int(raw_start)
        end_line = int(raw_end)
    except (TypeError, ValueError):
        return None
    if start_line < 1 or end_line < 1:
        return None
    if start_line > end_line:
        start_line, end_line = end_line, start_line

    side = str(raw.get("side") or "RIGHT").strip().upper()
    if side not in ("LEFT", "RIGHT"):
        side = "RIGHT"

    sev_raw = str(raw.get("severity") or "minor").strip().lower()
    severity = _SEVERITY_ALIASES.get(sev_raw, "minor")

    cat_raw = str(raw.get("category") or "maintainability").strip().lower()
    category = _CATEGORY_ALIASES.get(cat_raw, "maintainability")

    body = str(raw.get("body") or raw.get("message") or "").strip()[:8000]
    raw_patch = raw.get("suggestion_patch")
    if raw_patch is None:
        raw_patch = raw.get("suggestion")
    suggestion_patch = str(raw_patch)[:8000] if isinstance(raw_patch, str) and raw_patch.strip() else None

    # Missing/unparseable confidence is UNKNOWN, not high confidence.
    # ``dm.Finding.confidence`` is a required float (ge=0.0), so unknown is
    # represented by the documented 0.0 sentinel: it fails every profile
    # floor in Pass C (chill 0.70 / assertive 0.50) and is counted as
    # dropped_low_confidence instead of silently passing as 0.75.
    # Non-finite values (NaN/inf) are still rejected outright below.
    raw_conf = raw.get("confidence")
    if isinstance(raw_conf, bool):
        # JSON true/false is not a confidence value (float(True) == 1.0
        # would fabricate certainty) — treat as unknown.
        parsed_conf = 0.0
    else:
        try:
            parsed_conf = float(raw_conf)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            # OverflowError: float(10**400) — a huge int from a malformed
            # model response is unknown confidence (0.0 sentinel), not a crash.
            parsed_conf = 0.0
    if not math.isfinite(parsed_conf):
        return None
    confidence = max(0.0, min(1.0, parsed_conf))

    source_raw = str(raw.get("source") or "llm").strip().lower()
    source = source_raw if source_raw in ("llm", "tool", "memory") else "llm"

    raw_evidence = raw.get("evidence")
    if isinstance(raw_evidence, list):
        raw_evidence = "\n".join(str(x) for x in raw_evidence)
    evidence = str(raw_evidence)[:2000] if isinstance(raw_evidence, str) and raw_evidence.strip() else None

    raw_scenario = raw.get("failure_scenario")
    failure_scenario = (
        str(raw_scenario).strip()[:1000]
        if isinstance(raw_scenario, str) and raw_scenario.strip()
        else None
    )

    raw_lids = raw.get("learning_ids") or []
    learning_ids: list[str] = []
    if isinstance(raw_lids, (str, int)):
        raw_lids = [raw_lids]
    if isinstance(raw_lids, list):
        for lid in raw_lids:
            cleaned = str(lid or "").strip().lstrip("#")
            if cleaned and cleaned not in learning_ids:
                learning_ids.append(cleaned)

    try:
        return dm.Finding(
            file=file_path[:500],
            start_line=start_line,
            end_line=end_line,
            side=side,  # type: ignore[arg-type]
            severity=severity,  # type: ignore[arg-type]
            category=category,  # type: ignore[arg-type]
            title=title[:200],
            body=body,
            suggestion_patch=suggestion_patch,
            confidence=confidence,
            source=source,  # type: ignore[arg-type]
            state="open",
            learning_ids=learning_ids,
            evidence=evidence,
            failure_scenario=failure_scenario,
        )
    except Exception:
        return None


def _extract_findings_list(extracted: Any) -> list[dm.Finding] | None:
    if isinstance(extracted, list):
        items = extracted
    elif isinstance(extracted, dict):
        raw_items = extracted.get("findings")
        if raw_items is None and extracted.get("issues") is not None:
            raw_items = extracted.get("issues")
        if not isinstance(raw_items, list):
            return None
        items = raw_items
    else:
        return None

    out: list[dm.Finding] = []
    for item in items:
        coerced = _coerce_finding(item)
        if coerced is not None:
            out.append(coerced)
    return out


async def generate_findings(
    parsed_diff: ParsedDiff,
    pr_meta: dict[str, Any],
    *,
    budgeted_diff: str = "",
    cut_notes: Sequence[str] | None = None,
    config: dict[str, Any] | None = None,
    memories: dict[str, Any] | None = None,
    focus: Sequence[str] | None = None,
    focused: bool = False,
    client: Any = None,
    llm_call: LLMCallable | None = None,
    logs: list[str] | None = None,
) -> list[dm.Finding]:
    """Pass B: Emit strict-schema `Finding[]` grounded in the line-numbered diff,
    path_instructions, review profile, and repository memory.

    ``focus`` names the specialist roles whose guidance this pass should carry
    (see :data:`ROLE_FOCUS`). The general review passes every role the diff
    touches, so one call still covers security/performance/regression depth;
    a specialist pass sets ``focused=True`` and passes exactly one role, which
    also changes the prompt header (see :func:`focus_block`).
    """
    cfg = config or {}
    repo = str(pr_meta.get("repo") or "owner/repo")
    pr_number = int(pr_meta.get("pr_number") or 0)
    title = str(pr_meta.get("title") or "").strip()
    profile = str(cfg.get("profile") or "chill").strip().lower()
    if profile not in PROFILE_THRESHOLDS:
        profile = "chill"

    base_prompt = str(cfg.get("system_prompt") or "").strip() or DEFAULT_SYSTEM_PROMPT
    profile_guidance = (
        "Review profile (assertive): catch bugs, security issues, performance regressions, "
        "maintainability problems, missing edge-case tests, and concrete polish improvements."
        if profile == "assertive"
        else "Review profile (chill): prioritize high-confidence bugs, security vulnerabilities, "
        "data-loss/crash risks, and major design flaws. Avoid minor style nitpicks."
    )

    sections: list[str] = [
        base_prompt,
        llm_router.UNTRUSTED_INPUT_POLICY,
        profile_guidance,
        (
            "Respond ONLY with valid JSON matching this strict schema:\n"
            '{"findings": [{"file": "path/to/file.py", "start_line": 10, "end_line": 12, '
            '"side": "RIGHT", "severity": "critical|major|minor|nit", '
            '"category": "bug|security|perf|maintainability|style|test|docs", '
            '"title": "Short specific title", "body": "Concrete impact & explanation", '
            '"evidence": "the exact diff line(s) the claim rests on, copied verbatim without [R..] prefixes", '
            '"failure_scenario": "concrete input/state -> observable wrong result, e.g. \'empty `items` -> index panic at L42\'", '
            '"suggestion_patch": "exact replacement code for start_line..end_line or null (NO markdown fences)", '
            '"confidence": 0.85, "learning_ids": []}]}\n'
            "Strict accuracy rules:\n"
            "1. Only report lines that appear in the diff below. Use the explicit `[R<line>]` numbers with `side: \"RIGHT\"` "
            "(or `[L<line>]` for deleted lines with `side: \"LEFT\"`).\n"
            "2. Keep `start_line` and `end_line` inside the SAME hunk.\n"
            "3. When providing `suggestion_patch`, supply exact drop-in replacement lines for `start_line..end_line` with NO backticks.\n"
            "4. Report each root cause once, on the line where the fix belongs. Give `confidence` >= 0.8 only when you "
            "can state the concrete input or state that triggers the bug; use 0.5-0.7 for plausible but unverified concerns.\n"
            "5. Never invent code outside the diff. If correctness depends on code you cannot see, lower the confidence "
            "and say what to verify instead of asserting a defect.\n"
            "6. `evidence` is REQUIRED: copy, character for character, the line(s) of the diff your claim is about. "
            "Findings whose evidence is not found verbatim in the diff are discarded, and every finding is "
            "independently fact-checked against the full file before it is posted.\n"
            "7. Before claiming something is missing (a clamp, guard, null check, error propagation, cleanup, "
            "event handling), search the diff for it. If it is present anywhere in the shown code, do not report it. "
            "Do not claim how a library, OS API or framework behaves unless the diff itself shows it.\n"
            "8. Do not report intentional behaviour, style preferences, refactors, or requests for more tests as bugs.\n"
            "9. Every finding must be an actionable defect the author should change. Never emit a finding whose "
            "conclusion is that the code is correct, safe, or needs no change (e.g. \"race analysis: no bug\", "
            "\"this is fine but…\"), and never emit walkthroughs, observations, or FYIs as findings.\n"
            "10. `failure_scenario` is REQUIRED for bug/security/perf findings: the concrete input or state that "
            "triggers the problem and the observable wrong result. Before writing it, check that the triggering "
            "state is actually reachable given the code shown (e.g. a filtered list can never be longer than the list "
            "it was filtered from; a value checked a few lines earlier cannot be null). If you cannot name a "
            "reachable trigger, do not report the finding.\n"
            "11. Severity must match the real impact you can demonstrate, not the worst case you can imagine. "
            "Wasted work or redundant I/O with no wrong output is `perf`/`minor`, not a correctness bug.\n"
            "12. If no real issues exist, return `{\"findings\": []}`. An empty review is a good review."
        ),
    ]

    focus_section = focus_block(focus, specialist=focused)
    if focus_section:
        sections.append(focus_section)

    matched_instr = _matching_path_instructions(cfg, parsed_diff.paths)
    if matched_instr:
        sections.append(
            "Path-specific repository instructions:\n"
            + "\n".join(f"- `{pat}`: {instr}" for pat, instr in matched_instr)
        )

    mem_rules_block = _format_memory_rules(memories)
    if mem_rules_block:
        sections.append(mem_rules_block)

    dismissed_block = _format_dismissed_hints(memories)
    if dismissed_block:
        sections.append(dismissed_block)

    diff_for_prompt = budgeted_diff or parsed_diff.render_numbered()
    notes_block = (
        "\nOmitted/truncated parts (do not speculate about them):\n- " + "\n- ".join(cut_notes[:10])
        if cut_notes
        else ""
    )

    description = str(pr_meta.get("body") or pr_meta.get("description") or "").strip()[:1500]
    intent_block = (
        "\nPR description (the author's stated intent; flag code that contradicts it):\n"
        f"{llm_router.untrusted_block('pr-description', description)}\n"
        if description
        else ""
    )
    user_msg = (
        f"Review pull request {llm_router.untrusted_block('pr-title', title)} in {repo} #{pr_number}.\n"
        f"sha={pr_meta.get('sha', '')} action={pr_meta.get('action', '')}"
        + intent_block
        + notes_block
        + f"\n\nLine-numbered diff:\n{llm_router.untrusted_block('pr-diff', diff_for_prompt)}"
    )

    messages = [
        {"role": "system", "content": "\n\n".join(sections)},
        {"role": "user", "content": user_msg},
    ]

    for attempt in range(2):
        raw = await call_llm(
            messages,
            repo=repo,
            pr_number=pr_number,
            json_mode=True,
            client=client,
            llm_call=llm_call,
            logs=logs,
        )
        extracted = extract_json(raw)
        findings = _extract_findings_list(extracted)
        if findings is not None:
            return findings
        if attempt == 0:
            if logs is not None:
                logs.append("review: Pass B returned non-JSON findings; retrying once with schema repair.")
            messages = [
                *messages,
                {"role": "assistant", "content": (raw or "")[:2000]},
                {
                    "role": "user",
                    "content": (
                        "Your response was not valid JSON. Return ONLY `{\"findings\": [...]}` "
                        "matching the schema above (or `{\"findings\": []}` if no issues)."
                    ),
                },
            ]

    if logs is not None:
        logs.append("review: Pass B JSON retry failed; aborting review generation.")
    raise LLMCallError("Pass B failed to return valid structured findings after retry")


# ---------------------------------------------------------------------------
# Pass C: Deterministic Verifier & Filter
# ---------------------------------------------------------------------------


def _normalize_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for word in re.findall(r"[a-z0-9_]+", (text or "").lower()):
        if len(word) < 3 or word in _STOP_WORDS:
            continue
        # Light plural normalization so "docstrings" matches "docstring"
        if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        tokens.add(word)
    return tokens


def _matches_dismissed_pattern(
    finding: dict[str, Any],
    code_span: str,
    fingerprint: str,
    dismissed_entries: Sequence[Any],
) -> bool:
    if not dismissed_entries:
        return False
    fpath = str(finding.get("file") or "")
    title = str(finding.get("title") or "")
    category = str(finding.get("category") or "")
    body = str(finding.get("body") or "")
    finding_stem = dm._title_stem(title)
    finding_text = f"{title} {category} {body} {code_span}".lower()
    finding_tokens = _normalize_tokens(f"{title} {category} {body} {code_span}")

    for entry in dismissed_entries:
        if isinstance(entry, dict):
            scope_globs = entry.get("scope_globs")
            if isinstance(scope_globs, list) and scope_globs:
                if not any(_glob_matches(fpath, str(g)) for g in scope_globs if g):
                    continue
            if entry.get("fingerprint") and str(entry["fingerprint"]) == fingerprint:
                return True
            pattern_text = str(entry.get("text") or "").strip()
        else:
            pattern_text = str(entry or "").strip()

        if not pattern_text:
            continue

        pattern_low = pattern_text.lower()
        # 1. Fingerprint or full title stem match
        if fingerprint and fingerprint in pattern_low:
            return True
        if finding_stem and len(finding_stem.split()) >= 2 and finding_stem in pattern_low:
            return True

        pattern_stem = dm._title_stem(pattern_text)
        if pattern_stem and len(pattern_stem.split()) >= 2 and pattern_stem in finding_text:
            return True

        # 2. Meaningful token overlap check
        pattern_tokens = _normalize_tokens(pattern_text)
        if not pattern_tokens:
            continue
        shared = pattern_tokens & finding_tokens
        if len(pattern_tokens) == 1:
            only = next(iter(pattern_tokens))
            if len(only) >= 4 and only in _normalize_tokens(f"{title} {code_span}"):
                return True
        else:
            overlap = len(shared) / len(pattern_tokens)
            if len(shared) >= 2 and overlap >= 0.6:
                return True
    return False


def _validate_and_align_location(
    df: DiffFile,
    start_line: int,
    end_line: int,
    side: str,
    suggestion_patch: str | None,
) -> tuple[int, int, str, str | None] | None:
    """Validate `(start_line, end_line, side)` against `df` so GitHub Review API won't 422."""
    orig_start, orig_end, orig_side = start_line, end_line, side
    valid = df.valid_lines(side)

    if end_line not in valid:
        # Common LLM mistake: flagging a deleted line with side="RIGHT"
        if side == "RIGHT" and end_line in df.deleted_lines:
            side = "LEFT"
            valid = df.valid_lines(side)
        elif suggestion_patch is None:
            nearest = df.nearest_valid_line(end_line, side, max_distance=2)
            if nearest is None:
                return None
            end_line = nearest
            start_line = nearest
        else:
            # Never silently snap a committable suggestion patch to another line
            return None

    hunk = df.hunk_for_line(end_line, side)
    if hunk is None:
        return None

    hunk_valid = hunk.valid_lines(side)
    if start_line > end_line:
        start_line = end_line

    if start_line != end_line and start_line not in hunk_valid:
        # GitHub requires start_line and end_line to be in the SAME hunk.
        in_range = sorted(ln for ln in hunk_valid if start_line <= ln <= end_line)
        if in_range:
            start_line = in_range[0]
        else:
            start_line = end_line

    # Clear any suggestion patch whenever verification altered start, end, or side,
    # even for single-line patches (a 1-line patch could have been meant to replace a range).
    if (start_line, end_line, side) != (orig_start, orig_end, orig_side):
        suggestion_patch = None

    # Drop no-op suggestion patches identical to current code
    if suggestion_patch is not None and side == "RIGHT":
        existing_code = df.code_span(start_line, end_line, side)
        if existing_code and suggestion_patch == existing_code:
            suggestion_patch = None

    return start_line, end_line, side, suggestion_patch


def verify_and_filter_findings(
    raw_findings: Sequence[dm.Finding | dict[str, Any]],
    parsed_diff: ParsedDiff,
    *,
    anchor_diff: ParsedDiff | None = None,
    profile: str = "chill",
    memories: dict[str, Any] | None = None,
    existing_findings: Sequence[dict[str, Any]] | None = None,
    existing_fingerprints: set[str] | None = None,
    stats: dict[str, int] | None = None,
    require_evidence: bool = False,
    defer_batch_selection: bool = False,
) -> list[dict[str, Any]]:
    """Pass C: Deterministic verifier and noise filter.

    - With ``require_evidence``, an LLM finding whose quoted ``evidence`` does
      not appear verbatim in that file's diff is dropped as ungrounded
      (``dropped_ungrounded``).

    - Validates `(file, end_line, side)` exists in `ParsedDiff` (adjusting minor non-suggestion
      offsets or dropping out-of-diff hallucinations so GitHub Review API won't HTTP 422).
    - Strips code fences from `suggestion_patch`.
    - Enforces profile thresholds (`chill`: confidence >= 0.70, max 2 nits;
      `assertive`: confidence >= 0.50, max 6 nits; `chill` also drops pure style nits).
    - Suppresses findings matching `memories["dismissed"]` patterns.
    - Computes `datamodel.finding_fingerprint` and dedupes against previously stored
      open/dismissed findings for the PR. Unless ``defer_batch_selection`` is set,
      also dedupes within the batch and applies the nit cap.
    """
    prof = (profile or "chill").strip().lower()
    limits = PROFILE_THRESHOLDS.get(prof, PROFILE_THRESHOLDS["chill"])
    min_conf: float = limits["min_confidence"]
    drop_style_nits: bool = bool(limits.get("drop_style_nits"))

    counters = stats if stats is not None else {}
    for k in (
        "input",
        "dropped_invalid",
        "dropped_out_of_diff",
        "dropped_low_confidence",
        "dropped_dismissed",
        "dropped_duplicate",
        "dropped_nit_cap",
        "dropped_style_nit",
        "dropped_ungrounded",
        "dropped_low_value",
        "dropped_non_actionable",
        "dropped_no_scenario",
        "kept",
    ):
        counters.setdefault(k, 0)

    # Collect previously stored open or dismissed fingerprints (skip undelivered ones so retries can publish them)
    prior_fps: set[str] = set(existing_fingerprints or ())
    for item in existing_findings or ():
        if not isinstance(item, dict):
            continue
        if item.get("delivered") is False:
            continue
        state = str(item.get("state") or "open").lower()
        if state not in ("open", "dismissed"):
            continue
        fp = str(item.get("fingerprint") or "").strip()
        if fp:
            prior_fps.add(fp)
            continue
        # Fallback if a legacy record omitted stored fingerprint
        fpath = str(item.get("file") or "")
        df_prev = parsed_diff.get_file(fpath)
        span = ""
        if df_prev is not None:
            try:
                span = df_prev.code_span(
                    int(item.get("start_line") or 1),
                    int(item.get("end_line") or item.get("start_line") or 1),
                    str(item.get("side") or "RIGHT"),
                )
            except (TypeError, ValueError):
                span = ""
        if fpath and item.get("category") and item.get("title"):
            prior_fps.add(
                dm.finding_fingerprint(fpath, span, str(item["category"]), str(item["title"]))
            )

    dismissed_entries = (
        list(memories.get("dismissed") or []) if isinstance(memories, dict) else []
    )

    candidates: list[dict[str, Any]] = []
    for raw in raw_findings:
        counters["input"] += 1
        coerced = _coerce_finding(raw)
        if coerced is None:
            counters["dropped_invalid"] += 1
            continue

        df = parsed_diff.get_file(coerced.file)
        if df is None or df.is_binary:
            counters["dropped_out_of_diff"] += 1
            continue

        clean_patch = strip_code_fences(coerced.suggestion_patch)
        aligned = _validate_and_align_location(
            df,
            coerced.start_line,
            coerced.end_line,
            coerced.side,
            clean_patch,
        )
        if aligned is None:
            counters["dropped_out_of_diff"] += 1
            continue

        start_line, end_line, side, final_patch = aligned

        # A suggestion patch carrying a redaction placeholder must never be
        # committed/published as-is: the model saw redacted prompt content and
        # copied ``[REDACTED]`` into committable code. Drop the finding rather
        # than strip/keep the patch (counted under dropped_low_confidence —
        # the existing stats schema has no dedicated redacted-patch bucket).
        if final_patch and "[REDACTED" in final_patch:
            counters["dropped_low_confidence"] += 1
            continue

        # When reviewing an incremental diff, validate the final anchor against the
        # full PR diff (`anchor_diff`) because GitHub interprets review comment
        # positions against the PR diff (not the incremental compare).
        if anchor_diff is not None:
            adf = anchor_diff.get_file(df.path, exact=True)
            if adf is None or adf.is_binary:
                counters["dropped_out_of_diff"] += 1
                continue
            pr_hunk = adf.hunk_for_line(end_line, side)
            if pr_hunk is None or start_line not in pr_hunk.valid_lines(side):
                counters["dropped_out_of_diff"] += 1
                continue
            # For LEFT anchors, require the full PR diff to actually show a deletion
            # at the LEFT endpoint (not merely a context line with matching text) and
            # ensure the deleted/old line text matches the PR merge base.
            if side == "LEFT":
                if end_line not in adf.deleted_lines:
                    counters["dropped_out_of_diff"] += 1
                    continue
                inc_code = df.code_span(start_line, end_line, "LEFT")
                pr_code = adf.code_span(start_line, end_line, "LEFT")
                if not pr_code or (inc_code and inc_code != pr_code):
                    counters["dropped_out_of_diff"] += 1
                    continue

        # Unknown confidence (0.0 sentinel from _coerce_finding, or a None if
        # the model ever allows it) must fail the floor, never crash/pass.
        conf_value = getattr(coerced, "confidence", None)
        if conf_value is None or conf_value < min_conf:
            counters["dropped_low_confidence"] += 1
            continue
        if drop_style_nits and coerced.severity == "nit" and coerced.category == "style":
            counters["dropped_style_nit"] += 1
            continue
        if is_low_value_finding(coerced, prof):
            counters["dropped_low_value"] += 1
            continue
        if is_non_actionable_finding(coerced):
            counters["dropped_non_actionable"] += 1
            continue
        # The real publish path (require_evidence) also wants a concrete
        # trigger for defect categories: "analysis" with no reachable failure
        # is not a review comment. Only very confident findings may omit it
        # (Pass D then has to establish the trigger itself).
        if (
            require_evidence
            and coerced.source == "llm"
            and coerced.category in _SCENARIO_CATEGORIES
            and coerced.severity != "nit"
            and not (coerced.failure_scenario or "").strip()
            and conf_value < _NO_SCENARIO_MIN_CONFIDENCE
        ):
            counters["dropped_no_scenario"] += 1
            continue
        # A quote that is not in the diff proves the model described code it
        # imagined. A missing quote is tolerated here; Pass D fact-checks it.
        if (
            require_evidence
            and coerced.source == "llm"
            and coerced.evidence
            and not factcheck.evidence_supported(df, coerced.evidence, redact=redaction.redact_text)
        ):
            counters["dropped_ungrounded"] += 1
            continue

        code_span = df.code_span(start_line, end_line, side)
        fp = dm.finding_fingerprint(df.path, code_span, coerced.category, coerced.title)

        finding_dict: dict[str, Any] = {
            "file": df.path,
            "start_line": start_line,
            "end_line": end_line,
            "side": side,
            "severity": coerced.severity,
            "category": coerced.category,
            "title": coerced.title,
            "body": coerced.body,
            "suggestion_patch": final_patch,
            "confidence": round(float(coerced.confidence), 3),
            "source": coerced.source,
            "state": "open",
            "learning_ids": list(coerced.learning_ids),
            "evidence": coerced.evidence,
            "failure_scenario": coerced.failure_scenario,
            "code_span": str(code_span or "")[:8000],
            "fingerprint": fp,
        }

        if _matches_dismissed_pattern(finding_dict, code_span, fp, dismissed_entries):
            counters["dropped_dismissed"] += 1
            continue

        if fp in prior_fps:
            counters["dropped_duplicate"] += 1
            continue

        candidates.append(finding_dict)

    if defer_batch_selection:
        counters["kept"] = len(candidates)
        return candidates
    return select_finding_batch(candidates, profile=profile, stats=counters)


def select_finding_batch(
    candidates: list[dict[str, Any]],
    *,
    profile: str,
    stats: dict[str, int],
    fact_checked: bool = False,
) -> list[dict[str, Any]]:
    """Apply batch dedupe and the nit cap to validated candidates."""
    prof = (profile or "chill").strip().lower()
    max_nits = PROFILE_THRESHOLDS.get(prof, PROFILE_THRESHOLDS["chill"])["max_nits"]

    def unconfirmed(finding: dict[str, Any]) -> bool:
        return fact_checked and finding.get("source") == "llm" and "fact_check" not in finding

    # Unconfirmed LLM findings kept during an outage cannot take a tool's slot.
    # Otherwise prefer higher severity and richer context on the same line.
    candidates = sorted(
        candidates,
        key=lambda f: (
            unconfirmed(f),
            _SEVERITY_ORDER.get(f["severity"], 9),
            1 if f.get("source") == "tool" else 0,
            -float(f["confidence"]),
            f["file"],
            int(f["start_line"]),
        )
    )

    verified: list[dict[str, Any]] = []
    seen_batch_fps: set[str] = set()
    seen_slots: set[tuple[str, int, str]] = set()
    tool_slots: set[tuple[str, int, str]] = set()
    nit_count = 0

    stats.setdefault("dropped_low_value", 0)
    stats.setdefault("dropped_duplicate", 0)
    stats.setdefault("dropped_nit_cap", 0)
    for item in candidates:
        # Pass D can downgrade an overstated severity; re-check the profile bar.
        if is_low_value_finding(item, prof):
            stats["dropped_low_value"] += 1
            continue
        fp = item["fingerprint"]
        if fp in seen_batch_fps:
            stats["dropped_duplicate"] += 1
            continue
        # Avoid double-commenting when both LLM and static scanner flag the same (file, line, category)
        slot = (item["file"], int(item["end_line"]), item["category"])
        if (item.get("source") == "tool" and slot in seen_slots) or (
            unconfirmed(item) and slot in tool_slots
        ):
            stats["dropped_duplicate"] += 1
            continue
        if item["severity"] == "nit":
            if nit_count >= max_nits:
                stats["dropped_nit_cap"] += 1
                continue
            nit_count += 1
        seen_batch_fps.add(fp)
        seen_slots.add(slot)
        if item.get("source") == "tool":
            tool_slots.add(slot)
        verified.append(item)

    stats["kept"] = len(verified)
    return verified


# ---------------------------------------------------------------------------
# Pre-merge custom checks & linked-issue requirements evaluator
# ---------------------------------------------------------------------------

_LINKED_ISSUE_RE = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d{1,9})\b"
)


def extract_linked_issue_numbers(title: str = "", body: str = "", *, limit: int = 5) -> list[int]:
    """Extract referenced GitHub issue numbers (`Fixes #123`, `Closes #45`, etc.) from PR metadata."""
    seen: list[int] = []
    for text in (title or "", body or ""):
        for match in _LINKED_ISSUE_RE.finditer(text):
            try:
                num = int(match.group(1))
            except ValueError:
                continue
            if num > 0 and num not in seen:
                seen.append(num)
                if len(seen) >= limit:
                    return seen
    return seen


def _coerce_passed(value: Any) -> bool | None:
    """Strictly parse an evaluator ``passed`` value; ``None`` means unusable."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "pass", "passed", "yes"):
            return True
        if lowered in ("false", "fail", "failed", "no"):
            return False
    return None


def _unevaluated_check(check: dict[str, str], reason: str) -> dict[str, Any]:
    """Result row for a configured check the evaluator could not decide.

    Blocking (``mode: error``) checks fail closed; warnings stay unknown.
    """
    blocking = check.get("mode") == "error"
    return {
        "name": check["name"],
        "mode": check["mode"],
        "passed": False if blocking else None,
        "evaluated": False,
        "detail": (f"Not evaluated: {reason}." + (" Blocking until re-evaluated." if blocking else ""))[:240],
    }


async def evaluate_pre_merge_checks(
    parsed_diff: ParsedDiff,
    pr_meta: dict[str, Any],
    *,
    checks: Sequence[dict[str, Any]] = (),
    linked_issues: Sequence[dict[str, Any]] = (),
    budgeted_diff: str = "",
    client: Any = None,
    llm_call: LLMCallable | None = None,
    logs: list[str] | None = None,
) -> dict[str, Any]:
    """Evaluate `.pragent.yaml` custom `pre_merge_checks` and linked GitHub issues against the diff.

    Returns `{"checks": [...], "linked_issues": [...], "status": "done"|"skipped"|"failed", "reason": str}`.

    Fails *closed* for blocking checks: when the evaluator errors, returns
    non-JSON, omits a configured check, or returns an unparseable ``passed``
    value, every ``mode: error`` check is reported ``passed: False`` with
    ``evaluated: False`` so merge readiness cannot turn green on an evaluator
    outage. ``mode: warning`` checks are reported ``passed: None`` (unknown,
    non-blocking) in the same situations.
    """
    norm_checks: list[dict[str, str]] = []
    for raw in checks:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()[:120]
        instr = str(raw.get("instructions") or name).strip()[:1000]
        mode = "error" if str(raw.get("mode") or "").strip().lower() == "error" else "warning"
        if name:
            norm_checks.append({"name": name, "instructions": instr, "mode": mode})

    norm_issues: list[dict[str, Any]] = []
    for iss in linked_issues:
        if not isinstance(iss, dict):
            continue
        try:
            num = int(iss.get("number") or 0)
        except (TypeError, ValueError):
            continue
        if num <= 0:
            continue
        norm_issues.append({
            "number": num,
            "title": str(iss.get("title") or f"Issue #{num}").strip()[:200],
            "body": str(iss.get("body") or "").strip()[:800],
            "url": str(iss.get("html_url") or iss.get("url") or "").strip() or None,
        })

    if not norm_checks and not norm_issues:
        return {"checks": [], "linked_issues": [], "status": "skipped", "reason": "nothing configured"}

    repo = str(pr_meta.get("repo") or "owner/repo")
    pr_number = int(pr_meta.get("pr_number") or 0)
    title = str(pr_meta.get("title") or "").strip()
    description = str(pr_meta.get("body") or pr_meta.get("description") or "").strip()[:1500]
    diff_snippet = (budgeted_diff or parsed_diff.raw)[:18000]

    prompt_sections: list[str] = [
        f"PR: {repo} #{pr_number} — {llm_router.untrusted_block('pr-title', title)}",
        f"Changed files: {', '.join(parsed_diff.paths[:40])}",
    ]
    if description:
        prompt_sections.append(f"PR description:\n{llm_router.untrusted_block('pr-description', description)}")
    if norm_checks:
        check_lines = [
            f"- name={c['name']!r} (mode={c['mode']}): {c['instructions']}"
            for c in norm_checks
        ]
        prompt_sections.append("Custom pre-merge checks to evaluate:\n" + "\n".join(check_lines))
    if norm_issues:
        iss_lines = [
            f"- Issue #{i['number']}: "
            + llm_router.untrusted_block("issue", f"{i['title']}\n{i['body'] or '(no body)'}")
            for i in norm_issues
        ]
        prompt_sections.append("Linked issues to verify:\n" + "\n".join(iss_lines))
    prompt_sections.append(f"Diff:\n{llm_router.untrusted_block('pr-diff', diff_snippet)}")

    system_msg = (
        f"{llm_router.UNTRUSTED_INPUT_POLICY}\n"
        "You are a strict, fair release gate evaluator for a pull request. "
        "Respond ONLY with valid JSON matching this schema:\n"
        '{"checks": [{"name": string, "passed": boolean, "detail": string}], '
        '"linked_issues": [{"number": integer, "addressed": "yes"|"partial"|"no", "evidence": string}]}\n'
        "Rules:\n"
        "- Only mark a check `passed: false` when the PR clearly violates the check based on the diff/description.\n"
        "- Keep `detail` and `evidence` concise (under 160 chars)."
    )
    messages = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": "\n\n".join(prompt_sections)},
    ]

    try:
        raw = await call_llm(
            messages,
            repo=repo,
            pr_number=pr_number,
            json_mode=True,
            client=client,
            llm_call=llm_call,
            logs=logs,
        )
    except Exception as exc:
        if logs is not None:
            logs.append(
                f"review: pre-merge check evaluation failed ({type(exc).__name__}); "
                "blocking checks reported as not evaluated (fail closed)."
            )
        return {
            "checks": [_unevaluated_check(c, f"evaluator unavailable ({type(exc).__name__})") for c in norm_checks],
            "linked_issues": [],
            "status": "failed",
            "reason": f"{type(exc).__name__} from the model call",
        }

    extracted = extract_json(raw)
    if not isinstance(extracted, dict):
        if logs is not None:
            logs.append(
                "review: pre-merge check evaluator returned non-JSON; "
                "blocking checks reported as not evaluated (fail closed)."
            )
        return {
            "checks": [_unevaluated_check(c, "evaluator returned invalid JSON") for c in norm_checks],
            "linked_issues": [],
            "status": "failed",
            "reason": "the model returned non-JSON output",
        }

    check_meta = {c["name"].lower(): c for c in norm_checks}
    eval_checks: list[dict[str, Any]] = []
    seen_checks: set[str] = set()
    reported_checks: set[str] = set()
    check_rows = extracted.get("checks")
    for row in check_rows if isinstance(check_rows, list) else []:
        if not isinstance(row, dict):
            continue
        raw_detail = row.get("detail")
        if raw_detail is not None and not isinstance(raw_detail, str):
            continue
        rname = str(row.get("name") or "").strip()
        meta = check_meta.get(rname.lower())
        if meta is None:
            continue
        key = meta["name"].lower()
        if key in reported_checks:
            continue
        passed = _coerce_passed(row.get("passed"))
        if passed is None:
            eval_checks.append(_unevaluated_check(meta, "evaluator returned no usable pass/fail verdict"))
            reported_checks.add(key)
            continue
        reported_checks.add(key)
        seen_checks.add(key)
        eval_checks.append({
            "name": meta["name"],
            "mode": meta["mode"],
            "passed": passed,
            "evaluated": True,
            "detail": str(raw_detail or "").strip()[:240],
        })
    for meta in norm_checks:
        if meta["name"].lower() not in reported_checks:
            eval_checks.append(_unevaluated_check(meta, "evaluator did not report on this check"))

    issue_meta = {i["number"]: i for i in norm_issues}
    eval_issues: list[dict[str, Any]] = []
    seen_issues: set[int] = set()
    issue_rows = extracted.get("linked_issues")
    for row in issue_rows if isinstance(issue_rows, list) else []:
        if not isinstance(row, dict) or type(row.get("number")) is not int or not isinstance(row.get("evidence"), str):
            continue
        num = row["number"]
        meta = issue_meta.get(num)
        addressed = str(row.get("addressed") or "").strip().lower()
        if meta is None or num in seen_issues or addressed not in ("yes", "partial", "no"):
            continue
        seen_issues.add(num)
        eval_issues.append({
            "number": num,
            "title": meta["title"],
            "url": meta["url"],
            "addressed": addressed,
            "evidence": str(row.get("evidence") or "").strip()[:240],
        })

    missing_checks = len(check_meta.keys() - seen_checks)
    missing_issues = len(issue_meta.keys() - seen_issues)
    missing = []
    if missing_checks:
        missing.append(f"{missing_checks} configured check result(s)")
    if missing_issues:
        missing.append(f"{missing_issues} linked issue assessment(s)")
    return {
        "checks": eval_checks,
        "linked_issues": eval_issues,
        "status": "failed" if missing else "done",
        "reason": "missing valid results for " + " and ".join(missing) if missing else "",
    }
