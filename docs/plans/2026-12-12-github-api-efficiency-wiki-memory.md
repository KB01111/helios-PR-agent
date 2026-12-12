# GitHub API efficiency, Repo Wiki and Memory improvements

Date: 2026-12-12

## Why

The backend hit GitHub's API rate limit for the first time. An audit of every
GitHub call site found several amplifiers that grew as features landed (merge
readiness, Helios workflow, Repo Wiki, Memory):

| # | Amplifier | Cost |
|---|-----------|------|
| 1 | Every CI `check_run` / `check_suite` / `status` completion schedules a merge-readiness recompute. The debounce is 12 s, and the dirty-PR sweeper re-runs every 60 s. | ~7 GETs + 1–3 writes per recompute, many per CI run |
| 2 | A readiness recompute that **raises** never clears `prdirty:*`, so the 60 s sweeper retries it every minute for up to 7 days (the dirty TTL). | Up to 20 PRs × ~8 calls × 60/h ≈ 9,600 calls/h, above the 5,000/h limit |
| 3 | Repos without `.pragent.yaml` cache nothing, so every readiness pass, review and draft check re-probes both config filenames. | 2 × 404 per pass |
| 4 | No client honours `X-RateLimit-*` or `Retry-After`. After the first 403/429 every caller keeps sending requests, which extends secondary-limit penalties. | Unbounded |
| 5 | No conditional requests (ETag). Re-reading an unchanged PR, check runs, reviews or files costs full quota each time, even though GitHub does not count `304 Not Modified` responses against the primary limit. | Every repeat GET |
| 6 | The `@pr-agent` / `/review` comment path checks collaborator permission with a live API call on every comment. | 1 per comment |
| 7 | Repo Wiki re-downloads every key file on each re-index, and a burst of merges triggers one full re-index per merge. | ~15 calls per merge |
| 8 | Memory bootstrap requests 7 well-known files one by one, mostly 404s. | 7–8 calls |

## Plan

### A. Rate-limit-aware GitHub HTTP layer (`backend/gh_http.py`)

- An `httpx` transport wrapper that only acts on `api.github.com`:
  - records `X-RateLimit-Remaining/Limit/Reset/Resource` per credential (keyed
    by a hash of the token, never the token itself);
  - on a primary-limit (`remaining: 0`) or secondary-limit (`Retry-After`, or a
    "secondary rate limit" message) 403/429, starts a cooldown for that
    credential. Until the cooldown ends, requests are answered locally with a
    synthetic `429` (`x-pr-agent-ratelimited: 1`) instead of being sent;
  - adds `If-None-Match` to GETs from a bounded in-process ETag cache and turns
    the `304` back into the cached `200`, so existing callers need no change.
    Callers that set their own `If-None-Match` are passed through untouched.
- `gh_http.client(**kw)` factory used by every GitHub call site instead of
  `httpx.AsyncClient(...)`. It respects test monkeypatches of `httpx.AsyncClient`.
- `gh_http.background_budget_ok()` lets background jobs back off when a
  cooldown is active or a credential's remaining quota is low.
- Expose the snapshot at `GET /github/rate-limit` and in `/health`.

### B. Merge-readiness / PR agent

- Debounce is configurable (`READINESS_DEBOUNCE_S`, default raised 12 s → 30 s).
- Failure budget: after 5 consecutive recompute failures for one PR, clear its
  dirty marker instead of retrying every minute for a week.
- The dirty-PR sweeper and other background sweeps skip their GitHub work while
  the budget is low or a cooldown is active.
- Negative cache for absent `.pragent.yaml` (10 minutes, per base ref; pushes to
  the default branch that touch config files still invalidate it).
- Cache collaborator-permission checks (write: 5 min, no write: 1 min).

### C. Repo Wiki

- Cache key-file text by Git blob SHA (immutable content), so a re-index only
  downloads files that changed.
- Coalesce merge-triggered refreshes: at most one auto-refresh per repo per
  10 minutes, and none while the GitHub budget is low.

### D. Memory

- Bootstrap lists the repository root once and only downloads bootstrap files
  that exist. The listing also proves Contents access. If the listing fails, it
  falls back to the old per-file path, so fetch errors are still told apart
  from verified absence.

## Verification

- Unit tests for the transport (headers, cooldown, synthetic 429, ETag 304
  replay, passthrough), the failure budget, the config negative cache, the
  permission cache, the wiki blob cache, the merge-refresh coalescing and the
  single-listing bootstrap.
- Full `pytest backend/tests` must stay green.
