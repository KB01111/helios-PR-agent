import {
  ArrowSquareOut,
  CaretDown,
  CaretRight,
  Check,
  CheckCircle,
  CircleNotch,
  Key,
  ShieldCheck,
  Sparkle,
  WarningCircle,
  WebhooksLogo,
} from "@phosphor-icons/react";
import { useEffect, useRef, useState } from "react";
import { PageTitle } from "@/components/page";
import {
  Badge,
  Button,
  Card,
  CardHeader,
  CodeChip,
  ErrorBox,
  Field,
  Input,
  Select,
  Spinner,
  StatusPill,
  cn,
} from "@/components/ui";
import { getSelectedBackend, useApi, useQuery, type Api } from "@/lib/api";
import { navigate } from "@/lib/router";

const STATE_KEY = "pr-agent.app-manifest-state";
const CALLBACK = "/github-app/callback";

// Mirrors backend/github_app.py REQUIRED_PERMISSIONS / REQUIRED_EVENTS and src-tauri/src/github_app.rs.
const PERMISSIONS = { metadata: "read", contents: "read", pull_requests: "write", issues: "write", checks: "write", statuses: "write" };
const EVENTS = [
  "pull_request",
  "pull_request_review",
  "pull_request_review_comment",
  "pull_request_review_thread",
  "issue_comment",
  "check_suite",
  "check_run",
  "status",
  "push",
];

function randomId(bytes = 16): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(bytes)), (b) => b.toString(16).padStart(2, "0")).join("");
}

/** Posts the manifest to GitHub in a normal form submit (GitHub requires a browser POST). */
export function startManifest(opts: { name?: string; org?: string; webhookBase: string; public?: boolean }) {
  const state = randomId();
  try {
    sessionStorage.setItem(STATE_KEY, state);
  } catch {
    /* the callback will refuse without it, which is the safe failure */
  }
  const appName = (opts.name ?? "").trim() || `Helios PR Agent ${randomId(2)}`;
  const manifest = {
    name: appName.slice(0, 34),
    url: location.origin,
    hook_attributes: { url: `${opts.webhookBase}/webhooks/github`, active: true },
    redirect_url: `${location.origin}${CALLBACK}`,
    setup_url: `${location.origin}/repos?installed=1`,
    public: !!opts.public,
    default_permissions: PERMISSIONS,
    default_events: EVENTS,
  };
  const org = (opts.org ?? "").trim();
  const form = Object.assign(document.createElement("form"), {
    method: "post",
    action: `https://github.com/${org ? `organizations/${encodeURIComponent(org)}/` : ""}settings/apps/new?state=${state}`,
  });
  form.append(Object.assign(document.createElement("input"), { type: "hidden", name: "manifest", value: JSON.stringify(manifest) }));
  document.body.append(form);
  form.submit();
}

/** Instant one-click connect button usable from Repositories, Overview, or Settings. */
export function QuickConnectAppButton({
  webhookBase,
  size = "md",
  label = "Connect GitHub App",
}: {
  webhookBase: string | null;
  size?: "sm" | "md";
  label?: string;
}) {
  if (!webhookBase) return null;
  return (
    <Button size={size} onClick={() => startManifest({ webhookBase })}>
      <Sparkle /> {label}
    </Button>
  );
}

const SETUP_STEPS = [
  { icon: ShieldCheck, title: "Register on GitHub", detail: "Creates a private App with least-privilege PR & Check Run permissions." },
  { icon: Key, title: "Encrypt credentials", detail: "Exchanges the manifest code and stores the PEM key & webhook secret in Redis." },
  { icon: WebhooksLogo, title: "Select repositories", detail: "Verifies webhook delivery and lets you pick exactly which repos to enable." },
];

/** One-click App creation & auto-configuration card. Shown on Settings when the App is not set up yet. */
export function CreateAppCard({ webhookBase }: { webhookBase: string | null }) {
  const [name, setName] = useState(() => `Helios PR Agent ${randomId(2)}`);
  const [org, setOrg] = useState("");
  const [isPublic, setIsPublic] = useState(false);
  const [showCustom, setShowCustom] = useState(false);

  const webhookUrl = webhookBase ? `${webhookBase}/webhooks/github` : null;

  return (
    <Card className="overflow-hidden border-primary/30 bg-card lg:col-span-2">
      <CardHeader
        icon={<Sparkle className="text-primary-ink" />}
        badge={<Badge tone="accent">1-click manifest setup</Badge>}
        title="Connect & auto-configure GitHub App"
        description="Confirms on GitHub, stores encrypted credentials, wires webhooks, and creates your default reviewer — then you choose which repositories to enable."
      />
      <form
        className="grid gap-5 p-5"
        onSubmit={(e) => {
          e.preventDefault();
          if (webhookBase) startManifest({ name: name.trim(), org, webhookBase, public: isPublic });
        }}
      >
        <div className="grid gap-3 md:grid-cols-3">
          {SETUP_STEPS.map((step, i) => {
            const Icon = step.icon;
            return (
              <div key={step.title} className="rounded-lg border border-border/80 bg-surface-subtle/60 p-3.5">
                <div className="flex items-center gap-2">
                  <span className="flex size-6 shrink-0 items-center justify-center rounded-md border border-primary/25 bg-primary/10 font-mono text-xs font-semibold tabular-nums text-primary-ink">
                    {i + 1}
                  </span>
                  <Icon className="size-3.5 text-muted-foreground" />
                  <span className="text-xs font-semibold text-foreground">{step.title}</span>
                </div>
                <p className="mt-2 text-xs leading-relaxed text-muted-foreground">{step.detail}</p>
              </div>
            );
          })}
        </div>

        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" disabled={!webhookBase || !name.trim()}>
              <Sparkle /> Connect GitHub App automatically <ArrowSquareOut />
            </Button>
            <button
              type="button"
              onClick={() => setShowCustom((v) => !v)}
              className="inline-flex cursor-pointer items-center gap-1 rounded-md px-2 py-1 text-xs font-medium text-muted-foreground transition-colors hover:bg-surface-subtle hover:text-foreground"
            >
              {showCustom ? <CaretDown className="size-3.5" /> : <CaretRight className="size-3.5" />}
              Customize app name or organization
            </button>
          </div>

          <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            <span>Webhook target:</span>
            {webhookUrl ? (
              <CodeChip copyText={webhookUrl} icon={<WebhooksLogo />}>
                {webhookUrl}
              </CodeChip>
            ) : (
              <Badge tone="warning">No public HTTPS backend URL configured</Badge>
            )}
          </div>
        </div>

        {showCustom && (
          <div className="grid gap-3 rounded-lg border border-border/80 bg-surface-subtle/70 p-4 sm:grid-cols-2">
            <Field label="App name" hint="Must be unique across GitHub (max 34 characters).">
              <Input value={name} onChange={(e) => setName(e.target.value)} maxLength={34} required className="font-mono" />
            </Field>
            <Field label="Organization" hint="Leave empty to register under your personal GitHub account.">
              <Input value={org} onChange={(e) => setOrg(e.target.value)} placeholder="my-org" className="font-mono" />
            </Field>
            <Field
              label="App visibility"
              hint={
                isPublic
                  ? "Public apps can be installed by any GitHub user — use this for the hosted shared app."
                  : "Private apps can only be installed on your own account/organization."
              }
            >
              <Select value={isPublic ? "public" : "private"} onChange={(e) => setIsPublic(e.target.value === "public")}>
                <option value="private">Private — bring your own app (default)</option>
                <option value="public">Public — hosted shared app</option>
              </Select>
            </Field>
          </div>
        )}
      </form>
    </Card>
  );
}

// One exchange per page load: the code is single-use, and StrictMode/remounts must not spend it twice.
let inflight: ReturnType<typeof finish> | null = null;

async function finish(api: Api) {
  const p = new URLSearchParams(location.search);
  const code = p.get("code") ?? "";
  const state = p.get("state") ?? "";
  let expected: string | null = null;
  try {
    expected = sessionStorage.getItem(STATE_KEY);
    sessionStorage.removeItem(STATE_KEY);
  } catch {
    /* fall through to the refusal below */
  }
  if (!code || !expected || state !== expected) {
    throw new Error("This page must be opened by GitHub after you create the App from the dashboard. Start again from Repositories or Settings.");
  }
  return api.completeAppManifest(code);
}

/** GitHub redirects here with ?code&state; the Worker finishes the exchange and forwards straight to repository install. */
export default function GithubAppCallback() {
  const api = useApi();
  const q = useQuery(() => (inflight ??= finish(api)));
  const [autoRedirect, setAutoRedirect] = useState(true);
  const cleaned = useRef(false);

  useEffect(() => {
    if (!cleaned.current && (q.data || q.error)) {
      cleaned.current = true;
      history.replaceState(null, "", CALLBACK);
    }
  }, [q.data, q.error]);

  useEffect(() => {
    if (!q.data?.install_url || !autoRedirect) return;
    const timer = setTimeout(() => {
      window.location.assign(q.data!.install_url);
    }, 1400);
    return () => clearTimeout(timer);
  }, [q.data, autoRedirect]);

  const backend = getSelectedBackend() ?? "default";
  const phase: "loading" | "error" | "done" = q.loading && !q.data ? "loading" : q.error ? "error" : "done";

  const steps: { title: string; detail: string; state: "done" | "active" | "pending" | "error" }[] = [
    {
      title: "Verify manifest & store credentials",
      detail: "Validates CSRF state and saves the App PEM key and webhook secret.",
      state: phase === "loading" ? "active" : phase === "error" ? "error" : "done",
    },
    {
      title: "Configure webhook & default reviewer",
      detail: q.data?.agent_created
        ? "Webhook verified and “Default reviewer” agent created with static security scanning."
        : "Webhook endpoint verified on the active backend.",
      state: phase === "loading" ? "pending" : phase === "error" ? "pending" : "done",
    },
    {
      title: "Install on GitHub repositories",
      detail: "Grant access to specific repositories, then enable them from Repositories.",
      state: phase === "done" ? "active" : "pending",
    },
  ];

  return (
    <div className="mx-auto max-w-2xl">
      <PageTitle
        eyebrow="GitHub App onboarding"
        title="Connecting GitHub App"
        badge={
          phase === "loading" ? (
            <StatusPill tone="accent" pulse>
              Configuring
            </StatusPill>
          ) : phase === "error" ? (
            <StatusPill tone="danger">Action required</StatusPill>
          ) : (
            <StatusPill tone="success">Connected</StatusPill>
          )
        }
        description={
          <span>
            Configuring the <code className="text-xs">{backend}</code> backend automatically.
          </span>
        }
      />

      <Card className="overflow-hidden">
        <div className="border-b border-border/80 bg-surface-subtle/50 px-5 py-4">
          <ol className="grid gap-3 sm:grid-cols-3">
            {steps.map((s, idx) => (
              <li key={s.title} className="flex items-start gap-2.5">
                <span
                  className={cn(
                    "mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full border font-mono text-[11px] font-semibold tabular-nums",
                    s.state === "done" && "border-success/40 bg-success/15 text-success",
                    s.state === "active" && "border-primary/40 bg-primary/15 text-primary-ink",
                    s.state === "error" && "border-destructive/40 bg-destructive/15 text-destructive",
                    s.state === "pending" && "border-border bg-card text-muted-foreground",
                  )}
                >
                  {s.state === "done" ? (
                    <Check className="size-3" />
                  ) : s.state === "active" ? (
                    <CircleNotch className="size-3 animate-spin" />
                  ) : s.state === "error" ? (
                    <WarningCircle className="size-3" />
                  ) : (
                    idx + 1
                  )}
                </span>
                <div className="min-w-0">
                  <p className={cn("text-xs font-medium", s.state === "pending" ? "text-muted-foreground" : "text-foreground")}>{s.title}</p>
                  <p className="mt-0.5 text-[11px] leading-relaxed text-muted-foreground">{s.detail}</p>
                </div>
              </li>
            ))}
          </ol>
        </div>

        <div className="p-6">
          {q.loading && !q.data ? (
            <Spinner label="Saving encrypted App credentials & creating default reviewer…" />
          ) : q.error ? (
            <div className="grid gap-4">
              <ErrorBox error={q.error} />
              <div className="flex flex-wrap gap-2">
                <Button variant="outline" onClick={() => navigate("/settings")}>
                  Back to Settings
                </Button>
                <Button variant="ghost" onClick={() => navigate("/repos")}>
                  Go to Repositories
                </Button>
              </div>
            </div>
          ) : (
            q.data && (
              <div className="grid gap-5">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="flex items-start gap-2.5">
                    <CheckCircle className="mt-0.5 size-5 shrink-0 text-success" />
                    <div>
                      <div className="flex flex-wrap items-center gap-2">
                        <h2 className="text-base font-semibold tracking-tight text-foreground">{q.data.name} is connected</h2>
                        <CodeChip tone="accent">@{q.data.slug}</CodeChip>
                      </div>
                      <ul className="mt-2 space-y-1 text-xs text-muted-foreground">
                        <li className="flex items-center gap-1.5">
                          <Check className="size-3.5 text-success" /> App credentials & webhook secret stored securely on the backend
                        </li>
                        <li className="flex items-center gap-1.5">
                          <Check className="size-3.5 text-success" /> Webhook configured automatically
                        </li>
                        {q.data.agent_created && (
                          <li className="flex items-center gap-1.5">
                            <Check className="size-3.5 text-success" /> “Default reviewer” agent created with static security scanning
                          </li>
                        )}
                      </ul>
                    </div>
                  </div>
                </div>

                {autoRedirect ? (
                  <div className="flex items-center gap-2.5 rounded-lg border border-primary/25 bg-primary/8 px-4 py-3 text-sm text-foreground">
                    <CircleNotch className="size-4 shrink-0 animate-spin text-primary-ink" />
                    <span>Redirecting to GitHub so you can grant access to your repositories — then pick the ones to enable on the Repositories page…</span>
                  </div>
                ) : (
                  <p className="rounded-lg border border-border/80 bg-surface-subtle/60 px-4 py-3 text-sm text-muted-foreground">
                    Final step: install the App on your GitHub account or specific repositories, then enable the ones you want on the Repositories page.
                  </p>
                )}

                <div className="flex flex-wrap items-center gap-2">
                  <a href={q.data.install_url}>
                    <Button>
                      Install on repositories now <ArrowSquareOut />
                    </Button>
                  </a>
                  {autoRedirect && (
                    <Button variant="outline" onClick={() => setAutoRedirect(false)}>
                      Stay on this page
                    </Button>
                  )}
                  <Button variant="ghost" onClick={() => navigate("/repos")}>
                    Go to Repositories
                  </Button>
                </div>
              </div>
            )
          )}
        </div>
      </Card>
    </div>
  );
}
