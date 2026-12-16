<img src="assets/icon.svg" width="64" height="64" alt="">

# Helios PR Guardian (`helios-PR-agent`)

Cloudflare Workers multi-repo AI PR review agent forked from [`antongulin/robin`](https://github.com/antongulin/robin) (MIT), pre-configured with deep project knowledge for **[`KB01111/helios`](https://github.com/KB01111/helios)** and extensible to any future repository via one-click GitHub App installation.

## Key Capabilities

- **100% Cloudflare Free Tier Runtime:** Workers + Workflows + D1 (SQLite) + Vectorize + Workers AI embeddings (`@cf/baai/bge-base-en-v1.5`) + AI Gateway. No containers, no paid databases, no credit card required.
- **OpenCode Go Primary -> OpenRouter Fallback:**
  - **Primary:** OpenCode Go `deepseek-v4.1-flash` (*DeepSeek V4.1 Flash 1017*) with `reasoning_effort: "high"`, persistent per-review `x-opencode-session` UUID, `reasoning_content` replay across tool turns, and an explicit 8k output cap. If reasoning still consumes the whole budget, the same provider is retried at `low` effort before any failover.
  - **Fallback:** OpenRouter `deepseek/deepseek-v4.1-flash-1017` (with `reasoning: { effort: "low", exclude: true }` and a 4k cap, routed through Cloudflare AI Gateway when configured) + optional `openrouter/free` tertiary fallback.
- **Deep `helios-xbox` Project Knowledge:**
  - Curated constitution covering WinUI 3, Win32 hooks (`AltTabHook`, `ShellHooks`), `XboxMode` / `Package.appxmanifest` / `CustomCapability.SCCD`, Win2D/Composition GPU lifecycle, SQLite WAL recovery, UWP Game Bar Widget, and `Install-Helios.ps1` rollback invariants.
  - Automatic incremental Vectorize RAG indexing on every push to `master`.
  - Virtual RepoFS tools (`read_file`, `grep`, `list_files`, `search_project_knowledge`, `search_microsoft_learn`) — investigates the codebase without executing untrusted PR code.
- **Helios Guardian Verification Pipeline:**
  - Path-based **Specialist Routing** (activates Win32, Xbox Manifest, GPU, Concurrency/SQLite, UWP, PowerShell, Security, or Rust lenses only when relevant files change).
  - **Adversarial Evidence Verifier** that fact-checks *every* finding (high, medium, low, suggestion) against the real files at the PR head, not just the diff, with the PR description as scope. Only findings it CONFIRMS are posted as verified; REFUTED and UNVERIFIABLE ones are dropped. Findings whose suggested fix is already the code in the file are dropped without a model call. See [Review accuracy](docs/REVIEW-ACCURACY.md).
  - Deterministic **`PASS` / `REVIEW` / `BLOCK` Merge Gate** emitted as a GitHub Check Run alongside inline comments. Only *verified* findings can `BLOCK`; output from the free fallback router is advisory and never blocks.
- **One-Click GitHub App & Auto-Updates:** Visit `/setup/github-app` on your live Worker to create your private GitHub App (`Helios PR Guardian`). Installing the App on any repo automatically registers it in D1 and indexes it into Vectorize; renaming a repo (`repository.renamed`) or pushing to its default branch updates the index automatically.
- **Multi-Repo Ready:** Pre-loaded with `KB01111/helios`; register future repos automatically by installing the GitHub App, via `POST /admin/repos`, `src/config/repos.ts`, or in-repo `.github/pr-agent.yml`.

## Documentation

- [PR Agent Comparison & Fork Rationale](docs/AGENT-COMPARISON.md)
- [Cloudflare & GitHub App Setup Guide](docs/SETUP.md)
- [Onboarding Future Repositories](docs/ADDING-REPOS.md)
- [Upstream Provenance (`antongulin/robin`)](UPSTREAM.md)

## Quick Commands

```powershell
npm install
npm run typecheck
npm test
npm run deploy:dry-run
```
