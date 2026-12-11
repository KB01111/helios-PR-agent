"""Credential redaction for text headed to external LLM providers.

``redact_text`` replaces well-known credential shapes (AWS key ids, GitHub
tokens, ``sk-`` style API keys, PEM private-key blocks, ``Bearer`` tokens and
hardcoded password/token assignments) with ``[REDACTED]``.

Wiring: ``review.pipeline.call_llm`` applies this to every message content
just before dispatch — the single choke point for the review pipeline's
LLM calls (Pass A / Pass B / pre-merge checks). It does NOT cover call
sites that POST to an LLM directly (e.g. ``autofix.service._generate_llm_edits``)
or non-LLM external sinks; those are unwired as of this change.

Patterns are intentionally local regexes (mirroring the secret rules in
``review/scanner.py``) so this module stays dependency-free and importable
from anywhere without cycles. Redaction is best-effort, not a guarantee:
unusual credential formats are not detected.
"""
from __future__ import annotations

import re

REDACTED = "[REDACTED]"

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)
_AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:ghp_[A-Za-z0-9]{30,}|gho_[A-Za-z0-9]{30,}|ghu_[A-Za-z0-9]{30,}"
    r"|ghs_[A-Za-z0-9]{30,}|ghr_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b"
)
_API_KEY_PREFIX_RE = re.compile(
    r"\b(?:sk-or-v1-[A-Za-z0-9]{20,}|sk-ant-[A-Za-z0-9_-]{20,}"
    r"|sk-proj-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9_-]{20,}"
    r"|sk_live_[A-Za-z0-9]{20,}|rk_live_[A-Za-z0-9]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{16,})\b"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}")
# Hardcoded assignment: keep `key = "` shape, replace only the literal value.
_ASSIGNMENT_RE = re.compile(
    r"""(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|db[_-]?password|password|passwd|token)(\s*[:=]\s*)(["'])[^"'\n]{8,}?(["'])"""
)


def redact_text(text: str | None) -> str:
    """Return ``text`` with credential-shaped substrings replaced by ``[REDACTED]``.

    Normal code (identifiers, env lookups, comparisons) is left unchanged.
    ``None`` becomes ``""``; non-str input is stringified first.
    """
    if text is None:
        return ""
    out = str(text)
    out = _PEM_BLOCK_RE.sub(REDACTED, out)
    out = _AWS_KEY_RE.sub(REDACTED, out)
    out = _GITHUB_TOKEN_RE.sub(REDACTED, out)
    out = _API_KEY_PREFIX_RE.sub(REDACTED, out)
    out = _BEARER_RE.sub(f"Bearer {REDACTED}", out)
    out = _ASSIGNMENT_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{REDACTED}{m.group(4)}",
        out,
    )
    return out
