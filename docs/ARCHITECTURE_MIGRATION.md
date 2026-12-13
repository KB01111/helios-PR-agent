# Helios Architecture Migration, Redis Keyspace & Deployment Runbook

This guide is the authoritative operational reference for the Helios Autonomous Merge Intelligence Engine: its complete Redis keyspace & TTLs, single-tenant to multi-tenant state migration, single control-plane deployment topology (eliminating Dokploy vs FastAPI Cloud split-brain), component deployment procedures, and incident playbooks.

---

## 1. Complete Redis Keyspace & TTL Reference

All workflow, tenancy, durable delivery, and scoped memory state shares one Redis database (configured via `REDIS_URL` or Upstash REST fallback). Use `--maxmemory-policy noeviction` with AOF persistence (`--appendonly yes --appendfsync everysec`) so leases, locks, and installation bindings are never silently evicted under memory pressure.

### 1.1 Helios Workflow Keys (`wf*`)

| Key Pattern | Module Owner | Purpose | TTL | Notes / Lock Key |
|---|---|---|---|---|
| `wf-task:{task_id}` | `workflow/taskmaster.py` | Serialized `TaskRecord` (`task_id` = `wf:{repo}:{pr}:{head}[#genN]`) | `HELIOS_WORKFLOW_TTL_S` (default 30d, min 1d, refreshed on write) | Locked via `wflock:{task_id}` |
| `wfhead:{repo}:{pr}` | `workflow/taskmaster.py` | Active PR head pointer `{task_id, head_sha, generation, base_sha?}` | `HELIOS_WORKFLOW_TTL_S` (30d, refreshed on write) | Locked via `wflock:pointer:{repo}:{pr}` & `wfheadlock:{repo}:{pr}` |
| `wfhead-event:{repo}:{pr}` | `backend/main.py` | Webhook event-ordering timestamp guard per PR | `HELIOS_WORKFLOW_TTL_S` | Prevents out-of-order webhook regression |
| `wf-delivery:{delivery_id}` | `workflow/taskmaster.py` | NX webhook delivery deduplication marker (`"1"`) | `HELIOS_WORKFLOW_TTL_S` (30d) | First delivery wins via `nx_set` |
| `wfgraph:{task_id}` | `workflow/orchestrator.py` | Persisted `TaskGraph` DAG JSON (node states, outputs, checkpoints) | `HELIOS_WORKFLOW_TTL_S` (via `StoreTaskBackend`) | Locked via `wflock:graph:{task_id}` |
| `wfoutbox:{idempotency_key}` | `workflow/orchestrator.py` | Durable `OutboxEntry` (`pending \| published \| superseded_skipped \| dead_letter`) | `HELIOS_WORKFLOW_TTL_S` | Locked via `wflock:outbox:{idempotency_key}` |
| `wfdlq:{task_id}:{subtask_id}` | `workflow/orchestrator.py` | Orchestrator/outbox `DeadLetterEntry` | `HELIOS_WORKFLOW_TTL_S` | Locked via `wflock:dlq:{key}` |
| `wfmanifest:{repo}:{pr}:{head}` | `workflow/context.py` | Immutable `ContextManifest` JSON (refs-only, SHA-256 `context_hash`) | `MANIFEST_TTL_S` (14d) | — |
| `wfstate:{repo}:{pr}:{head}` | `workflow/context.py` | Append-only event ledger list (capped at `LEDGER_CAP = 500`) | `LEDGER_TTL_S` (14d) | Locked via `wfledgerlock:{repo}:{pr}:{head}` |
| `wfevt:{repo}:{pr}:{head}:{event_id}` | `workflow/context.py` | NX idempotency marker per ledger event | `LEDGER_TTL_S` (14d, matches `wfstate:`) | Prevents duplicate replay appends |
| `wfblob:{sha256}` | `workflow/context.py` | Content-addressed immutable text artifact blob | `MANIFEST_TTL_S` (14d) | Referenced by SHA from manifests/events |
| `wfcollect-pending:{repo}:{pr}` | `workflow/scheduler.py` | Queued head `{head_sha, risk}` awaiting external review collection | `PENDING_TTL_S` (24h) | Cleared only if value still matches collected head |
| `wfcollect-lease:{repo}:{pr}:{head}` | `workflow/scheduler.py` | NX collector worker lease | `ABSOLUTE_MAX_WAIT_S + 120` (1320s) | Prevents concurrent polling of same head |
| `wfcollect:{repo}:{pr}:{head}` | `workflow/scheduler.py` / `collector.py` | External collection summary (`providers`, `complete`, `finding_count`, `reopened`) | `RESULT_TTL_S` (14d) | Updated on late critical finding reopen |
| `wfext:{repo}:{pr}:{head}` | `workflow/collector.py` / `scheduler.py` | Persisted list of normalized, provenance-merged `ExternalFinding` JSON records | `_EXTERNAL_FINDINGS_TTL_S` (14d) | Untrusted text sanitized & capped |
| `wfcollect-reval:{repo}:{pr}:{head}` | `workflow/collector.py` | Revalidation/reopen flag written when a late blocking finding arrives | `_EXTERNAL_FINDINGS_TTL_S` (14d) | Signals gate & dashboard revalidation |
| `wfval:{repo}:{pr}:{head}` | `workflow/validator.py` | Persisted `ValidationVerdict` list for one head | `VERDICTS_TTL_S` (14d) | — |
| `wf-budget:{dim}:{key}` | `workflow/budgets.py` | Aggregated `BudgetSnapshot` (`dim` ∈ `tenant, repo, pr, workflow, provider, specialist`) | `HELIOS_WORKFLOW_TTL_S` (when backed by `StoreTaskBackend`) | Locked via `lock:budget:{dim}:{key}` |
| `wf-budget-res:{dim}:{key}` | `workflow/budgets.py` | Active atomic capacity reservations map `{res_id: {calls, tokens}}` | `HELIOS_WORKFLOW_TTL_S` | Locked via `lock:budget:{dim}:{key}` |
| `wfcodeidx:{lang}:{sha256}` | `workflow/code_graph.py` | Content-addressed `BlobIndexEntry` symbol/import/call index | `BLOB_INDEX_TTL_S` (14d) | Unchanged file blobs never re-parsed |
| `wfctxbundle:{manifest_hash}:{profile}:{budget}` | `workflow/retrieval.py` | Shared immutable 10-tier `ContextBundle` JSON | `MANIFEST_TTL_S` (14d) | Shared across specialist passes |
| `wfrepmem:snapshot` | `workflow/reviewer_memory.py` | Multi-dimensional `ReviewerMemory` stats & latency snapshot (8 dimensions) | Persistent (no TTL) | Metrics only; never stores instructions |
| `wflearn:{tenant_id}:{proposal_id}` | `workflow/learning.py` | Governed `LearningProposal` record (versioned, audited, rollback-safe) | Persistent (no TTL) | Tenant-isolated by key prefix |

### 1.2 Tenancy & GitHub App Installation Keys (`ghinst*`, `ghrepo*`, `tenant*`)

| Key Pattern | Module Owner | Purpose | TTL | Notes / Lock Key |
|---|---|---|---|---|
| `tenantrec:{tenant_id}` | `backend/tenancy.py` | Tenant registry metadata `{id, name, created_at, revoked?, revoked_at?, revoked_reason?}` | Persistent (no TTL) | Created NX via `ensure_tenant` |
| `tenantmember:{tenant_id}:{user_id}` | `backend/tenancy.py` | Tenant member role snapshot `{tenant_id, user_id, role, updated_at}` | Persistent (no TTL) | — |
| `tenantrevoked:{tenant_id}` | `backend/tenancy.py` | Explicit tenant revocation flag `{tenant_id, revoked: true, reason, revoked_at}` | Persistent (no TTL) | Checked fail-closed on all tenant/repo operations |
| `audit:{tenant_id}` | `backend/tenancy.py` | Per-tenant mutating audit log list (newest-first, capped at 500 entries) | Persistent (no TTL) | `rlpush_json_capped` |
| `ghinstrec:{installation_id}` | `backend/tenancy.py` | Authoritative `InstallationRecord` (tenant, status, permissions, repos, `repo_ids`) | Persistent (no TTL) | Locked via `ghinst-lock:{installation_id}` |
| `ghinst-tenant:{tenant_id}` | `backend/tenancy.py` | Sorted JSON array of installation IDs belonging to `tenant_id` | Persistent (no TTL) | Locked via `ghinst-tenant-lock:{tenant_id}` |
| `ghrepo-tenant:{owner/repo}` | `backend/tenancy.py` | Repo name → `{installation_id, tenant_id, repo_id}` or `{orphaned: true, ...}` | Persistent (no TTL) | Lowercased `owner/repo`; fail-closed on orphan |
| `ghrepo-id:{repo_id}` | `backend/tenancy.py` | Immutable GitHub numeric repo ID → `{repo, installation_id, tenant_id}` or `orphaned` | Persistent (no TTL) | Authoritative across renames & transfers |
| `ghinst:{owner/repo}` | `backend/github_app.py` | Legacy installation ID cache per repo | Cached TTL (app-managed) | Adopted into `ghinstrec:` by `migrate_legacy_to_tenant` |

### 1.3 Pi Durable Bridge Keys (`durable*`)

| Key Pattern | Module Owner | Purpose | TTL | Notes |
|---|---|---|---|---|
| `durablejob:{run_id}` | `backend/durable.py` | Staged run payload `{agent_cfg, pr, staged_at}` for crash-safe replay | `JOB_TTL_S` (7d) | Cleared on terminal completion or local fallback |
| `durablesub:{run_id}` | `backend/durable.py` | Marker `"1"` indicating Pi Durable worker accepted `run_id` | `JOB_TTL_S` (7d) | Absent > 60s triggers `resubmit_orphans()` |
| `durablelease:{run_id}` | `backend/durable.py` | Token-fenced execution lease (value = UUID token) | `DURABLE_RUN_LEASE_S` (default 120s, clamped 15–3600s) | Renewed every `TTL/3` via `rexpire_if_equal`; released via `rdelete_if_equal` |
| `durablewf:{task_id}` | `backend/durable.py` | Staged workflow tick payload `{task_id, payload, staged_at}` | `JOB_TTL_S` (7d) | — |
| `durablewfsub:{task_id}` | `backend/durable.py` | Marker `"1"` indicating Pi Durable accepted `pragent.workflow-tick` | `JOB_TTL_S` (7d) | — |
| `durabledlq:{kind}:{item_id}` | `backend/durable.py` | Dead-lettered durable run or workflow record `{kind, item_id, reason, payload, recorded_at}` | `DLQ_TTL_S` (14d) | Inspected via `list_durable_dlq` |

### 1.4 Scoped Memory, Legacy Memory, Wiki & Quota Keys

| Key Pattern | Module Owner | Purpose | TTL | Notes / Lock Key |
|---|---|---|---|---|
| `scmem:{tenant}:{scope}:{scope_id}:{mem_id}` | `datamodel.py` / `memory/service.py` | 5-scope cross-repo knowledge (`workflow`, `repository`, `project`, `tenant`) | Persistent (entry `expires_at` checked on read) | Locked via `scmemlock:{prefix}` |
| `scmem:global:approved_general_knowledge:{scope_id}:{mem_id}` | `datamodel.py` / `memory/service.py` | Curated cross-tenant approved general knowledge (redacted & sanitized) | Persistent (entry `expires_at` checked on read) | Locked via `scmemlock:{prefix}` |
| `mem:{repo}:{mem_id}` | `datamodel.py` / `memory/service.py` | Repository-scoped `MemoryEntry` (cap 500/repo) | Persistent (LRU pruned) | Locked via `memrepolock:{repo}` / `memlock:{repo}:{id}` |
| `orgmem:{org}:{mem_id}` | `datamodel.py` / `memory/service.py` | Legacy organization-scoped memory entry | Persistent | — |
| `memdismiss:{repo}:{hash}` | `memory/service.py` | Dismissal counter per finding stem | `_DISMISS_COUNTER_TTL_S` (180d) | — |
| `wiki:{repo}:settings` / `wiki:{repo}:index` | `datamodel.py` / `wiki/service.py` | Repo Wiki settings and module index | Persistent | — |
| `fixrun:{repo}:{pr}:{run_id}` | `datamodel.py` / `autofix/` | Autofix run record & verification verdicts | Persistent | — |
| `quota:{provider}:{YYYY-MM}` | `sandboxes/router.py` | Monthly CPU-second quota accounting per sandbox provider (`LIMIT = 18000`s) | Monthly rollover | Failover cutoff at `0.9 × 18000 = 16200`s |

> **Transient lock keys**: All distributed locks (`wflock:*`, `wfheadlock:*`, `wfledgerlock:*`, `ghinst-lock:*`, `ghinst-tenant-lock:*`, `lock:budget:*`, `scmemlock:*`, `memrepolock:*`, `memlock:*`) use `store.key_lock(...)` with short bounded lease TTLs and compare-and-delete release.

---

## 2. Database / Redis State Migration & Single-Tenant → Multi-Tenant Adoption Runbook

Legacy single-operator deployments stored unstamped agents (`tenant_id` absent → treated as `"default"`) and unowned `ghinst:{owner/repo}` installation ID caches. Moving to hosted multi-tenant mode requires binding those records to an authoritative Clerk organization tenant ID without breaking active PRs.

### Step 1: Pre-Flight Verification & Redis Backup
1. Verify Redis health and confirm `noeviction` + AOF are active:
   ```bash
   redis-cli -u "$REDIS_URL" INFO persistence
   redis-cli -u "$REDIS_URL" CONFIG GET maxmemory-policy
   ```
2. Trigger a consistent snapshot before migration:
   ```bash
   redis-cli -u "$REDIS_URL" BGSAVE
   # Wait until LASTSAVE advances, then copy dump.rdb and appendonlydir off-host.
   ```
3. Inventory existing legacy keys (always use `SCAN`, never `KEYS`, in production):
   ```bash
   redis-cli -u "$REDIS_URL" --scan --pattern 'agent:*' | wc -l
   redis-cli -u "$REDIS_URL" --scan --pattern 'ghinst:*' | wc -l
   redis-cli -u "$REDIS_URL" --scan --pattern 'ghinstrec:*' | wc -l
   ```

### Step 2: Confirm Target Tenant ID & Hosted App Env
1. Obtain the target Clerk Organization ID (e.g., `org_2abcXYZ...`) — **never** use `"default"` as a multi-tenant target (`migrate_legacy_to_tenant` rejects `"default"`).
2. Ensure the backend has `HOSTED_GITHUB_APP_SLUG` (and/or `HOSTED_MODE=1`) configured if operating a shared public GitHub App, and the web Cloudflare Worker has Clerk org roles configured (`SELF_SERVE_ORGS=1` for self-serve orgs).

### Step 3: Adopt Legacy Agents & Installations into the Authoritative Tenant
Run the idempotent adoption helper from the backend container against the live Redis store:
```bash
python -c '
import json, os, sys
sys.path.insert(0, "backend")
import tenancy

target_tenant = os.environ["TARGET_TENANT_ID"]
result = tenancy.migrate_legacy_to_tenant(target_tenant)
print(json.dumps(result, indent=2))
'
```
What `migrate_legacy_to_tenant(target_tenant)` executes atomically and idempotently:
1. Calls `ensure_tenant(target_tenant)` (refuses if target is `"default"` or revoked).
2. Scans `agent:*` and stamps `tenant_id = target_tenant` **only** on agents currently belonging to `"default"` — agents already owned by other tenants are untouched.
3. Rebinds any `default`-owned `InstallationRecord` (`ghinstrec:*`) to `target_tenant`, preserving `suspended`/`deleted` status if non-active.
4. Reads legacy `ghinst:{owner/repo}` cache entries, groups them by `installation_id`, and calls `bind_installation` / `add_installation_repos` for any unbound installation (never stealing an installation already bound to a different non-default tenant).

### Step 4: Backfill Immutable GitHub Repository IDs & Permissions
Because legacy `ghinst:{owner/repo}` cache entries only stored repo names (not numeric GitHub repository IDs or permission maps), trigger a live GitHub App sync from the authenticated admin session (or call `bind_installation(..., repo_ids={...}, permissions={...})`) so `ghrepo-id:{repo_id}` mappings are populated before any repo rename or cross-org transfer occurs.

### Step 5: Post-Migration Verification
```bash
python -c '
import sys
sys.path.insert(0, "backend")
import tenancy

tid = "org_YOUR_TENANT_ID"
insts = tenancy.list_tenant_installations(tid)
print("Installations:", [(i.installation_id, i.status, len(i.repositories)) for i in insts])
for inst in insts:
    assert tenancy.resolve_tenant_for_installation(inst.installation_id) == tid
    for repo in inst.repositories:
        assert tenancy.resolve_tenant_for_repo(repo, installation_id=inst.installation_id) == tid
print("ALL TENANT BINDINGS VERIFIED")
'
```
Also verify via the Web Dashboard **Team & access** page (`GET /tenancy/me`, `GET /tenancy/members`, `GET /tenancy/audit`) and confirm that a fresh test organization sees **zero** agents and receives `404` on cross-tenant agent/run lookups.

### Step 6: Rollback Procedure (If Needed)
- Restore the pre-migration `dump.rdb` / AOF snapshot taken in Step 1, **or** revert specific installations back to `"default"` via `tenancy.bind_installation(iid, "default")` and re-stamp affected `agent:*` keys if only a subset needs rollback.

---

## 3. Authoritative Control Plane Architecture (Eliminating Split-Brain)

Running webhook ingestion, the collector reaper loop, or review dispatch simultaneously on **Dokploy** and **FastAPI Cloud** causes duplicate webhook processing, competing in-process pools, inconsistent runtime settings, and split-brain queue state. Helios enforces a **single authoritative control plane**:

```
GitHub Webhooks ──► Cloudflare Worker (/api/webhooks/github) ──► Dokploy Backend (Authoritative)
Web Browser     ──► Cloudflare Worker (Clerk + RBAC proxy)   ──►   ├─ FastAPI control plane
Desktop Tauri   ──► HTTPS + Bearer BACKEND_API_TOKEN         ──►   ├─ Redis 7.4 (AOF, noeviction)
                                                                   └─ Pi Durable Sidecar (SQLite)

Health Monitors ──► FastAPI Cloud (PR_AGENT_LIGHTWEIGHT_ONLY=1)   [Stateless health/read only]
```

### Role Assignment Rules
| Plane | Host | `PR_AGENT_LIGHTWEIGHT_ONLY` | Responsibilities |
|---|---|---|---|
| **Primary Control Plane** | **Dokploy** (`deploy/docker-compose.yml`) | `0` (unset) | Sole owner of `/webhooks/github`, PR review/workflow execution, external review collector reaper (`_reap_loop`), Pi Durable sidecar (`durable`), Redis state, autofix, and sandbox dispatch. |
| **Stateless Lightweight Node** | **FastAPI Cloud** | `1` (**REQUIRED**) | Lightweight `/health` endpoint only. Refuses webhook execution and review job dispatch so no split-brain can occur. |
| **Edge Proxy & UI** | **Cloudflare Workers** (`web/` + `cloudflare-worker/`) | N/A | Clerk session auth, tenant RBAC (`admin`/`member`/`viewer`), dual-secret HMAC webhook signature verification, KV retry queue, and routing to Dokploy (keeping Dokploy & Cloudflare Access secrets server-side). |

> **Never point GitHub App webhooks at both Dokploy and FastAPI Cloud.** Point the GitHub App webhook URL exclusively at the Cloudflare Worker (`/api/webhooks/github`) forwarding to Dokploy, or directly at the Dokploy backend HTTPS URL.

---

## 4. Operational Deployment Instructions

### 4.1 Primary Stack: FastAPI Backend + Redis + Pi Durable (Dokploy / Docker Compose)
The canonical one-file stack is [`deploy/docker-compose.yml`](../deploy/docker-compose.yml). All cross-service values (`REDIS_URL`, `PI_DURABLE_URL`, `BACKEND_URL`, `PI_DURABLE_TOKEN`) are derived automatically so services cannot drift.

1. Generate required secrets:
   ```bash
   openssl rand -hex 24  # REDIS_PASSWORD
   openssl rand -hex 24  # BACKEND_API_TOKEN
   openssl rand -hex 24  # PI_DURABLE_TOKEN
   ```
2. Configure `deploy/.env` (or Dokploy Compose environment variables) with:
   - Required secrets: `REDIS_PASSWORD`, `BACKEND_API_TOKEN`, `PI_DURABLE_TOKEN`
   - Optional encryption key: `SETTINGS_ENCRYPTION_KEY` (falls back to `BACKEND_API_TOKEN`; set explicitly so rotating `BACKEND_API_TOKEN` does not invalidate encrypted Redis settings)
   - GitHub App credentials: `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_APP_WEBHOOK_SECRET`, optional `HOSTED_GITHUB_APP_SLUG`
   - LLM provider keys & routing: `LLM_PROVIDER`, `LLM_MODEL`, `OPENROUTER_API_KEY` (and/or `COMMANDCODE_API_KEY`, `OPENCODE_GO_API_KEY`, `OPENCODE_ZEN_API_KEY`), `LLM_FALLBACK_CHAIN`, `LLM_ROUTING`
   - Helios settings: `HELIOS_WORKFLOW_ENABLED=1`, `HELIOS_GATE_MODE=shadow` (or `enforce`), `HELIOS_BOT_LOGINS=<your-app-slug>[bot]`
   - Sandbox providers (optional): `SANDBOX_DEFAULT_PROVIDER=auto`, `VERCEL_TOKEN`, `VERCEL_TEAM_ID`, `VERCEL_PROJECT_ID`, `UPSTASH_BOX_API_KEY`, `CODESANDBOX_API_TOKEN`, `HELIOS_CODESANDBOX_EXEC=1`
3. Launch the stack:
   ```bash
   cd deploy
   docker compose up -d --build
   ```
4. Verify all three services:
   - `GET http://<backend>:8000/health` → `"store": "redis"`
   - `GET http://<backend>:8000/config/status` (with `Authorization: Bearer $BACKEND_API_TOKEN`) → inspect `doctor` checks (Redis, Pi Durable reachability & auth, GitHub App, LLM provider)
   - `GET http://durable:8787/healthz` (inside compose network) → `{"ok": true, "backend": "ok"}`
   - **Important**: Mount a persistent volume at `/data` for `durable` (SQLite state) and run **exactly one** Pi Durable container per SQLite file. Do **not** publish Redis port `6379` externally.

### 4.2 FastAPI Cloud Lightweight Health Node
1. Deploy `backend/` to FastAPI Cloud with **`PR_AGENT_LIGHTWEIGHT_ONLY=1`**.
2. Do **not** point GitHub webhooks or Pi Durable at FastAPI Cloud.
3. Verify `GET https://<fastapi-cloud-host>/health` responds `200 OK` without spawning background review or collector loops.

### 4.3 Cloudflare Worker Edge Receiver & Web Dashboard (`web/`, `cloudflare-worker/`)
1. Configure Worker secrets via `wrangler secret put`:
   - `BACKEND_URL` (Dokploy HTTPS origin)
   - `BACKEND_API_TOKEN` (matches Dokploy backend)
   - Clerk keys (`CLERK_SECRET_KEY`, `CLERK_PUBLISHABLE_KEY`, `CLERK_JWKS_URL` / issuer)
   - `GITHUB_WEBHOOK_SECRET` and/or `GITHUB_APP_WEBHOOK_SECRET` (for timing-safe dual-secret HMAC-SHA256 verification)
   - Optional Cloudflare Access service token headers if Dokploy sits behind Zero Trust
   - Optional scoped manual review operator vars: `REVIEW_OPERATOR_TOKEN` + `REVIEW_OPERATOR_REPO`
2. Set non-secret Worker vars: `SELF_SERVE_ORGS=1` (for hosted multi-tenant orgs) and `HELIOS_BOT_LOGINS` (matching your GitHub App bot login).
3. Build and deploy:
   ```bash
   cd web
   npm ci
   npm run build
   npx wrangler deploy
   ```
4. Verify Clerk sign-in, `/api/health`, `/api/tenancy/me`, and `/api/repos/{owner}/{name}/pulls/{pr}/workflow`.

### 4.4 Desktop Tauri Application (`src/`, `src-tauri/`)
1. Prerequisites: Node 20.19+, Rust stable, WebView2 (Windows 10/11), Python 3.12+ (for optional local CLI reviews).
2. Build or run locally:
   ```powershell
   npm install
   npm run typecheck
   npx tauri dev      # local development
   npx tauri build    # produces NSIS setup.exe and MSI under src-tauri/target/release/bundle
   ```
3. In the desktop app **Cloud setup** / **Settings** tab, enter the Dokploy HTTPS backend URL and `BACKEND_API_TOKEN` (optionally opting into the Windows DPAPI vault at `%APPDATA%\com.pragent.control\vault.bin`).

---

## 5. Disaster Recovery & Incident Playbooks

### Playbook 1: Backend or Durable Worker Crash / Restart
- **What happens automatically**:
  - `durable` persists active `pragent.dispatch-run` and `pragent.workflow-tick` tasks in `/data` SQLite and resumes polling after restart.
  - The backend reaper clears expired TaskMaster leases (`TaskMaster.reconcile_orphans()`), re-submits orphaned `durablejob:*` / `durablewf:*` handoffs, and drives external review collection sweeps.
  - LLM walkthrough/findings batch checkpoints (24h TTL) prevent redundant paid LLM calls on replay.
- **Explicit DAG resumption** (required when an in-flight `TaskGraph` was interrupted with `RUNNING` nodes, because the reaper clears leases but does not execute graph nodes automatically without a configured executor):
  ```bash
  python -c '
  import asyncio, sys; sys.path.insert(0, "backend")
  from workflow.taskmaster import StoreTaskBackend, TaskMaster
  from workflow.orchestrator import WorkflowOrchestrator
  # Supply your runtime subtask executor callable: async def executor(task, spec) -> dict
  backend = StoreTaskBackend()
  orch = WorkflowOrchestrator(TaskMaster(backend), backend)
  # asyncio.run(orch.recover_pending(executor))
  print("Pending tasks:", [t.task_id for t in TaskMaster(backend).reconcile_orphans()])
  '
  ```
- **Operator verification**:
  1. Check `GET /config/status` (`doctor` section) and `GET /v1/stats` on the durable sidecar.
  2. Confirm `resubmit_orphans()` has no stuck `durablejob:*` or `durablewf:*` entries older than 60s without their submitted markers.
  3. Confirm no PRs remain stuck in `queued` past `DURABLE_RUN_LEASE_S` (120s).

### Playbook 2: Lost or Orphaned Execution / Workflow Lease
- **Symptoms**: A task stays stuck in an active stage (`REVIEWING`, `FIXING`, etc.) after a worker OOM/SIGKILL, or logs report `lease_conflict`.
- **Recovery**:
  - **Durable run lease (`durablelease:{run_id}`)**: Automatically expires after `DURABLE_RUN_LEASE_S` (default 120s). A fenced stale worker cannot renew (`rexpire_if_equal`) or delete (`rdelete_if_equal`) its successor's lease.
  - **TaskMaster lease (`wf-task:{task_id}`)**: Run `TaskMaster(StoreTaskBackend(store)).reconcile_orphans()` (invoked automatically by `recover_pending()`). Any expired `lease_expires_at` is cleared and logged as `orphan_lease_cleared` in `TaskRecord.history`.
  - **Collector lease (`wfcollect-lease:{repo}:{pr}:{head}`)**: Expires automatically after `1320s`. For immediate emergency recovery after confirming no live poller exists on that head, delete only that specific `wfcollect-lease:` key and re-mark `wfcollect-pending:{repo}:{pr}`.

### Playbook 3: Dead-Letter Queue (`wfdlq:*` & `durabledlq:*`) Inspection & Replay
1. **List orchestrator DLQ entries**:
   ```bash
   python -c '
   import json, sys; sys.path.insert(0, "backend")
   from workflow.taskmaster import StoreTaskBackend
   from workflow.orchestrator import DeadLetterQueue
   dlq = DeadLetterQueue(StoreTaskBackend())
   for e in dlq.list_dead_letters(limit=50):
       print(e.key, e.reason, "replayed=", e.replayed, "count=", e.replay_count)
   '
   ```
2. **List Pi Durable DLQ entries**:
   ```bash
   python -c '
   import json, sys; sys.path.insert(0, "backend")
   import durable
   print(json.dumps(durable.list_durable_dlq(limit=50), indent=2))
   '
   ```
3. **Fix root cause first** (e.g., broken provider key, GitHub API outage, sandbox quota exhaustion), then **replay** an orchestrator DLQ item:
   ```bash
   python -c '
   import sys; sys.path.insert(0, "backend")
   from workflow.taskmaster import StoreTaskBackend
   from workflow.orchestrator import DeadLetterQueue
   dlq = DeadLetterQueue(StoreTaskBackend())
   entry = dlq.replay_dead_letter("wfdlq:<task_id>:<subtask_id>")
   print("Replayed:", entry)
   '
   ```
   `replay_dead_letter` resets the failed node and any dependents cancelled solely due to `dependency_failed:{subtask_id}` back to `PLANNED` in `wfgraph:{task_id}`. It does **not** automatically execute the reset nodes; follow up by calling `POST /repos/{owner}/{name}/pulls/{pr}/workflow/retry` or invoking `WorkflowOrchestrator.recover_pending(executor)` with the appropriate subtask executor.

### Playbook 4: Durable Outbox (`wfoutbox:*`) Reconciliation
- **Symptoms**: Outbound GitHub comments or Check Run publications delayed during a GitHub API 5xx outage.
- **Recovery**:
  1. Inspect pending entries via `DurableOutbox(StoreTaskBackend()).list_entries(status="pending")`.
  2. Once GitHub API recovers, invoke `publish_pending(publisher, live_head_checker=...)`.
  3. Entries whose PR head SHA or generation has since advanced are automatically marked `superseded_skipped` (never posting stale reviews to a newer commit). Entries exceeding `max_attempts` move to `dead_letter` and record in `wfdlq:*`.

### Playbook 5: Compromised Tenant / Installation Revocation & Repo Transfer
- **Emergency tenant revocation**:
  ```bash
  python -c '
  import json, sys; sys.path.insert(0, "backend")
  import tenancy
  res = tenancy.revoke_tenant("org_COMPROMISED_TENANT", reason="security_incident_YYYYMMDD")
  print(json.dumps(res, indent=2))
  '
  ```
  This atomically sets `tenantrevoked:{tid}`, marks `tenantrec:{tid}` revoked, suspends all non-deleted installations belonging to that tenant, and calls `github_app.evict_installation_token` for every installation ID. Revoked installations cannot be reactivated while the tenant remains revoked.
- **Unexpected repository rename or cross-org transfer**:
  - Call `tenancy.handle_repo_transfer(old_repo, new_repo, repo_id=..., new_installation_id=...)`. If `new_installation_id` is absent or does not resolve to an active non-revoked tenant, both `ghrepo-tenant:` and `ghrepo-id:` are marked `orphaned: true` and old installation tokens are evicted (fail-closed).

### Playbook 6: Secret & Encryption Key Rotation
| Secret | Impact of Rotation | Safe Rotation Procedure |
|---|---|---|
| `BACKEND_API_TOKEN` | Authenticates Cloudflare Worker, Desktop app, and admin API. Also fallback for `SETTINGS_ENCRYPTION_KEY` if unset! | **If `SETTINGS_ENCRYPTION_KEY` was previously unset, set `SETTINGS_ENCRYPTION_KEY` to the *existing (old)* `BACKEND_API_TOKEN` value first** so stored encrypted secrets remain decryptable. Then rotate `BACKEND_API_TOKEN` in Dokploy + Cloudflare Worker + Desktop app during a brief maintenance window and restart backend. (If you want a brand-new encryption key instead, follow the `SETTINGS_ENCRYPTION_KEY` row and re-enter/re-encrypt stored secrets.) |
| `SETTINGS_ENCRYPTION_KEY` | Encrypts runtime secrets stored in Redis via Fernet (`PUT /config/settings`). | Rotating invalidates stored encrypted secrets in Redis. After restarting with the new key, re-enter provider/GitHub secrets via **Integrations** / `PUT /config/settings` (the UI flags unreadable secrets). |
| `PI_DURABLE_TOKEN` | Shared bearer secret between `backend` and `durable`. | Declared once in `deploy/docker-compose.yml` env; update value and run `docker compose up -d backend durable` together. Verify `GET /healthz` shows `backend: "ok"`. |
| `GITHUB_WEBHOOK_SECRET` / `GITHUB_APP_WEBHOOK_SECRET` | Verifies webhook HMAC-SHA256 signatures. | Cloudflare Worker supports dual secrets (`GITHUB_WEBHOOK_SECRET` + `GITHUB_APP_WEBHOOK_SECRET`). Stage the new secret in the secondary slot, rotate in GitHub App settings, then update the primary slot and remove the old secret. |
| `REDIS_PASSWORD` | Authenticates backend to internal Redis container. | Update `REDIS_PASSWORD` in compose env and recreate both `redis` and `backend` (`docker compose up -d`). |
| LLM / Sandbox API Keys (`OPENROUTER_API_KEY`, `VERCEL_TOKEN`, `UPSTASH_BOX_API_KEY`, `CODESANDBOX_API_TOKEN`) | Provider auth; runtime settings in Redis override process env within ~10s. | Update via `PUT /config/settings` (or **Settings → Encrypted secrets**) and verify with `POST /config/test`, then revoke the old key at the upstream provider. |
