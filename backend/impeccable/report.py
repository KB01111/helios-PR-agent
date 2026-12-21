"""Turn raw `impeccable detect --json` findings into a PR-ready review."""
from __future__ import annotations

import hashlib
import re
from urllib.parse import quote
from collections import Counter
from typing import Any, Iterable

try:
    from sandboxes.safety import safe_label
except ImportError:  # pragma: no cover - repo-root layout
    from backend.sandboxes.safety import safe_label  # type: ignore[no-redef]

MARKER_PREFIX = "<!-- pr-agent-control:impeccable:"
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_RULE_ID = re.compile(r"^[A-Za-z0-9._-]{1,60}$")
_SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}


def impeccable_marker(agent_key: object) -> str:
    key = str(agent_key or "")
    label = safe_label(key, "pr-agent")
    if label == key and len(label) < 64 and "_" not in label and label != "pr-agent":
        return f"{MARKER_PREFIX}{label} -->"
    return f"{MARKER_PREFIX}v2:{hashlib.sha256(key.encode('utf-8')).hexdigest()} -->"


def added_lines(patch: str | None) -> set[int]:
    """Right-side line numbers added or modified by a unified-diff patch."""
    lines: set[int] = set()
    current = 0
    for raw in str(patch or "").splitlines():
        hunk = _HUNK.match(raw)
        if hunk:
            current = int(hunk.group(1))
            continue
        if not current:
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            lines.add(current)
            current += 1
        elif raw.startswith("-") or raw.startswith("\\"):
            continue
        else:
            current += 1
    return lines


def relativize(path: Any, roots: Iterable[str] = ()) -> str:
    """Repo-relative POSIX path from a detector path (absolute, ./-prefixed, or backslashed)."""
    value = str(path or "").replace("\\", "/").strip()
    for root in roots:
        base = str(root or "").replace("\\", "/").rstrip("/")
        if base and value.startswith(base + "/"):
            value = value[len(base) + 1:]
            break
    while value.startswith("./"):
        value = value[2:]
    return value


def _clip(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _match_known(value: str, known: list[str]) -> str:
    """Map a detector path (maybe absolute inside a sandbox) back to a scanned path."""
    best = ""
    for path in known:
        if (value == path or value.endswith("/" + path)) and len(path) > len(best):
            best = path
    return best or value


def normalize_findings(raw: Any, *, roots: Iterable[str] = (), prefix: str = "",
                       known: Iterable[str] = (), ignore_rules: Iterable[str] = ()) -> list[dict[str, Any]]:
    """Tolerantly normalize detector output; unknown shapes are skipped, not fatal."""
    ignored = {r for r in ignore_rules}
    known_paths = list(known)
    out: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        rule = str(item.get("antipattern") or item.get("rule") or item.get("id") or "").strip()
        if not _RULE_ID.fullmatch(rule) or rule in ignored:
            continue
        path = item.get("file") or item.get("path")
        if not isinstance(path, str) or not path.strip():
            continue  # cannot be attributed to a PR file
        file = _match_known(relativize(path, roots), known_paths)
        if prefix and file and file in known_paths:
            file = prefix + file
        raw_line = item.get("line")
        if isinstance(raw_line, bool):
            line = 0
        else:
            try:
                line = max(0, int(raw_line or 0))
            except (TypeError, ValueError):
                line = 0
        severity = str(item.get("severity") or "warning").lower()
        out.append({
            "rule": rule,
            "name": _clip(item.get("name") or rule, 120),
            "description": _clip(item.get("description"), 400),
            "severity": severity if severity in _SEVERITY_ORDER else "warning",
            "category": _clip(item.get("category") or "design", 40),
            "file": file,
            "line": line,
            "snippet": _clip(item.get("snippet"), 160),
        })
    return out


def build_review(findings: list[dict[str, Any]], files: list[dict[str, Any]], *,
                 scanned: int, max_listed: int = 15) -> dict[str, Any]:
    """Split findings into those on lines this PR touched vs. already-present ones."""
    patches = {str(f.get("filename") or ""): added_lines(f.get("patch")) for f in files}
    changed = set(patches)
    new: list[dict[str, Any]] = []
    existing: list[dict[str, Any]] = []
    elsewhere = 0
    seen: set[tuple] = set()
    for f in findings:
        key = (f["rule"], f["file"], f["line"], f["snippet"])
        if key in seen:
            continue
        seen.add(key)
        if f["file"] not in changed:
            elsewhere += 1
            continue
        added = patches.get(f["file"], set())
        # No patch (large/binary diff) means line attribution is unknown: treat as existing.
        (new if f["line"] in added else existing).append(f)

    def order(f: dict[str, Any]):
        return (_SEVERITY_ORDER.get(f["severity"], 1), f["file"], f["line"])

    new.sort(key=order)
    existing.sort(key=order)
    verdict = "warn" if new else "pass"
    if new:
        summary = (f"Impeccable flagged {len(new)} UI pattern{'s' if len(new) != 1 else ''} on lines "
                   f"this PR changes" + (f" and {len(existing)} already present in touched files." if existing else "."))
    elif existing:
        summary = (f"No new Impeccable findings on changed lines. {len(existing)} pre-existing "
                   f"finding{'s' if len(existing) != 1 else ''} in touched files.")
    else:
        summary = f"Impeccable found no UI anti-patterns in {scanned} scanned file{'s' if scanned != 1 else ''}."
    return {
        "verdict": verdict,
        "summary": summary,
        "scanned": scanned,
        "new": new[:max_listed],
        "new_total": len(new),
        "existing": existing[:max_listed],
        "existing_total": len(existing),
        "elsewhere": elsewhere,
        "rules": dict(Counter(f["rule"] for f in new).most_common(10)),
    }


def _loc(repo: str, sha: str, f: dict[str, Any]) -> str:
    file_path = str(f.get("file") or "").replace("\\", "/").lstrip("/")
    if not file_path or ".." in file_path.split("/"):
        return "(unknown file)"
    safe_label_path = file_path.replace("`", "'").replace("]", "")
    label = f"{safe_label_path}:{f['line']}" if f["line"] else safe_label_path
    anchor = f"#L{f['line']}" if f["line"] else ""
    return f"[`{label}`](https://github.com/{repo}/blob/{sha}/{quote(file_path, safe='/')}{anchor})"


def _table(repo: str, sha: str, items: list[dict[str, Any]]) -> list[str]:
    rows = ["| Rule | Where | Why it matters |", "| --- | --- | --- |"]
    for f in items:
        detail = _clip(f["description"], 200)
        if f["snippet"]:
            detail = f"`{f['snippet'].replace('`', chr(39))}` — {detail}"
        rows.append(f"| **{f['name'].replace('|', '/')}**<br><sub>`{f['rule']}`</sub> | "
                    f"{_loc(repo, sha, f)} | {detail.replace('|', '/')} |")
    return rows


def render_comment(*, agent_name: str, repo: str, sha: str, review: dict[str, Any], marker: str,
                   notes: list[str] | None = None) -> str:
    icon = {"pass": "✅", "warn": "🎨"}.get(review.get("verdict", ""), "🎨")
    lines = [
        marker,
        f"### {icon} Impeccable UI review",
        f"<sub>{_clip(agent_name, 80)} · [impeccable.style](https://impeccable.style) detector · "
        f"non-blocking · `{sha[:7]}`</sub>",
        "",
        review.get("summary", ""),
        "",
    ]
    if review["new"]:
        lines += ["#### On lines this PR changes", *_table(repo, sha, review["new"])]
        extra = review["new_total"] - len(review["new"])
        if extra > 0:
            lines.append(f"\n…and {extra} more.")
        lines.append("")
    if review["existing"]:
        lines += [
            f"<details><summary>{review['existing_total']} pre-existing in touched files</summary>\n",
            *_table(repo, sha, review["existing"]),
            "\n</details>",
            "",
        ]
    if review.get("elsewhere"):
        lines.append(f"<sub>{review['elsewhere']} finding(s) in untouched files were left out.</sub>")
    for note in notes or []:
        lines.append(f"<sub>{_clip(note, 300)}</sub>")
    lines.append("<sub>Suppress a rule for a value with `npx impeccable ignores add-value <rule> <value> --reason \"…\"`.</sub>")
    return "\n".join(lines).strip() + "\n"
