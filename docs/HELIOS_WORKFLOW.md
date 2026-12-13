# Helios Workflow Intelligence — architecture and operations

This upgrade adds a durable, evidence-bound workflow layer on top of the
existing Helios review engine. It does **not** replace the native review
engine, Pi Durable scheduler, sandbox router, repository memory/wiki, or the
merge-score publisher. All new state lives under `wf*` Redis keys and is
additive; the existing readiness score/check publication is unchanged
(shadow mode).

## Phase 0 fixes (correctness)

- **Autofix credential shadowing** (`backend/autofix/service.py`): the
  fingerprint-selection loop rebound the GitHub token variable, sending a
  fingerprint as `Authorization: Bearer …`. Renamed to `fp_token`; regression
  tests assert the real token on exact, prefix, stacked, and push paths.
- **No premature resolution**: a pushed autofix no longer marks the finding
  `resolved`. It records `fix_commit_sha` etc. and stays open until a later
  verification decides. In `backend/workflow/findings.py`,
  `can_mark_resolved` requires confirmed validation plus CI/independent
  verification evidence at the current head.
- **No artificial confidence** (`backend/review/pipeline.py`): missing or
  unparseable model confidence was defaulted to 0.75 (passing the chill
  0.70 floor). It is now a documented 0.0 "unknown" sentinel (`Finding` is
  float-typed) and fails both profile floors instead of being kept.
  `workflow.findings.normalize_confidence` represents unknown as `None`.
- **Mandatory secret scanning** (`backend/review/publisher.py`): secret-rule
  findings from the deterministic scanner now always run; the full rule set
  remains gated on agent `tools`. All LLM-bound text in the review pipeline
  passes through `backend/redaction.py` (`call_llm` choke point). Autofix's
  direct LLM calls are not yet redacted — known gap.
- **`agent.enabled`** (`backend/main.py`, `backend/decision_flow.py`):
  `AgentConfig.enabled` now round-trips through create/update (previously
  silently dropped, and PUTs wiped a stored `false`); dispatch re-checks it.
- **Bot ingestion ≠ authorization** (`backend/events.py`,
  `cloudflare-worker/worker.js`): external bot reviews/comments are recorded
  and deduplicated (delivery-claimed) but return `skipped=="bot"` so they can
  never trigger chat/commands; bot `unresolved` thread events no longer
  reopen findings. The edge worker forwards external-reviewer events for
  collection and drops only Helios's own bot (`HELIOS_BOT_LOGINS`).
- **Tenant-scoped installation sync** (authenticated path): reviewer
  selection and any created default reviewer are scoped to the caller's
  tenant. Webhook-driven sync remains legacy-unscoped (no Clerk tenant
  mapping in installation payloads) — documented, not yet solved.

## New package: `backend/workflow/`

| Module | Role |
|---|---|
| `context.py` | `ContextManifest` (versioned, content-hashed, refs-only for large artifacts), append-only idempotent `Ledger` (`wfevt:`/`wfmanifest:` keys), deterministic `Projector` (replay uses recorded payloads; a new projector over the same backend reconstructs state after restart), `AgentTaskSpec`/`Result`, `select_specialists` |
| `findings.py` | `Evidence`, `UnifiedFinding` (dedupe by `finding_fingerprint` root cause; different defects on one line are not merged; conflicts → `UNCERTAIN`; stale-head evidence excluded from corroboration), validation vs remediation state machines, resolution gate |
| `impact.py` | Pure-stdlib impact analysis: Python AST + TS/JS import regexes, reverse import graph over provided texts, direct/transitive importers, matched tests. Incomplete coverage is explicit (`complete=False`, importer lists emptied) — it never claims "no importers" from partial indexing. No SCIP/LSP yet |
| `taskmaster.py` | 18-stage lifecycle (`NEW` → … → `MERGE_READY`/`SUPERSEDED`), deterministic task identity, generation pointer (`wfhead:`), NX idempotent transitions returning conflict dicts, token-fenced leases, supersede-on-new-head, delivery dedupe, budget modes (`budget`/`balanced`/`precise`/`ultra`; mandatory gates are never weakened by budget). Includes `StoreTaskBackend` over the real Redis store |
| `collector.py` | External Review Collector: provider detection (CodeRabbit, CodeAnt, Copilot, Sourcery, Qodo, Entelligence, Qlty, generic, human), deterministic metadata parsing (HTML markers, severity/category lines, file mentions — no LLM), sanitized `ExternalFinding` (untrusted data, never instructions), adaptive windows (min 90s, quiet 45s, normal timeout 300s, complex 900s, absolute cap 1200s), provider states incl. `RATE_LIMITED`/`TIMED_OUT`/`LATE`, edited/deleted handling, duplicate dropping, late-finding revalidation flags. `collect()` takes an injected fetcher/clock/sleep — it never blocks a request |
| `gate.py` | Deterministic merge gate. The quality score is **not an input**. Fail-closed precedence: `STALE` > `BLOCKED` > `WAITING_FOR_CI` > `WAITING_FOR_REVIEW` > `VERIFICATION_INCOMPLETE` > `HUMAN_APPROVAL_REQUIRED` > `NOT_READY` > `MERGE_READY` |
| `verification.py` | Verification planner (change-type → required categories, escalates to `full` for high/critical), flaky/outcome classification (`LIKELY_FLAKY` keeps the original failure), perf comparison (median/p95/IQR; `<3` comparable samples or high variance → `inconclusive`/`not_measured`, never a fabricated improvement) |
| `repair.py` | Bounded repair-loop planner (default max 3 iterations; stops on repeated failure signature, stale head, unavailable CI/verification, exhausted budget, no progress, human-required) |
| `reviewer_memory.py` | Measured per-provider precision/duplicate-rate/latency from outcomes only. Hints affect validation order/waiting only — metrics can never mark a finding correct, and there is no instruction-ingestion path |
| `evalbench.py` | Precision/recall/duplicate-rate evaluator over caller-supplied expected/found keys (denominators of 0 → `None`, never fake numbers) plus a synthetic seeded-defect catalog. Historical PR #38/#40/#41 replay fixtures are **not** included — they must be curated from real PR data |
| `specialists.py` | Mission role activation (`review_aggregator`, `finding_validator`, `risk_and_task_planner`, correctness/architecture/security/performance/test/coding/independent-verifier/learning) by deterministic risk/flags only. Also `classify_paths` (path-only risk band + flags), `focus_roles` (the guidance the single review prompt always carries) and `plan_specialist_passes` (capped, priority-ordered passes) |

### Wiring (shadow mode)

- `github_webhook` (`backend/main.py`): after PR validation, an idempotent
  shadow hook builds/persists the manifest, ensures the task (superseding on
  a new head), and appends a `manifest_built` ledger event. Guarded — it can
  never change dispatch or the response. Disable with
  `HELIOS_WORKFLOW_ENABLED=0`.
- `GET /repos/{owner}/{name}/pulls/{n}/workflow`: read-only endpoint serving
  the dashboard contract (stage/head/generation, manifest coverage,
  external providers observed in activity, unified findings, shadow gate
  computed from the stored readiness report, ledger timeline, budget mode).
  Returns 404 when no workflow state exists; coverage is `null` (unknown),
  never fabricated, when no manifest is stored.
- The gate is **shadow (advisory) by default**. Enforcement is opt-in per
  repo (`.pragent.yaml` `workflow_gate: enforce`) or backend-wide
  (`HELIOS_GATE_MODE=enforce`; a repo value wins). When enforced,
  `recompute_pr_readiness` evaluates the gate from the *live* merge signals
  (`workflow.gate.gate_from_merge_signals`) and the published Check Run /
  commit status additionally requires `MERGE_READY` — the legacy score gate
  still applies, so enforcement can only make a conclusion stricter. Inputs:
  critical findings, failing `mode: error` checks and blocking memory
  violations are critical blockers; `collection_complete` = PR Agent's own
  non-partial review is recorded for this head; verification = `targeted`
  only when at least one external check succeeded on head and none are
  failing/pending; the stored manifest must exist with no coverage gaps.
  Evaluation errors fail closed (`status: ERROR`). The reason surfaces in
  the check summary as `workflow_gate:<STATUS>`.
- External review collection is scheduled: the shadow hook queues the head
  (`wfcollect-pending:*`), the backend reaper loop (`_reap_loop`) leases it
  and runs `collector.collect()` against GitHub reviews + review comments
  (`workflow/scheduler.py`, 30 s poll, ≤3 in flight), persists a summary at
  `wfcollect:{repo}:{pr}:{head}` (14 d TTL) and appends an
  `external_review_collected` ledger event. The workflow endpoint returns it
  as `collection`, and a complete collection counts as collected evidence
  for the shadow gate.

## Review subagents and verified fixes

The review engine is no longer one generic pass per batch: `specialists.py`
decides which roles a diff justifies, and the pipeline renders their guidance
into the review prompt.

- **Always on, free:** every Pass B call carries the role-focus block for the
  roles the changed paths select (`security_reviewer`, `performance_reviewer`,
  `test_and_regression_agent`, `architecture_reviewer`), headed
  `Role guidance for this diff: …`. No extra LLM call.
- **Opt-in focused passes:** `specialists.enabled: true` in `.pragent.yaml`
  (or `REVIEW_SPECIALIST_PASSES=1` for an operator) runs each selected role as
  its own strict-schema pass over the highest-risk diff batch, headed
  `Specialist review: <role>`, concurrently under `REVIEW_CONCURRENCY`,
  checkpointed per role, merged before Pass C so fingerprints dedupe. A failing
  pass is logged and recorded as a coverage gap — it never fails the review.
  Budget: `specialists.max_passes` (default 2, +1 at critical, 1 on a partial
  run, capped at 3); `specialists.roles` narrows the set.
  `REVIEW_SPECIALIST_PASSES=0` disables it even where a repo opted in.
- **Verified fixes:** `backend/autofix/verify.py` asks a separate, read-only
  pass whether an LLM-authored edit resolves the finding (strict
  `{verdict, confidence, objections}`), and `workflow/repair.RepairLoop` bounds
  the retry (2 attempts, stopping on repeated objections). Verification never
  marks a finding resolved — findings still close only when a later review
  confirms the fix. `REVIEW_FIX_VERIFICATION=0` turns it off.
- **Run reporting:** `run_structured_review` returns
  `specialists: {enabled, risk_band, focus_roles, roles_run, roles_failed,
  roles_skipped, findings_added}`; `main.py` stores it on the run record and
  the web PR page renders it next to merge readiness.

## Execution backends (`backend/sandboxes/execution.py`)

One provider-neutral `ExecutionBackend` protocol (create/checkout/prepare/
run/read/patch/artifacts/snapshot/restore/pause/destroy) with
`ExecutionResult` evidence bound to an exact code SHA. `review_only` results
and unavailable/timed-out executions can never satisfy
`execution_gate_satisfied`.

- `LocalExecutionBackend`: real isolated subprocess execution in a temp
  workspace (argv-only, command allowlist, timeouts, path-traversal guards,
  artifact files with sha256 refs, git clone/apply for local paths). It is
  same-user process execution, **not** an OS sandbox — documented as such.
- `CodeSandboxCloudBackend` (`providers_codesandbox_cloud.py` +
  `codesandbox_exec.mjs`): real cloud microVMs via the official
  `@codesandbox/sdk` from a small Node JSON-lines helper (tokens only via
  child env `CSB_API_KEY`/`CODESANDBOX_API_TOKEN`, never argv/logs).
  Enable: install the SDK (`backend/sandboxes/package.json`), set the token
  env var (also a recognized runtime-settings secret), set
  `HELIOS_CODESANDBOX_EXEC=1`, optionally pass `test_command` in PR context.
  Live verification note (2026-12-11): the maintainer account's workspace is
  frozen ("Your workspace has been frozen. Please upgrade or increase your
  spending limit"), so VM start is rejected until the spending limit is
  raised; the frozen-account failure path is implemented and tested, and
  every failure falls back to review-only with `cpu_seconds=0` — never a
  fake execution success.

## Dashboards

- Web (`web/`): "Workflow intelligence" card on the PR detail page
  (`web/src/components/pr-intelligence.tsx`, `api.workflow`). Honest
  unavailable/partial states; success styling only for literal
  `MERGE_READY`.
- Desktop (Tauri `src/`): "Workflow & wiki" page (`src/pages/intelligence.tsx`)
  reads the same `/workflow` and `/wiki/ask` endpoints (stage, gate + mode,
  coverage, collection, blockers; Repo Wiki answers with references).

## Configuration summary

| Env | Meaning |
|---|---|
| `HELIOS_WORKFLOW_ENABLED` | `0` disables the webhook shadow hook and collector scheduling (endpoint reads remain) |
| `HELIOS_GATE_MODE` | `shadow` (default) or `enforce`; `.pragent.yaml` `workflow_gate` overrides per repo |
| `HELIOS_COLLECTOR_ENABLED` | `0` disables only collector scheduling |
| `HELIOS_COLLECTOR_POLL_S`, `HELIOS_COLLECTOR_MAX_IN_FLIGHT` | Collector poll interval (default 30) and concurrency (default 3) |
| `HELIOS_WORKFLOW_TTL_S` | TTL for `wf*` task/pointer/delivery keys, refreshed on write (default 30 d, min 1 d) |
| `HELIOS_LOCAL_SANDBOX` | `bwrap` runs local execution inside bubblewrap (no network, read-only root); refuses to run if bwrap is missing |
| `HELIOS_CODESANDBOX_EXEC` | `1` enables real CodeSandbox execution in the codesandbox provider |
| `CSB_API_KEY` / `CODESANDBOX_API_TOKEN` | CodeSandbox API token (secret; runtime-settings recognized) |
| `HELIOS_CODESANDBOX_HELPER`, `HELIOS_NODE_BIN` | Overrides for helper path / node binary |
| `HELIOS_BOT_LOGINS` | Edge worker: comma-separated own-bot logins never forwarded (default `pr-agent[bot]`) |
| `REVIEW_SPECIALIST_PASSES` | `1` forces focused review passes on for every repo, `0` disables them; unset follows `.pragent.yaml` |
| `REVIEW_FIX_VERIFICATION` | `0` disables independent verification of LLM-authored fixes (on by default) |

## Known limitations (explicit, not hidden)

1. Gate enforcement is shadow-only; score-based `passes_gate` still governs
   published conclusions.
2. Impact analysis is heuristic (AST/regex over provided texts), not
   SCIP/LSP-precise; dynamic dispatch/reflection gaps surface as coverage
   warnings, and escalation to broader review is the caller's job.
3. Collector scheduling runs in-process from the backend reaper loop
   (lease-protected, so multiple workers are safe). It reads only the first
   page (100) of reviews and review comments per poll to protect API quota.
4. Redaction runs for every LLM call through `llm_router.chat_completion`
   (chat, wiki, autofix) and the review pipeline's `call_llm`.
5. `Finding.confidence` remains a float; unknown confidence is a 0.0
   sentinel that now fails profile floors. A `float | None` model change is
   the cleaner follow-up.
6. Perf comparison needs comparable measured samples; specialized hardware
   verification is reported unavailable rather than estimated.
7. Historical HeliosBench fixtures (PRs #38/#40/#41) are not curated in
   this change; the evaluator and synthetic seeded catalog are.
8. Full installation→tenant mapping for webhook-driven sync is incomplete
   (see Phase 0 notes).
9. `wf*` task/pointer/delivery keys now carry a TTL refreshed on every
   write (`HELIOS_WORKFLOW_TTL_S`). Ledger sequence numbers are still
   computed from a read (concurrent appends to the same head may race
   numbering; NX dedupe still prevents duplicates).
10. `LocalExecutionBackend` defaults to same-user process execution with a
    scrubbed env, a private `HOME` (no dotfile credentials), no global git
    config, and POSIX CPU/memory/file-size rlimits with process-group kill.
    That is still not an OS sandbox: untrusted PR code needs
    `HELIOS_LOCAL_SANDBOX=bwrap` (Linux), the CodeSandbox cloud backend, or
    platform CI. Windows has no equivalent wrapper here.
12. Impact analysis remains heuristic (no SCIP/LSP index), and HeliosBench
    still ships synthetic fixtures only; both are tracked follow-ups.
13. The CodeSandbox cloud backend stays opt-in (`HELIOS_CODESANDBOX_EXEC=1`)
    and the maintainer workspace is still frozen; execution falls back to
    review-only until the spending limit is raised (account action, not code).
11. The edge worker's own-bot default (`pr-agent[bot]`) must be overridden
    via `HELIOS_BOT_LOGINS` if the deployed GitHub App login differs.
12. Focused review passes see the highest-risk diff batch only; when the diff
    was split, the remaining batches are covered by the general pass and the
    gap is stated in the pass's coverage note rather than silently reviewed.
13. Fix verification judges a candidate edit from the finding, the original
    windows and the diff. It is evidence about this change, not proof of
    correctness, and it never closes a finding by itself.
