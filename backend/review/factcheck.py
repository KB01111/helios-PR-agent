"""Grounding and fact-checking for LLM review findings.

Pass C (``verify_and_filter_findings``) only proves a finding sits on a real
diff line. It never checks whether the *claim* is true, so a model can anchor
"scale is not clamped" on a line that reads ``.min(1.)`` and it gets posted.

This module adds two guards, both applied only to ``source == "llm"`` findings
(scanner/tool and memory findings are already deterministic):

1. ``evidence_supported`` — deterministic. Each finding must quote the code it
   rests on (``evidence``), and that quote must appear verbatim (whitespace
   normalized) in the diff for that file. A quote that is not in the diff means
   the model is describing code it imagined.
2. ``fact_check_findings`` — an adversarial LLM pass. A separate call sees each
   finding next to the actual code at the PR head (the full file when it can be
   fetched, else the diff hunks) and must answer CONFIRMED, REFUTED or
   UNVERIFIABLE, and may downgrade an overstated severity. Only CONFIRMED
   findings are published. If the verifier itself fails, only critical/major
   findings are kept (fail open) so an outage never silences a serious issue
   but also never lets unchecked nits through.
"""

from __future__ import annotations

import asyncio
import logging
import re
import urllib.parse
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

try:
    import llm_router
except ImportError:  # pragma: no cover - package import path
    from backend import llm_router  # type: ignore[no-redef]

from .diff import DiffFile, ParsedDiff

log = logging.getLogger("pr-agent.review.factcheck")

GITHUB_API = "https://api.github.com"

# Prefixes on lines in the numbered diff, such as "[R12] +" or "[L3] -".
_DIFF_PREFIX_RE = re.compile(r"^\s*\[[RL]\d+\]\s?[+\- ]?")
_MAX_FILE_CHARS = 40_000
_CONTEXT_RADIUS = 60  # lines either side of a finding when a file is too large
_BATCH = 10

VERDICTS = ("CONFIRMED", "REFUTED", "UNVERIFIABLE")

FactCheckCall = Callable[[list[dict[str, Any]]], Awaitable[str]]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _diff_lines(df: DiffFile) -> list[str]:
    lines: list[str] = []
    for hunk in df.hunks:
        for dl in hunk.lines:
            n = _norm(dl.content)
            if n:
                lines.append(n)
    return lines


def evidence_supported(
    df: DiffFile,
    evidence: str | None,
    *,
    redact: Callable[[str], str] | None = None,
) -> bool:
    """Require quoted lines to match the diff and contain enough code overall.

    Short lines must match exactly. Longer lines may match real substrings.
    """
    if redact is None:
        haystack = _diff_lines(df)
    else:
        # Redact the numbered diff as a whole, just as in the prompt, so
        # credentials spanning several lines are also replaced.
        haystack = [
            _norm(line[prefix.end():])
            for line in redact(df.render_numbered()).splitlines()
            if (prefix := _DIFF_PREFIX_RE.match(line))
        ]

    matched: set[str] = set()
    for raw in (evidence or "").splitlines():
        prefix = _DIFF_PREFIX_RE.match(raw)
        line = _norm(raw[prefix.end():] if prefix else raw)
        # A bare + or - can be real code or a copied diff marker. Try the
        # actual code first, and only strip the marker as a fallback.
        fragment = line[1:].lstrip() if not prefix and line.startswith(("+", "-")) else line
        if not line or fragment in ("...", "…"):
            continue
        for part in (line, fragment) if fragment and fragment != line else (line,):
            if part in haystack or (len(part) >= 6 and any(part in candidate for candidate in haystack)):
                matched.add(part)
                break
        else:
            return False

    return sum(len(line.replace(" ", "")) for line in matched if any(c.isalnum() for c in line)) >= 6


# ---------------------------------------------------------------------------
# Head file contents
# ---------------------------------------------------------------------------


async def fetch_head_files(
    client: Any,
    repo: str,
    paths: Sequence[str],
    head_sha: str,
    github_token: str,
    *,
    limit: int = 20,
    timeout_s: float = 30.0,
) -> dict[str, str]:
    """Best-effort raw file contents at ``head_sha``. Missing files are skipped."""
    out: dict[str, str] = {}
    if not (client and repo and head_sha and github_token):
        return out
    headers = {
        "Authorization": f"Bearer {github_token}",
        "Accept": "application/vnd.github.raw+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    sem = asyncio.Semaphore(5)

    async def _one(path: str) -> None:
        async with sem:
            try:
                resp = await client.get(
                    f"{GITHUB_API}/repos/{repo}/contents/{urllib.parse.quote(path)}",
                    params={"ref": head_sha},
                    headers=headers,
                )
                if resp.status_code == 200:
                    text = resp.text
                    if text and "\x00" not in text[:2048]:
                        out[path] = text
            except Exception as exc:  # network/timeout: verifier falls back to hunks
                log.debug("factcheck: could not fetch %s (%s)", path, type(exc).__name__)

    # Parallel and bounded overall, so slow GitHub responses cannot delay
    # publication; files that miss the deadline fall back to diff hunks.
    tasks = [asyncio.ensure_future(_one(p)) for p in list(dict.fromkeys(paths))[:limit]]
    if tasks:
        _, pending = await asyncio.wait(tasks, timeout=timeout_s)
        for t in pending:
            t.cancel()
    return out


def _numbered(lines: list[str], start: int) -> str:
    return "\n".join(f"{start + i:>5}| {line}" for i, line in enumerate(lines))


def _code_context(finding: dict[str, Any], df: DiffFile | None, contents: str | None) -> str:
    """The code the verifier judges against: head file (windowed if large) or hunks.

    LEFT-side findings point at the old file, and deleted lines are not in the
    head file, so they are judged against the diff hunks instead.
    """
    if contents and str(finding.get("side") or "RIGHT").upper() != "LEFT":
        lines = contents.splitlines()
        if len(contents) <= _MAX_FILE_CHARS:
            return f"Full file at PR head:\n{_numbered(lines, 1)}"
        start = max(1, int(finding.get("start_line") or 1) - _CONTEXT_RADIUS)
        end = min(len(lines), int(finding.get("end_line") or start) + _CONTEXT_RADIUS)
        return (
            f"File at PR head, lines {start}-{end} of {len(lines)} (rest omitted):\n"
            + _numbered(lines[start - 1 : end], start)
        )
    if df is not None:
        return "Diff hunks only (full file unavailable):\n" + df.render_numbered()
    return "(no code available)"


_SYSTEM = (
    "You are a skeptical senior engineer auditing another reviewer's comments before they are "
    "posted on a pull request. Most automated review comments that get rejected are rejected "
    "because they state something about the code that is not true: a value is said to be "
    "unclamped when it is clamped, an error is said to be dropped when it is propagated, a call "
    "is said to be missing when it is present, or a library is said to behave in a way it does "
    "not.\n\n"
    "The other common rejection is a comment that is true but useless: an analysis that ends in "
    "\"no bug\", an observation with nothing to change, a scenario that cannot actually happen, or "
    "a minor inefficiency dressed up as a correctness bug.\n\n"
    "For each finding, work through these questions in order:\n"
    "1. Is every factual statement about the code true at the lines shown?\n"
    "2. Is the triggering state reachable? Trace the values: if invariants visible in the code "
    "make it impossible (e.g. a filtered list cannot exceed its source, a value is checked or "
    "clamped earlier, a lock/ordering already prevents the interleaving), it is not reachable.\n"
    "3. Does it ask for a concrete change the author should make? A finding that concludes the "
    "code is correct, or only describes behaviour, asks for nothing.\n"
    "4. What is the real impact you can demonstrate from the code (wrong output, crash, data loss, "
    "security hole, wasted work only, or cosmetic)?\n\n"
    "Then decide:\n"
    "- CONFIRMED: 1-3 all hold. You can point to the exact lines and describe the input or state "
    "that triggers it.\n"
    "- REFUTED: any factual claim is false (the guard, clamp, call, propagation or handling it says "
    "is missing is actually there), the finding describes code that does not exist, the trigger is "
    "unreachable, it asks for no change, it restates intentional behaviour as a bug, or it is a "
    "style/refactor preference presented as a defect.\n"
    "- UNVERIFIABLE: the claim depends on code, configuration or library behaviour you cannot "
    "see, so it may or may not be true.\n\n"
    "For CONFIRMED findings also give `severity`: the severity the demonstrated impact justifies "
    "(critical = exploitable/data loss/crash in normal use; major = wrong behaviour users will hit; "
    "minor = edge-case misbehaviour or wasted work with correct output; nit = cosmetic). Never raise it "
    "above the finding's own severity.\n\n"
    "Judge only from the code provided. Do not trust the finding's own description of the code. "
    "When in doubt between CONFIRMED and anything else, do not choose CONFIRMED.\n\n"
    'Respond ONLY with JSON: {"verdicts": [{"id": 0, "verdict": "CONFIRMED|REFUTED|UNVERIFIABLE", '
    '"severity": "critical|major|minor|nit", "reason": "one sentence citing line numbers"}]}'
)

_SEVERITY_RANK = {"critical": 0, "major": 1, "minor": 2, "nit": 3}
# When the verifier is down, only findings this severe are worth posting
# unverified; everything else waits for the next review.
_FAIL_OPEN_SEVERITIES = frozenset({"critical", "major"})


def _finding_block(idx: int, finding: dict[str, Any], context: str) -> str:
    return (
        f"### Finding {idx}\n"
        f"file: {finding.get('file')} lines {finding.get('start_line')}-{finding.get('end_line')} "
        f"({finding.get('side', 'RIGHT')})\n"
        f"severity: {finding.get('severity')} category: {finding.get('category')}\n"
        f"title: {finding.get('title')}\n"
        f"claim: {str(finding.get('body') or '')[:2500]}\n"
        f"claimed trigger: {str(finding.get('failure_scenario') or '(none given)')[:600]}\n"
        f"quoted evidence: {str(finding.get('evidence') or '')[:800]}\n\n"
        f"{context}\n"
    )


def _parse_verdicts(raw: str, extract_json: Callable[[str], Any]) -> dict[int, tuple[str, str, str | None]]:
    data = extract_json(raw)
    items = data.get("verdicts") if isinstance(data, dict) else data
    out: dict[int, tuple[str, str, str | None]] = {}
    if not isinstance(items, list):
        return out
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        verdict = str(item.get("verdict") or "").strip().upper()
        sev = str(item.get("severity") or "").strip().lower()
        if verdict in VERDICTS:
            out[idx] = (verdict, str(item.get("reason") or "")[:300], sev if sev in _SEVERITY_RANK else None)
    return out


def _apply_verified_severity(finding: dict[str, Any], verified: str | None) -> str | None:
    """Downgrade (never upgrade) a finding to the verifier's severity. Returns the old one if changed."""
    current = str(finding.get("severity") or "minor")
    if verified is None or _SEVERITY_RANK.get(verified, -1) <= _SEVERITY_RANK.get(current, 9):
        return None
    finding["severity"] = verified
    return current


async def fact_check_findings(
    findings: list[dict[str, Any]],
    parsed_diff: ParsedDiff,
    *,
    llm: FactCheckCall,
    extract_json: Callable[[str], Any],
    file_contents: dict[str, str] | None = None,
    logs: list[str] | None = None,
    stats: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Drop LLM findings an independent verifier refutes or cannot confirm.

    Non-LLM findings pass through untouched. Each kept LLM finding gets a
    ``fact_check`` note. Verifier errors keep the affected findings (fail open).
    """
    counters = stats if stats is not None else {}
    for key in (
        "fact_checked", "dropped_refuted", "dropped_unverifiable", "fact_check_errors",
        "dropped_unverified_on_error", "downgraded",
    ):
        counters.setdefault(key, 0)
    contents = file_contents or {}

    to_check = [i for i, f in enumerate(findings) if f.get("source", "llm") == "llm"]
    if not to_check:
        return list(findings)

    drop: set[int] = set()
    for b in range(0, len(to_check), _BATCH):
        batch = to_check[b : b + _BATCH]
        blocks = []
        for local, idx in enumerate(batch):
            f = findings[idx]
            df = parsed_diff.get_file(str(f.get("file") or ""))
            ctx = _code_context(f, df, contents.get(str(f.get("file") or "")))
            blocks.append(_finding_block(local, f, ctx))
        messages = [
            {"role": "system", "content": _SYSTEM + "\n\n" + llm_router.UNTRUSTED_INPUT_POLICY},
            {
                "role": "user",
                "content": llm_router.untrusted_block("findings-and-code", "\n".join(blocks)),
            },
        ]
        failure: str | None = None
        try:
            verdicts = _parse_verdicts(await llm(messages), extract_json)
            if not verdicts:
                failure = "returned no usable verdicts"
        except Exception as exc:
            verdicts = {}
            failure = f"call failed ({type(exc).__name__})"
        if failure is not None:
            # Fail open only for findings severe enough to risk posting
            # unverified; low-severity ones wait for the next review.
            counters["fact_check_errors"] += 1
            kept = 0
            for idx in batch:
                if str(findings[idx].get("severity") or "") in _FAIL_OPEN_SEVERITIES:
                    kept += 1
                else:
                    counters["dropped_unverified_on_error"] += 1
                    drop.add(idx)
            if logs is not None:
                logs.append(
                    f"review: fact-check {failure}; kept {kept}/{len(batch)} critical/major finding(s) unverified."
                )
            continue
        for local, idx in enumerate(batch):
            counters["fact_checked"] += 1
            verdict, reason, verified_sev = verdicts.get(local, ("UNVERIFIABLE", "no verdict returned", None))
            if verdict == "REFUTED":
                counters["dropped_refuted"] += 1
                drop.add(idx)
            elif verdict == "UNVERIFIABLE":
                counters["dropped_unverifiable"] += 1
                drop.add(idx)
            else:
                findings[idx]["fact_check"] = reason
                old_sev = _apply_verified_severity(findings[idx], verified_sev)
                if old_sev is not None:
                    counters["downgraded"] += 1
                    if logs is not None:
                        logs.append(
                            f"review: fact-check downgraded '{findings[idx].get('title')}' "
                            f"{old_sev} -> {findings[idx]['severity']}: {reason}"
                        )
            if verdict != "CONFIRMED" and logs is not None:
                logs.append(
                    f"review: fact-check {verdict.lower()} '{findings[idx].get('title')}' "
                    f"({findings[idx].get('file')}): {reason}"
                )
    return [f for i, f in enumerate(findings) if i not in drop]
