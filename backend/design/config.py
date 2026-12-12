"""Which files a design agent should look at, and its settings."""
from __future__ import annotations

import re
from typing import Any, Iterable

try:  # cwd=backend (`uvicorn main:app`)
    from datamodel import DEFAULT_DESIGN_GLOBS, DesignSettings
except ImportError:  # pragma: no cover - repo-root layout
    from backend.datamodel import DEFAULT_DESIGN_GLOBS, DesignSettings  # type: ignore[no-redef]

_UI_SUFFIXES = (
    ".tsx", ".jsx", ".vue", ".svelte", ".astro",
    ".css", ".scss", ".sass", ".less",
    ".html", ".htm", ".svg",
)
_CONFIG_NAMES = (
    "tailwind.config.ts", "tailwind.config.js", "tailwind.config.mjs", "tailwind.config.cjs",
    "postcss.config.js", "postcss.config.mjs", "postcss.config.cjs",
)


def _strip_leading_rel(value: str) -> str:
    s = str(value or "").strip()
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def match_glob(path: str, pattern: str) -> bool:
    """Match a POSIX repo path against a glob supporting ``**`` and ``[...]``."""
    p = _strip_leading_rel(path)
    pat = _strip_leading_rel(pattern)
    if not p or not pat:
        return False
    parts: list[str] = ["^"]
    i = 0
    while i < len(pat):
        if pat.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif pat.startswith("**", i):
            parts.append(".*")
            i += 2
        elif pat[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            parts.append("[^/]")
            i += 1
        elif pat[i] == "[":
            end = pat.find("]", i + 1)
            if end != -1:
                inner = pat[i + 1:end]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                elif inner.startswith("^"):
                    inner = "\\" + inner
                parts.append(f"[{inner}]")
                i = end + 1
            else:
                parts.append(re.escape(pat[i]))
                i += 1
        else:
            parts.append(re.escape(pat[i]))
            i += 1
    parts.append("$")
    try:
        return bool(re.match("".join(parts), p))
    except re.error:
        return False


def is_ui_file(path: str, globs: Iterable[str] | None = None) -> bool:
    """True when a changed path is likely to affect rendered UI or theme."""
    clean = _strip_leading_rel(path)
    if not clean:
        return False
    lower = clean.lower()
    name = lower.rsplit("/", 1)[-1]
    if lower.endswith(_UI_SUFFIXES) or name in _CONFIG_NAMES:
        return True
    # Design tokens often live in theme/ or styles/ under any extension.
    if "/" not in lower and lower in _CONFIG_NAMES:
        return True
    return any(match_glob(clean, g) for g in (globs or DEFAULT_DESIGN_GLOBS))


def changed_ui_files(files: Iterable[dict[str, Any]], globs: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Filter GitHub PR file objects down to the design surface."""
    out: list[dict[str, Any]] = []
    for item in files:
        if not isinstance(item, dict):
            continue
        filename = str(item.get("filename") or item.get("path") or "").strip()
        previous_filename = str(item.get("previous_filename") or "").strip()
        if is_ui_file(filename, globs) or is_ui_file(previous_filename, globs):
            out.append(item)
    return out


def settings_from(agent_config: dict[str, Any]) -> DesignSettings:
    """Build DesignSettings from an agent config dict, tolerating legacy rows."""
    raw = agent_config.get("design") if isinstance(agent_config, dict) else None
    if isinstance(raw, DesignSettings):
        return raw
    if isinstance(raw, dict):
        try:
            return DesignSettings(**raw)
        except Exception:
            pass
    return DesignSettings()
