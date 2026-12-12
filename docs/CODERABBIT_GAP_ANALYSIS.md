# CodeRabbit Clone — Gap Analysis

Date: 2026-12-11 · Branch: `t3/coderabbit-gap-analysis-free-models`
Method: 4 parallel audit subagents (backend review engine, integrations/platforms,
providers/models/security, UX/product) + local verification of the Opencode
free-model configuration. Evidence is code existence/wiring (`file:line`),
not runtime test results unless stated.

## TL;DR verdict

- **Core review engine on GitHub: ~80% CodeRabbit parity.** Multi-pass
  walkthrough + inline findings with committable ```` ```suggestion ```` blocks,
  incremental reviews, merge-readiness 0–100, repo learnings/memory,
  `@pr-agent` chat, and autofix are implemented and tested.
- **Product/platform: improving (~55%).** GitHub-only; hosted shared-App mode
  and Clerk-org multi-tenancy with RBAC/audit are implemented (BYO private App
  remains the default), no billing (BYO external sandboxes instead), no
  Slack/Linear/Jira, no GitLab/Bitbucket/Azure, no IDE extensions, split
  Desktop/Web parity remains.
- **Free-model routing in product code: partial.** OpenRouter free is the
  default; Opencode Zen (`opencode/muse-ember-1.1-free`) is **not** a product
  provider. The agent harness (this machine) is now configured free-first —
  see §5.

## 1) Scorecard

| Area | Status | One-line reason |
|---|---|---|
| Walkthrough + summary (sticky) | Complete (GitHub) | Pass A + `render_summary_comment`, upsert |
| Inline comments + suggestions | Complete | One GitHub Review, 422 fallback, fingerprint dedup |
| Incremental reviews | Complete | Ancestor-verified `compare`, partial-coverage fallback |
| Merge readiness 0–100 | Complete | Deterministic score, hard-blocker cap 49, Check Run |
| Learnings / repo memory | Complete | Repo+org memory, dismissal teaches, `.pr-agent/memory.md` sync |
| `@pr-agent` chat | Complete (backend) / Partial (UI) | Commands in `backend/chat.py`; no first-class chat UI |
| Autofix | Complete (backend) | preview/stacked/push modes, fork07 fail-closed |
| GitHub App + webhooks | Complete | Manifest (desktop+web), RS256 tokens, health, 11 events |
| Actions Lite (zero-host) | Complete | Pinned PR-Agent action, `/review` etc., memory bridge |
| Desktop (Tauri) | Complete, Windows-only | 12 tabs, DPAPI vault, daemon; unsigned, no updater |
| Web dashboard | Complete (core) / Partial (extras) | PR-detail/walkthrough page, Team & access, external-sandbox settings landed; Clerk allowlist or self-serve orgs |
| Design + Impeccable add-ons | Complete (beyond CodeRabbit) | Sticky + non-blocking check, screenshots; results on GitHub |
| Decider/daemon/autonomy | Complete (beyond CodeRabbit) | Calibrated policy pinned by `decider_cases.json` |
| LLM providers | Partial | OpenRouter-free default; Command Code + OpenCode Go BYOK; no Zen, no ordered fallback chain |
| Multi-SCM (GitLab/Bitbucket/Azure) | **Missing** | 0 implementation hits; GitHub REST only |
| Tenancy/billing/RBAC/SSO | Tenancy+RBAC implemented; billing not pursued | Clerk-org tenancy, exact role matching (admin/member/viewer), per-tenant audit log; SSO/SAML/SCIM via Clerk; shared `BACKEND_API_TOKEN` remains server-side only; no billing (external BYO sandboxes instead) |
| Notifications (email/Slack/…) | **Missing** | In-app badges only; digests are plan-doc only |
| IDE extensions / 1st-party CLI | **Missing** | Desktop shells out to upstream `pr-agent[github]==0.50.0` |
| Analytics/insights | Partial (web) / Missing (desktop) | Snapshot KPIs only; no merge-time, trends, per-author cuts |
| i18n / in-product docs | **Missing** | English-only; README + plan docs only |

## 2) Complete — evidence

### Backend review engine (`backend/review/`, `backend/merge/`, `backend/memory/`)
- Multi-pass A/B/C: `pipeline.py` `generate_walkthrough:503`,
  `generate_findings:786`, `verify_and_filter_findings:1047-1251`;
  orchestrated in `publisher.py:1845-1931`.
- Walkthrough schema (summary, effort 1–5, file table ≤40, Mermaid) +
  sticky upsert: `publisher.render_summary_comment:639-785`,
  `publish_review:1049-1102`.
- Inline findings as a single GitHub Review (`event=COMMENT`, commit-pinned),
  suggestion fences, multiline→single-line 422 retry:
  `publisher.py:926-996`, `_suggestion_fence:570`.
- Incremental: `diff.py:fetch_incremental_diff:550-649` (ancestor/merge-base
  verified, diverged/empty → full), `publisher.py:1527-1556,2136-2143`.
- Large diffs: risk-tiered budgeted selection `diff.py:696-818`, bounded
  batches `batches.py:plan_batches:10-46`, checkpoint resume.
- Pre-merge checks + linked issues: `pipeline.py:1279-1431`,
  `publisher.py:1276`, scored in `merge/score.py:275-305`.
- Merge readiness: `merge/score.py:compute_readiness:105-467`
  (hard-blocker cap 49; bands ready ≥85 / nits 70–84 / needs-work 50–69 /
  blocked <50), signals `merge/signals.py:518-750`, Check Run + sticky
  checklist `merge/publisher.py`.
- Learnings: `memory/service.py:retrieve_for_diff:592`,
  `record_finding_dismissal:936`, `bootstrap_repo:1524`,
  `extract_learnings_from_merged_pr:1822`; injected into Pass B.
- Chat: `chat.py:parse_agent_command:183`, `handle_pr_mention:647`
  (remember/dismiss/resolve/review/readiness/describe/tests/security/fix/ask/help),
  owner/member/collaborator gating, bot/loop guards.
- Autofix: `autofix/service.py:run_pr_fix:555` (preview = no mutation,
  stacked = branch+PR, push = commit to head; fork fail-closed `:685-696`).
- Config: `.pragent.yaml/.yml` loaded **base-branch only**, blob-SHA cached
  (`review/config.py:727-838`); profile/path_filters/path_instructions/
  auto_review/merge_gate/tools/labels (`:134-150`).
- Nitpick control: fingerprints `datamodel.py:343`, profile thresholds +
  nit caps + dedup + dismissed-pattern suppression (`pipeline.py:54-58,933-1251`).
- Triggers: opened/reopened/synchronize/ready_for_review/labeled, draft gate,
  SHA debounce (`main.py:223,1642-1747`).

### Integrations & delivery
- GitHub App: RS256 JWT + cached installation tokens (`github_app.py:117-250`),
  health check (`:265-397`, `main.py:2409-2437`), webhook repair,
  installation lifecycle sync (`events.py:345-380`).
- Manifest creation desktop (`src-tauri/src/github_app.rs:349-519`) and web
  Worker (`web/worker/github-app.ts:133-378`).
- Webhooks: dual-secret timing-safe HMAC, fail-closed (`main.py:408-469`);
  11 events via Cloudflare edge worker with KV retry/cron
  (`cloudflare-worker/worker.js:262-315`).
- Actions Lite generator v8, pinned action, first-line JSON settings,
  `${{` injection rejection, per-PR queue, memory bridge
  (`src-tauri/src/autoreview.rs:169-321`); 1-click setup modes
  actions/backend/both (`src-tauri/src/main.rs:1832-2368`).
- Web dashboard: Clerk JWKS + allowlist, backend token server-side, explicit
  route allowlist (`web/worker/auth.ts:81-118`, `routes.ts`, `index.ts`).
- Durable Pi worker (crash-safe delivery, opt-in), Upstash Box cron,
  one-file Dokploy compose (`deploy/docker-compose.yml`).

### Security baseline (already good)
- Fernet-at-rest cloud secrets, never returned (`runtime_settings.py:92-326`);
  Windows DPAPI desktop vault (`src-tauri/src/vault.rs`).
- `.pragent.yaml` trust boundary = base branch only (`review/config.py:3-8`).
- Chat authz = OWNER/MEMBER/COLLABORATOR humans (`chat.py:70`).
- CORS secure-by-default; sandbox input quoting (`sandboxes/safety.py`).
- CI gate: backend pytest (20 test files), durable, web, frontend
  typecheck+build (`.github/workflows/ci.yml:16-82`).

### Differentiators beyond CodeRabbit (complete + tested)
Design-review add-on (`backend/design/`), Impeccable scan (`backend/impeccable/`),
calibrated decider/daemon (`backend/sandboxes/decider.py`,
`src-tauri/src/daemon.rs`) — gaps are results presentation + web parity, not core.

## 3) Partial — what's missing on top

| Surface | Gap |
|---|---|
| Security/static scan | Opt-in only (`publisher.py:1809-1814`, default `tools=[]`); `gitleaks/semgrep` names silently run the built-in 13-rule regex scanner (`review/scanner.py`); no SARIF/external tools |
| Quality/security/perf passes | Single LLM Pass B prompt; chat `security`/`tests` are Q&A text, not structured findings/committed tests |
| Pre-merge checks | Fail **open**: LLM error → empty checks (`pipeline.py:1374-1383`); linked-issue partial/no displayed, unscored |
| Walkthrough in-product | GitHub-complete; web has **no** walkthrough rendering, desktop only snippets it in Cloud-setup (`src/pages/cloud-setup.tsx:1847-1870`) |
| Review verdict | Always `event=COMMENT`; gating via Check Run only, never APPROVE/REQUEST_CHANGES |
| Auto-labels / learnings | Double-flag gated (`labels.enabled && auto_apply`, both default False); learnings stay `pending` unless `auto_approve` |
| `.coderabbit.yaml` compat | No ingestion; `extra="ignore"` silently drops unknown keys; only hoists `reviews.*` subset |
| Analytics | `/analytics` (`main.py:3217-3340`) = snapshot counts; no merge/cycle time, trends, date range, per-author, export; desktop = none |
| Config editors | Three disjoint editors (desktop Agents, web Repos dialog, web Agents); weights/base_branches/path_filters inconsistently editable |
| Onboarding (web) | Allowlist dead-end requires copying user-id + redeploying Worker (`web/src/App.tsx:258-282`) |
| LLM provider registry | Backend 4 providers (incl. `omniroute`) vs frontend/Rust 3; hardcoded tiny model lists, no live `/models` discovery; alias keys not storable via cloud settings |
| Zen/free routing | Only exact `deepseek-v4.1-flash-free` string routes to console (`providers_review.py:300-304`); 429 → OpenRouter Gemma-free (`pipeline.py:381-391`); no shared fallback chain (legacy/chat/wiki/autofix have their own copies) |
| Repo-webhook mode | Subscribes to `pull_request` only (`src-tauri/src/main.rs:1861-1865`) — chat/readiness events never fire without the App |
| GitHub App shape | Personal-only (`public:false`); desktop manifest requests broader `contents/workflows/secrets: write` than backend/web minimum — align to least privilege; README stale on this (`README.md:435-439`) |
| Desktop distribution | Unsigned (SmartScreen), no updater, Windows-centric, no macOS/Linux evidence |

## 4) Missing (prioritized roadmap)

### P0 — CodeRabbit table stakes
1. **Hosted/shared GitHub App** — implemented as an option: `HOSTED_GITHUB_APP_SLUG`
   mode with a public manifest choice in the web flow and install-via-shared-slug
   in Settings. The default flow remains a private per-deployment BYO App; a
   Marketplace listing is still outstanding.
2. **Multi-tenancy** — implemented with limits: Clerk-org tenancy + exact-match
   RBAC (viewer/member/admin) enforced at the Worker and backend, tenant-scoped
   agents/runs/analytics, deny-by-default repo access, audit log, self-serve
   orgs (`SELF_SERVE_ORGS=1`, off by default). SSO/SAML/SCIM come from Clerk;
   the shared server-side `BACKEND_API_TOKEN` remains. Repo ownership still
   derives from tenant agents' explicit `target_repos` (validated against
   server-side App installations) — a full tenant↔installation claim flow is
   still future work.
3. **Billing** — deliberately not pursued; external sandbox providers are BYO
   via Settings (CodeSandbox/Vercel/Box).
4. **Web PR-detail / walkthrough page** — implemented (`/pulls/{owner}/{repo}/{n}`:
   summary, effort, file table, diagram, readiness, findings, fixes, design
   screenshots). Remaining gaps: chat UI, screenshot lightbox niceties.
5. **Self-serve web onboarding** — remove allowlist+redeploy dead-end;
   org creation → install → pick repos → first review.

### P1 — parity depth
6. **Multi-SCM**: GitLab first (MR webhooks, inline discussions, MR notes),
   then Bitbucket/Azure. Today: `api.github.com` hardcoded everywhere; no GHES base-URL configurability.
7. **Scanner on by default + real tools**: gitleaks/semgrep/SARIF, linter autofix executors; dedicated security/perf finding passes.
8. **Fail-closed pre-merge checks** + score linked-issue outcomes.
9. **`.coderabbit.yaml` compatibility + strict validation** surfaced on the PR
   (typos today silently ignored); `knowledge_base`, `reviews.tools.*`, `chat.auto_reply`.
10. **Notifications**: email/Slack/Teams digests + preference center; in-product notification center.
11. **Chat parity**: `pause/resume/config` commands, `@coderabbitai` alias,
   commit-all-suggestions; first-class chat UI in web/desktop.
12. **Desktop/Web parity merge**: analytics/wiki/autofix-push (web-only) vs
    Cloud-setup/Auto-review/Autonomy/Quota/Providers (desktop-only).
13. **Analytics depth**: merge/cycle time, trends + date ranges, per-author/reviewer cuts, export/digests.

### P2 — ecosystem & ops maturity
14. Slack/Linear/Jira/Discord/Teams integrations; VS Code + JetBrains extensions; first-party CLI.
15. Public REST API/SDK + outgoing webhooks; usage analytics export.
16. **Prompt-injection defense-in-depth**: untrusted-data framing in every
    prompt (today diff is interpolated raw, `pipeline.py:538-545,869-875`);
    injection regression corpus. **Diff redaction before LLM egress** —
    scanner flags secrets as findings but the full diff (incl. secrets) is
    sent to the external LLM verbatim; add PII rules + redaction.
17. **CI completeness**: `cargo test` job (Rust tests exist but never run),
    frontend unit tests (`tests/oauth.test.cjs`), cloudflare-worker +
    upstash-box jobs, coverage gate, live-provider contract tests.
18. **Observability**: wire the pinned OTel API (no SDK/exporter today),
    `/metrics`, error tracking/alerting; Redis HA (single 512 MB compose Redis = SPOF).
19. Fix stale paths: repo's own `.github/workflows/pr-agent.yml` vs generator
    drift; orphaned `deploy-guardian.yml` (missing root `wrangler.jsonc`);
    align App permission minimums across desktop/web/backend.

### Known risks/bugs found
- Scanner off by default misses deterministic secret findings.
- Sticky-only fallback loses committable suggestions (cannot commit from GitHub UI).
- Dismissal token-overlap ≥0.6 can over-suppress distinct findings sharing vocabulary.
- Fingerprint brittleness (title/code-span wording changes re-post as new).
- Silent sticky failure: inline posts but sticky upsert raises → swallowed, walkthrough lost.
- `both` mode (Actions + backend) can double-post reviews; mitigated by warnings, not dedupe.
- Box REST endpoints in `providers_box.py` are guessed/probed — likely broken vs real Upstash Box API.
- Encryption key defaults to deriving from auth token (rotation orphans stored secrets); no KMS/rotation path.

## 5) Free models — done (harness) + next (product)

### 5a. Done: this machine's Opencode config (free-first, Ember 1.1 Free High)
File: `C:\Users\kevin\.config\opencode\opencode.json`
(backup: `opencode.json.bak-before-free-models-<timestamp>` created first).

```jsonc
"model": "opencode/muse-ember-1.1-free",
"small_model": "opencode/big-pickle",          // free; title/compaction/summary
"agents": {
  "build":   { "model": "opencode/muse-ember-1.1-free#high" },
  "plan":    { "model": "opencode/muse-ember-1.1-free#high" },
  "general": { "model": "opencode/muse-ember-1.1-free#high" },
  "explore": { "model": "opencode/muse-ember-1.1-free" }
}
```

Why agent-level `#high`: per <https://opencode.ai/docs/models>, the root
`model` does not retain a `#variant`; variants (`#high`) apply to session/
agent/command selections. Verified: `opencode/muse-ember-1.1-free#high`
resolves and replies; a bare `opencode run` (new default) reports
`build · muse-ember-1.1-free`; JSON validates. `OPENCODE_DISABLE_FREE_MODELS`
is unset, so the 12 free `opencode/*` models remain enabled:
`big-pickle`, `deepseek-v4.1-flash-free`, `flint-v1.1-free`, `hy4-flash-free`,
`iceman-free`, `mimo-v2.6-flash-free`, `muse-ember-1.1-free`,
`nemotron-3.5-lightning-free`, `nemotron-3.5-super-vl-free`,
`seaglass-alpha-free`, `subq-savant-1.4-free`, `tidepool-alpha-free`.
Existing sessions keep their selected model; new sessions pick this up
(config reloads live, no restart needed).

Note on prior instruction conflict: project `CLAUDE.md` said launch subagents
with Haiku; user instruction now overrides — free Opencode models first.
Explore stays on the free default variant (faster searches); build/plan/general are `#high`.

### 5b. Next: product-code free-first routing (not yet implemented)
Verified gap: `muse-ember` has **zero hits** in `backend/ src/ src-tauri/ web/
.pr_agent.toml` (product). `opencode`/`opencode-go` ids fall back to OpenRouter
(`providers_review.py:169-177`, `src/lib/store.ts:463-465`). Target chain:

1. `opencode` Zen `muse-ember-1.1-free` (new provider; verify Zen base URL/auth first)
2. Zen/console free SKUs (`deepseek-v4.1-flash-free`, generic `-free`/`:free`)
3. OpenRouter `thinkingmachines/inkling-2-small:free` (current default)
4. `openrouter/free`
5. `google/gemma-4-26b-a4b-it:free`
6. Paid provider default — only if `LLM_ALLOW_PAID_FALLBACK` explicitly enabled

Exact files (from providers audit): `backend/sandboxes/providers_review.py`
(Zen entry, aliases, `is_free_model()`, per-provider `fallback_models`),
`backend/review/pipeline.py` (one ordered chain in `call_llm`, free payload
shaping keyed on `is_free_model`), `backend/main.py` (accept `opencode`,
surface provider in status/health), `backend/runtime_settings.py`
(`OPENCODE_ZEN_API_KEY`, omniroute/CF keys, `LLM_FALLBACK_CHAIN` in plain keys),
`src/lib/store.ts` + `cloud.ts`/`session.ts`/`tauri.ts`/`oauth.ts`,
`src-tauri/src/main.rs` + `vault.rs` (`ALLOWED_KEYS += opencode_zen_api_key`),
`.env.example` files + README env table, selectors in
`src/pages/{review,cloud-setup,integrations,settings,quota}.tsx` +
`web/src/pages/settings.tsx`, tests in `backend/tests/test_llm_providers.py` /
`test_runtime_settings.py` / `test_chat.py`. Actions-Lite/Box paths are
OpenRouter-locked today — parameterize or explicitly scope them; do not blindly
swap `CONFIG__MODEL` in `.pr_agent.toml` without LiteLLM Zen endpoint config.

## 6) Suggested sequencing

1. **Harden what exists** (days): scanner default-on, prompt-injection framing
   + diff redaction, fail-closed pre-merge, CI cargo/frontend tests, permission alignment.
2. **Free-first product routing** (§5b) behind `LLM_FALLBACK_CHAIN` (days).
3. **Web PR-detail/walkthrough + results galleries** (1–2 weeks) — closes the core CodeRabbit view gap.
4. **`.coderabbit.yaml` compat + dedicated security/perf passes** (1–2 weeks).
5. **GitLab SCM** (weeks) — largest parity block; needs a provider abstraction over publisher/signals/chat.
6. **SaaS platform** (weeks–months): hosted App, tenancy/RBAC/billing/SSO, notifications, self-serve onboarding.
