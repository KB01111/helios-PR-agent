"""Independent verification of AI-generated fixes.

The AI Coding Agent that writes a fix is the worst possible judge of it: it
already believes the defect exists and that its patch addresses it. This module
asks a *separate* read-only pass -- same finding, the original lines, and the
candidate diff -- for a verdict, so "fixed" is never the fixer's own opinion.

Contract: strict JSON ``{"verdict", "confidence", "objections"}``; anything else
is an unparseable answer, which is reported as ``partial`` with the parse
failure as an objection. Never raises for provider trouble -- a verifier that
cannot answer is ``unavailable``, and the caller keeps the fix unverified.
"""
from __future__ import annotations

import contextlib
import difflib
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

try:  # cwd=backend / PYTHONPATH=backend
    import llm_router
    from redaction import redact_text
    from review.pipeline import extract_json
    from sandboxes.providers_review import (
        DEFAULT_LLM_MODEL,
        LEGACY_DEFAULT_LLM_MODELS,
        LLM_PROVIDERS,
        OPENROUTER_FALLBACK_MODEL,
        _OPENROUTER_RETRY_STATUSES,
        _extract_choice_content,
        adapt_llm_payload,
        llm_chat_request,
        llm_key_for,
        resolve_llm_provider,
    )
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import llm_router  # type: ignore[no-redef]
    from backend.redaction import redact_text  # type: ignore[no-redef]
    from backend.review.pipeline import extract_json  # type: ignore[no-redef]
    from backend.sandboxes.providers_review import (  # type: ignore[no-redef]
        DEFAULT_LLM_MODEL,
        LEGACY_DEFAULT_LLM_MODELS,
        LLM_PROVIDERS,
        OPENROUTER_FALLBACK_MODEL,
        _OPENROUTER_RETRY_STATUSES,
        _extract_choice_content,
        adapt_llm_payload,
        llm_chat_request,
        llm_key_for,
        resolve_llm_provider,
    )

__all__ = ["FixVerdict", "VERIFY_MARKER", "verify_fix", "verification_enabled"]

#: Marker so logs (and test fakes) can tell a verifier call from a fix call.
VERIFY_MARKER = "Independent fix verification:"

VERDICTS = ("fixed", "partial", "not_fixed")

_VERIFY_SYSTEM_PROMPT = (
    "You are PR Agent's independent fix verifier. You did NOT write this fix and you are not "
    "its author: decide from evidence whether it resolves the reported root cause without "
    "breaking surrounding behaviour.\n"
    f"{VERIFY_MARKER}\n"
    "Respond ONLY with a valid JSON object:\n"
    '{"verdict": "fixed|partial|not_fixed", "confidence": 0.0, '
    '"objections": ["concrete, actionable objection"]}\n'
    "Rules:\n"
    "1. `fixed` only when you can name the changed lines that remove the failure path the finding "
    "describes. A patch that merely renames, guards a symptom or moves the check elsewhere is `partial`.\n"
    "2. `not_fixed` when the defect described by the finding is still reachable from the new code.\n"
    "3. `partial` when the change helps but an objection remains, or when the evidence is insufficient.\n"
    "4. Objections must be about THIS change and cite the finding they answer. No refactor wishes, "
    "no style notes, no new findings of your own.\n"
    "5. `confidence` is your confidence in the verdict itself, 0.0-1.0. Do not inflate it.\n"
    "6. If the diff is empty, the verdict is `not_fixed` with the objection \"no change was produced\"."
)

_MAX_TEXT_CHARS = 12_000
_WINDOW_RADIUS = 25


@dataclass
class FixVerdict:
    """One verifier answer. ``verdict`` is always one of :data:`VERDICTS`."""

    verdict: str = "partial"
    confidence: float = 0.0
    objections: list[str] = field(default_factory=list)
    available: bool = True
    reason: str = ""

    @property
    def verified(self) -> bool:
        return self.available and self.verdict == "fixed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "confidence": self.confidence,
            "objections": list(self.objections),
            "available": self.available,
            "reason": self.reason,
        }


def verification_enabled() -> bool:
    """On by default; ``REVIEW_FIX_VERIFICATION=0`` turns it off."""
    return os.environ.get("REVIEW_FIX_VERIFICATION", "").strip().lower() not in (
        "0",
        "false",
        "off",
        "no",
    )


def _normalize_verdict(raw: Any) -> str:
    text = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if text in VERDICTS:
        return text
    if text in ("pass", "ok", "resolved", "complete", "completed", "true", "yes"):
        return "fixed"
    if text in ("fail", "failed", "unresolved", "no", "false", "broken"):
        return "not_fixed"
    return "partial"


def _window(text: str, ranges: list[tuple[int, int]], *, cap: int = _MAX_TEXT_CHARS) -> tuple[str, bool]:
    """Numbered excerpt covering ``ranges`` (1-based, inclusive), plus truncation flag."""
    lines = text.splitlines()
    if not lines:
        return "", False
    if not ranges:
        ranges = [(1, min(len(lines), _WINDOW_RADIUS * 2))]
    keep: set[int] = set()
    for start, end in ranges:
        lo = max(1, int(start) - _WINDOW_RADIUS)
        hi = min(len(lines), int(end) + _WINDOW_RADIUS)
        keep.update(range(lo, hi + 1))
    out: list[str] = []
    size = 0
    truncated = False
    previous = 0
    for number in sorted(keep):
        if number - previous > 1:
            out.append("...")
            size += 4
        line = f"{number}: {lines[number - 1]}"
        if size + len(line) + 1 > cap:
            truncated = True
            break
        out.append(line)
        size += len(line) + 1
        previous = number
    return "\n".join(out), truncated


def _diff(original: str, proposed: str, *, cap: int = _MAX_TEXT_CHARS) -> tuple[str, bool]:
    """Unified diff of proposed vs original (empty string when identical)."""
    if original == proposed:
        return "", False
    chunks = difflib.unified_diff(
        original.splitlines(keepends=True),
        proposed.splitlines(keepends=True),
        fromfile="before",
        tofile="after",
        n=3,
    )
    text = "".join(
        chunk if chunk.endswith("\n") else chunk + "\n\\ No newline at end of file\n"
        for chunk in chunks
    ).removesuffix("\n")
    if len(text) > cap:
        return text[:cap] + "\n... (diff truncated)", True
    return text, False


def _finding_ranges(findings: list[dict[str, Any]]) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for item in findings[:10]:
        try:
            start = int(item.get("start_line") or 1)
            end = int(item.get("end_line") or start)
        except (TypeError, ValueError):
            continue
        ranges.append((max(1, start), max(start, end)))
    return ranges


def _findings_block(findings: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in findings[:10]:
        lines.append(
            f"- [{item.get('severity', 'major')}/{item.get('category', 'bug')}] "
            f"{item.get('start_line')}-{item.get('end_line')}: "
            f"{redact_text(str(item.get('title') or ''))}"
        )
        body = redact_text(str(item.get("body") or ""))
        if body:
            lines.append(f"  {body[:1200]}")
        patch = item.get("suggestion_patch")
        if patch:
            lines.append("  Suggested patch from the reviewer:")
            lines.append("  " + redact_text(str(patch))[:1200].replace("\n", "\n  "))
    return "\n".join(lines) or "- (no finding detail provided)"


def _resolve_runtime() -> tuple[str, str, str, str]:
    provider = resolve_llm_provider(os.environ.get("LLM_PROVIDER"))
    model = os.environ.get("LLM_MODEL", "").strip()
    if not model or (
        provider != "openrouter"
        and (
            model == DEFAULT_LLM_MODEL
            or model in LEGACY_DEFAULT_LLM_MODELS
            or model.startswith("openrouter/")
        )
    ):
        model = LLM_PROVIDERS[provider]["default_model"]
    key, key_env = llm_key_for(provider)
    return provider, model, key, key_env


def _resolve_verifier_routes(
    generator_route: str | None = None,
) -> tuple[list[tuple[str, str, str, str]], str]:
    """Return ordered keyed ``(provider, model, key, key_env)`` verifier candidates.

    Considers every route in ``llm_router.route_chain()`` (so a configured
    fallback can verify when the primary has no key) and prefers routes distinct
    from ``generator_route`` for verifier independence.
    """
    chain = llm_router.route_chain()
    if not chain:
        p, m, k, ke = _resolve_runtime()
        return ([(p, m, k, ke)] if k else []), f"{ke} not configured"

    distinct: list[tuple[str, str, str, str]] = []
    same: list[tuple[str, str, str, str]] = []
    missing_envs: list[str] = []
    gen_norm = (generator_route or "").strip().lower()
    for route in chain:
        key, key_env = llm_key_for(route.provider)
        if not key:
            if key_env not in missing_envs:
                missing_envs.append(key_env)
            continue
        item = (route.provider, route.model, key, key_env)
        if gen_norm and f"{route.provider}:{route.model}".lower() == gen_norm:
            same.append(item)
        else:
            distinct.append(item)

    ordered = distinct + same
    if ordered:
        return ordered, ""
    if len(missing_envs) == 1:
        return [], f"{missing_envs[0]} not configured"
    return [], f"no keyed verifier route available ({', '.join(missing_envs) or 'unconfigured'})"


async def verify_fix(
    *,
    repo: str,
    pr_number: int,
    file_path: str,
    findings: list[dict[str, Any]],
    original: str,
    proposed: str,
    instruction: str = "",
    generator_route: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> FixVerdict:
    """Ask an independent pass whether ``proposed`` fixes ``findings`` in ``file_path``."""
    if original == proposed:
        return FixVerdict(
            verdict="not_fixed",
            confidence=1.0,
            objections=["no change was produced"],
            reason="unchanged",
        )

    excerpt, excerpt_truncated = _window(original, _finding_ranges(findings))
    diff_text, diff_truncated = _diff(original, proposed)
    if not diff_text:
        return FixVerdict(
            verdict="not_fixed",
            confidence=1.0,
            objections=["no change was produced"],
            reason="unchanged",
        )

    parts = [
        redact_text(f"Repository: {repo} (PR #{pr_number})"),
        redact_text(f"File: {file_path}"),
        "Reported finding(s) this fix must resolve:\n"
        + llm_router.untrusted_block("findings", _findings_block(findings)),
        "Code before the fix (numbered, windows around the findings):\n"
        + llm_router.untrusted_block("file-excerpt", f"```\n{redact_text(excerpt)}\n```"),
        "Candidate diff produced by the fixer:\n"
        + llm_router.untrusted_block("candidate-diff", f"```diff\n{redact_text(diff_text)}\n```"),
    ]
    if instruction.strip():
        parts.append(
            "The author also asked for:\n"
            + llm_router.untrusted_block("instruction", redact_text(instruction.strip())[:600])
        )
    if excerpt_truncated or diff_truncated:
        parts.append(
            "Note: the excerpt or diff above was truncated. If the decisive lines are missing, "
            "answer `partial` and say which lines you need."
        )

    candidates, missing_reason = _resolve_verifier_routes(generator_route=generator_route)
    if not candidates:
        return FixVerdict(
            verdict="partial",
            confidence=0.0,
            available=False,
            reason=missing_reason,
        )

    messages = [
        {"role": "system", "content": llm_router.with_untrusted_policy(_VERIFY_SYSTEM_PROMPT)},
        {"role": "user", "content": "\n\n".join(parts)},
    ]

    raw = ""
    last_reason = "verifier unavailable"
    client_cm = contextlib.nullcontext(client) if client is not None else httpx.AsyncClient(timeout=90.0)
    try:
        async with client_cm as http:
            for provider, model, key, _key_env in candidates:
                try:
                    llm_url, extra_headers, send_model = llm_chat_request(provider, model, repo, int(pr_number or 0))
                except ValueError as exc:
                    last_reason = str(exc)
                    continue
                headers = {
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                    **extra_headers,
                }
                payload: dict[str, Any] = {
                    "model": send_model,
                    "messages": messages,
                    "response_format": {"type": "json_object"},
                }
                if provider == "omniroute":
                    payload["stream"] = False
                try:
                    resp = await http.post(llm_url, headers=headers, json=adapt_llm_payload(llm_url, payload))
                    if resp.status_code in (400, 422):
                        payload.pop("response_format", None)
                        resp = await http.post(llm_url, headers=headers, json=adapt_llm_payload(llm_url, payload))
                    raw = _extract_choice_content(resp.json()) if resp.status_code == 200 else ""
                    if (
                        provider == "openrouter"
                        and send_model != OPENROUTER_FALLBACK_MODEL
                        and (resp.status_code in _OPENROUTER_RETRY_STATUSES or (resp.status_code == 200 and not raw))
                    ):
                        fallback = {"model": OPENROUTER_FALLBACK_MODEL, "messages": payload["messages"]}
                        resp = await http.post(llm_url, headers=headers, json=adapt_llm_payload(llm_url, fallback))
                        if resp.status_code == 200:
                            raw = _extract_choice_content(resp.json())
                    if resp.status_code == 200 and raw:
                        break
                    last_reason = f"verifier HTTP {resp.status_code}"
                    raw = ""
                except Exception as exc:
                    last_reason = f"verifier unavailable ({type(exc).__name__})"
                    raw = ""
    except Exception as exc:  # provider trouble is not a verdict
        return FixVerdict(
            verdict="partial",
            confidence=0.0,
            available=False,
            reason=f"verifier unavailable ({type(exc).__name__})",
        )

    if not raw:
        return FixVerdict(
            verdict="partial",
            confidence=0.0,
            available=False,
            reason=last_reason,
        )

    parsed = extract_json(raw)
    if not isinstance(parsed, dict):
        return FixVerdict(
            verdict="partial",
            confidence=0.0,
            objections=["the verifier returned output that was not valid JSON"],
            reason="unparseable verdict",
        )

    raw_verdict = parsed.get("verdict")
    raw_confidence = parsed.get("confidence")
    raw_objections = parsed.get("objections")
    if isinstance(raw_objections, str):
        raw_objections_list: list[Any] | None = [raw_objections]
    elif isinstance(raw_objections, list) and all(isinstance(item, str) for item in raw_objections):
        raw_objections_list = raw_objections
    else:
        raw_objections_list = None
    if (
        not isinstance(raw_verdict, str)
        or not raw_verdict.strip()
        or "confidence" not in parsed
        or isinstance(raw_confidence, bool)
        or not isinstance(raw_confidence, (int, float))
        or not math.isfinite(float(raw_confidence))
        or "objections" not in parsed
        or raw_objections_list is None
    ):
        return FixVerdict(
            verdict="partial",
            confidence=0.0,
            objections=["the verifier response missed required fields or used invalid field types"],
            reason="invalid verdict schema",
        )

    verdict = _normalize_verdict(raw_verdict)
    confidence = max(0.0, min(1.0, float(raw_confidence)))
    objections = [
        re.sub(r"\s+", " ", item).strip()[:400]
        for item in raw_objections_list
        if item.strip()
    ][:6]
    return FixVerdict(verdict=verdict, confidence=confidence, objections=objections)
