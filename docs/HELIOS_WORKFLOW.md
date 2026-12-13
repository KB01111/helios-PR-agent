# Helios Autonomous Merge Intelligence Engine — Architecture & Operations

Helios is a durable, evidence-bound, fail-closed autonomous merge-intelligence layer built on top of the native PR Agent review engine, Pi Durable worker, sandbox execution backends, scoped repository memory/wiki, and merge-readiness publisher. All workflow state lives under additive `wf*`, `ghinst*`, `ghrepo*`, `scmem*`, and `durable*` Redis keys so existing readiness scoring and review publication continue to operate cleanly alongside Helios.

---

## Core Epistemic & Safety Invariants

1. **Evidence-bound truth**: Reviewer agreement alone (`EXTERNAL_REVIEW` / `LLM_REVIEW`) can **never** confirm a finding. Findings are never closed on an author's or autofix model's claim alone (`can_mark_resolved` requires confirmed validation plus head-bound CI/independent verification evidence).
2. **Fail-closed gating**: Numeric readiness scores are **never** an input to the Helios merge gate. Stale heads, unknown confidence, missing verification, incomplete manifests, or unverified external collection always fail closed.
3. **Untrusted-input isolation**: All PR diffs, titles, comments, external bot reviews, and file contents are treated strictly as untrusted data (`untrusted=True`), sanitized, wrapped in nonce-tagged `<untrusted-...>` blocks (`llm_router.untrusted_block`), and scanned for prompt injection (`detect_prompt_injection`).
4. **Honest accounting & coverage**: Unknown LLM pricing is never coerced to `$0.00` (`cost_usd=None` increments `unknown_cost_calls`; `cost_complete` is `True` only when `unknown_cost_calls == 0`). Partial code-graph indexing and unexecuted/unavailable sandboxes are surfaced explicitly — never fabricated as complete or passing.
5. **Safe defaults**: `workflow_gate` defaults to `shadow`, `merge_gate.auto_merge` defaults to `false`, `repair.enabled` defaults to `false`, `memory.cross_repo.enabled` defaults to `false`, and GitHub branch-protection writes fail closed unless `admin_authorized=True`.

---

## Phase 0: Correctness & Security Foundations

- **Autofix credential shadowing (`backend/autofix/service.py`)**: Fixed variable shadowing where a fingerprint loop overwrote the GitHub token (`fp_token` rename), ensuring real Bearer credentials on exact, prefix, stacked, and push paths.
- **No premature resolution (`backend/workflow/findings.py`, `backend/autofix/verify.py`)**: Pushing an autofix records `fix_commit_sha` and keeps the finding open until verified at the current head. `can_mark_resolved` enforces confirmed validation plus head-bound verification/CI evidence.
- **No artificial confidence (`backend/review/pipeline.py`, `backend/workflow/findings.py`)**: Missing or unparseable model confidence is never defaulted to `0.75`. `workflow.findings.normalize_confidence` maps unknown confidence to `None` (and `pipeline.py` uses a `0.0` sentinel on float-typed `dm.Finding` so it fails profile floors).
- **Mandatory secret scanning & redaction (`backend/review/publisher.py`, `backend/redaction.py`, `backend/llm_router.py`)**: Deterministic secret rules always execute regardless of `tools` settings and merge before file caps. Every LLM call routed through `llm_router.chat_completion` and the review pipeline's `call_llm` redacts credentials before leaving the process.
- **`agent.enabled` persistence (`backend/main.py`, `backend/decision_flow.py`)**: `AgentConfig.enabled` round-trips through create/update and is re-checked at dispatch.
- **Bot ingestion ≠ authorization (`backend/events.py`, `cloudflare-worker/worker.js`)**: External bot reviews/comments are ingested and delivery-deduplicated for Helios review collection, while returning `skipped == "bot"` for chat/command dispatch so bots can never trigger commands or reopen threads. The edge worker forwards third-party bots and filters only Helios's own logins (`HELIOS_BOT_LOGINS`).

---

## P0 & P1 Architecture

### 1. Production Taskmaster & Orchestrator
**Modules**: `backend/workflow/taskmaster.py`, `backend/workflow/orchestrator.py`, `backend/workflow/context.py`

#### 18-Stage Lifecycle (`Stage`)
Each `(repo, pr_number, head_sha)` has a deterministic task ID (`wf:{repo}:{pr}:{head}`, or `#gen{N}` on revisited heads / base-SHA changes) and transitions strictly along `ALLOWED_TRANSITIONS`:

```
NEW -> SNAPSHOTTING -> COLLECTING_EXTERNAL_REVIEWS -> BUILDING_CONTEXT
    -> ANALYZING_IMPACT -> REVIEWING -> VALIDATING_FINDINGS
    -> PLANNING_FIXES -> FIXING -> VERIFYING_FIX -> AWAITING_CI
    -> INDEPENDENT_REVIEW -> RECONCILING -> MERGE_READY
```

Active escape hatches available from every non-terminal stage: `REPAIR_REQUIRED`, `HUMAN_REQUIRED`, `BLOCKED`, and `SUPERSEDED`.
- **Terminal stages (`TERMINAL_STAGES`)**: `SUPERSEDED` (no outgoing transitions) and `MERGE_READY` (may only transition to `SUPERSEDED` on a new head, base change, or late blocking finding).

#### Typed Contracts & Dynamic `TaskGraph` DAG
- **`TaskRecord`**: Tracks `task_id`, `repo`, `pr_number`, `head_sha`, `base_sha`, `eval_id`, `manifest_hash`, `stage`, `generation`, `version`, `lease_owner`, `lease_token`, `lease_expires_at`, `tenant_id`, `installation_id`, `repo_id`, `assigned_agent`, `input_refs`, `output_schema`, `dependencies`, `budget_allocation`, `deadline_at`, `attempt_count`, `evidence_refs`, `status`, `cancelled`, `cancel_reason`, `idempotency_keys`, `superseded_by`, and audit `history`.
- **`SubTaskSpec`**: Typed subtask contract inside a `TaskGraph`. Enforces explicit `allowed_tools` — wildcard grants (`{"*", "all", "unlimited", "any"}`) raise `ValueError`. Tracks `SubTaskStatus` (`PLANNED`, `RUNNING`, `COMPLETED`, `VERIFIED`, `FAILED`, `CANCELLED`, `DEAD_LETTER`, `STALE`), `deadline_s`, `attempt_count`, `max_attempts`, and `idempotency_key`.
- **`TaskGraph` & `WorkflowOrchestrator`**: Validates acyclic DAG topology (`topological_order`), executes ready nodes concurrently via `asyncio.gather` bounded by `asyncio.Semaphore(max_concurrency)`, checkpoints node state after every transition under `wfgraph:{task_id}`, propagates failure/cancellation to downstream dependents, and resumes incomplete graphs from persisted checkpoints after crashes (`recover_pending`).

#### Generation & Base-SHA Fencing, Leases & Orphan Reconciliation
- **Head & base fencing**: `supersede_on_new_head` and `supersede_on_base_change` update the per-PR pointer `wfhead:{repo}:{pr}` under `wfheadlock:{repo}:{pr}`, mark the prior task `SUPERSEDED`, and mint `generation + 1` (using `{base_id}#gen{gen}` for A→B→A head revisits or base-branch updates). Workers check `(head_sha, generation, lease_token)` before committing subtask outputs or stage transitions; conflicts return structured `{"conflict": ...}` dicts instead of raising.
- **TTL leases & heartbeats**: `acquire_lease(task_id, owner, ttl_s=...)` issues a fencing `lease_token` with `lease_expires_at` (reclaiming expired leases cleanly with `lease_reclaimed`). `renew_lease` performs compare-and-renew heartbeats; `release_lease` performs compare-and-clear. `reconcile_orphans()` scans `wf-task:*` for non-terminal tasks with expired leases and clears them (`orphan_lease_cleared`).

#### Durable Outbox & Dead-Letter Queue
- **`DurableOutbox` (`wfoutbox:{idempotency_key}`)**: NX-idempotent outbound publication queue (`OutboxEntry` statuses: `pending`, `published`, `superseded_skipped`, `dead_letter`). Before calling the publisher, `publish_pending` verifies both TaskMaster state and an optional `live_head_checker`; stale head SHAs or superseded generations transition cleanly to `superseded_skipped`. Exhausted retries route to the DLQ.
- **`DeadLetterQueue` (`wfdlq:{task_id}:{subtask_id}`)**: Persists `DeadLetterEntry` records for exhausted subtasks and outbox items. `replay_dead_letter(key)` increments `replay_count` and resets the dead-lettered node (plus dependents cancelled solely by `dependency_failed:{subtask_id}`) back to `PLANNED` in `wfgraph:{task_id}`.

---

### 2. External Review Aggregator
**Modules**: `backend/workflow/collector.py`, `backend/workflow/scheduler.py`

- **All 6 GitHub signal types** normalized via `normalize_signal` / `normalize_review`:
  1. `issue_comment` — top-level PR conversation comments
  2. `pull_request_review_comment` — inline diff review comments
  3. `pull_request_review` — PR review submissions
  4. `review_thread` — GraphQL/REST review threads (preserving `is_resolved` / `is_outdated`)
  5. `check_run` and `check_run_annotation` — external Check Runs and annotations (excluding Helios's own `PR Agent / Merge Readiness` check)
  6. `commit_status` — GitHub Commit Statuses
- **Provider detection & deterministic metadata parsing**: Token-based `detect_provider` recognizes `coderabbit`, `codeant`, `github_copilot`, `sourcery`, `qodo`, `qlty`, `entelligence`, `generic_bot`, and `human`. `parse_provider_metadata` extracts HTML comment markers, `Severity:` / `Category:` lines, `<summary>` titles, `- [ ]` checkboxes, ```` ```suggestion ```` blocks, and `file:line` mentions without an LLM.
- **Paginated fetcher with resource budgets**: `github_fetcher` follows `Link: <...>; rel="next"` across reviews, review comments, issue comments, check runs, and commit statuses within explicit `max_pages` (default `5` per endpoint) and `max_requests` (default `20` per poll) budgets. HTTP `429` and rate-limited `403` responses map to `ProviderState.RATE_LIMITED` (non-terminal → `complete=False`).
- **Adaptive collection windows**: Risk-based `CollectionWindow` (`initial_wait_s=90`, `quiet_period_s=45`, `max_wait_s=300` for low/normal, `max_wait_s=900` for high/critical, hard cap `ABSOLUTE_MAX_WAIT_S=1200`). Unfinished providers at timeout become `ProviderState.TIMED_OUT` and land in `incomplete_sources`.
- **Persistence & multi-provider provenance**: Individual normalized `ExternalFinding` items are persisted at `wfext:{repo}:{pr}:{head}` (14d TTL) alongside summary metadata at `wfcollect:{repo}:{pr}:{head}` (14d TTL) and pending queues at `wfcollect-pending:{repo}:{pr}` (24h TTL, lease-protected by `wfcollect-lease:{repo}:{pr}:{head}`). `merge_provenance` merges duplicate findings sharing a canonical fingerprint while preserving every provider's provenance entry and highest severity.
- **Edited, deleted & late critical finding reopening**: `apply_review_event` marks deleted findings `DELETED` and appends an `"edited"` marker on edits while preserving prior evidence/IDs. `classify_late_finding` / `handle_late_finding` classify late arrivals on old heads as `STALE`, and on the current head with blocking severity (`critical`/`high`/`major`/`blocking`/`blocker`) persist to `wfext:...`, set `wfcollect-reval:...`, invalidate any `MERGE_READY` task to `SUPERSEDED` (`reason="late_finding_reopen"`), and append a `late_finding_reopen` ledger event.
- **Untrusted framing**: Every `ExternalFinding` sets `untrusted=True`, collapses/truncates text to 2,000 chars (`sanitize_external_text`), and carries text strictly as data.

---

### 3. Independent Finding Validator
**Modules**: `backend/workflow/validator.py`, `backend/workflow/findings.py`

- **`ValidationState` outcomes**:
  - Core validator verdict states: `CONFIRMED`, `FALSE_POSITIVE`, `CORROBORATED`, `UNCERTAIN`, `NEEDS_EXECUTION`, `NEEDS_HUMAN_REVIEW`, `STALE`, and `DUPLICATE` (with `UNVERIFIED` as the initial pre-validation state and `REJECTED` retained for backward compatibility).
- **Deterministic precheck (`FindingValidator.deterministic_precheck`)** executes before any LLM call:
  1. Prompt-injection scan (`detect_prompt_injection`) over all untrusted text fields.
  2. Stale-head check (`observed_head_sha != head_sha` → `STALE`).
  3. Canonical duplicate check against `seen_fingerprints` → `DUPLICATE`.
  4. File, line-range bounds, and symbol existence verification against head `file_contents` → `FALSE_POSITIVE` when non-existent/out-of-bounds.
  5. Head-bound deterministic proof check (`DETERMINISTIC_PROOF_KINDS`: `STATIC_ANALYSIS`, `EXECUTION`, `CI`, `TEST`, `TEST_RUN`, `CHECK` with confirming outcomes) → `CONFIRMED`.
- **Isolated model & context selection**: `FindingValidator.select_validator_route` selects a route preferring (1) different provider AND model from the generator, (2) different model, (3) different provider, falling back only when no distinct route exists. Validation prompts wrap finding data, file contents, diffs, context, and evidence in nonce-tagged `llm_router.untrusted_block(...)` sections with `UNTRUSTED_INPUT_POLICY`.
- **Epistemic enforcement**:
  - Multiple `REVIEW_ONLY_KINDS` (`EXTERNAL_REVIEW`, `LLM_REVIEW`, `LLM`) alone can **never** yield `CONFIRMED` (downgraded to `CORROBORATED` if ≥2 distinct sources, or `UNCERTAIN`).
  - High/critical findings without deterministic static/execution proof always escalate to `NEEDS_EXECUTION` (never silently dropped or confirmed on LLM opinion alone).
  - Prompt-injection detections neutralize offending patterns with `[REDACTED_INJECTION_ATTEMPT]` and refuse to confirm or dismiss without deterministic proof (`NEEDS_EXECUTION` for high-risk, `NEEDS_HUMAN_REVIEW` otherwise).
- **Persistence**: Verdicts are persisted via `save_verdicts` / `load_verdicts` under `wfval:{repo}:{pr}:{head}` (14d TTL).

---

### 4. Deterministic Merge Gate & GitHub Enforcement Assistant
**Module**: `backend/workflow/gate.py`

- **Fail-closed precedence (`evaluate_gate`)** — numeric quality score is **not** an input:
  1. `STALE` (`head_sha != current_head_sha`)
  2. `BLOCKED` (merge conflicts, failing checks, critical/blocker open findings, `changes_requested > 0`, `unknown_confidence_blockers > 0`)
  3. `WAITING_FOR_CI` (pending checks)
  4. `WAITING_FOR_REVIEW` (`collection_complete=False`, insufficient head approvals, or unresolved required threads)
  5. `VERIFICATION_INCOMPLETE` (`incomplete_signals`, `manifest_complete=False`, `verification_level` not in `{"full", "targeted"}`, or `verification_evidence_ok=False`; high/critical risk requires `"full"`)
  6. `HUMAN_APPROVAL_REQUIRED` (`safety_flagged=True` without `safety_approved=True`)
  7. `NOT_READY` (remaining non-critical open blockers or optional unresolved threads)
  8. `MERGE_READY`
- **Shadow vs Enforce mode**: Resolved by `gate_mode(repo_value)`: `.pragent.yaml` `workflow_gate` > `HELIOS_GATE_MODE` > `shadow` (default). In `enforce` mode, published Check Run / commit status conclusions require **both** `MERGE_READY` and the legacy score gate (enforcement only ever tightens conclusions).
- **Safe auto-merge default**: `MergeGatePolicyConfig.auto_merge` defaults to `False`.
- **GitHub Enforcement Assistant**:
  - `inspect_branch_protection_enforcement(http, repo, branch, required_check_name="PR Agent / Merge Readiness")` audits both classic branch protection (`/branches/{branch}/protection`) and repository rulesets (`/rules/branches/{branch}`), returning a `BranchProtectionAudit` with `enforcement_active`, `allows_admin_bypass`, `required_approvals`, `require_conversation_resolution`, `missing_requirements`, and `recommended_actions`. HTTP 401/403/404/errors never falsely report `enforcement_active=True`.
  - `apply_branch_protection_requirement(..., admin_authorized=False)` refuses with `PermissionError` unless `admin_authorized is True` (strict boolean) and a non-empty admin token is supplied; when authorized, it preserves existing required status check contexts while adding `required_check_name`.

---

### 5. Live Sandbox Verification & Execution Backends
**Modules**: `backend/workflow/verification.py`, `backend/sandboxes/execution.py`, `backend/sandboxes/router.py`, `backend/sandboxes/providers_codesandbox_cloud.py`, `backend/sandboxes/providers_vercel.py`, `backend/sandboxes/providers_box.py`

- **Repository Verification Planning (`RepoVerificationPlan`, `build_repo_verification_plan`)**:
  - Maps impact flags, risk band (high/critical auto-escalates to `level="full"`), and changed paths into 10 typed `VerificationCategory` buckets (`build`, `unit_tests`, `integration_tests`, `typecheck`, `lint`, `security_scan`, `dependency_check`, `regression_tests`, `ui_smoke`, `performance`).
  - Auto-discovers runnable verification commands across **5 ecosystems**: Python (`pytest`, `pyright`/`mypy`, `ruff`, `bandit`, `pip-audit`), JavaScript/TypeScript (`npm`/`vitest`/`tsc`/`playwright`), Rust (`cargo`), .NET/C# (`dotnet`), and Go (`go test`), while honoring `.pragent.yaml` `verification.sandbox.commands` overrides and scoping targeted `matched_tests`.
  - `classify_test_outcome` classifies flaky/infra/timeout/deterministic histories (`PASSED`, `DETERMINISTIC_FAILURE`, `LIKELY_FLAKY`, `INFRA_FAILURE`, `TIMED_OUT`, `NOT_EXECUTED`, `UNKNOWN`). `compare_perf` computes median/p95/IQR and reports `inconclusive` / `not_measured` for `<3` samples or high variance.
- **Provider-neutral `ExecutionBackend` & trust boundary (`execution_gate_satisfied`)**:
  - Unified async lifecycle: create, checkout, prepare, run, read, patch, artifacts, snapshot, restore, pause, destroy — returning an `ExecutionResult` bound to `code_sha_or_candidate_hash` with SHA-256 `artifact_hashes`.
  - `execution_gate_satisfied` rejects `review_only`, `unavailable`, `timed_out`, non-zero/missing exit codes, and missing/mismatched commit SHAs.
- **Private-repo token safety**:
  - Vercel Sandbox (`providers_vercel.py`) and Upstash Box (`providers_box.py`) authenticate private `git clone`/`fetch` via a temporary `chmod 700` `GIT_ASKPASS` helper script with `GIT_TERMINAL_PROMPT=0`, a shell `trap` cleanup, and immediate post-checkout `unset GH_TOKEN GIT_ASKPASS; rm -f "$git_askpass_file"` — tokens never appear in clone URLs, argv, or `.git/config`.
  - `CodeSandboxCloudBackend` passes `git_access_token` and `CSB_API_KEY` / `CODESANDBOX_API_TOKEN` exclusively via child process environment variables to `codesandbox_exec.mjs`, never argv or logs.
- **5-Factor Provider Scoring (`select_execution_provider`)**:
  - Scores eligible providers across **quota remaining (`0.25`)**, **runtime compatibility (`0.25`)**, **historical reliability (`0.25`)**, **isolation strength (`0.15`)**, and **cost efficiency (`0.10`)**.
  - `review_only` is **never** returned as an execution-capable provider. If no execution provider is eligible, returns `provider=None, execution_capable=False` so verification gates fail closed.
- **Health & Operator Smoke Testing**:
  - `provider_health_check()` audits 6 execution targets (`local`, `local_bwrap`, `vercel_sandbox`, `upstash_box`, `codesandbox`, `github_actions`), reporting `available`, `configured`, `isolation`, and actionable `operator_actions`.
  - `run_operator_smoke_test(provider="auto", ...)` executes a real workspace smoke test with guaranteed teardown (`cleaned_up=True`) and `execution_gate_satisfied` verification; unconfigured cloud providers return `status="unavailable"` honestly with exact remediation steps.

---

### 6. Installation-to-Tenant Multi-Tenancy
**Modules**: `backend/tenancy.py`, `backend/events.py`, `backend/github_app.py`

- **Authoritative model (`InstallationRecord`)**: Stored at `ghinstrec:{installation_id}` with `tenant_id`, `account_login`, `account_type`, `status` (`active | suspended | deleted`), `permissions`, `repositories`, immutable `repo_ids: dict[str, int]`, `created_at`, `updated_at`, and `revoked_at`.
- **Indexes**:
  - `ghinst-tenant:{tenant_id}` — sorted installation IDs for a tenant (locked via `ghinst-tenant-lock:{tenant_id}`)
  - `ghrepo-tenant:{owner/repo}` — repo name → `(installation_id, tenant_id, repo_id)` or `orphaned: true`
  - `ghrepo-id:{repo_id}` — immutable GitHub numeric repo ID → `(repo, installation_id, tenant_id)` or `orphaned: true`
  - `tenantrevoked:{tenant_id}` — explicit revocation flag
- **Fail-closed webhook & API resolution**:
  - `resolve_tenant_for_installation(installation_id)` resolves solely from active, non-revoked stored records (`allow_legacy_fallback=False` by default).
  - `resolve_tenant_for_repo(repo, repo_id=..., installation_id=...)` checks immutable `repo_id` first, then repo name, failing closed on orphaned records, cross-tenant conflicts, suspended/deleted installations, or revoked tenants.
- **Full lifecycle**: `bind_installation`, `set_installation_status` (evicts cached installation tokens on `suspended`/`deleted` and refuses reactivation if tenant is revoked), `update_installation_permissions`, `add_installation_repos`, `remove_installation_repos` (marks detached repos orphaned), and `handle_repo_transfer` (detaches old repo, rebinds new repo **only** if `new_installation_id` resolves to an active non-revoked tenant, otherwise marks orphaned and evicts old tokens).
- **Tenant revocation**: `revoke_tenant(tenant_id, reason=...)` marks `tenantrevoked:{tid}` and `tenantrec:{tid}`, suspends all non-deleted tenant installations, and calls `github_app.evict_installation_token` for every installation ID.
- **Single-tenant adoption**: `migrate_legacy_to_tenant(tenant_id)` adopts `default`/unstamped agents (`agent:*`), `default`-bound `InstallationRecord`s, and unbound `ghinst:{owner/repo}` cache entries without disturbing other tenants.

---

### 7. Durable Recovery & Single Control Plane
**Modules**: `durable/src/task.ts`, `durable/src/server.ts`, `durable/src/backend.ts`, `backend/durable.py`, `deploy/docker-compose.yml`

- **Pi Durable sidecar (`durable/`)**: Node 22.19+ SQLite-backed durable runner exposing bearer-authenticated (`PI_DURABLE_TOKEN`) routes:
  - `pragent.dispatch-run` (`POST /v1/runs`, `POST /v1/runs/{id}/cancel`): polls backend `POST /internal/durable/runs/{id}/ensure` until terminal (`done`/`failed`/`missing`), invoking `POST /internal/durable/runs/{id}/give-up` after `PI_DURABLE_MAX_AGE_S` (default 6h) or 12 consecutive transport failures.
  - `pragent.workflow-tick` (`POST /v1/workflows`, `POST /v1/workflows/{id}/cancel`): polls backend `POST /internal/durable/workflows/{id}/tick` while `started|running|busy|waiting`, terminating on `done|failed|missing|superseded|cancelled`, and invoking `POST /internal/durable/workflows/{id}/give-up` on deadline/transport exhaustion.
- **Redis leases, staging & durable DLQ (`backend/durable.py`)**:
  - Staged payloads (`durablejob:{run_id}`, `durablewf:{task_id}`, 7d TTL) + submission markers (`durablesub:`, `durablewfsub:`) + orphan resubmission (`resubmit_orphans`, `ORPHAN_AFTER_S=60`).
  - Token-fenced execution leases (`durablelease:{run_id}`, `DURABLE_RUN_LEASE_S=120`, refreshed every `TTL/3` by `Heartbeat` via `rexpire_if_equal` and released via `rdelete_if_equal`).
  - Durable DLQ (`durabledlq:{kind}:{item_id}`, 14d TTL) via `record_durable_dlq` / `list_durable_dlq`.
- **Single authoritative control plane**:
  - **Dokploy Compose stack** (`deploy/docker-compose.yml`) is the sole operational control plane owning webhooks, background review/workflow execution, the reaper/collector loop, Redis state, and Pi Durable.
  - **FastAPI Cloud** runs with `PR_AGENT_LIGHTWEIGHT_ONLY=1` as a stateless lightweight health/read node — disabling webhook processing and review job execution to eliminate split-brain. See [ARCHITECTURE_MIGRATION.md](./ARCHITECTURE_MIGRATION.md) for deployment topology and failover runbooks.

---

## P2 Architecture: Specialists, Retrieval, Repair, Eval, Learning & Dependencies

### 8. Specialist Architecture, Budget Profiles, Circuit Breakers & Cost Accounting
**Modules**: `backend/workflow/specialists.py`, `backend/workflow/budgets.py`, `backend/llm_router.py`

- **12 Mission Roles (`ALL_ROLES`)**: Core 11 (`ROLES`: `review_aggregator`, `finding_validator`, `risk_and_task_planner`, `correctness_reviewer`, `architecture_reviewer`, `security_reviewer`, `performance_reviewer`, `test_and_regression_agent`, `coding_agent`, `independent_fix_verifier`, `learning_agent`) plus additive `dependency_agent`.
  - **Always-on focus guidance**: Every Pass B prompt includes role focus guidance derived deterministically from changed paths (`classify_paths`, `focus_roles`) at zero extra LLM cost.
  - **Opt-in focused specialist passes**: Enabled via `.pragent.yaml` `specialists.enabled: true` (or `REVIEW_SPECIALIST_PASSES=1`), capped by `specialists.max_passes` (0–3, 1 on partial runs), run concurrently, checkpointed per role, and merged prior to Pass C deduplication.
- **4 Budget Profiles (`BudgetMode` via `budget_for`)**:

| Profile | Base Agent Tasks | Base Diff Chars | Base Call Cap | Base Token Cap | Verification Level (low/normal) | High/Critical Risk | Mandatory Gates |
|---|---:|---:|---:|---:|---|---|---|
| `BUDGET` | 1 | 20,000 | 6 | 60,000 | `targeted` (sandbox off on `low`) | `full` (+1/+2 tasks, 1.5×/2× diff) | Always `True` |
| `BALANCED` | 3 | 60,000 | 18 | 200,000 | `targeted` | `full` | Always `True` |
| `PRECISE` | 6 | 150,000 | 40 | 500,000 | `full` | `full` | Always `True` |
| `ULTRA` | 12 | 400,000 | 80 | 1,200,000 | `full` | `full` | Always `True` |

- **Multi-dimensional `BudgetLedger` (`wf-budget:{dim}:{key}`, `wf-budget-res:{dim}:{key}`)**: Aggregates `UsageEvent` records across 6 dimensions (`tenant`, `repo`, `pr`, `workflow`, `provider`, `specialist`) with atomic pre-flight capacity reservations (`reserve` / `release_reservation`).
- **Honest cost accounting (`unknown != 0`)**: `llm_router.estimate_cost_usd` returns `0.0` only for explicitly free models (`:free`/`-free`/`openrouter/free`), computed USD for `KNOWN_MODEL_PRICING_PER_1M`, and `None` for unpriced models. When `cost_usd is None` and `llm_calls > 0`, `BudgetLedger` increments `unknown_cost_calls`; `BudgetSnapshot.cost_complete` is `True` iff `unknown_cost_calls == 0`.
- **LLM Circuit Breakers (`llm_router.CircuitBreaker`)**: Thread-safe rolling breaker keyed by `provider:model`. Opens after `LLM_CB_FAILURE_THRESHOLD` (default `4`) consecutive transient failures (429, 5xx, timeout, network error), skips open routes for `LLM_CB_COOLDOWN_S` (default `60.0`s), transitions to `half_open` after cooldown, and resets to `closed` on success.

---

### 9. 10-Tier Hierarchical Context Retrieval & Incremental Symbol Code Graph
**Modules**: `backend/workflow/retrieval.py`, `backend/workflow/code_graph.py`, `backend/workflow/context.py`

- **10 `ContextTier` levels (strict priority order, bounded by `char_budget`)**:
  1. `changed_lines`
  2. `surrounding_symbols`
  3. `direct_dependencies`
  4. `callers_consumers`
  5. `interfaces_contracts`
  6. `existing_tests`
  7. `repo_instructions`
  8. `historical_findings`
  9. `wiki_sections`
  10. `architectural_decisions`
- **Shared immutable `ContextBundle`**: Cached under `wfctxbundle:{manifest_hash}:{profile}:{char_budget}` (14d TTL) so multiple specialists share the exact same manifest-bound bundle without rebuilding. Explicitly surfaces `coverage_complete` and `missing_evidence` whenever items are budget-dropped or languages are unknown.
- **Incremental Symbol `CodeGraph` & `BlobIndexCache`**:
  - Content-addressed cache keyed by `(language, sha256(content))` at `wfcodeidx:{lang}:{sha}` (14d TTL) so unchanged blobs are never re-parsed.
  - **Explicit coverage precision**:
    - Python (`.py`): stdlib `ast` → `precision="precise"` (SyntaxError → `precision="unknown"`).
    - TypeScript/JavaScript (`.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs`), Rust (`.rs`), C# (`.cs`), C/C++ (`.c`, `.cc`, `.cpp`, `.cxx`, `.h`, `.hh`, `.hpp`, `.hxx`): language-specific extractors → `precision="heuristic"` (unless optional `tree_sitter` is active).
    - Unsupported extensions or unparseable files: `precision="unknown"`, tracked in `unknown_files` — never falsely reported as complete coverage.

---

### 10. Autonomous CI Failure Repair Agent
**Modules**: `backend/workflow/ci_repair.py`, `backend/workflow/repair.py`

- **Deterministic log parsing (`parse_ci_logs`)**: Extracts failing tests (pytest, Jest, Node test, Go, Rust), Python/JS stack traces, compiler/type/build diagnostics (tsc, mypy, rustc, bundler/package errors), and normalized file paths.
- **9 `CIFailureClass` categories (`classify_ci_failure`)**:
  1. `CODE_REGRESSION`
  2. `TEST_REGRESSION`
  3. `TYPE_ERROR`
  4. `BUILD_ERROR`
  5. `DEPENDENCY_ERROR`
  6. `CONFIGURATION_ERROR`
  7. `INFRASTRUCTURE_ERROR`
  8. `LIKELY_FLAKY`
  9. `UNKNOWN`
  Distinguishes PR-attributable regressions from infrastructure/flaky failures before attempting repair.
- **Bounded `RepairLoop` (`CIRepairAgent`)**: Default `max_iterations=3`, policy-gated push (`require_approval_for_push=True`), halts immediately on repeated failure signatures, stale head, exhausted budget, unavailable verification, no progress, or guardrail violation.
- **Strict Anti-Cheat Guardrails (`validate_repair_patch`)** — fail-closed rejection of any candidate diff that:
  1. **Deletes or skips tests** (`test_deletion`, `test_skip` — deleted test files/functions, skip decorators, `.skip(`, `#[ignore]`).
  2. **Weakens assertions** (`assertion_weakening` — tautological `assert True` or net deletion of real assertions).
  3. **Disables security checks** (`security_check_disabled` — adding `# nosec`, `verify=False`, `shell=True`, or removing security scanners).
  4. **Tampers with workflows/secrets/infra** (`protected_config_edit` — modifying `.github/workflows/`, secrets, or deployment configs unless `allow_workflow_edits=True`).

---

### 11. HeliosBench Evaluation Framework
**Modules**: `backend/workflow/evalbench.py`, `backend/workflow/fixtures/historical_prs.json`

- **Git-grounded historical fixtures** (independently verified from git commits & unit/integration tests — never from unverified external bot comments):
  - **7 `dev` split fixtures**: PR `#38` (Impeccable UI scan), PR `#40` (hosted app tenancy & sandbox routing), PR `#42` (Helios Phase 0 & path traversal/redaction), PR `#49` (sandbox execution routing), PR `#52` (GitHub API quota & permission recheck), PR `#55` (live workflow safety & fail-closed pre-merge checks), PR `#56` (specialist passes & autofix verification).
  - **4 isolated `holdout` split fixtures**: PR `#44`, PR `#46`, PR `#50`, PR `#53` — excluded by default (`load_historical_fixtures(include_holdout=False)`).
- **Synthetic seeded catalog (`seeded_cases`)**: 13 deterministic `SEEDED_CATEGORIES` (`off_by_one`, `null_handling`, `credential_shadowing`, `permission`, `esm_cjs`, `api_contract`, `cache_invalidation`, `race`, `resource_leak`, `unsafe_migration`, `n_plus_one`, `perf_regression`, `stale_head_mutation`).
- **Statistical rigor**: `wilson_ci(successes, total, z=1.96)` computes two-sided Wilson 95% confidence intervals (returning `(None, None)` on empty denominators — never fabricating bounds). `BenchmarkMetrics` reports precision/recall/critical-recall + CIs, FP rate, duplicate rate, repair success rate, regression introduction rate, verification success rate, cost per confirmed finding/repair, and time to merge readiness.
- **5 Comparison Modes (`BENCHMARK_CONFIGURATIONS`)**: `helios_native`, `external_only`, `helios_plus_external`, `helios_specialist_validation`, `helios_full_autonomous` via `compare_configurations`.

---

### 12. Multi-Dimensional Reviewer Reputation & Governed Learning Loop
**Modules**: `backend/workflow/reviewer_memory.py`, `backend/workflow/learning.py`

- **Multi-dimensional `ReviewerMemory`** (persisted at `wfrepmem:snapshot`):
  - Tracks outcomes (`confirmed`, `false_positive`, `duplicate`, `unresolved`), median latency, repair usefulness, and known/unknown cost across **8 dimensions (`DIMENSIONS`)**: `provider`, `external_reviewer`, `specialist_role`, `model`, `repo`, `language`, `category`, `risk_class`.
  - **Conservative Beta/Laplace smoothing**: `smoothed_precision` uses `(confirmed_unique + prior_alpha) / (confirmed_unique + false_positives + prior_alpha + prior_beta)` (defaults `prior_alpha=2.0`, `prior_beta=2.0`) and requires `_MIN_SAMPLES_FOR_HINT = 5` before assigning non-`"normal"` routing hints.
  - **Metrics-only invariant**: No instruction-text field exists. Routing hints may only influence validation order, wait windows, specialist priority, model preference, and budget weighting — **never** correctness or validation bypass.
- **Governed `LearningEngine`** (persisted at `wflearn:{tenant_id}:{proposal_id}`):
  - Lifecycle (`LearningStatus`): `proposed` → `evaluated` → `approved` / `rejected` / `rolled_back`.
  - Requires at least one validated outcome (`confirmed`, `fixed`, `verified`, `resolved_verified`, `dismissed_verified`, `false_positive_verified`) or explicit `evidence_refs`; redacts all text via `redaction.redact_text`.
  - Supports version chains (`version`, `previous_version_id`, `superseded_by`) and audited rollback (`rolled_back_by`, `rolled_back_at`).
  - **Safety policy protection (`is_unsafe_policy_modification`)**: Rejects any proposal that attempts `weakens_merge_gate`, `disables_security_or_secret_scan`, `alters_production_system_prompt`, or `bypasses_verification`.

---

### 13. 5-Scope Cross-Repository Knowledge
**Modules**: `backend/datamodel.py`, `backend/memory/service.py`

- **5 `MemoryScope` tiers** (in precedence order):
  1. `WORKFLOW` (`scmem:{tenant}:workflow:{scope_id}:{mem_id}`)
  2. `REPOSITORY` (`scmem:{tenant}:repository:{scope_id}:{mem_id}`)
  3. `PROJECT` (`scmem:{tenant}:project:{scope_id}:{mem_id}`)
  4. `TENANT` (`scmem:{tenant}:tenant:{tenant}:{mem_id}`)
  5. `APPROVED_GENERAL_KNOWLEDGE` (`scmem:global:approved_general_knowledge:{scope_id}:{mem_id}`)
- **Strict governance**:
  - **Opt-in**: Disabled by default (`memory.cross_repo.enabled: false` in `.pragent.yaml`).
  - **Tenant-isolated**: All non-global scopes partition keys by `tenant_id`; cross-tenant reads are impossible by key construction.
  - **Sanitized & redacted (`sanitize_knowledge_text`)**: Always runs `redaction.redact_text`; for scopes beyond `repository` (`project`, `tenant`, `approved_general_knowledge`), also strips GitHub repo URLs (`[REDACTED_REPO_URL]`), emails (`[REDACTED_EMAIL]`), absolute Windows/POSIX paths (`[REDACTED_PATH]`), and private `owner/repo` identifiers (`[REDACTED_REPO]`).
  - **Versioned, expiring & conflict-checked**: Entries carry version metadata, optional `expires_at` filtering, and conflict detection prior to promotion across scopes.

---

### 14. 5-Ecosystem Dependency Intelligence
**Module**: `backend/workflow/dependencies.py`

- **Pure deterministic analysis (`deterministic=True`)**: Never calls an LLM to invent CVEs, versions, or advisories.
- **5 Ecosystems (`Ecosystem`)**:
  1. `pypi`: `requirements.txt`, `pyproject.toml` (PEP 621 & Poetry), `poetry.lock`
  2. `npm`: `package.json`, `package-lock.json`
  3. `cargo`: `Cargo.toml`, `Cargo.lock`
  4. `nuget`: `*.csproj`, `packages.lock.json`
  5. `github_actions`: `.github/workflows/*.yml|yaml` (checks SHA pinning vs floating tags)
- **Guards & matching**:
  - Deterministic version-range evaluation (`match_advisories`, `AdvisoryCache`) against supplied OSV/advisory records (`AdvisoryRecord`).
  - License policy enforcement, deprecated package detection, dependency-confusion checks (`internal-*`/`*-private` naming heuristics), suspicious npm lifecycle scripts (`preinstall`/`install`/`postinstall`/`prepare` invoking `curl`/`bash`/`eval`/etc.), and major-upgrade guards (`major_bump=True` sets `auto_upgrade_allowed=False`).
- **Standard outputs**: CycloneDX 1.5 SBOM (`generate_sbom` with Package URLs `pkg:...`) and SARIF 2.1.0 (`generate_sarif`).

---

## Product Integration: Web & Desktop PR Intelligence Dashboards + Operator Controls

- **Web Dashboard (`web/src/components/pr-intelligence.tsx`, `web/src/pages/pr-detail.tsx`)**:
  - Reads `GET /repos/{owner}/{name}/pulls/{pr}/workflow` and `GET /repos/{owner}/{name}/pulls/{pr}/detail` through the Cloudflare Worker edge proxy (`web/worker/routes.ts`).
  - Displays task stage, head SHA, generation, risk band, budget mode/remaining, external provider states, unified finding validation/remediation breakdowns, merge gate status + shadow/enforce badge + blockers + incomplete signals, coverage gaps, specialist passes (`SpecialistPasses`), and ledger timeline.
  - **UI honesty**: `null`/missing payloads render explicit "not reported" / "unavailable" states; green success styling is reserved exclusively for literal `MERGE_READY`.
- **Desktop Tauri App (`src/pages/intelligence.tsx`)**:
  - "Workflow & wiki" page reading the same `/repos/{owner}/{name}/pulls/{n}/workflow` and `POST /repos/{owner}/{name}/wiki/ask` endpoints with identical fail-closed tone rules.
- **RBAC & Operator Controls (`web/worker/routes.ts`, `backend/tenancy.py`, `backend/main.py`)**:
  - **Roles**: `viewer` (GET/HEAD only), `member` (reviews, fixes, non-destructive memory edits), `admin` (settings `PUT /config/settings`, provider connectivity tests `POST /config/test`, GitHub App management `/github-app/*`, agent CRUD `/agents*`, memory approval/delete/merge/decay, wiki index delete, run approvals `POST /runs/{id}/approve`).
  - **Scoped manual review operator token**: `BACKEND_REVIEW_TOKEN` + `BACKEND_REVIEW_REPO` (backend) and `REVIEW_OPERATOR_TOKEN` + `REVIEW_OPERATOR_REPO` (Worker) permit triggering and inspecting manual reviews on one repository without sharing `BACKEND_API_TOKEN`.

---

## Configuration Summary (Environment Variables)

| Variable | Default | Purpose |
|---|---|---|
| `HELIOS_WORKFLOW_ENABLED` | `1` | Set `0` to disable webhook shadow hook & collector scheduling (read endpoints stay active) |
| `HELIOS_GATE_MODE` | `shadow` | Backend-wide workflow gate default (`shadow` or `enforce`; `.pragent.yaml` `workflow_gate` overrides per repo) |
| `HELIOS_COLLECTOR_ENABLED` | `1` | Set `0` to disable only external review collector scheduling |
| `HELIOS_COLLECTOR_POLL_S` / `HELIOS_COLLECTOR_MAX_IN_FLIGHT` | `30` / `3` | External review collector polling interval and concurrency ceiling |
| `HELIOS_WORKFLOW_TTL_S` | `2592000` (30d) | Sliding TTL for `wf-task:*`, `wfhead:*`, `wf-delivery:*` (min 1 day) |
| `REVIEW_SPECIALIST_PASSES` | unset | `1` forces opt-in specialist passes on; `0` forces off; unset follows `.pragent.yaml` |
| `REVIEW_FIX_VERIFICATION` | `1` | Set `0` to disable independent verification of LLM-authored autofixes |
| `LLM_CB_FAILURE_THRESHOLD` / `LLM_CB_COOLDOWN_S` | `4` / `60.0` | Per-route LLM circuit breaker consecutive failure threshold and cooldown |
| `LLM_FALLBACK_CHAIN` / `LLM_ROUTING` | unset | Ordered fallback routes (`provider` or `provider:model`) and `free_first` routing |
| `HELIOS_LOCAL_SANDBOX` | unset | Set `bwrap` on Linux for bubblewrap OS namespace isolation (refuses to run if `bwrap` missing) |
| `HELIOS_CODESANDBOX_EXEC` | `0` | Set `1` to enable live `@codesandbox/sdk` cloud microVM execution |
| `CSB_API_KEY` / `CODESANDBOX_API_TOKEN` | unset | CodeSandbox API token (secret; runtime-settings recognized) |
| `VERCEL_TOKEN`, `VERCEL_TEAM_ID`, `VERCEL_PROJECT_ID` | unset | Vercel Sandbox credentials |
| `UPSTASH_BOX_API_KEY` | unset | Upstash Box credentials |
| `SANDBOX_DEFAULT_PROVIDER` | `auto` | Default ephemeral sandbox routing (`auto \| vercel \| box \| codesandbox`) |
| `PI_DURABLE_URL` / `PI_DURABLE_TOKEN` | unset | Enables Pi Durable worker sidecar for crash-safe run and workflow delivery |
| `DURABLE_RUN_LEASE_S` / `PI_DURABLE_MAX_AGE_S` | `120` / `21600` | Execution lease TTL and max durable job age (6h default) |
| `PR_AGENT_LIGHTWEIGHT_ONLY` | `0` | Set `1` on FastAPI Cloud to disable webhook/review execution and prevent split-brain |
| `HELIOS_BOT_LOGINS` | `pr-agent[bot]` | Comma-separated own-bot logins ignored by external review collector and edge worker |

---

## Known Limitations & External Infrastructure Blockers

Helios is deliberately honest about boundaries, unconfigured cloud dependencies, and areas still rolling out:

1. **External cloud sandbox live verification blockers**:
   - **CodeSandbox Cloud**: `CodeSandboxCloudBackend` stays opt-in (`HELIOS_CODESANDBOX_EXEC=1`). The maintainer workspace was frozen at the billing/spending-limit level ("Your workspace has been frozen. Please upgrade or increase your spending limit"); VM creation fails cleanly to `unavailable`/review-only with `cpu_seconds=0` until the account spending limit is raised (account action, not code).
   - **Vercel Sandbox & Upstash Box**: Live execution requires operator-supplied credentials (`VERCEL_TOKEN` + team/project, `UPSTASH_BOX_API_KEY` + `upstash-box` SDK). Without them, `provider_health_check()` and `run_operator_smoke_test()` report `status="unavailable"` with explicit `operator_actions` rather than simulating success.
   - **`LocalExecutionBackend` isolation**: Default mode uses workspace-scoped subprocesses, scrubbed `HOME`, and POSIX rlimits — **not** an OS sandbox. Untrusted PR code requires `HELIOS_LOCAL_SANDBOX=bwrap` on Linux, a configured cloud sandbox, or platform CI. Windows has no `bwrap` equivalent.
2. **Code graph & static analysis precision**:
   - Python indexing uses stdlib `ast` (`precision="precise"`), while TS/JS, Rust, C#, and C/C++ use language extractors (`precision="heuristic"`) unless optional `tree_sitter` is installed. No SCIP/LSP index is wired yet; dynamic dispatch/reflection and unsupported file extensions are explicitly flagged as `unknown_files` / coverage gaps.
3. **API endpoint wiring still expanding**:
   - Several P1/P2 modules (`WorkflowOrchestrator`, `FindingValidator`, `CIRepairAgent`, `LearningEngine`, `BudgetLedger`, `dependencies.py`, `evalbench.py`, `inspect_branch_protection_enforcement`, `apply_branch_protection_requirement`, and `POST /internal/durable/workflows/{id}/tick|give-up`) are complete, standalone-tested backend libraries; some operator HTTP routes and Cloudflare Worker allowlist entries in `web/worker/routes.ts` are still being wired incrementally into `backend/main.py`. Check `backend/main.py` and `web/worker/routes.ts` before assuming an HTTP route is live on the public dashboard.
4. **Shadow gate default**:
   - The deterministic merge gate defaults to `shadow` (advisory) unless opted in via `.pragent.yaml` (`workflow_gate: enforce`) or `HELIOS_GATE_MODE=enforce`.
5. **Collector pagination caps & ledger sequence numbers**:
   - `github_fetcher` caps pagination at `max_pages=5` / `max_requests=20` per poll to protect GitHub API quota; extraordinarily large PRs beyond those caps may have partial external collection.
   - Ledger sequence numbers in `workflow/context.py` are read-then-appended (concurrent appends to the same head can race numbering, though `wfevt:` NX dedupe prevents duplicate events).
6. **`Finding.confidence` float sentinel**:
   - `dm.Finding.confidence` remains float-typed (`0.0` sentinel for unknown confidence in `pipeline.py`, failing profile floors), whereas `workflow.findings.UnifiedFinding.confidence` uses `float | None`.
7. **Live OSV network feed**:
   - `backend/workflow/dependencies.py` matches advisories deterministically against caller-supplied `AdvisoryRecord` datasets (never fabricating CVEs via LLM); fetching live OSV feeds requires an external HTTP caller with network access.
8. **Own-bot login configuration**:
   - Deployments whose GitHub App slug differs from `pr-agent[bot]` must set `HELIOS_BOT_LOGINS` on both the backend and Cloudflare Worker so Helios never ingests its own comments as external reviews.
