import type { GitHubClient, InlineReviewCommentInput, PullRequestFile } from "./client";
import type { ActiveProviderState } from "../llm/fallback-client";
import type { MergeGateDecision } from "../review/merge-gate";
import type { ReviewFinding, StructuredReview } from "../robin/review-parser";

const SEVERITY_BADGE: Record<ReviewFinding["severity"], string> = {
  high: "🔴 **HIGH**",
  medium: "🟠 **MEDIUM**",
  low: "🟡 **LOW**",
  suggestion: "💡 **SUGGESTION**",
};

/**
 * Extracts valid right-side (new-file) line numbers present in a GitHub unified patch
 * so inline comments never hit GitHub's HTTP 422 "line must be part of the diff".
 */
export function extractValidDiffLines(patch: string | undefined): Set<number> {
  const valid = new Set<number>();
  if (!patch) return valid;

  let newLine = 0;
  for (const line of patch.split("\n")) {
    const hunk = line.match(/^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
    if (hunk) {
      newLine = parseInt(hunk[1], 10);
      continue;
    }
    if (line.startsWith("+") && !line.startsWith("+++")) {
      valid.add(newLine);
      newLine++;
    } else if (line.startsWith(" ")) {
      valid.add(newLine);
      newLine++;
    }
  }
  return valid;
}

function formatVerificationStatus(finding: ReviewFinding): string | null {
  if (finding.verified === true && finding.verification) {
    return `**Verified against the code:** ${finding.verification}`;
  }
  if (finding.verified === false) {
    return "_Not verified: the verifier did not confirm this finding, so it cannot block merge._";
  }
  return null;
}

function formatFindingBody(finding: ReviewFinding): string {
  const parts: string[] = [];
  const meta: string[] = [SEVERITY_BADGE[finding.severity]];
  if (finding.category) meta.push(`\`${finding.category}\``);
  if (finding.evidenceLevel) meta.push(`\`${finding.evidenceLevel}\``);
  if (finding.confidence) meta.push(`confidence: ${finding.confidence}`);
  if (finding.mergeBlocking) meta.push("**merge-blocking**");
  parts.push(meta.join(" · "));

  parts.push("", finding.description);
  if (finding.evidence) {
    parts.push("", `**Evidence:** ${finding.evidence}`);
  }
  const verificationStatus = formatVerificationStatus(finding);
  if (verificationStatus) {
    parts.push("", verificationStatus);
  }
  if (finding.recommendation) {
    parts.push("", `**Recommendation:** ${finding.recommendation}`);
  }
  if (finding.suggestion) {
    parts.push("", "```suggestion", finding.suggestion, "```");
  } else if (finding.codeSnippet) {
    parts.push("", "```", finding.codeSnippet.trim(), "```");
  }
  return parts.join("\n");
}

export interface PublishReviewParams {
  github: GitHubClient;
  owner: string;
  repo: string;
  prNumber: number;
  headSha: string;
  prFiles: PullRequestFile[];
  review: StructuredReview;
  gate: MergeGateDecision;
  provider: ActiveProviderState;
  specialists: string[];
  prunedCount: number;
  agentStats?: { turns: number; toolCalls: number };
  /** Plain-text lines shown under the summary table (verifier outage, advisory provider, ...). */
  notes?: string[];
}

export async function publishPullRequestReview(
  params: PublishReviewParams,
): Promise<{ reviewUrl: string; inlineCount: number }> {
  const fileLineMap = new Map<string, Set<number>>();
  for (const file of params.prFiles) {
    fileLineMap.set(file.filename, extractValidDiffLines(file.patch));
  }

  const allFindings: ReviewFinding[] = [
    ...params.review.high,
    ...params.review.medium,
    ...params.review.low,
    ...params.review.suggestions,
  ];

  const inlineComments: InlineReviewCommentInput[] = [];
  const unanchoredFindings: ReviewFinding[] = [];

  for (const finding of allFindings) {
    const validLines = finding.file ? fileLineMap.get(finding.file) : undefined;
    if (finding.file && finding.line && validLines?.has(finding.line)) {
      const comment: InlineReviewCommentInput = {
        path: finding.file,
        line: finding.line,
        side: "RIGHT",
        body: formatFindingBody(finding),
      };
      if (finding.startLine && finding.startLine < finding.line && validLines.has(finding.startLine)) {
        comment.start_line = finding.startLine;
        comment.start_side = "RIGHT";
      }
      inlineComments.push(comment);
    } else {
      unanchoredFindings.push(finding);
    }
  }

  const verdictIcon =
    params.gate.verdict === "BLOCK" ? "🛑" : params.gate.verdict === "REVIEW" ? "⚠️" : "✅";

  const bodyLines: string[] = [
    `## ${verdictIcon} PR Guardian Verdict: \`${params.gate.verdict}\``,
    "",
    params.review.summary || params.gate.reason,
    "",
    `| High | Medium | Low | Suggestions | Verified & Pruned |`,
    `| ---: | ---: | ---: | ---: | ---: |`,
    `| ${params.review.high.length} | ${params.review.medium.length} | ${params.review.low.length} | ${params.review.suggestions.length} | ${params.prunedCount} |`,
  ];

  if (params.notes && params.notes.length > 0) {
    bodyLines.push("", ...params.notes.map((note) => `> ${note}`));
  }

  if (unanchoredFindings.length > 0) {
    bodyLines.push("", "### General / File-Level Findings", "");
    for (const f of unanchoredFindings) {
      const loc = f.file ? `\`${f.file}${f.line ? `:${f.line}` : ""}\` — ` : "";
      bodyLines.push(`- ${SEVERITY_BADGE[f.severity]} ${loc}${f.description}`);
      if (f.evidence) bodyLines.push(`  - *Evidence:* ${f.evidence}`);
      const verificationStatus = formatVerificationStatus(f);
      if (verificationStatus) bodyLines.push(`  - ${verificationStatus}`);
      if (f.recommendation) bodyLines.push(`  - *Recommendation:* ${f.recommendation}`);
    }
  }

  const failoverNote =
    params.provider.failovers.length > 0
      ? ` (failover from ${params.provider.failovers.map((f) => `${f.fromSlot}: ${f.reason.slice(0, 80)}`).join("; ")})`
      : "";
  const statsNote = params.agentStats
    ? ` · ${params.agentStats.turns} turns, ${params.agentStats.toolCalls} tool calls`
    : "";

  bodyLines.push(
    "",
    "---",
    `<sub>Specialists: ${params.specialists.join(", ")} · Provider: **${params.provider.label}** (\`${params.provider.model}\`)${failoverNote}${statsNote} · Commit: \`${params.headSha.slice(0, 7)}\`</sub>`,
  );

  const summaryBody = bodyLines.join("\n");

  let reviewUrl = "";
  let postedInlineCount = inlineComments.length;

  try {
    const res = await params.github.createPullRequestReview(params.owner, params.repo, params.prNumber, {
      commit_id: params.headSha,
      body: summaryBody,
      event: params.gate.githubReviewEvent,
      comments: inlineComments.slice(0, 30),
    });
    reviewUrl = res.html_url;
  } catch (err) {
    // Fallback on HTTP 422 (stale diff line / hunk mismatch): post all findings in review body
    const status = (err as { status?: number })?.status;
    if (status === 422 && inlineComments.length > 0) {
      postedInlineCount = 0;
      const fallbackBody = [
        summaryBody,
        "",
        "### Detailed Findings (inline placement fallback)",
        "",
        ...inlineComments.map((c) => `#### \`${c.path}:${c.line}\`\n${c.body}`),
      ].join("\n\n");
      const res = await params.github.createPullRequestReview(params.owner, params.repo, params.prNumber, {
        commit_id: params.headSha,
        body: fallbackBody,
        event: params.gate.githubReviewEvent,
      });
      reviewUrl = res.html_url;
    } else {
      throw err;
    }
  }

  // Emit deterministic Merge Gate Check Run (best-effort; succeeds when running as GitHub App)
  await params.github.createCheckRun(params.owner, params.repo, {
    name: "PR Guardian Gate",
    head_sha: params.headSha,
    status: "completed",
    conclusion: params.gate.checkConclusion,
    output: {
      title: `${params.gate.verdict}: ${params.gate.reason}`,
      summary: summaryBody,
    },
  });

  return { reviewUrl, inlineCount: postedInlineCount };
}
