"""GitHub PR sticky report & dedicated ``Helios / Visual Verification`` check publisher (P0).

Reuses the existing sticky-comment marker, lock, head-SHA fencing, and GitHub
API rate-limit client (``gh_http``) so retries update idempotently without
spamming duplicate PR comments.

Security & honesty rules:
- Public screenshots render inline only when safe and explicitly public.
- Private repository artifacts NEVER expose raw public URLs; they link to the
  authenticated Helios Visual Changes dashboard.
- Check Run conclusions report pending, success, failure, incomplete (neutral/
  action_required), and non-applicable (skipped/neutral) honestly.
- Comment publication or screenshot upload NEVER falsely implies verification passed.
"""
from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import quote

import httpx

try:
    from design.prompt import design_marker
    from design.provider import _upsert_comment
except ImportError:  # pragma: no cover - repo-root layout
    from backend.design.prompt import design_marker  # type: ignore[no-redef]
    from backend.design.provider import _upsert_comment  # type: ignore[no-redef]

from .models import (
    ArtifactReference,
    CheckpointEvidence,
    VisualDiffClassification,
    VisualPolicyMode,
    VisualVerificationReport,
    VisualVerificationStatus,
)

GITHUB_API = "https://api.github.com"
VISUAL_CHECK_RUN_NAME = "Helios / Visual Verification"
VISUAL_STATUS_CONTEXT = "helios/visual-verification"
VISUAL_COMMENT_MARKER_KEY = "helios-visual-verification"

_STATUS_BADGES: dict[VisualVerificationStatus, str] = {
    VisualVerificationStatus.PASSED: "🟢 Passed",
    VisualVerificationStatus.PASSED_WITH_CHANGES: "🔵 Passed (visual changes detected)",
    VisualVerificationStatus.APPROVAL_REQUIRED: "🟠 Visual approval required",
    VisualVerificationStatus.FAILED: "🔴 Regressions detected",
    VisualVerificationStatus.INCOMPLETE: "🟡 Verification incomplete",
    VisualVerificationStatus.PENDING: "⏳ Pending",
    VisualVerificationStatus.NOT_APPLICABLE: "⚪ Not applicable (no UI impact)",
    VisualVerificationStatus.STALE: "⚠️ Stale (superseded by newer commit)",
}


def _status_badge_for_report(report: VisualVerificationReport) -> str:
    if report.status is VisualVerificationStatus.PASSED_WITH_CHANGES:
        has_unapproved_unexpected = any(
            c.classification is VisualDiffClassification.UNEXPECTED_VISUAL_CHANGE for c in report.checkpoints
        ) and not report.has_valid_approval()
        if has_unapproved_unexpected:
            return "🔵 Passed (advisory visual changes detected)"
        return "🔵 Passed (expected visual changes)"
    if report.status is VisualVerificationStatus.NOT_APPLICABLE and report.policy_mode is VisualPolicyMode.OFF:
        return "⚪ Disabled (visual policy mode: off)"
    return _STATUS_BADGES.get(report.status, report.status.value)


def visual_comment_marker(agent_key: str = VISUAL_COMMENT_MARKER_KEY) -> str:
    return design_marker(agent_key)


def _safe_https_url(url: str) -> str:
    u = str(url or "").strip()
    if u.startswith("https://") and not re.search(r"[\s\"'<>]", u):
        return u
    return ""


def _artifact_cell(
    ref: ArtifactReference | None,
    *,
    label: str,
    dashboard_url: str,
) -> str:
    if ref is None:
        return f"<sub>{html.escape(label)}: unavailable</sub>"
    if ref.expired:
        return f"<sub>{html.escape(label)}: expired (metadata preserved)</sub>"
    if not ref.private_repo and _safe_https_url(ref.public_url):
        pub = _safe_https_url(ref.public_url)
        alt = html.escape(f"{label} ({ref.checkpoint_id})")
        return f'<a href="{pub}"><img src="{pub}" alt="{alt}" width="260"></a><br><sub>{html.escape(label)}</sub>'
    if _safe_https_url(dashboard_url):
        return f'<a href="{_safe_https_url(dashboard_url)}">View private {html.escape(label)} in Helios</a>'
    return f"<sub>{html.escape(label)} (private artifact `{html.escape(ref.artifact_id)}`)</sub>"


def render_visual_report_comment(
    report: VisualVerificationReport,
    *,
    dashboard_base_url: str = "",
    marker: str | None = None,
    max_checkpoints: int = 6,
) -> str:
    """Render a concise, structured sticky PR comment from a VisualVerificationReport."""
    resolved_marker = marker or visual_comment_marker()
    owner, _, name = report.repo.partition("/")
    raw_dashboard_url = (
        f"{dashboard_base_url.rstrip('/')}/pulls/{quote(owner, safe='')}/{quote(name, safe='')}/{report.pr_number}#visual"
        if dashboard_base_url
        else ""
    )
    dashboard_url = _safe_https_url(raw_dashboard_url)

    lines: list[str] = [resolved_marker]
    lines.append("## Helios Visual Verification")
    lines.append("")
    badge = _status_badge_for_report(report)
    lines.append(
        f"**Status:** {badge} · **Policy:** `{report.policy_mode.value}` · "
        f"**Strategy:** `{report.revision.comparison_strategy.value}`"
    )
    lines.append(
        f"**Revisions:** baseline `{report.revision.effective_baseline_sha[:12]}` "
        f"→ candidate `{report.revision.effective_candidate_sha[:12]}`"
    )
    if dashboard_url:
        lines.append(f"**Visual Gallery:** [Open interactive before/after comparison in Helios]({dashboard_url})")
    lines.append("")

    # Coverage summary
    cov = report.coverage
    lines.append("### Coverage & Execution")
    lines.append(
        f"- **Mandatory checkpoints:** {cov.required_completed}/{cov.required_planned} completed"
        + (f" ({cov.baseline_cache_hits} baseline cache hit(s))" if cov.baseline_cache_hits else "")
    )
    if cov.optional_planned:
        lines.append(f"- **Optional matrix:** {cov.optional_completed}/{cov.optional_planned} completed")
    if cov.surface_coverage:
        surface_text = ", ".join(f"`{k}`: {v}" for k, v in sorted(cov.surface_coverage.items()))
        lines.append(f"- **Runtime surfaces:** {surface_text}")
    if cov.missing_reasons:
        for reason in cov.missing_reasons[:6]:
            lines.append(f"- ⚠️ **Coverage gap:** {reason}")
    lines.append("")

    # Functional UI tests
    if report.scenario_results:
        passed_n = sum(1 for s in report.scenario_results if s.outcome.value == "PASSED")
        failed_n = len(report.functional_failures)
        flaky_n = sum(1 for s in report.scenario_results if s.outcome.value == "LIKELY_FLAKY")
        lines.append("### Functional UI Tests")
        lines.append(
            f"- **Outcomes:** {passed_n} passed · {failed_n} failed · {flaky_n} flaky "
            f"(total {len(report.scenario_results)})"
        )
        for s in report.scenario_results[:8]:
            icon = "✅" if s.outcome.value == "PASSED" else ("⚠️" if s.outcome.value == "LIKELY_FLAKY" else "❌")
            detail = f" — {s.failure_reason}" if s.failure_reason else ""
            lines.append(f"  - {icon} `{s.scenario_id}` ({s.viewport} · {s.theme} · {s.browser}): **{s.outcome.value}**{detail}")
        lines.append("")

    # Accessibility summary
    a11y = report.accessibility
    lines.append("### Accessibility Verification")
    if a11y.scan_complete:
        lines.append(
            f"- **New violations:** **{len(a11y.new_violations)}** (blocking: {a11y.blocking_new_violations}) · "
            f"**Pre-existing debt:** {len(a11y.preexisting_violations)} · "
            f"**Resolved:** {len(a11y.resolved_violations)}"
        )
        for v in a11y.new_violations[:5]:
            lines.append(f"  - 🔴 `[{v.impact}]` `{v.rule_id}` on `{v.route}` ({v.viewport}): {v.help}")
    else:
        lines.append("- ⚠️ Automated accessibility scan did not complete.")
    lines.append(f"- _{a11y.wcag_disclaimer}_")
    lines.append("")

    # Visual comparisons (prioritize changed/failing checkpoints)
    if report.checkpoints:
        ordered = sorted(
            report.checkpoints,
            key=lambda c: (
                0 if c.classification is VisualDiffClassification.UNEXPECTED_VISUAL_CHANGE else
                1 if c.classification in (VisualDiffClassification.NEWLY_INTRODUCED_UI, VisualDiffClassification.REMOVED_UI, VisualDiffClassification.INCOMPARABLE) else
                2 if c.classification is VisualDiffClassification.EXPECTED_VISUAL_CHANGE else 3,
                -(c.changed_ratio if c.changed_ratio is not None else -1.0),
                c.checkpoint_id,
            ),
        )
        lines.append(f"### Visual Evidence ({len(report.checkpoints)} checkpoint(s))")
        lines.append("")
        for cp in ordered[:max_checkpoints]:
            lines.append(
                f"#### `{cp.route}` · `{cp.checkpoint_id}` ({cp.viewport} {cp.width}×{cp.height} · {cp.theme} · {cp.browser})"
            )
            delta_str = (
                f"{cp.changed_percent:.2f}% ({cp.changed_pixels:,} px)"
                if cp.changed_percent is not None and cp.changed_pixels is not None
                else "Unavailable (incomparable image dimensions)"
            )
            lines.append(
                f"- **Classification:** `{cp.classification.value}` · **Pixel delta:** {delta_str}"
            )
            if cp.classification_reason:
                lines.append(f"- {cp.classification_reason}")
            if cp.masks_applied:
                mask_desc = ", ".join(m.reason for m in cp.masks_applied)
                lines.append(f"- **Reviewed masks applied:** {mask_desc}")
            lines.append("")
            lines.append("<table><tr>")
            lines.append(f'<td align="center">{_artifact_cell(cp.before_artifact, label="Before", dashboard_url=dashboard_url)}</td>')
            lines.append(f'<td align="center">{_artifact_cell(cp.after_artifact, label="After", dashboard_url=dashboard_url)}</td>')
            lines.append(f'<td align="center">{_artifact_cell(cp.diff_artifact, label="Diff", dashboard_url=dashboard_url)}</td>')
            lines.append("</tr></table>")
            lines.append("")
        if len(report.checkpoints) > max_checkpoints:
            lines.append(
                f"_{len(report.checkpoints) - max_checkpoints} additional checkpoint(s) available in the Helios Visual Changes dashboard._"
            )
            lines.append("")

    # Confirmed regressions & findings
    confirmed = [f for f in report.findings if f.confirmed_deterministic]
    if confirmed:
        lines.append(f"### Confirmed Regressions ({len(confirmed)})")
        for f in confirmed[:8]:
            block_tag = " **[blocking]**" if f.blocking else ""
            lines.append(f"- 🔴 **{f.title}**{block_tag} — {f.message}")
        lines.append("")

    # AI Visual Analysis (clearly separated, graceful when unavailable)
    ai = report.ai_analysis
    lines.append("### AI Visual Analysis")
    if ai.available and ai.summary:
        lines.append(f"- **Verdict:** `{ai.verdict}` · **Score:** {ai.score}/100" + (f" · **Images analyzed:** {ai.images_analyzed}" if ai.vision_used else " (diff + deterministic evidence only)"))
        lines.append(f"- {ai.summary}")
        if ai.intent_assessment:
            lines.append(f"- **Intent match:** {ai.intent_assessment}")
        if ai.responsive_assessment:
            lines.append(f"- **Responsiveness:** {ai.responsive_assessment}")
        if ai.advisory_observations:
            lines.append("- **Advisory notes (non-blocking):**")
            for obs in ai.advisory_observations[:4]:
                lines.append(f"  - [{obs.get('severity', 'low')}] {obs.get('message', '')}")
    else:
        reason = ai.fallback_reason or "AI vision analysis was not run; deterministic visual evidence is published above."
        lines.append(f"- _{reason}_")
    lines.append("")

    if report.approvals and report.has_valid_approval():
        latest = report.approvals[-1]
        lines.append(
            f"> ✅ Visual changes approved by `{latest.approved_by}` for head `{latest.head_sha[:12]}` "
            f"(evidence digest `{latest.evidence_digest[:12]}`)."
        )
        lines.append("")

    lines.append(
        f"<sub>Helios Visual Verification · digest `{report.evidence_digest[:12]}` · "
        f"wall {report.resource_usage.wall_clock_seconds:.1f}s</sub>"
    )
    return "\n".join(lines)


def check_run_payload_for_report(
    report: VisualVerificationReport,
    *,
    details_url: str = "",
) -> dict[str, Any]:
    """Build the GitHub Check Run payload for ``Helios / Visual Verification`` honestly."""
    enforce = report.policy_mode is VisualPolicyMode.ENFORCE
    status = "completed"
    if report.status is VisualVerificationStatus.PENDING:
        status = "in_progress"
        conclusion = None
        title = "Visual verification in progress"
    elif report.status is VisualVerificationStatus.NOT_APPLICABLE:
        conclusion = "skipped"
        title = "No UI impact detected"
    elif report.status is VisualVerificationStatus.PASSED:
        conclusion = "success"
        title = f"Passed ({report.coverage.required_completed}/{report.coverage.required_planned} views verified)"
    elif report.status is VisualVerificationStatus.PASSED_WITH_CHANGES:
        conclusion = "success"
        has_unapproved_unexpected = any(
            c.classification is VisualDiffClassification.UNEXPECTED_VISUAL_CHANGE for c in report.checkpoints
        ) and not report.has_valid_approval()
        title = (
            "Advisory visual changes detected (no regressions)"
            if has_unapproved_unexpected
            else "Visual changes verified (no regressions)"
        )
    elif report.status is VisualVerificationStatus.APPROVAL_REQUIRED:
        conclusion = "action_required" if enforce else "neutral"
        title = "Visual changes require authorized human approval"
    elif report.status is VisualVerificationStatus.FAILED:
        conclusion = "failure" if enforce else "neutral"
        title = f"Visual/functional regressions detected ({len(report.blocking_findings)} blocking)"
    elif report.status is VisualVerificationStatus.INCOMPLETE:
        conclusion = "failure" if enforce else "neutral"
        title = "Visual verification incomplete"
    elif report.status is VisualVerificationStatus.STALE:
        conclusion = "neutral"
        title = "Superseded by newer PR head"
    else:
        conclusion = "neutral"
        title = f"Visual verification: {report.status.value}"

    summary_lines = [
        f"**Status:** {report.status.value} (policy mode: `{report.policy_mode.value}`)",
        f"**Baseline:** `{report.revision.effective_baseline_sha[:12]}` → **Candidate:** `{report.revision.effective_candidate_sha[:12]}`",
        f"**Mandatory coverage:** {report.coverage.required_completed}/{report.coverage.required_planned}",
        f"**Evidence digest:** `{report.evidence_digest}`",
    ]
    if report.coverage.missing_reasons:
        summary_lines.append("\n**Coverage gaps:**")
        summary_lines.extend(f"- {r}" for r in report.coverage.missing_reasons[:6])
    if report.blocking_findings:
        summary_lines.append("\n**Blocking findings:**")
        summary_lines.extend(f"- {f.title}: {f.message}" for f in report.blocking_findings[:6])

    body: dict[str, Any] = {
        "name": VISUAL_CHECK_RUN_NAME,
        "head_sha": report.revision.head_sha,
        "status": status,
        "output": {
            "title": title[:250],
            "summary": "\n".join(summary_lines)[:65000],
        },
    }
    if conclusion is not None:
        body["conclusion"] = conclusion
    if _safe_https_url(details_url):
        body["details_url"] = _safe_https_url(details_url)
    return body


async def publish_visual_report(
    client: httpx.AsyncClient,
    *,
    report: VisualVerificationReport,
    headers: dict[str, str],
    auth_kind: str = "app",
    dashboard_base_url: str = "",
    logs: list[str] | None = None,
) -> tuple[str, int | None, str]:
    """Idempotently publish sticky PR comment and ``Helios / Visual Verification`` check run."""
    log_out = logs if logs is not None else []
    marker = visual_comment_marker()
    body = render_visual_report_comment(report, dashboard_base_url=dashboard_base_url, marker=marker)

    comment_url = await _upsert_comment(
        client,
        report.repo,
        report.pr_number,
        headers,
        marker,
        body,
        log_out,
        sha=report.revision.head_sha,
        auth_kind=auth_kind,
    )

    check_payload = check_run_payload_for_report(report, details_url=comment_url)
    check_id: int | None = report.check_run_id
    intended_conclusion = str(check_payload.get("conclusion") or "")
    published_conclusion = ""

    # Resolve existing Check Run for this repo + head_sha so retries update idempotently instead of creating duplicates.
    if check_id is None:
        try:
            list_resp = await client.get(
                f"{GITHUB_API}/repos/{report.repo}/commits/{report.revision.head_sha}/check-runs",
                params={"check_name": VISUAL_CHECK_RUN_NAME},
                headers=headers,
            )
            if list_resp.status_code == 200 and list_resp.content:
                list_data = list_resp.json()
                runs = list_data.get("check_runs") if isinstance(list_data, dict) else None
                if isinstance(runs, list):
                    for run in runs:
                        if isinstance(run, dict) and run.get("name") == VISUAL_CHECK_RUN_NAME and isinstance(run.get("id"), int):
                            check_id = run["id"]
                            break
        except Exception:
            pass

    try:
        resp = None
        if check_id is not None:
            patch_payload = {k: v for k, v in check_payload.items() if k != "head_sha"}
            resp = await client.patch(
                f"{GITHUB_API}/repos/{report.repo}/check-runs/{check_id}",
                headers=headers,
                json=patch_payload,
            )
            if resp.status_code == 404:
                check_id = None
                resp = None
        if resp is None:
            resp = await client.post(
                f"{GITHUB_API}/repos/{report.repo}/check-runs",
                headers=headers,
                json=check_payload,
            )
        if resp.status_code in (200, 201):
            data = resp.json() if resp.content else {}
            if isinstance(data, dict) and isinstance(data.get("id"), int):
                check_id = data["id"]
            published_conclusion = intended_conclusion or "in_progress"
            log_out.append(f"visual: published check run '{VISUAL_CHECK_RUN_NAME}' ({published_conclusion}).")
        else:
            check_id = None
            published_conclusion = ""
            log_out.append(f"visual: check run returned HTTP {resp.status_code}.")
    except Exception as exc:
        check_id = None
        published_conclusion = ""
        log_out.append(f"visual: check run publication error ({type(exc).__name__}).")

    return comment_url, check_id, published_conclusion
