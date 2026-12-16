import type { ReviewFinding, StructuredReview } from "../robin/review-parser";

export type MergeVerdict = "PASS" | "REVIEW" | "BLOCK";

export interface MergeGateDecision {
  verdict: MergeVerdict;
  githubReviewEvent: "COMMENT" | "REQUEST_CHANGES";
  checkConclusion: "success" | "neutral" | "action_required";
  blockingCount: number;
  reason: string;
}

export interface MergeGateOptions {
  /**
   * True when the review or the verifier ran on an unpinned router (the free OpenRouter fallback),
   * which picks an arbitrary model per request. Its output is advisory: it can never block a merge.
   */
  advisoryProvider?: boolean;
}

const SUBSTANTIATED_EVIDENCE = new Set([
  "STATICALLY_VERIFIED",
  "DOCUMENTATION_CONFIRMED",
  "COMPILER_CONFIRMED",
]);

/**
 * Deterministic merge gate.
 *
 * A finding can only produce `BLOCK` when all of these hold:
 * - an independent verifier CONFIRMED it against the code at the PR head (`verified === true`);
 * - the reviewer named a substantiated evidence level (a missing level is not evidence);
 * - the reviewer's confidence is not low;
 * - it is a High finding not marked `mergeBlocking: false`, or a Medium finding marked `mergeBlocking: true`.
 *
 * Anything else that is High/Medium produces `REVIEW`. Clean or low/suggestion-only reviews produce `PASS`.
 * Output from an advisory provider never blocks.
 */
export function evaluateMergeGate(
  review: StructuredReview,
  enforceMergeGate: boolean,
  options: MergeGateOptions = {},
): MergeGateDecision {
  const isSubstantiated = (f: ReviewFinding): boolean => {
    if (f.verified !== true) return false;
    if (f.confidence === "low") return false;
    return f.evidenceLevel !== undefined && SUBSTANTIATED_EVIDENCE.has(f.evidenceLevel);
  };

  const blockingFindings = options.advisoryProvider
    ? []
    : [
        ...review.high.filter((f) => f.mergeBlocking !== false && isSubstantiated(f)),
        ...review.medium.filter((f) => f.mergeBlocking === true && isSubstantiated(f)),
      ];

  if (blockingFindings.length > 0) {
    return {
      verdict: "BLOCK",
      githubReviewEvent: enforceMergeGate ? "REQUEST_CHANGES" : "COMMENT",
      checkConclusion: enforceMergeGate ? "action_required" : "neutral",
      blockingCount: blockingFindings.length,
      reason: `${blockingFindings.length} verified blocking finding(s) require resolution before merge.`,
    };
  }

  const reviewFindings = review.high.length + review.medium.length;
  if (reviewFindings > 0) {
    const why = options.advisoryProvider
      ? "reviewed on a fallback model, so findings are advisory and cannot block"
      : "none is both verified against the code and merge-blocking";
    return {
      verdict: "REVIEW",
      githubReviewEvent: "COMMENT",
      checkConclusion: "neutral",
      blockingCount: 0,
      reason: `${reviewFindings} finding(s) flagged for human review (${why}).`,
    };
  }

  return {
    verdict: "PASS",
    githubReviewEvent: "COMMENT",
    checkConclusion: "success",
    blockingCount: 0,
    reason: "No blocking or high-risk defects found.",
  };
}
