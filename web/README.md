# PR Agent web dashboard

Browser dashboard for the Cloud PR Agent, behind Clerk sign-in and hosted on
Cloudflare Workers (static assets + a small API Worker).

```
browser ──Clerk session JWT──▶ Worker /api/* ──BACKEND_API_TOKEN──▶ FastAPI backend
```

- **Worker (`worker/`)** verifies the Clerk session against Clerk's public JWKS
  (only the publishable key is needed, no Clerk secret key). It checks issuer,
  expiry and `azp` (origin), then an allowlist of Clerk user ids or org ids. With no
  allowlist, nobody gets in — unless `SELF_SERVE_ORGS=1` (hosted mode), where any
  user with an active Clerk org is authorized. The tenant is the Clerk org id
  (`default` for allowlisted personal accounts) and the role comes from the
  session claims: `viewer` is read-only, `member` can review/fix/edit memory,
  and settings, agents, GitHub App changes and approvals are `admin`-only —
  enforced in the Worker (`canAccess` in `worker/routes.ts`) before proxying.
  Roles match exactly (`org:admin`/`org:member`); unknown custom roles fail
  closed to `viewer`, while an org session with no role claim at all falls
  back to `member`. Tenant/role/user are forwarded as `X-PR-Agent-Tenant`,
  `X-PR-Agent-Role` and `X-PR-Agent-Dashboard-User` headers;
  the backend stamps and filters per tenant and keeps an audit log
  (`/tenancy/me|members|audit`). Allowed calls are proxied to an explicit list of backend
  routes (`worker/routes.ts`). The backend token is a Worker secret and never reaches the browser.
- **SPA (`src/`)**: Overview, **Repositories** (enable the agent on any repo the GitHub
  App can see, bulk-enable, install the App on more repos, view effective config and
  commit a starter `.pragent.yaml`), Agents (full editor), PR inbox (readiness,
  findings, run review), **PR detail** (`/pulls/{owner}/{repo}/{n}` — walkthrough,
  effort, file table, diagram, findings, screenshots, fixes), Runs (approve queued),
  Memory, **Team & access** (Clerk org management incl. SSO/SAML invites, members,
  audit log), Settings (model, secrets, external sandboxes — CodeSandbox/Vercel/Box,
  GitHub App incl. hosted shared-app install, webhook URL, connectivity tests).

## Deploy

```powershell
cd web
npm install
# 1. Point at the backend and share its API token
#    wrangler.jsonc → vars.BACKEND_URL = "https://<your-backend>"
npx wrangler secret put BACKEND_API_TOKEN     # same value as the backend's BACKEND_API_TOKEN
# 2. Deploy, open the URL, sign up. The page then shows your Clerk user id.
npm run deploy
# 3. Allowlist yourself: wrangler.jsonc → vars.ALLOWED_USER_IDS = "user_..." (or ALLOWED_ORG_IDS)
npm run deploy
#    Hosted multi-tenant instead: vars.SELF_SERVE_ORGS = "1" — any signed-in
#    user with a Clerk organization gets in as that tenant (role from their
#    org membership: admin/member/viewer). No allowlist redeploy per user.
```

The backend must have `BACKEND_API_TOKEN` set. The Worker calls it server-to-server,
so the backend's `ALLOWED_ORIGINS` does not need the dashboard origin.

Clerk app: **PR Agent Dashboard** (development instance). For production, create a
production instance in Clerk, then replace `CLERK_PUBLISHABLE_KEY` with the `pk_live_...` key.

## Develop

```powershell
cp .dev.vars.example .dev.vars   # BACKEND_URL=http://localhost:8000, token, your user id
npm run dev                      # Vite + the Worker together (Cloudflare Vite plugin)
npm test                         # Worker auth + route allowlist tests
npm run typecheck
```
