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
| `specialists.py` | Mission role activation (`review_aggregator`, `finding_validator`, `risk_and_task_planner`, correctness/architecture/security/performance/test/coding/independent-verifier/learning) by deterministic risk/flags only |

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
- The gate is **advisory/shadow only in this change**: `passes_gate` and
  published check conclusions are unchanged. Enforcement is a follow-up
  behind explicit opt-in.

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
- Desktop (Tauri `src/`): intentionally unchanged in this change — web and
  the live backend are the supported surfaces; desktop parity is a follow-up.

## Configuration summary

| Env | Meaning |
|---|---|
| `HELIOS_WORKFLOW_ENABLED` | `0` disables the webhook shadow hook (endpoint reads remain) |
| `HELIOS_CODESANDBOX_EXEC` | `1` enables real CodeSandbox execution in the codesandbox provider |
| `CSB_API_KEY` / `CODESANDBOX_API_TOKEN` | CodeSandbox API token (secret; runtime-settings recognized) |
| `HELIOS_CODESANDBOX_HELPER`, `HELIOS_NODE_BIN` | Overrides for helper path / node binary |
| `HELIOS_BOT_LOGINS` | Edge worker: comma-separated own-bot logins never forwarded (default `pr-agent[bot]`) |

## Known limitations (explicit, not hidden)

1. Gate enforcement is shadow-only; score-based `passes_gate` still governs
   published conclusions.
2. Impact analysis is heuristic (AST/regex over provided texts), not
   SCIP/LSP-precise; dynamic dispatch/reflection gaps surface as coverage
   warnings, and escalation to broader review is the caller's job.
3. Collector `collect()` is a library function with injected fetcher/clock;
   production scheduling (Pi Durable timers/sweeper driving it per PR) is
   not wired in this change.
4. Redaction covers the review pipeline's `call_llm` only; autofix LLM calls
   still send unredacted file content.
5. `Finding.confidence` remains a float; unknown confidence is a 0.0
   sentinel that now fails profile floors. A `float | None` model change is
   the cleaner follow-up.
6. Perf comparison needs comparable measured samples; specialized hardware
   verification is reported unavailable rather than estimated.
7. Historical HeliosBench fixtures (PRs #38/#40/#41) are not curated in
   this change; the evaluator and synthetic seeded catalog are.
8. Full installation→tenant mapping for webhook-driven sync is incomplete
   (see Phase 0 notes).
9. `wf*` task/pointer/delivery keys currently have no TTL (growth is
   bounded by PR/workflow volume; a retention policy is a follow-up), and
   ledger sequence numbers are computed from a read (concurrent appends to
   the same head may race numbering; NX dedupe still prevents duplicates).
10. `LocalExecutionBackend` is trusted-caller only: child env is scrubbed
    and credential-reading snippets are rejected, but workspace scripts
    still execute as the current user. Untrusted PR code belongs in the
    CodeSandbox cloud backend (or platform CI), not the local backend.
11. The edge worker's own-bot default (`pr-agent[bot]`) must be overridden
    via `HELIOS_BOT_LOGINS` if the deployed GitHub App login differs.
