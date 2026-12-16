# Review accuracy

How PR Guardian keeps wrong comments off a pull request, and what to do when one slips through.

## Incident: KB01111/helios#55

Four of the six comments on that PR were wrong, and the HIGH one produced a `BLOCK` verdict with `REQUEST_CHANGES`:

| Comment | Why it was wrong |
| --- | --- |
| HIGH: tile plan computed before windows are gathered | The file gathers first, then plans. The "suggested fix" was the existing code. |
| MEDIUM: a failed save still sends a refresh event | Settings are rolled back before the event, and the event shows the error. |
| MEDIUM: one app in two roles could claim the wrong window | Both waits are for the same app on the same display; an existing test covers it. |
| LOW: let users change the 45 s wait | New setting, outside the PR's stated scope. |
| Suggestion: document the roles-text helper | It already has a doc comment. |

### Root causes

1. **The verifier never saw the code the claim was about.** It got the annotated diff only (hunks, first 60 000 chars). Every wrong claim concerned code outside, or only partly inside, those hunks: ordering inside a function, a rollback a few lines away, a doc comment above an unchanged symbol, a test in another file.
2. **Only high/medium findings were verified.** Low findings and suggestions were posted unchecked.
3. **The verifier failed open and defaulted to KEEP.** A finding without a decision, an unparseable answer or a failed call all meant "keep". The PR showed `Verified & Pruned: 0`, which looked like "verified, nothing wrong" but was indistinguishable from "verifier did not work".
4. **The merge gate trusted the reviewer's own labels.** A finding with a missing `evidenceLevel` counted as substantiated, and nothing independent had to confirm it, so the model's self-reported confidence was enough for `BLOCK` + `REQUEST_CHANGES`.
5. **The review ran on an unpinned router.** The log showed failover from OpenCode Go (HTTP 429) and OpenRouter (HTTP 402) to `openrouter/free`, which serves each request with whatever model it picks. That weakest link was allowed to block a merge.
6. **No scope awareness.** The PR description said it only uses three existing fields, yet the reviewer asked for a new setting. Neither the reviewer nor the verifier was told to treat the description as scope.
7. **No check for self-evidently empty advice.** A suggestion identical to the current code is proof that the finding is wrong, and needs no LLM to detect.

## Pipeline now

```
reviewer (agentic, tools)   prompt: grounding rules - quote lines, ordering claims need the actual order,
        |                           never suggest what is already there, stay inside PR scope
        v
deterministic grounding     drop findings whose suggestion/snippet already exists near the finding
        |                   (head file if loadable, else diff lines)
        v
evidence verifier (LLM)     every finding, in batches; sees the real file at the PR head (full file or windows),
        |                   the diff and the PR description; CONFIRMED / REFUTED / UNVERIFIABLE
        v
merge gate                  BLOCK only for verified && substantiated evidenceLevel && confidence != low
                            advisory provider (openrouter-free) -> never blocks
```

Behaviour you can rely on:

- Only `CONFIRMED` findings are marked verified and shown with a "Verified against the code" line.
- `REFUTED`, `UNVERIFIABLE`, and "no verdict returned" all drop the finding.
- If the verifier itself fails (outage, unparseable output), findings are kept so an outage never silences the review, but they are marked unverified, flagged in the summary, and cannot block.
- `ENABLE_EVIDENCE_VERIFIER=false` keeps findings but also disables blocking.
- `verified` is set only by the verifier. It is never read from model output.

## When a bad comment still gets through

1. Add the code, the comment and the maintainer's reason as a regression case in `tests/verifier.test.ts` (see the PR #55 fixtures).
2. Check the verdict comment footer: the provider, any failover, and whether the summary carries a "verifier unavailable" or "advisory" note.
3. If the claim was true of the diff but false of the file, the verifier's context is the thing to look at (`renderFileContext`, file fetch limits `maxFiles`).
