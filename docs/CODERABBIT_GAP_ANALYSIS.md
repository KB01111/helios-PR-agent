# CodeRabbit Clone — Gap Analysis

Date: 2026-12-11 · Branch: `t3/coderabbit-gap-analysis-free-models`
Method: 4 parallel audit subagents (backend review engine, integrations/platforms,
providers/models/security, UX/product) + local verification. Evidence is code
existence/wiring with `file:line` references (`backend/tests/`, Rust unit tests and
workflow files count as evidence); no live-provider or E2E runtime tests were run
for this analysis.

## TL;DR verdict

- **Review engine on GitHub: substantially CodeRabbit-parity (~80%).** Multi-pass
  walkthrough + inline findings with committable ` ```suggestion `, incremental
  reviews, deterministic merge-readiness, repo memory/learnings, `@pr-agent` chat,
  and autofix are implemented and tested.
- **Product/platform around that engine: ~40% of a CodeRabbit.** It is a
  single-tenant, BYO-backend, GitHub-only, free-software tool with a split
  desktop/web UI. Missing table-stakes: other git providers, hosted/shared GitHub
  App, multi-tenancy/RBAC/billing, external notifications, IDE extensions,
  web walkthrough/PR-detail page, deep analytics, i18n.
- **Free-model routing in the product is the weakest link.** OpenRouter free is
  the default, but Opencode (Zen) free models — including
  `muse-ember-1.1-free` — are not a recognised provider in product code at all.
  The agent harness config is fixed (see §5); the product change is planned in §6.

## 1. Scorecard

| Area | Status | One-line reason |
|---|---|---|
| Walkthrough + summary (GitHub sticky) | COMPLETE | Pass A + sticky rendering, upserted |
| Inline findings + suggestions | COMPLETE | One GitHub Review, ` ```suggestion `, fallback ladder |
| Incremental reviews | COMPLETE | Ancestor-verified `compare`, fingerprint dedup |
| Merge readiness 0–100 | COMPLETE | Deterministic score + Check Run + checklist |
| Learnings / repo memory | COMPLETE (opt-in automation) | Approval queue; auto-approve off by default |
| `@pr-agent` chat | COMPLETE backend, no chat UI | Commands incl. review/readiness/fix/describe |
| Autofix | COMPLETE | preview/stacked/push, fork fail-closed |
| `.pragent.yaml` config | PARTIAL | No `.coderabbit.yaml`, unknown keys silently dropped |
| Security/static scanning | PARTIAL | Regex scanner, off by default, `gitleaks/semgrep` names are aliased not executed |
| GitHub App + webhooks | COMPLETE | Manifest flow, health, dual-secret HMAC, KV retry |
| Actions Lite (zero-host) | COMPLETE | Pinned workflow generator, memory bridge |
| Desktop app (Tauri) | COMPLETE single-user | 12 tabs; unsigned, Windows-centric, no updater |
| Web dashboard | PARTIAL | 8 routes, Clerk allowlist, no walkthrough page |
| Analytics/insights | PARTIAL | Snapshot counts only; web-only; no trends/merge-time |
| GitLab/Bitbucket/Azure | MISSING | 0 hits codebase-wide |
| Tenancy/RBAC/billing/seats | MISSING | One shared `BACKEND_API_TOKEN`, Clerk is a gate only |
| Notifications (email/Slack/…) | MISSING | In-app badges/toasts only |
| IDE extensions / first-party CLI | MISSING | CLI = shelling out to upstream `pr-agent` venv |
| i18n / in-product docs | MISSING | English-only; README + plan docs only |
| LLM providers | PARTIAL | OpenRouter-free + Command Code + OpenCode Go; no Zen, no fallback chain |
| Local/Ollama | PARTIAL | Only via generic `omniroute` proxy; no first-class provider |
| Prompt-injection hardening | PARTIAL | Structural checks only; diff interpolated raw, no untrusted-data framing |
| Secret/PII egress redaction | MISSING | Scanner flags findings; full diff (incl. secrets) sent to LLM verbatim |
| Observability | PARTIAL | Logs + `/health` only; OTel pinned but unwired, no `/metrics`/alerts |
| CI | PARTIAL | Backend/JS run; Rust `cargo test`, frontend unit tests, coverage gate absent |

Differentiators beyond CodeRabbit that already exist and are tested: design
add-on (`backend/design/`), Impeccable UI scan (`backend/impeccable/`), calibrated
decider + desktop daemon (`backend/sandboxes/decider.py`, `src-tauri/src/daemon.rs`).

## 2. What is complete (evidence)

### Backend review engine (`backend/review/`, `backend/merge/`, `backend/memory/`, `backend/chat.py`)
- Multi-pass A/B/C: walkthrough `pipeline.generate_walkthrough:503`, findings
  `generate_findings:786`, verification `verify_and_filter_findings:1047-1251`;
  concurrent orchestration `publisher.py:1845-1931`.
- Sticky summary: `publisher.render_summary_comment:639-785` (effort, scope,
  file table ≤40, Mermaid, findings table, pre-merge checks, linked issues,
  applied learnings, review history); upsert via PATCH `publish_review:1049-1102`.
- Inline comments: `_suggestion_fence:570-573`, `format_inline_comment:576-599`,
  posted as one GitHub Review `publish_review:926-987` (422 → single-line retry →
  sticky fallback).
- Incremental: `diff.fetch_incremental_diff:550-649` (ancestor-verified compare,
  full fallback on divergence), `run_structured_review:1527-1556`,
  fingerprint `datamodel.finding_fingerprint:343`.
- Large diffs: risk-tiered budgeted selection `diff.select_budgeted_files:696-818`,
  batch planning `batches.plan_batches:10-46`, bounded concurrency + checkpoints.
- Merge readiness: `merge/score.compute_readiness:105-467` (100 start, weighted
  penalties, hard-blocker cap 49, bands), signals `merge/signals.collect_signals:518-750`
  (own-check exclusion prevents loops), Check Run + checklist
  `merge/publisher.py:48-49,279,465,1262`.
- Memory: path/glob retrieval with dismissed-pattern reserve
  `memory/service.retrieve_for_diff:592`, dismissal learning `:936`, bootstrap
  `:1524`, merged-PR extraction `:1822`, org scope `:1884+`.
- Chat: `chat.handle_pr_mention:647` — remember/dismiss/resolve/review/readiness/
  describe+apply/tests/security/fix/autofix/ask; trust gate OWNER/MEMBER/COLLABORATOR.
- Autofix: `autofix/service.run_pr_fix:555` preview (verified, no mutation),
  stacked (branch+PR), push (head commit); fork fail-closed.
- Config: base-branch-only `.pragent.yaml/.yml` `review/config.py:33,727-838`
  (blob-SHA cached, 64 KB cap, malformed→defaults), merge precedence `:858-971`,
  triggers opened/reopened/synchronize/ready_for_review/labeled `main.py:223`.
- Tests: `test_review_engine.py`, `test_review_quality.py`, `test_review_diff.py`,
  `test_merge_readiness.py`, `test_memory*.py`, `test_chat.py`, `test_events.py`,
  `test_decision_flow.py`, `test_e2e_cloud_agent.py`, scanner/design/impeccable tests.

### Integrations & delivery
- GitHub App: JWT + per-repo installation tokens with PAT fallback
  `backend/github_app.py:117-131,208-250`; live health `:265-283,364-397`;
  webhook-URL repair `:287-307`; manifest creation desktop
  `src-tauri/src/github_app.rs:349-519` and web `web/worker/github-app.ts:133-378`.
- Webhooks: dual-secret timing-safe HMAC, fail-closed `backend/main.py:408-469`;
  full routing + delivery dedupe `backend/events.py:205+`; Cloudflare edge worker
  forwards 11 events, KV parking + cron sweep `cloudflare-worker/worker.js:262-315`.
- Actions Lite: pinned generator v8 with settings header, draft-skip, per-PR
  queueing, `.pr-agent/memory.md` bridge `src-tauri/src/autoreview.rs:109-321`;
  1-click repo setup modes `actions|backend|both` `src-tauri/src/main.rs:1832-2368`;
  OpenRabbit alternative `:713-735`.
- Durable delivery: Pi Durable crash-safe queue `durable/` (off unless
  `PI_DURABLE_URL`); Upstash Box cron `upstash-box/auto-review.py:137-205`;
  one-file Dokploy stack `deploy/docker-compose.yml:1-60`.
- Web dashboard: Clerk JWKS verification + allowlist `web/worker/auth.ts:81-118`,
  explicit route allowlist, token stays server-side `web/worker/index.ts:150,200`.

### Providers, security, ops (existing)
- OpenRouter free default + `openrouter/free` fallback: `.pr_agent.toml:3-4`,
  `backend/sandboxes/providers_review.py:29-30`, structured-pipeline retry
  `backend/review/pipeline.py:400-412`.
- Command Code and OpenCode Go providers (BYOK): `providers_review.py:54-81`
  (Go default `openai/kimi-k3`, `x-opencode-session` header `:190-193`).
- Secrets: Fernet-at-rest cloud settings `backend/runtime_settings.py:92-117`
  (refuses without key material), Windows DPAPI vault `src-tauri/src/vault.rs:1-33`.
- `.pragent.yaml` trust boundary: base branch only, `safe_repo/safe_git_ref`
  `backend/review/config.py:3-8,742-747`; sandbox input safety
  `backend/sandboxes/safety.py:12-48`; CORS secure-by-default `main.py:118-127`.
- CI: backend pytest + durable/web/frontend jobs `.github/workflows/ci.yml:16-82`;
  health/diagnostics `/health`, `/github-app/health`, `backend/doctor.py`.

### UX (existing)
- Desktop (12 tabs `src/App.tsx:75-176,469-482`): PR inbox with score ring and
  blocker checklists, finding triage with dismiss-teaches-memory, Memory CRUD +
  `.pr-agent/memory.md` sync, 5-step Cloud Setup wizard `src/pages/cloud-setup.tsx`,
  Auto-review deploy matrix, Agents incl. design/impeccable kinds, Runs, Autonomy,
  Quota, Providers, Integrations, Settings. Strong a11y (skip-link, aria-live).
- Web (8 routes `web/src/App.tsx:65-74`): Overview KPIs + `/analytics`
  (`backend/main.py:3217-3340`), Inbox with patch preview/copy and autofix modes,
  Memory with repo/org scope + recall simulator, Wiki, Repositories, Agents.
- Only explicit stub found repo-wide: Wiki semantic RAG chat
  "coming soon" `web/src/pages/wiki.tsx:1854` (shipped Q&A is local search).

## 3. Partial — finish the job

1. **Security/static tools are name-aliased and off by default.**
   Scanner runs only if `tools ∩ {security,secrets,static_scanner,gitleaks,semgrep}`
   (`publisher.py:1809-1814`); default `tools=[]` → off. `gitleaks/semgrep` names run
   the built-in regex scanner (`review/scanner.py:70-274`, 13 rules). No external
   tool execution, no SARIF. → Enable deterministic scanner by default; execute
   real gitleaks/semgrep where available; ingest SARIF.
2. **Pre-merge checks fail open.** LLM error/non-JSON → empty checks
   (`pipeline.py:1374-1383`); diff truncated at 18k; linked-issue partial states
   displayed but unscored. → Fail closed, score linked-issue outcomes.
3. **`.coderabbit.yaml` compatibility.** No ingestion; `extra="ignore"` silently
   drops unknown keys; only `reviews.{profile,path_filters,path_instructions,auto_review}`
   hoisted (`config.py:154-165`). → Parse `.coderabbit.yaml`, surface validation
   errors on the PR instead of silent ignore.
4. **Dedicated security/perf passes missing.** One LLM Pass B emits all categories;
   chat `security`/`tests` are Q&A text, not findings/committed tests
   (`chat.py:956-1012`). → Structured security & perf finding passes, deduped into Pass C.
5. **Walkthrough divergence risk.** Walkthrough uses a single truncated budget while
   findings may batch more (`publisher.py:1379,1847-1853`); summary/findings scope
   can differ; no assessment/questions section.
6. **Auto-labels & learnings automation gated off.** Labels need both
   `labels.enabled && auto_apply` (both default False, `config.py:102-106`);
   learnings stay `pending` unless `memory.auto_approve` (default False).
7. **No review verdict.** Always `event=COMMENT` (`publisher.py:938`); gating is
   only via Check Run. → Optional APPROVE/REQUEST_CHANGES.
8. **Web has no walkthrough/PR-detail page.** Backend returns it
   (`main.py:1008-1042`) and GitHub sticky renders it; web inbox stops at
   findings/readiness; desktop only snippets it in Cloud-setup verification
   (`src/pages/cloud-setup.tsx:1847-1870`). → `/inbox/:pr` route (summary, effort,
   file table, Mermaid, findings) — highest-value UX add.
9. **Config UIs are split three ways** (desktop Agents fullest, web Repositories
   subset `web/src/pages/repos.tsx:68-121`, web Agents) with schema fields
   (weights, base_branches, filters) not consistently editable.
10. **Desktop/Web split-brain.** Analytics/Wiki/org-memory/autofix-push web-only;
    Cloud-setup/Auto-review/Autonomy/Quota/Providers desktop-only. Design/Impeccable
    results viewable only on GitHub (`src/pages/runs.tsx:154-158`).
11. **Analytics shallow.** Snapshot counts + signal rate; no merge-time/cycle-time,
    trends, date ranges, per-author cuts, exports; desktop has none.
12. **GitHub App permission drift & personal-only.** Desktop manifest requests
    `contents/workflows/secrets: write` vs backend/web minimum `contents: read`
    (README stale); both manifests `public: false` → BYO-App, no hosted install.
    Repo-webhook mode subscribes to `pull_request` only
    (`src-tauri/src/main.rs:1861-1865`) so chat/readiness never fire there.
13. **Provider registry split.** Backend has `omniroute` (`providers_review.py:69-74`)
    that frontend/Rust/cloud-settings don't know (`src/lib/store.ts:416`,
    `runtime_settings.py:51-63`); model lists are tiny hardcoded snapshots
    (Go: only `kimi-k3`) with custom-string as the only escape hatch.
14. **Prompt injection.** Diff/title interpolated raw (`pipeline.py:538-545,869-875`)
    with no untrusted-data framing; defences are structural (JSON schema, Pass-C
    line anchoring, base-branch config). Autofix-push amplifies blast radius.
15. **Secrets/PII egress.** Scanner flags secret findings but nothing redacts the
    diff before it is sent to the external LLM (`pipeline.py:544,874`); no PII rules.
16. **CI/ops gaps.** No `cargo test` job (Rust vault/routing tests never run in CI),
    frontend job is typecheck+build only (`ci.yml:69-82`), no coverage gate, LLM
    tests fully mocked, no `/metrics`/tracing/alerting (OTel pinned, unwired:
    `pyproject.toml:10`), Redis in-memory fallback loses all state on restart.

## 4. Missing — roadmap (prioritized)

### P0 — table stakes for "full CodeRabbit clone"
1. **Multi-SCM: GitLab first, then Bitbucket/Azure DevOps.** Today GitHub-only
   (0 hits for `gitlab|bitbucket|azure`). Needs provider abstraction over diff/
   comment/check APIs in publisher, signals, events, and GitHub-App equivalents.
2. **Hosted SaaS mode:** public/shared GitHub App (marketplace install),
   self-serve org onboarding replacing Clerk-allowlist + Worker redeploy
   (`web/src/App.tsx:234-282`), per-org isolation replacing the single shared
   `BACKEND_API_TOKEN` (`web/worker/routes.ts:14-66`), RBAC/roles/invites,
   SSO/SAML/SCIM, audit log.
3. **Billing:** plans/seats/Stripe checkout + per-seat quotas. Nothing exists
   ("Quota" today is sandbox CPU-seconds).
4. **Notifications:** email/Slack/Teams digest + preferences (planned only:
   `docs/plans/2026-11-20-pr-agent-feature-parity.md:153,208`).
5. **Free-first LLM routing in product (§6)** incl. Opencode Zen
   `muse-ember-1.1-free` as a first-class provider.

### P1
6. Web PR-detail/walkthrough page; converge desktop/web parity; unified visual
   config editor over the full `.pragent.yaml` schema.
7. Chat commands `pause/resume/config`, `@coderabbitai` alias, first-class chat UI.
8. Ecosystem: Slack/Linear/Jira/Discord integrations; VS Code + JetBrains
   extensions; first-party CLI; public REST API/webhooks-out + SDK.
9. Desktop signing/notarization + auto-updater; macOS/Linux builds; GHES support.
10. Diff secret/PII redaction before LLM egress; untrusted-data prompt framing +
    injection regression corpus; real gitleaks/semgrep execution (see §3.1/3.4).

### P2
11. Deep analytics (merge/cycle time, trends, author/team cuts, digest/export,
    leaderboards), status page, docs/help site, i18n.

### Suggested phases
- **Phase 1 (harden what exists):** free-first routing (§6), scanner-on-by-default,
  fail-closed pre-merge checks, prompt-egress redaction + injection framing,
  `cargo test` + frontend unit tests + coverage gate in CI.
- **Phase 2 (core UX parity):** web `/inbox/:pr` walkthrough page, merge
  desktop/web config editors, `.coderabbit.yaml` compat with validation surface.
- **Phase 3 (depth):** real security/SAST tool execution + SARIF, dedicated
  security/perf passes, verdict events, one-click commit-all-suggestions.
- **Phase 4 (reach):** GitLab provider, Slack/Linear/Jira, IDE extensions, CLI.
- **Phase 5 (SaaS):** hosted App, tenancy/RBAC/billing/notifications, signed
  updater desktop releases.

### Known risks to fix along the way
- Shared-token tenancy: one leaked `BACKEND_API_TOKEN` = full admin over all
  repos/settings; encryption key derived from the same token
  (`runtime_settings.py:93`) so rotation orphans secrets.
- Dismissal over-suppression (token-overlap ≥0.6, `pipeline.py:985-987`) and
  fingerprint brittleness on title wording changes.
- Sticky-only fallback loses committable suggestions when full diff unavailable
  (`publisher.py:1975-1999`); silent sticky failure swallowed as `summary_error`.
- Duplicate reviews in `both` mode / stale webhook+workflow combos.
- `upstash-box/` and Rust Tauri code have no CI job; Box REST endpoints in
  `providers_box.py:105-108` are guessed against the real API.
- Orphaned `deploy-guardian.yml` references a root `wrangler.jsonc` that doesn't exist.

## 5. Free models — agent harness (DONE, verified 2026-12-11)

Global config `C:\Users\kevin\.config\opencode\opencode.json` (backup taken first:
`opencode.json.bak-before-free-models-<timestamp>`):

```jsonc
"agents": {
  "build":   { "model": "opencode/muse-ember-1.1-free#high" },
  "plan":    { "model": "opencode/muse-ember-1.1-free#high" },
  "general": { "model": "opencode/muse-ember-1.1-free#high" },
  "explore": { "model": "opencode/muse-ember-1.1-free" }
},
"model": "opencode/muse-ember-1.1-free",
"small_model": "opencode/big-pickle"
```

Why shaped this way (OpenCode V2 docs, https://opencode.ai/docs/models):
root `model` does not retain `#variant`, so `#high` lives on the agents;
free = `opencode`/`opencode-go` model with no input price, hidden only if
`OPENCODE_DISABLE_FREE_MODELS=1` (not set here). Available free `opencode/*`
models at verification: `big-pickle`, `deepseek-v4.1-flash-free`,
`flint-v1.1-free`, `hy4-flash-free`, `iceman-free`, `mimo-v2.6-flash-free`,
`muse-ember-1.1-free`, `nemotron-3.5-lightning-free`,
`nemotron-3.5-super-vl-free`, `seaglass-alpha-free`, `subq-savant-1.4-free`,
`tidepool-alpha-free`.

Verification run: JSON valid; `opencode run --model "opencode/muse-ember-1.1-free#high"`
→ `OK`; bare `opencode run "Reply with exactly: OK"` → `OK` on
`build · muse-ember-1.1-free` (new default picked up without restart).
Note: an already-running session keeps its selected model; new sessions use the above.

## 6. Free models — product code (plan, not yet implemented)

Current state: **no Zen support.** `muse-ember` has 0 hits in
`backend/ src/ src-tauri/ web/`; provider id `opencode` (and `opencode-go`) falls
back to OpenRouter (`providers_review.py:169-177`, `src/lib/store.ts:463-465`);
only exact `deepseek-v4.1-flash-free` routes to the console endpoint
(`providers_review.py:300-304`) with a 429 fallback to OpenRouter Gemma-free
(`pipeline.py:381-391`). Manually setting `LLM_PROVIDER=opencode_go,
LLM_MODEL=muse-ember-1.1-free` would hit the paid **Go** endpoint, not Zen, and
desktop CLI import rejects a plain `opencode` (Zen) key
(`src-tauri/src/oauth.rs:522-523,1563-1574`).

Target order: (1) Zen `muse-ember-1.1-free` → (2) other Zen/console free SKUs
(`-free`) → (3) OpenRouter `thinkingmachines/inkling-2-small:free` →
(4) `openrouter/free` → (5) `google/gemma-4-26b-a4b-it:free` →
(6) paid default only if explicitly enabled. Verify Zen base URL/auth against
Opencode docs before coding (it differs from Go).

| # | File | Change |
|---|---|---|
| 1 | `backend/sandboxes/providers_review.py` | Add `opencode` (Zen) provider (`default_model=muse-ember-1.1-free`, keys `OPENCODE_ZEN_API_KEY\|OPENCODE_API_KEY`); generalize exact-match free test to `is_free_model()` (`:free`/`-free`/allowlist); alias `opencode-go→opencode_go`, `zen→opencode` in `resolve_llm_provider:169-177`; per-provider `fallback_models`. |
| 2 | `backend/review/pipeline.py` | Replace ad-hoc 429 retries (`:381-412`) with one ordered free-first fallback chain in `call_llm`; paid final hop gated by `LLM_ALLOW_PAID_FALLBACK` (default off). |
| 3 | `backend/main.py` | Accept `opencode` in `_get_llm_provider/_get_llm_model:194-208`; surface provider in `/config/status` + `/health`; add Zen `/models` probe next to `_test_opencode_go:2367`. |
| 4 | `backend/runtime_settings.py` | Add `OPENCODE_ZEN_API_KEY`, `OMNIROUTE_API_KEY`, `CF_ACCESS_*` to `SECRET_KEYS:51-63`; allow a validated `LLM_FALLBACK_CHAIN` plain key. |
| 5 | `backend/.env.example`, `deploy/.env.example`, `README.md:389-418,668-672` | Document Zen key + free-first chain + `LLM_PROVIDER=opencode`. |
| 6 | `src/lib/store.ts` | `LlmProviderId:416` += `"opencode"`; `LLM_PROVIDERS:426-455` += Zen with `muse-ember-1.1-free` first; fix `toProviderId:463-465` aliases. |
| 7 | `src/lib/cloud.ts`, `session.ts`, `tauri.ts`, `oauth.ts`; `src-tauri/src/oauth.rs:508-544,1508-1528` | Zen key in cloud/session allowlists; import Zen CLI key separately from Go (distinct validation). |
| 8 | `src-tauri/src/main.rs:226,260-285,3626-3651`; `src-tauri/src/vault.rs:27-33` | Zen base/env in Rust routing + `opencode_zen_api_key` in vault allowlist; update tests. |
| 9 | `src/pages/{review,cloud-setup,integrations,settings,quota}.tsx`, `web/src/pages/settings.tsx` | Pick up Zen via `LLM_PROVIDERS`; fix Go-default copy (`cloud-setup.tsx:1111`); decide Box-path policy (`quota.tsx:56-68`). |
| 10 | `.pr_agent.toml`, `.github/workflows/pr-agent.yml`, `src/lib/autoreview.ts:23`, `src/lib/actions.ts:42-48`, `src-tauri/src/autoreview.rs:15` | Actions path only if LiteLLM/Zen endpoint+key verified; otherwise keep Actions on OpenRouter-free and document backend-only Zen. Do not blindly swap `CONFIG__MODEL`. |
| 11 | `upstash-box/{auto-review.py:47-50,provision.mjs,.env.example}` | Parameterize MODEL+endpoint, or explicitly scope Box cron to OpenRouter-free. |
| 12 | Tests: `backend/tests/test_llm_providers.py`, `test_runtime_settings.py`, `test_chat.py` | Zen routing/aliases, full chain order incl. paid-last gating, 429 at each hop, missing Zen key → OpenRouter-free (not error). |
