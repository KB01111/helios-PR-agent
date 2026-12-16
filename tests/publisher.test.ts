import { describe, expect, it, vi } from "vitest";
import type { GitHubClient } from "../src/github/client";
import { publishPullRequestReview } from "../src/github/publisher";
import { evaluateMergeGate } from "../src/review/merge-gate";
import type { StructuredReview } from "../src/robin/review-parser";

describe("publishPullRequestReview verification status", () => {
  it("shows verification status for both inline and general/unanchored findings", async () => {
    const createPullRequestReview = vi.fn().mockResolvedValue({ html_url: "https://github.com/o/r/pull/1#pullrequestreview-1" });
    const createCheckRun = vi.fn().mockResolvedValue(undefined);
    const github = { createPullRequestReview, createCheckRun } as unknown as GitHubClient;

    const review: StructuredReview = {
      summary: "Summary text.",
      high: [
        {
          severity: "high",
          category: "correctness",
          confidence: "high",
          evidenceLevel: "STATICALLY_VERIFIED",
          mergeBlocking: true,
          file: "src/a.ts",
          line: 1,
          description: "Inline verified bug.",
          recommendation: "Fix it.",
          verified: true,
          verification: "src/a.ts:1 dereferences null.",
        },
        {
          severity: "high",
          category: "correctness",
          confidence: "high",
          evidenceLevel: "STATICALLY_VERIFIED",
          mergeBlocking: true,
          file: "src/other.ts",
          line: 99,
          description: "Unanchored verified bug.",
          recommendation: "Fix other.",
          verified: true,
          verification: "src/other.ts:99 misses guard.",
        },
      ],
      medium: [
        {
          severity: "medium",
          category: "reliability",
          confidence: "medium",
          file: "src/other.ts",
          line: 120,
          description: "Unanchored unverified concern.",
          recommendation: "Check caller.",
          verified: false,
        },
      ],
      low: [],
      suggestions: [],
      rawResponse: "",
    };

    const gate = evaluateMergeGate(review, true);
    await publishPullRequestReview({
      github,
      owner: "o",
      repo: "r",
      prNumber: 1,
      headSha: "abcdef1234567890",
      prFiles: [{ filename: "src/a.ts", status: "modified", additions: 1, deletions: 0, patch: "@@ -0,0 +1,1 @@\n+const x = null;" }],
      review,
      gate,
      provider: { slot: "opencode-go", label: "OpenCode Go", model: "deepseek-v4.1-flash", failovers: [] },
      specialists: ["Functional Correctness"],
      prunedCount: 0,
    });

    const payload = createPullRequestReview.mock.calls[0][3] as {
      body: string;
      comments: Array<{ body: string }>;
    };
    expect(payload.comments).toHaveLength(1);
    expect(payload.comments[0].body).toContain("**Verified against the code:** src/a.ts:1 dereferences null.");
    expect(payload.body).toContain("**Verified against the code:** src/other.ts:99 misses guard.");
    expect(payload.body).toContain("_Not verified: the verifier did not confirm this finding, so it cannot block merge._");
  });
});
