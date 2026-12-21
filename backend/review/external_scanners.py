"""Real external scanners (gitleaks / semgrep) and SARIF import/export.

Config tool names ``gitleaks`` and ``semgrep`` used to silently run only the
built-in regex scanner (``scanner.py``). This module runs the real binaries
when they are installed and reports honestly when they are not:

* A binary is found via ``HELIOS_GITLEAKS_BIN`` / ``HELIOS_SEMGREP_BIN`` or
  ``PATH``. Missing binaries are logged as ``unavailable`` and the built-in
  scanner keeps covering the review — never presented as the external tool.
* The review only has the PR diff, not a checkout, so each changed file is
  reconstructed at its exact new-side line numbers from diff ``add`` and
  ``context`` lines (other lines blank). Results are kept only when they land
  on an *added* line, so anchors are always valid GitHub review positions.
* Both tools emit SARIF 2.1.0, parsed by :func:`findings_from_sarif`.
  :func:`findings_to_sarif` exports any finding list (LLM, built-in, external)
  as SARIF for code-scanning upload or download.

Everything is argv-only (no shell), time-bounded, runs in a private temp dir,
and never raises into the review: failures degrade to ``[]`` plus a log line.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Sequence

try:  # cwd=backend / PYTHONPATH=backend
    import datamodel as dm
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import datamodel as dm  # type: ignore[no-redef]

from .diff import ParsedDiff, _is_noisy_file

EXTERNAL_TOOLS: tuple[str, ...] = ("gitleaks", "semgrep")
_DEFAULT_TIMEOUT_S = 90
_MAX_FINDINGS = 25
_MAX_FILES = 200
SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"

_SARIF_LEVEL_TO_SEVERITY: dict[str, dm.Severity] = {
    "error": "major",
    "warning": "minor",
    "note": "nit",
    "none": "nit",
}
_SEVERITY_TO_SARIF_LEVEL: dict[str, str] = {
    "critical": "error",
    "major": "error",
    "minor": "warning",
    "nit": "note",
}


def tool_binary(tool: str) -> str | None:
    """Resolve the executable for ``tool`` (env override first, then PATH)."""
    override = os.environ.get(f"HELIOS_{tool.upper()}_BIN", "").strip()
    if override:
        p = Path(override)
        return str(p.resolve()) if p.is_file() else None
    found = shutil.which(tool)
    if found and not Path(found).is_absolute():
        return str(Path(found).resolve())
    return found


def tool_availability(tools: Iterable[str]) -> dict[str, bool]:
    """Which requested external tools are actually runnable here."""
    return {t: tool_binary(t) is not None for t in tools if t in EXTERNAL_TOOLS}


def _safe_rel_path(path: str) -> PurePosixPath | None:
    rel = PurePosixPath(path.replace("\\", "/"))
    if rel.is_absolute() or any(part in ("..", "") for part in rel.parts):
        return None
    return rel


_MAX_FILE_LINES = 50_000
_MAX_TOTAL_LINES = 200_000


def materialize_diff(
    parsed_diff: ParsedDiff,
    root: Path,
    *,
    path_filter: Any = None,
    logs: list[str] | None = None,
) -> dict[str, set[int]]:
    """Write each changed file's new-side lines at their real line numbers.

    Returns ``{path: added_line_numbers}`` for the files written.
    Applies optional ``path_filter(path) -> bool`` before file caps, and enforces
    per-file and total line reconstruction caps before allocating output.
    """
    written: dict[str, set[int]] = {}
    total_lines = 0
    skipped_large: list[str] = []
    for df in parsed_diff.files:
        if len(written) >= _MAX_FILES:
            break
        if df.is_binary or df.status == "deleted" or not df.added_lines or _is_noisy_file(df):
            continue
        if callable(path_filter) and not path_filter(df.path):
            continue
        rel = _safe_rel_path(df.path)
        if rel is None:
            continue
        lines: dict[int, str] = {}
        for hunk in df.hunks:
            for dl in hunk.lines:
                if dl.kind in ("add", "context") and dl.new_line is not None:
                    lines[dl.new_line] = dl.content
        if not lines:
            continue
        top = max(lines)
        if top > _MAX_FILE_LINES or (total_lines + top) > _MAX_TOTAL_LINES:
            skipped_large.append(f"{df.path} (line {top})")
            continue
        total_lines += top
        target = root.joinpath(*rel.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(lines.get(n, "") for n in range(1, top + 1)) + "\n", encoding="utf-8")
        written[str(rel)] = set(df.added_lines)
    if skipped_large and logs is not None:
        logs.append(
            f"scanner: skipped {len(skipped_large)} file(s) exceeding line reconstruction cap "
            f"({', '.join(skipped_large[:5])})."
        )
    return written


def _rule_index(run: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rules = ((run.get("tool") or {}).get("driver") or {}).get("rules") or []
    return {str(r.get("id")): r for r in rules if isinstance(r, dict) and r.get("id")}


def _sarif_text(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("markdown") or value.get("text") or "").strip()
    return str(value or "").strip()


def findings_from_sarif(
    sarif: dict[str, Any],
    *,
    tool: str,
    added_lines: dict[str, set[int]] | None = None,
    root: str = "",
) -> list[dm.Finding]:
    """Convert SARIF 2.1.0 results into review findings.

    When ``added_lines`` is given, results outside added lines are dropped so
    every finding anchors to a commentable RIGHT-side line.
    """
    out: list[dm.Finding] = []
    root_norm = root.replace("\\", "/").rstrip("/")
    for run in sarif.get("runs") or []:
        if not isinstance(run, dict):
            continue
        rules = _rule_index(run)
        for res in run.get("results") or []:
            if not isinstance(res, dict):
                continue
            locs = res.get("locations") or []
            phys = (locs[0] or {}).get("physicalLocation") if locs and isinstance(locs[0], dict) else None
            if not isinstance(phys, dict):
                continue
            uri = str(((phys.get("artifactLocation") or {}).get("uri")) or "").replace("\\", "/")
            if uri.startswith("file://"):
                uri = urllib.parse.unquote(uri[len("file://"):])
                # On Windows, file:///C:/path strips to /C:/path; remove the leading slash.
                if re.match(r"^/[A-Za-z]:/", uri):
                    uri = uri[1:]
            else:
                uri = urllib.parse.unquote(uri)
            if root_norm:
                if uri.startswith(root_norm):
                    uri = uri[len(root_norm):]
                elif uri.lower().startswith(root_norm.lower()):
                    uri = uri[len(root_norm):]
            uri = uri.lstrip("/")
            if not uri:
                continue
            region = phys.get("region") or {}
            try:
                start = max(1, int(region.get("startLine") or 1))
                end = max(start, int(region.get("endLine") or start))
            except (TypeError, ValueError):
                continue
            if added_lines is not None:
                allowed = added_lines.get(uri)
                if not allowed or start not in allowed:
                    continue
                # Clamp to the contiguous added span so the anchor stays valid.
                stop = start
                while stop + 1 <= end and stop + 1 in allowed:
                    stop += 1
                end = stop
            rule_id = str(res.get("ruleId") or "rule")
            rule = rules.get(rule_id, {})
            level = str(res.get("level") or (rule.get("defaultConfiguration") or {}).get("level") or "warning")
            severity: dm.Severity = _SARIF_LEVEL_TO_SEVERITY.get(level, "minor")
            category: dm.Category = "security"
            if tool == "gitleaks":
                severity = "critical"
            message = _sarif_text(res.get("message")) or _sarif_text(rule.get("shortDescription")) or rule_id
            title = (_sarif_text(rule.get("shortDescription")) or message.splitlines()[0])[:200]
            body = (
                f"{message}\n\n_Detected by `{tool}` rule `{rule_id}` (external scanner, SARIF)._"
            )[:8000]
            out.append(
                dm.Finding(
                    file=uri[:500],
                    start_line=start,
                    end_line=end,
                    side="RIGHT",
                    severity=severity,
                    category=category,
                    title=title or f"{tool}: {rule_id}",
                    body=body,
                    confidence=0.9,
                    source="tool",
                    state="open",
                    learning_ids=[],
                )
            )
            if len(out) >= _MAX_FINDINGS:
                return out
    return out


def _argv(tool: str, binary: str, target: Path, report: Path) -> list[str]:
    if tool == "gitleaks":
        return [
            binary, "dir", str(target),
            "--report-format", "sarif", "--report-path", str(report),
            "--no-banner", "--redact", "--exit-code", "0", "--log-level", "error",
        ]
    config = os.environ.get("HELIOS_SEMGREP_CONFIG", "").strip() or "p/default"
    return [
        binary, "scan", "--config", config, "--sarif", "--output", str(report),
        "--metrics", "off", "--quiet", "--disable-version-check", str(target),
    ]


def _scan_env() -> dict[str, str]:
    """Minimal child env: never forward provider/GitHub secrets to scanners."""
    keep = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TEMP", "TMP", "LANG", "LC_ALL",
            "SEMGREP_APP_TOKEN", "GITLEAKS_CONFIG", "XDG_CACHE_HOME", "XDG_CONFIG_HOME")
    env = {k: v for k, v in os.environ.items() if k in keep}
    env["SEMGREP_SEND_METRICS"] = "off"
    return env


def run_external_scanners(
    parsed_diff: ParsedDiff,
    tools: Sequence[str],
    *,
    logs: list[str] | None = None,
    timeout_s: int | None = None,
    runner: Any = None,
    path_filter: Any = None,
) -> tuple[list[dm.Finding], dict[str, str]]:
    """Run requested external scanners over the diff.

    Returns ``(findings, status)`` where ``status[tool]`` is one of
    ``ran`` / ``unavailable`` / ``failed`` / ``timeout`` / ``skipped``.
    ``runner`` (``subprocess.run``-compatible) is injectable for tests.
    """
    requested = [t for t in dict.fromkeys(str(x).strip().lower() for x in tools) if t in EXTERNAL_TOOLS]
    status: dict[str, str] = {}
    if not requested:
        return [], status
    run = runner or subprocess.run
    if timeout_s is not None:
        deadline = max(1, int(timeout_s))
    else:
        try:
            deadline = max(5, int(os.environ.get("HELIOS_SCANNER_TIMEOUT_S", str(_DEFAULT_TIMEOUT_S)) or _DEFAULT_TIMEOUT_S))
        except (TypeError, ValueError):
            deadline = _DEFAULT_TIMEOUT_S
    findings: list[dm.Finding] = []
    sev_rank = {"critical": 0, "major": 1, "minor": 2, "nit": 3}
    by_slot: dict[tuple[str, int, str], int] = {}
    with tempfile.TemporaryDirectory(prefix="helios-scan-") as tmp:
        src = Path(tmp) / "src"
        src.mkdir()
        added = materialize_diff(parsed_diff, src, path_filter=path_filter, logs=logs)
        for tool in requested:
            binary = tool_binary(tool)
            if binary is None:
                status[tool] = "unavailable"
                if logs is not None:
                    logs.append(
                        f"scanner: `{tool}` requested but not installed; built-in rules cover this review "
                        f"(set HELIOS_{tool.upper()}_BIN or install it to run the real tool)."
                    )
                continue
            if not added:
                status[tool] = "skipped"
                continue
            report = Path(tmp) / f"{tool}.sarif"
            try:
                proc = run(
                    _argv(tool, binary, src, report),
                    cwd=tmp, env=_scan_env(), capture_output=True, text=True,
                    timeout=deadline, check=False,
                )
            except subprocess.TimeoutExpired:
                status[tool] = "timeout"
                if logs is not None:
                    logs.append(f"scanner: `{tool}` exceeded {deadline}s; its results are omitted.")
                continue
            except OSError as exc:
                status[tool] = "failed"
                if logs is not None:
                    logs.append(f"scanner: `{tool}` could not start ({type(exc).__name__}).")
                continue
            returncode = getattr(proc, "returncode", 0)
            allowed_rcs = (0,) if tool == "gitleaks" else (0, 1)
            if isinstance(returncode, int) and returncode not in allowed_rcs:
                status[tool] = "failed"
                if logs is not None:
                    logs.append(
                        f"scanner: `{tool}` scan incomplete (fatal exit status {returncode}); ignoring its output."
                    )
                continue
            try:
                sarif = json.loads(report.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                status[tool] = "failed"
                if logs is not None:
                    logs.append(
                        f"scanner: `{tool}` exited {returncode} without a readable SARIF report."
                    )
                continue
            if not isinstance(sarif, dict):
                status[tool] = "failed"
                if logs is not None:
                    logs.append(f"scanner: `{tool}` emitted a malformed non-object SARIF report.")
                continue
            if tool == "semgrep" and (
                returncode != 0
                or any(
                    isinstance(invocation, dict)
                    and (
                        invocation.get("executionSuccessful") is False
                        or any(
                            isinstance(n, dict) and n.get("level") == "error"
                            for n in (invocation.get("toolExecutionNotifications") or [])
                        )
                    )
                    for run_data in (sarif.get("runs") or [])
                    if isinstance(run_data, dict)
                    for invocation in (run_data.get("invocations") or [])
                )
            ):
                status[tool] = "failed"
                if logs is not None:
                    logs.append(f"scanner: `semgrep` scan incomplete (exit {returncode}); results omitted.")
                continue
            try:
                tool_hits = findings_from_sarif(sarif, tool=tool, added_lines=added, root=str(src))
            except Exception as exc:
                status[tool] = "failed"
                if logs is not None:
                    logs.append(f"scanner: `{tool}` SARIF parse failed ({type(exc).__name__}).")
                continue
            status[tool] = "ran"
            if logs is not None:
                logs.append(f"scanner: `{tool}` ran on {len(added)} file(s); {len(tool_hits)} finding(s) on added lines.")
            for hit in tool_hits:
                slot = (hit.file, hit.start_line, hit.category)
                prev_idx = by_slot.get(slot)
                if prev_idx is not None:
                    if sev_rank.get(str(hit.severity), 9) < sev_rank.get(str(findings[prev_idx].severity), 9):
                        findings[prev_idx] = hit
                    continue
                by_slot[slot] = len(findings)
                findings.append(hit)
    return findings[:_MAX_FINDINGS], status


def findings_to_sarif(
    findings: Iterable[dict[str, Any] | dm.Finding],
    *,
    tool_name: str = "pr-agent",
    version: str = "1",
    include_left: bool = False,
) -> dict[str, Any]:
    """Export findings as a SARIF 2.1.0 log (GitHub code-scanning compatible)."""
    rules: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []
    for item in findings:
        f = item.model_dump(mode="json") if isinstance(item, dm.Finding) else dict(item)
        if not include_left and str(f.get("side") or "RIGHT").strip().upper() == "LEFT":
            continue
        file = str(f.get("file") or "").strip()
        if not file:
            continue
        category = str(f.get("category") or "bug")
        source = str(f.get("source") or "llm")
        rule_id = f"{source}/{category}"
        rules.setdefault(rule_id, {
            "id": rule_id,
            "name": f"{source.title()}{category.title()}",
            "shortDescription": {"text": f"{category} finding ({source})"},
        })
        try:
            start = max(1, int(f.get("start_line") or 1))
            end = max(start, int(f.get("end_line") or start))
        except (TypeError, ValueError):
            start = end = 1
        title = str(f.get("title") or "Finding")
        body = str(f.get("body") or "")
        result: dict[str, Any] = {
            "ruleId": rule_id,
            "level": _SEVERITY_TO_SARIF_LEVEL.get(str(f.get("severity") or "minor"), "warning"),
            "message": {"text": f"{title}\n\n{body}".strip()[:8000]},
            "locations": [{
                "physicalLocation": {
                    "artifactLocation": {"uri": file},
                    "region": {"startLine": start, "endLine": end},
                }
            }],
            "properties": {
                "severity": f.get("severity"),
                "confidence": f.get("confidence"),
                "state": f.get("state"),
            },
        }
        if f.get("fingerprint"):
            result["partialFingerprints"] = {"prAgentFingerprint/v1": str(f["fingerprint"])}
        results.append(result)
    return {
        "$schema": SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {"name": tool_name, "version": version, "rules": list(rules.values())}},
            "results": results,
        }],
    }
