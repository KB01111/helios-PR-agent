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

/** Replacements shorter than this (excluding whitespace) are too generic to compare (`}`, `return;`). */
const MIN_COMPARABLE_CHARS = 12;
export type FileLines = ReadonlyMap<number, string>;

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
    if (!/^\d+$/.test(num) || (body[0] !== "+" && body[0] !== " ")) continue; // removed lines, hunk headers and markers carry no number
    // body[0] is the diff marker (`+` or a space); the rest is file content.
    current.set(Number(num), body.slice(1));
  }
  return files;
}

export function linesFromFileContent(content: string): Map<number, string> {
  const lines = new Map<number, string>();
  const rows = content.split("\n");
  if (rows.at(-1) === "") rows.pop(); // A terminal newline does not add a file line.
  rows.forEach((text, index) => lines.set(index + 1, text));
  return lines;
}

/** True only when every line in the exact replacement range is available and identical. */
export function isAlreadyPresent(
  replacement: string,
  existing: FileLines,
  startLine: number,
  endLine = startLine,
): boolean {
  if (!Number.isSafeInteger(startLine) || !Number.isSafeInteger(endLine) || startLine < 1) return false;
  if (replacement.replace(/\s/g, "").length < MIN_COMPARABLE_CHARS) return false;
  const wanted = replacement.split("\n");
  return wanted.length === endLine - startLine + 1 &&
    wanted.every((line, offset) => existing.get(startLine + offset) === line);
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
    const end = finding.line;
    const start = finding.startLine ?? end;

    // Only suggestion declares an exact replacement. A codeSnippet can be an example.
    if (lines && finding.suggestion && start !== undefined && end !== undefined &&
        isAlreadyPresent(finding.suggestion, lines, start, end)) {
      noOps.push({
        finding,
        reason: `the suggested change is identical to code already at ${finding.file}:${start}`,
      });
    }
    else kept.push(finding);
  }
  return { kept, noOps };
}
