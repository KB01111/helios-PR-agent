import { describe, expect, it, vi } from "vitest";
import { evaluateMergeGate } from "../src/review/merge-gate";
import { verifyFindingsAdversarially } from "../src/review/verifier";
import { ReviewParser, type ReviewFinding, type StructuredReview } from "../src/robin/review-parser";

function reviewWith(findings: Partial<Record<"high" | "medium" | "low" | "suggestions", unknown[]>>): StructuredReview {
  return ReviewParser.parse(JSON.stringify({ summary: "s", high: [], medium: [], low: [], suggestions: [], ...findings }));
}

function withVerified(review: StructuredReview, verified: boolean | undefined): StructuredReview {
  const mark = (list: ReviewFinding[]) => list.map((f) => ({ ...f, verified }));
  return { ...review, high: mark(review.high), medium: mark(review.medium) };
}

const BLOCKING_HIGH = {
  file: "src/Helios.Launcher/Windows/AltTabHook.cs",
  line: 42,
  category: "win32_resource_leak",
  confidence: "high",
  evidenceLevel: "STATICALLY_VERIFIED",
  evidence: "Start() assigns _thread before SetWindowsHookEx succeeds.",
  mergeBlocking: true,
  description: "Failed hook installation leaves hook state marked active.",
  recommendation: "Assign _thread only after hook handle is non-zero.",
  codeSnippet: "",
};

describe("ReviewParser + Merge Gate", () => {
  it("parses evidenceLevel and mergeBlocking and blocks only on verified, substantiated defects", () => {
    const parsed = ReviewParser.parse(JSON.stringify({ summary: "Found a hook leak.", high: [BLOCKING_HIGH] }));
    expect(parsed.high[0].evidenceLevel).toBe("STATICALLY_VERIFIED");
    expect(parsed.high[0].mergeBlocking).toBe(true);

    const gate = evaluateMergeGate(withVerified(parsed, true), true);
    expect(gate.verdict).toBe("BLOCK");
    expect(gate.githubReviewEvent).toBe("REQUEST_CHANGES");
    expect(gate.checkConclusion).toBe("action_required");
  });

  it("never lets an unverified finding block, however confident the model sounds", () => {
    const parsed = reviewWith({ high: [BLOCKING_HIGH] });
    for (const verified of [undefined, false]) {
      const gate = evaluateMergeGate(withVerified(parsed, verified), true);
      expect(gate.verdict).toBe("REVIEW");
      expect(gate.githubReviewEvent).toBe("COMMENT");
    }
  });

  it("does not read `verified` from model output", () => {
    const parsed = reviewWith({ high: [{ ...BLOCKING_HIGH, verified: true, verification: "trust me" }] });
    expect(parsed.high[0].verified).toBeUndefined();
    expect(parsed.high[0].verification).toBeUndefined();
    expect(evaluateMergeGate(parsed, true).verdict).toBe("REVIEW");
  });

  it("treats a missing evidenceLevel as no evidence (it used to count as substantiated)", () => {
    const { evidenceLevel: _omit, ...withoutLevel } = BLOCKING_HIGH;
    const parsed = withVerified(reviewWith({ high: [withoutLevel] }), true);
    expect(evaluateMergeGate(parsed, true).verdict).toBe("REVIEW");
  });

  it("downgrades SUSPECTED findings to REVIEW instead of auto-blocking merge", () => {
    const parsed = withVerified(
      reviewWith({ high: [{ ...BLOCKING_HIGH, confidence: "medium", evidenceLevel: "SUSPECTED" }] }),
      true,
    );
    const gate = evaluateMergeGate(parsed, true);
    expect(gate.verdict).toBe("REVIEW");
    expect(gate.githubReviewEvent).toBe("COMMENT");
    expect(gate.checkConclusion).toBe("neutral");
  });

  it("never blocks on output from an advisory (unpinned free router) provider", () => {
    const parsed = withVerified(reviewWith({ high: [BLOCKING_HIGH] }), true);
    const gate = evaluateMergeGate(parsed, true, { advisoryProvider: true });
    expect(gate.verdict).toBe("REVIEW");
    expect(gate.githubReviewEvent).toBe("COMMENT");
    expect(gate.reason).toMatch(/advisory/);
  });

  it("respects mergeBlocking:false from the verifier on a High finding", () => {
    const parsed = withVerified(reviewWith({ high: [{ ...BLOCKING_HIGH, mergeBlocking: false }] }), true);
    expect(evaluateMergeGate(parsed, true).verdict).toBe("REVIEW");
  });

  it("passes when only low findings and suggestions remain", () => {
    const parsed = reviewWith({ low: [{ ...BLOCKING_HIGH }], suggestions: [{ ...BLOCKING_HIGH }] });
    expect(evaluateMergeGate(parsed, true).verdict).toBe("PASS");
  });
});

describe("Adversarial verifier (basic protocol)", () => {
  it("drops REFUTED findings and keeps CONFIRMED ones marked verified", async () => {
    const parsed = reviewWith({
      high: [{ ...BLOCKING_HIGH, file: "a.cs", line: 10, description: "Real null deref" }],
      medium: [{ ...BLOCKING_HIGH, file: "b.cs", line: 20, mergeBlocking: false, description: "Prefer camelCase" }],
    });
    const llm = {
      chatCompletion: vi.fn().mockResolvedValue({
        content: JSON.stringify({
          verdicts: [
            { id: 0, verdict: "CONFIRMED", mergeBlocking: true, reason: "a.cs:10 dereferences x without a null check." },
            { id: 1, verdict: "REFUTED", reason: "Cosmetic style nit." },
          ],
        }),
      }),
    };

    const result = await verifyFindingsAdversarially(llm, parsed, "+ var x = null;");
    expect(result.prunedCount).toBe(1);
    expect(result.verifiedCount).toBe(1);
    expect(result.review.high).toHaveLength(1);
    expect(result.review.high[0].verified).toBe(true);
    expect(result.review.high[0].verification).toMatch(/a\.cs:10/);
    expect(result.review.medium).toHaveLength(0);
    expect(result.verifierAvailable).toBe(true);
  });
});
