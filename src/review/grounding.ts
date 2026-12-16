import type { ReviewFinding } from "../robin/review-parser";

/**
 * Deterministic grounding checks for review findings. They run before the LLM verifier and need
 * no model call, so they cannot be talked out of a verdict by a weak provider.
 *
 * The first check catches the most embarrassing false positive: a finding whose own suggested
 * fix is already the code in the file ("plan is computed before windows are gathered", with a
 * suggested fix that gathers first and plans second - which is exactly what the file does).
 */

const ANNOTATION_WIDTH = 5; // matches NUMBER_WIDTH in robin/diff-annotate.ts
const ANNOTATION_GAP = 2;

/** Replacements shorter than this (normalized, no spaces) are too generic to compare (`}`, `return;`). */
const MIN_COMPARABLE_CHARS = 12;
/** How far from the finding's line a matching block still counts as "the code is already there". */
const NEIGHBOURHOOD_LINES = 25;

export type FileLines = ReadonlyMap<number, string>;

export function normalizeCodeLine(text: string): string {
  return text.replace(/\s+/g, " ").trim();
}

/** New-file lines (added + context) per path, read back out of the line-annotated diff. */
export function newFileLinesFromAnnotatedDiff(annotatedDiff: string): Map<string, Map<number, string>> {
  const files = new Map<string, Map<number, string>>();
  let current: Map<number, string> | null = null;

  for (const raw of annotatedDiff.split("\n")) {
    const body = raw.slice(ANNOTATION_WIDTH + ANNOTATION_GAP);
    const header = body.match(/^diff --git a\/.+ b\/(.+)$/);
    if (header) {
      current = new Map();
      files.set(header[1].trim(), current);
      continue;
    }
    if (!current) continue;

    const num = raw.slice(0, ANNOTATION_WIDTH).trim();
    if (!/^\d+$/.test(num)) continue; // removed lines, hunk headers and markers carry no number
    // body[0] is the diff marker (`+` or a space); the rest is file content.
    current.set(Number(num), body.slice(1));
  }
  return files;
}

export function linesFromFileContent(content: string): Map<number, string> {
  const lines = new Map<number, string>();
  content.split(/\r?\n/).forEach((text, index) => lines.set(index + 1, text));
  return lines;
}

function comparableLines(text: string): string[] {
  return text
    .split(/\r?\n/)
    .map(normalizeCodeLine)
    .filter((line) => line.length > 0);
}

/**
 * True when `replacement` already appears, as a contiguous run of non-blank lines, in
 * `existing` near the finding. Whitespace is ignored.
 */
export function isAlreadyPresent(
  replacement: string,
  existing: FileLines,
  anchorLine?: number,
  minChars = MIN_COMPARABLE_CHARS,
): boolean {
  const wanted = comparableLines(replacement);
  if (wanted.length === 0) return false;
  if (wanted.join("").replace(/\s/g, "").length < minChars) return false;

  const candidates: string[] = [];
  const sortedNumbers = [...existing.keys()].sort((a, b) => a - b);
  for (const lineNo of sortedNumbers) {
    if (anchorLine !== undefined && Math.abs(lineNo - anchorLine) > NEIGHBOURHOOD_LINES + wanted.length) continue;
    const text = normalizeCodeLine(existing.get(lineNo) ?? "");
    if (text) candidates.push(text);
  }

  outer: for (let start = 0; start + wanted.length <= candidates.length; start++) {
    for (let offset = 0; offset < wanted.length; offset++) {
      if (candidates[start + offset] !== wanted[offset]) continue outer;
    }
    return true;
  }
  return false;
}

export interface NoOpFinding {
  finding: ReviewFinding;
  reason: string;
}

/**
 * Splits findings into those that stay and those whose suggested change is already the code in
 * the file. `linesFor` returns the best available view of the file (head file, else diff lines).
 */
export function partitionNoOpFindings(
  findings: ReviewFinding[],
  linesFor: (path: string) => FileLines | undefined,
): { kept: ReviewFinding[]; noOps: NoOpFinding[] } {
  const kept: ReviewFinding[] = [];
  const noOps: NoOpFinding[] = [];

  for (const finding of findings) {
    const lines = finding.file ? linesFor(finding.file) : undefined;
    const anchor = finding.line;
    let reason: string | null = null;

    if (lines) {
      if (finding.suggestion && isAlreadyPresent(finding.suggestion, lines, anchor)) {
        reason = `the suggested change is identical to code already at ${finding.file}:${finding.startLine ?? anchor ?? "?"}`;
      } else if (finding.codeSnippet && isAlreadyPresent(finding.codeSnippet, lines, anchor, MIN_COMPARABLE_CHARS * 2)) {
        reason = `the proposed code is identical to code already at ${finding.file}:${anchor ?? "?"}`;
      }
    }

    if (reason) noOps.push({ finding, reason });
    else kept.push(finding);
  }
  return { kept, noOps };
}
