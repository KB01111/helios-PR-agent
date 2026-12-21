"""Credential redaction for text headed to external LLM providers.

``redact_text`` replaces well-known credential shapes (AWS key ids, GitHub
tokens, ``sk-`` style API keys, PEM private-key blocks, ``Bearer`` tokens and
hardcoded password/token assignments) with ``[REDACTED]``.

Wiring: ``review.pipeline.call_llm`` applies this to every message content
just before dispatch — the single choke point for the review pipeline's
LLM calls (Pass A / Pass B / pre-merge checks), including multipart list
content. ``autofix.service._generate_llm_edits`` redacts each prompt part
(file context with redacted lines omitted, findings, instruction, memories)
before dispatch. Other call sites that POST to an LLM directly or non-LLM
external sinks remain unwired.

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
    r"|xox[baprs]-[A-Za-z0-9-]{16,}"
    r"|AIza[0-9A-Za-z_-]{35,}"
    r"|glpat-[A-Za-z0-9_-]{20,})\b"
)
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}")
_BASIC_AUTH_RE = re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/=]{12,}")
# Embedded credentials in URLs (e.g. redis://default:secret@host or https://user:pass@host)
_URL_CRED_RE = re.compile(
    r"(?i)(\b[a-z][a-z0-9+.-]{1,15}://[^/\s:@\"']{1,64}:)([^/\s@\"']{1,256})(@)"
)
# Hardcoded assignment: keep `key = "` shape, replace only the literal value.
# The key may be quoted (JSON / dict / YAML forms such as ``"password": "..."``
# or ``{'api_key': '...'}``) and the separator is a single ``:`` or ``=`` —
# ``==`` comparisons (and ``:=``/``>=`` etc., whose first character is followed
# by ``=``/another operator char) are never treated as assignments. Values may
# be double-quoted, single-quoted (inner content replaced, quotes preserved) or
# an unquoted token; unquoted values that are function calls or attribute/item
# lookups (``get_password()``, ``os.environ[...]``, ``settings.X``) are left
# alone because the token is followed by ``(``, ``.`` or ``[``.
# The key alternation is credential-specific and the separator must follow the
# key directly (``token_type:`` / ``password_hint:`` do not match), so even
# short literal values are redacted: a 1-char quoted or 3-char unquoted value
# assigned to a credential key is treated as a secret, not prose.
_ASSIGNMENT_RE = re.compile(
    r"""(?ix)
    (?P<prefix>(?<![A-Za-z0-9_])["']?
        (?:api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token
        |client[_-]?secret|db[_-]?password|password|passwd|token)
        ["']?\s*[:=](?!=)(?![<>])\s*)
    (?:
        "(?P<dval>[^"\n]+?)"
        |'(?P<sval>[^'\n]+?)'
        |(?P<uval>(?![A-Za-z0-9_]+\s*\()[A-Za-z0-9][A-Za-z0-9_+\-/=]{2,})(?![\w.(\[])
    )
    """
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
    out = _JWT_RE.sub(REDACTED, out)
    out = _BEARER_RE.sub(f"Bearer {REDACTED}", out)
    out = _BASIC_AUTH_RE.sub(f"Basic {REDACTED}", out)
    out = _URL_CRED_RE.sub(rf"\1{REDACTED}\3", out)

    def _redact_assignment(m: re.Match[str]) -> str:
        prefix = m.group("prefix")
        if m.group("dval") is not None:
            return f'{prefix}"{REDACTED}"'
        if m.group("sval") is not None:
            return f"{prefix}'{REDACTED}'"
        return f"{prefix}{REDACTED}"

    out = _ASSIGNMENT_RE.sub(_redact_assignment, out)
    return out
