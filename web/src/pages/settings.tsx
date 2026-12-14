import {
  ArrowSquareOut,
  CheckCircle,
  Cpu,
  Database,
  HardDrives,
  Key,
  Lock,
  MagicWand,
  PlugsConnected,
  ShieldCheck,
  Sparkle,
  Warning,
  WebhooksLogo,
} from "@phosphor-icons/react";
import { useEffect, useRef, useState } from "react";
import { PageTitle } from "@/components/page";
import {
  Badge,
  Button,
  buttonClasses,
  CodeChip,
  ErrorBox,
  Field,
  Input,
  PageSkeleton,
  SectionCard,
  Select,
  Spinner,
  StatusPill,
  Textarea,
  cn,
  useAction,
} from "@/components/ui";
import { activeBackendUrl, useApi, useQuery } from "@/lib/api";
import { VisualVerificationPolicyCard } from "@/components/visual-policy-card";
import { CreateAppCard } from "./github-app";

const PROVIDERS = [
  {
    id: "openrouter",
    label: "OpenRouter",
    key: "OPENROUTER_API_KEY",
    presets: [
      { id: "meta/muse-ember-1.1:free", label: "Muse Ember 1.1 Free (default)" },
      { id: "thinkingmachines/inkling-2-small:free", label: "Inkling 2 Small (free fallback)" },
      { id: "anthropic/claude-sonnet-4", label: "Claude Sonnet 4" },
      { id: "openai/gpt-4.1-mini", label: "GPT-4.1 Mini" },
    ],
  },
  {
    id: "commandcode",
    label: "Command Code",
    key: "COMMANDCODE_API_KEY",
    presets: [{ id: "openai/deepseek/deepseek-v4-flash", label: "DeepSeek v4 Flash (default)" }],
  },
  {
    id: "opencode_go",
    label: "OpenCode Go",
    key: "OPENCODE_GO_API_KEY",
    presets: [{ id: "openai/kimi-k3", label: "Kimi K3 (default)" }],
  },
  {
    id: "opencode_zen",
    label: "OpenCode Zen",
    key: "OPENCODE_ZEN_API_KEY",
    presets: [
      { id: "muse-ember-1.1-free", label: "Muse Ember 1.1 Free (default)" },
      { id: "deepseek-v4.1-flash-free", label: "DeepSeek V4.1 Flash Free" },
      { id: "mimo-v2.6-flash-free", label: "MiMo V2.6 Flash Free" },
    ],
  },
];

const EMBER_MODEL = "muse-ember-1.1-free";

const SECRET_LABELS: Record<string, string> = {
  OPENROUTER_API_KEY: "OpenRouter API key",
  COMMANDCODE_API_KEY: "Command Code API key",
  OPENCODE_GO_API_KEY: "OpenCode Go API key",
  OPENCODE_ZEN_API_KEY: "OpenCode Zen API key",
  GITHUB_TOKEN: "GitHub personal access token (fallback)",
  GITHUB_WEBHOOK_SECRET: "Repository webhook secret",
  GITHUB_APP_PRIVATE_KEY: "GitHub App private key (PEM)",
  GITHUB_APP_WEBHOOK_SECRET: "GitHub App webhook secret",
  UPSTASH_BOX_API_KEY: "Upstash Box API key",
  VERCEL_TOKEN: "Vercel token",
  CODESANDBOX_API_TOKEN: "CodeSandbox API token",
};

const TESTS: { id: string; label: string; group: string }[] = [
  { id: "github", label: "GitHub API", group: "SCM" },
  { id: "redis", label: "Redis store", group: "Storage" },
  { id: "openrouter", label: "OpenRouter", group: "LLM" },
  { id: "commandcode", label: "Command Code", group: "LLM" },
  { id: "opencode_go", label: "OpenCode Go", group: "LLM" },
  { id: "opencode_zen", label: "OpenCode Zen", group: "LLM" },
  { id: "vercel", label: "Vercel Sandbox", group: "Runtime" },
  { id: "upstash_box", label: "Upstash Box", group: "Runtime" },
  { id: "codesandbox", label: "CodeSandbox", group: "Runtime" },
];

export default function SettingsPage() {
  const api = useApi();
  const q = useQuery(() => api.settings());
  const app = useQuery(() => api.appHealth());
  const me = useQuery(() => api.me());
  const { busy, run } = useAction();

  const [provider, setProvider] = useState("openrouter");
  const [model, setModel] = useState("");
  const [appId, setAppId] = useState("");
  const [appSlug, setAppSlug] = useState("");
  const [vercelTeamDraft, setVercelTeamDraft] = useState<string | null>(null);
  const [vercelProjectDraft, setVercelProjectDraft] = useState<string | null>(null);
  const vercelTeam = vercelTeamDraft ?? q.data?.values.VERCEL_TEAM_ID ?? "";
  const vercelProject = vercelProjectDraft ?? q.data?.values.VERCEL_PROJECT_ID ?? "";
  const [csTeamDraft, setCsTeamDraft] = useState<string | null>(null);
  const [csBaseDraft, setCsBaseDraft] = useState<string | null>(null);
  const csTeam = csTeamDraft ?? q.data?.values.CODESANDBOX_TEAM_ID ?? "";
  const csBase = csBaseDraft ?? q.data?.values.CODESANDBOX_API_BASE ?? "";
  const [sandboxProviderDraft, setSandboxProviderDraft] = useState<string | null>(null);
  const sandboxProvider = sandboxProviderDraft ?? q.data?.values.SANDBOX_DEFAULT_PROVIDER ?? "auto";
  const [secret, setSecret] = useState({ key: "OPENROUTER_API_KEY", value: "" });
  const [zenKey, setZenKey] = useState("");
  const [hookBase, setHookBase] = useState("");
  const [tests, setTests] = useState<Record<string, { ok?: boolean; detail?: string }>>({});
  const secretInputRef = useRef<HTMLInputElement | HTMLTextAreaElement>(null);

  useEffect(() => {
    if (!q.data) return;
    const v = q.data.values;
    setProvider(v.LLM_PROVIDER || "openrouter");
    setModel(v.LLM_MODEL || "");
    setAppId(v.GITHUB_APP_ID || "");
    setAppSlug(v.GITHUB_APP_SLUG || "");
  }, [q.data]);

  const backendUrl = activeBackendUrl(me.data);
  const webhookBase = me.data?.webhookBase ?? backendUrl;

  const focusSecret = (key: string) => {
    setSecret({ key, value: "" });
    setTimeout(() => secretInputRef.current?.focus(), 0);
  };

  const save = async (values: Record<string, string | null>, msg: string) => {
    const out = await run("save", () => api.saveSettings(values), msg);
    if (out) q.setData(out);
    return !!out;
  };

  const testOne = async (p: string) => {
    const out = await run(`test:${p}`, () => api.testProvider(p));
    if (out) {
      setTests((t) => ({
        ...t,
        [p]: { ok: !!out.ok, detail: String(out.details ?? out.detail ?? out.error ?? out.message ?? (out.ok ? "ok" : "failed")) },
      }));
    }
  };

  // One click: store the key (if one was typed), switch provider + model, then verify live.
  const activateEmber = async () => {
    const values: Record<string, string | null> = { LLM_PROVIDER: "opencode_zen", LLM_MODEL: EMBER_MODEL };
    if (zenKey.trim()) values.OPENCODE_ZEN_API_KEY = zenKey.trim();
    const out = await run("ember", () => api.saveSettings(values), "Muse Ember 1.1 Free is now the review model");
    if (!out) return;
    q.setData(out);
    setZenKey("");
    setProvider("opencode_zen");
    setModel(EMBER_MODEL);
    await testOne("opencode_zen");
  };

  const testAll = async () => {
    await run("test:all", async () => {
      const results = await Promise.allSettled(TESTS.map(async ({ id }) => ({ id, out: await api.testProvider(id) })));
      const next: Record<string, { ok?: boolean; detail?: string }> = {};
      for (const r of results) {
        if (r.status === "fulfilled") {
          const { id, out } = r.value;
          next[id] = { ok: !!out.ok, detail: String(out.details ?? out.detail ?? out.error ?? out.message ?? (out.ok ? "ok" : "failed")) };
        }
      }
      setTests((prev) => ({ ...prev, ...next }));
      return true;
    }, "Connectivity checks finished");
  };

  if (q.loading && !q.data) return <PageSkeleton cards={2} />;
  if (q.error) return <ErrorBox error={q.error} onRetry={q.reload} />;
  const s = q.data!;
  const providerMeta = PROVIDERS.find((p) => p.id === provider) ?? PROVIDERS[0];
  const providerKeySet = !!s.secrets[providerMeta.key]?.set;
  const secretEntries = Object.entries(s.secrets);
  const secretsConfiguredCount = secretEntries.filter(([, v]) => v.set).length;
  const zenKeySet = !!s.secrets.OPENCODE_ZEN_API_KEY?.set;
  const emberActive = s.values.LLM_PROVIDER === "opencode_zen" && s.values.LLM_MODEL === EMBER_MODEL;
  const emberTest = tests.opencode_zen;
  const testedValues = Object.values(tests);
  const passedTests = testedValues.filter((t) => t.ok).length;

  return (
    <div className="grid gap-5">
      <PageTitle
        eyebrow="Platform"
        title="Settings"
        badge={
          s.persistent ? (
            <StatusPill tone="success" icon={<Lock />}>
              {s.encryption ? "Encrypted in Redis" : "Redis-backed"}
            </StatusPill>
          ) : (
            <StatusPill tone="warning">Ephemeral memory</StatusPill>
          )
        }
        description="Encrypted cloud configuration applied immediately on the active backend without a redeploy."
        meta={
          <>
            <CodeChip icon={<Cpu />} tone="info">
              {providerMeta.label}: {model.trim() || providerMeta.presets[0]?.id || "default"}
            </CodeChip>
            {backendUrl && (
              <CodeChip icon={<HardDrives />} copyText={backendUrl}>
                {backendUrl}
              </CodeChip>
            )}
          </>
        }
      />

      {!s.persistent && (
        <div className="flex items-start gap-2.5 rounded-xl border border-warning/35 bg-warning/10 px-4 py-3 text-sm text-warning">
          <Warning className="mt-0.5 size-4 shrink-0" />
          <span>The backend has no Redis store, so settings saved here will be lost on restart. Connect Redis on the backend first.</span>
        </div>
      )}

      {s.errors.length > 0 && (
        <div className="grid gap-2">
          {s.errors.map((e) => (
            <ErrorBox key={e} error={e} />
          ))}
        </div>
      )}

      {/* Quick setup: OpenCode Zen - Muse Ember 1.1 Free */}
      <SectionCard
        icon={<Sparkle />}
        title="Quick setup · Muse Ember 1.1 Free"
        description="Meta's free reasoning model via OpenCode Zen (1M context, free for a limited time). Paste your key once and switch over in one click."
        badge={
          emberActive ? (
            <StatusPill tone="success">Active review model</StatusPill>
          ) : (
            <StatusPill tone="neutral">Not active</StatusPill>
          )
        }
      >
        <form
          className="grid gap-4"
          onSubmit={(e) => {
            e.preventDefault();
            void activateEmber();
          }}
        >
          <ol className="grid gap-3 text-sm text-muted-foreground sm:grid-cols-3">
            <li className="flex gap-2.5">
              <span className="mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full bg-primary/12 text-[11px] font-semibold text-primary-ink">1</span>
              <span>
                Create a free key at{" "}
                <a className="font-medium text-primary-ink underline-offset-2 hover:underline" href="https://opencode.ai/auth" target="_blank" rel="noreferrer">
                  opencode.ai/auth <ArrowSquareOut className="inline size-3" />
                </a>
                . Your existing OpenCode key works too.
              </span>
            </li>
            <li className="flex gap-2.5">
              <span className="mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full bg-primary/12 text-[11px] font-semibold text-primary-ink">2</span>
              <span>Paste it below. It is stored encrypted and never shown again.</span>
            </li>
            <li className="flex gap-2.5">
              <span className="mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full bg-primary/12 text-[11px] font-semibold text-primary-ink">3</span>
              <span>Press <strong className="font-semibold text-foreground">Activate &amp; test</strong>. We switch the model and run a live check.</span>
            </li>
          </ol>

          <div className="grid gap-3 sm:grid-cols-[1fr_auto] sm:items-end">
            <Field
              label="OpenCode API key"
              hint={zenKeySet ? "A key is already saved. Leave blank to keep it, or paste a new one to replace it." : "Required once. Starts with oc_… or sk-…"}
            >
              <Input
                type="password"
                value={zenKey}
                onChange={(e) => setZenKey(e.target.value)}
                placeholder={zenKeySet ? "•••••••• (saved)" : "Paste your OpenCode API key…"}
                autoComplete="off"
                className="font-mono text-xs"
              />
            </Field>
            <Button type="submit" busy={busy === "ember" || busy === "test:opencode_zen"} disabled={!zenKeySet && !zenKey.trim()}>
              <Sparkle /> {emberActive ? "Re-test Ember" : "Activate & test"}
            </Button>
          </div>

          {emberTest && (
            <div
              className={cn(
                "flex items-start gap-2 rounded-lg border px-3.5 py-2.5 text-xs",
                emberTest.ok ? "border-success/30 bg-success/10 text-success" : "border-warning/30 bg-warning/10 text-warning",
              )}
            >
              {emberTest.ok ? <CheckCircle className="mt-0.5 size-4 shrink-0" /> : <Warning className="mt-0.5 size-4 shrink-0" />}
              <span>{emberTest.detail}</span>
            </div>
          )}
        </form>
      </SectionCard>

      <div className="grid gap-6 lg:grid-cols-2">
        {/* 1. AI Review Model */}
        <SectionCard
          icon={<Cpu />}
          title="AI review model"
          description="Provider and model used for walkthroughs, findings, and @pr-agent chat."
          badge={
            providerKeySet ? (
              <StatusPill tone="success">Key ready</StatusPill>
            ) : (
              <StatusPill tone="warning">Key missing</StatusPill>
            )
          }
        >
          <form
            className="grid gap-4"
            onSubmit={(e) => {
              e.preventDefault();
              void save({ LLM_PROVIDER: provider, LLM_MODEL: model.trim() || null }, "AI model saved");
            }}
          >
            <Field label="Provider">
              <div className="flex gap-2">
                <Select value={provider} onChange={(e) => setProvider(e.target.value)} className="flex-1">
                  {PROVIDERS.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.label} {s.secrets[p.key]?.set ? "" : "(key not set)"}
                    </option>
                  ))}
                </Select>
                {!providerKeySet && (
                  <Button type="button" size="sm" variant="subtle" onClick={() => focusSecret(providerMeta.key)}>
                    <Key /> Set API key
                  </Button>
                )}
              </div>
            </Field>

            <Field label="Model ID" hint="Leave blank to use the provider's built-in free default.">
              <Input
                value={model}
                onChange={(e) => setModel(e.target.value)}
                placeholder={providerMeta.presets[0]?.id ?? ""}
                className="font-mono text-xs"
              />
            </Field>

            <div className="grid gap-2">
              <span className="text-xs font-medium text-muted-foreground">Quick model presets</span>
              <div className="flex flex-wrap gap-1.5">
                {providerMeta.presets.map((preset) => {
                  const active = model === preset.id;
                  return (
                    <button
                      key={preset.id}
                      type="button"
                      onClick={() => setModel(preset.id)}
                      className={cn(
                        "cursor-pointer rounded-full border px-2.5 py-1 text-xs font-medium transition-colors",
                        active
                          ? "border-primary/60 bg-primary/12 text-primary-ink"
                          : "border-border bg-surface-subtle/60 text-muted-foreground hover:border-border/90 hover:text-foreground",
                      )}
                    >
                      {preset.label}
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2 border-t border-border/80 pt-3">
              <Button type="submit" busy={busy === "save"}>
                <Sparkle /> Save model
              </Button>
              {model && (
                <Button type="button" variant="ghost" onClick={() => setModel("")}>
                  Reset to default
                </Button>
              )}
            </div>
          </form>
        </SectionCard>

        <div className="grid gap-5">
          <SectionCard
            icon={<HardDrives />}
            title="External sandboxes"
            description="Runtime providers for design previews and fix execution. Tokens live in Encrypted secrets."
          >
            <form
              className="mb-4 grid gap-3 border-b border-border/70 pb-4"
              onSubmit={(e) => {
                e.preventDefault();
                void save({ SANDBOX_DEFAULT_PROVIDER: sandboxProvider || "auto" }, "Default sandbox provider saved").then((ok) => {
                  if (ok) setSandboxProviderDraft(null);
                });
              }}
            >
              <Field label="Default sandbox provider" hint="Auto preserves each agent's runtime-mode routing (ephemeral → Vercel Sandbox, interactive → Upstash Box); if Vercel has no token but CodeSandbox does, ephemeral runs use CodeSandbox. Choosing a provider overrides the ephemeral choice.">
                <div className="flex gap-2">
                  <Select value={sandboxProvider} onChange={(e) => setSandboxProviderDraft(e.target.value)} className="flex-1">
                    <option value="auto">Auto</option>
                    <option value="vercel">Vercel Sandbox</option>
                    <option value="box">Upstash Box</option>
                    <option value="codesandbox">CodeSandbox</option>
                    <option value="review_only">Review only</option>
                  </Select>
                  <Button type="submit" size="sm" variant="outline" busy={busy === "save"}>Save provider</Button>
                </div>
              </Field>
            </form>
            <form className="grid gap-3" onSubmit={(e) => {
              e.preventDefault();
              void save({
                VERCEL_TEAM_ID: vercelTeam.trim() || null,
                VERCEL_PROJECT_ID: vercelProject.trim() || null,
              }, "Vercel sandbox settings saved").then((ok) => {
                if (ok) {
                  setVercelTeamDraft(null);
                  setVercelProjectDraft(null);
                }
              });
            }}>
              <h3 className="text-sm font-semibold text-foreground">Vercel Sandbox</h3>
              <Field label="Team ID">
                <Input value={vercelTeam} onChange={(e) => setVercelTeamDraft(e.target.value)} placeholder="team_…" />
              </Field>
              <Field label="Project ID">
                <Input value={vercelProject} onChange={(e) => setVercelProjectDraft(e.target.value)} placeholder="prj_…" />
              </Field>
              <div className="flex flex-wrap gap-2">
                <Button type="submit" busy={busy === "save"}>Save sandbox settings</Button>
                <Button type="button" variant="outline" onClick={() => focusSecret("VERCEL_TOKEN")}>Edit access token</Button>
                {s.secrets.VERCEL_TOKEN?.set && <StatusPill tone="success">Token set</StatusPill>}
              </div>
            </form>
          </SectionCard>

          <SectionCard
            icon={<HardDrives />}
            title="CodeSandbox"
            description="CodeSandbox API token. Note: CodeSandbox has no REST exec/import API (SDK-only), so runs fall back to review-only — no preview execution yet."
            badge={s.secrets.CODESANDBOX_API_TOKEN?.set ? <StatusPill tone="success">Token set</StatusPill> : <StatusPill tone="warning">No token</StatusPill>}
          >
            <form className="grid gap-3" onSubmit={(e) => {
              e.preventDefault();
              void save({
                CODESANDBOX_TEAM_ID: csTeam.trim() || null,
                CODESANDBOX_API_BASE: csBase.trim() || null,
              }, "CodeSandbox settings saved").then((ok) => {
                if (ok) {
                  setCsTeamDraft(null);
                  setCsBaseDraft(null);
                }
              });
            }}>
              <Field label="Team ID">
                <Input value={csTeam} onChange={(e) => setCsTeamDraft(e.target.value)} placeholder="team_…" className="font-mono" />
              </Field>
              <Field label="API base (optional)" hint="Defaults to https://codesandbox.io/api/v1">
                <Input value={csBase} onChange={(e) => setCsBaseDraft(e.target.value)} placeholder="https://codesandbox.io/api/v1" inputMode="url" className="font-mono text-xs" />
              </Field>
              <div className="flex flex-wrap gap-2">
                <Button type="submit" busy={busy === "save"}>Save CodeSandbox settings</Button>
                <Button type="button" variant="outline" onClick={() => focusSecret("CODESANDBOX_API_TOKEN")}>Edit token</Button>
              </div>
            </form>
          </SectionCard>

          <SectionCard
            icon={<HardDrives />}
            title="Upstash Box"
            description="Warm box per repository for fast, repeatable preview and agent sessions."
            badge={s.secrets.UPSTASH_BOX_API_KEY?.set ? <StatusPill tone="success">Token set</StatusPill> : <StatusPill tone="warning">No token</StatusPill>}
          >
            <div className="flex flex-wrap items-center gap-2">
              <p className="min-w-0 flex-1 text-xs leading-relaxed text-muted-foreground">
                {s.secrets.UPSTASH_BOX_API_KEY?.set ? "API key is configured. Boxes are provisioned per repo on demand." : "Add the Upstash Box API key in Encrypted secrets to enable warm boxes."}
              </p>
              <Button type="button" variant="outline" onClick={() => focusSecret("UPSTASH_BOX_API_KEY")}>Edit token</Button>
            </div>
          </SectionCard>
        </div>

        {/* Encrypted Secrets Vault */}
        <SectionCard
          icon={<Key />}
          title="Encrypted secrets"
          description="Write-only (Fernet-encrypted in Redis). Click any row to set or update."
          badge={
            <Badge tone="neutral" className="tabular-nums">
              {secretsConfiguredCount}/{secretEntries.length} set
            </Badge>
          }
          padded={false}
        >
          <div className="max-h-64 divide-y divide-border/70 overflow-y-auto">
            {secretEntries.map(([k, v]) => {
              const isSelected = secret.key === k;
              return (
                <div
                  key={k}
                  className={cn(
                    "flex items-center justify-between gap-2 px-5 py-2.5 text-sm transition-colors hover:bg-surface-subtle/60",
                    isSelected && "bg-primary/5",
                  )}
                >
                  <div className="flex min-w-0 items-center gap-2.5">
                    <Key className={cn("size-3.5 shrink-0", v.set ? "text-success" : "text-muted-foreground")} />
                    <div className="min-w-0">
                      <p className="truncate text-xs font-medium text-foreground">{SECRET_LABELS[k] ?? k}</p>
                      <p className="truncate font-mono text-[11px] text-muted-foreground">{k}</p>
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-1.5">
                    {v.set ? (
                      <Badge tone="success" dot>
                        set
                      </Badge>
                    ) : (
                      <Badge>not set</Badge>
                    )}
                    {v.cloud && <Badge tone="info">dashboard</Badge>}
                    <Button size="xs" variant={isSelected ? "subtle" : "ghost"} onClick={() => focusSecret(k)}>
                      {v.set ? "Update" : "Set"}
                    </Button>
                  </div>
                </div>
              );
            })}
          </div>
          <form
            className="grid gap-3 border-t border-border/80 bg-surface-subtle/50 p-5"
            onSubmit={(e) => {
              e.preventDefault();
              void save({ [secret.key]: secret.value.trim() || null }, secret.value.trim() ? "Secret saved" : "Secret cleared").then(
                (ok) => ok && setSecret((x) => ({ ...x, value: "" })),
              );
            }}
          >
            <Field label="Selected secret" hint="Submit an empty value to clear a dashboard-saved secret.">
              <Select value={secret.key} onChange={(e) => setSecret({ key: e.target.value, value: "" })}>
                {Object.keys(s.secrets).map((k) => (
                  <option key={k} value={k}>
                    {SECRET_LABELS[k] ?? k}
                  </option>
                ))}
              </Select>
            </Field>
            {secret.key === "GITHUB_APP_PRIVATE_KEY" ? (
              <Textarea
                ref={secretInputRef as React.RefObject<HTMLTextAreaElement>}
                value={secret.value}
                onChange={(e) => setSecret((x) => ({ ...x, value: e.target.value }))}
                placeholder="-----BEGIN RSA PRIVATE KEY-----"
                autoComplete="off"
                spellCheck={false}
                className="font-mono text-xs"
              />
            ) : (
              <Input
                ref={secretInputRef as React.RefObject<HTMLInputElement>}
                type="password"
                value={secret.value}
                onChange={(e) => setSecret((x) => ({ ...x, value: e.target.value }))}
                placeholder="Paste secret value…"
                autoComplete="off"
                className="font-mono text-xs"
              />
            )}
            <div className="flex items-center justify-between gap-2">
              <Button type="submit" variant={secret.value.trim() ? "primary" : "outline"} busy={busy === "save"}>
                {secret.value.trim() ? "Save secret" : "Clear secret"}
              </Button>
              <span className="font-mono text-[11px] text-muted-foreground">{secret.key}</span>
            </div>
          </form>
        </SectionCard>

        {/* 3. Conditional 1-click GitHub App onboarding */}
        {app.data && !app.data.configured && webhookBase && <CreateAppCard webhookBase={webhookBase} />}

        {/* 4. GitHub App & Webhook Diagnostics */}
        <SectionCard
          icon={<ShieldCheck />}
          title="GitHub App"
          description={app.data?.name ? `${app.data.name}${app.data.slug ? ` · @${app.data.slug}` : ""}` : "Bot identity used for Check Runs, inline reviews, and webhooks."}
          badge={
            app.data?.ok ? (
              <StatusPill tone="success">Healthy</StatusPill>
            ) : app.data?.configured ? (
              <StatusPill tone="warning">Needs attention</StatusPill>
            ) : undefined
          }
          actions={
            <>
              {app.data?.configured && (
                <Button
                  size="sm"
                  busy={busy === "auto-setup"}
                  onClick={async () => {
                    const res = await run(
                      "auto-setup",
                      () => api.autoSetupGitHubApp({ force_webhook: true, enable_repos: false }),
                      "GitHub App auto-configured (webhook & default agent verified)",
                    );
                    if (res) void app.reload();
                  }}
                >
                  <Sparkle /> Auto-configure
                </Button>
              )}
              {app.data?.html_url && (
                <a href={app.data.html_url} target="_blank" rel="noreferrer">
                  <Button size="sm" variant="outline">
                    Open on GitHub <ArrowSquareOut />
                  </Button>
                </a>
              )}
            </>
          }
        >
          <div className="grid gap-4">
            {(app.data?.mode === "hosted" || app.data?.hosted_slug) && (
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-info/35 bg-info/10 px-3.5 py-2.5 text-xs text-info">
                <span className="flex items-center gap-2 font-medium">
                  <CheckCircle className="size-4 shrink-0" />
                  Hosted shared app {app.data.hosted_slug ? `@${app.data.hosted_slug}` : ""} — install it on your repositories instead of creating your own app.
                </span>
                {(app.data.install_url || app.data.hosted_slug) ? (
                  <a
                    href={app.data.install_url ?? `https://github.com/apps/${app.data.hosted_slug}/installations/new`}
                    target="_blank"
                    rel="noreferrer"
                    className={buttonClasses("outline", "sm")}
                  >
                    Install app <ArrowSquareOut />
                  </a>
                ) : (
                  <span className="font-medium">Shared app slug not configured on the backend yet.</span>
                )}
              </div>
            )}
            {app.loading && !app.data ? (
              <Spinner label="Checking GitHub App health…" />
            ) : app.data?.ok ? (
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-success/30 bg-success/10 px-3.5 py-2.5 text-xs text-success">
                <span className="flex items-center gap-2 font-medium">
                  <CheckCircle className="size-4 shrink-0" /> Healthy webhook delivery
                </span>
                {app.data.webhook_url && (
                  <CodeChip copyText={app.data.webhook_url} icon={<WebhooksLogo />} className="text-[11px]">
                    {app.data.webhook_url}
                  </CodeChip>
                )}
              </div>
            ) : (
              <ul className="space-y-1 rounded-lg border border-warning/30 bg-warning/10 px-3.5 py-2.5 text-xs text-warning">
                {(app.data?.problems ?? [app.error ?? "unknown"]).map((p) => (
                  <li key={p} className="flex items-start gap-2">
                    <Warning className="mt-0.5 size-3.5 shrink-0" />
                    <span>{p}</span>
                  </li>
                ))}
              </ul>
            )}

            <form
              className="grid gap-3 sm:grid-cols-2"
              onSubmit={(e) => {
                e.preventDefault();
                void save({ GITHUB_APP_ID: appId.trim() || null, GITHUB_APP_SLUG: appSlug.trim() || null }, "GitHub App saved").then((ok) => {
                  if (ok) void app.reload();
                });
              }}
            >
              <Field label="App ID">
                <Input value={appId} onChange={(e) => setAppId(e.target.value)} inputMode="numeric" placeholder="123456" className="font-mono" />
              </Field>
              <Field label="App slug">
                <Input value={appSlug} onChange={(e) => setAppSlug(e.target.value)} placeholder="helios-pr-agent" className="font-mono" />
              </Field>
              <div className="sm:col-span-2">
                <Button type="submit" variant="outline" busy={busy === "save"}>
                  Save App identity
                </Button>
              </div>
            </form>

            <form
              className="grid gap-2.5 border-t border-border/80 pt-4"
              onSubmit={(e) => {
                e.preventDefault();
                void run("hook", () => api.fixWebhook(hookBase.trim()), "Webhook URL updated").then((ok) => {
                  if (ok) void app.reload();
                });
              }}
            >
              <Field label="Point the App's webhook at" hint="Your backend or edge Worker base URL (/webhooks/github is appended automatically).">
                <div className="flex gap-2">
                  <Input
                    value={hookBase}
                    onChange={(e) => setHookBase(e.target.value)}
                    placeholder="https://helios-pr-agent-edge.you.workers.dev"
                    type="url"
                    className="font-mono text-xs"
                  />
                  {webhookBase && (
                    <Button type="button" variant="outline" size="sm" onClick={() => setHookBase(webhookBase)} title="Use current webhook ingress">
                      <MagicWand /> Auto-fill
                    </Button>
                  )}
                </div>
              </Field>
              <div>
                <Button type="submit" variant="outline" disabled={!hookBase.startsWith("https://")} busy={busy === "hook"}>
                  Fix webhook URL
                </Button>
              </div>
            </form>
          </div>
        </SectionCard>

        {/* 4b. Visual Verification Policy */}
        <VisualVerificationPolicyCard />

        {/* 5. Live Connectivity Matrix */}
        <SectionCard
          icon={<Database />}
          title="Live connectivity"
          description="Run live checks from the backend without exposing secrets."
          badge={
            testedValues.length > 0 ? (
              <Badge tone={passedTests === testedValues.length ? "success" : "warning"} className="tabular-nums">
                {passedTests}/{testedValues.length} passed
              </Badge>
            ) : undefined
          }
          actions={
            <Button size="sm" variant="outline" busy={busy === "test:all"} onClick={testAll}>
              <PlugsConnected /> Test all
            </Button>
          }
          padded={false}
        >
          <div className="divide-y divide-border/70">
            {TESTS.map(({ id, label, group }) => {
              const result = tests[id];
              return (
                <div key={id} className="flex flex-wrap items-center justify-between gap-2 px-5 py-3 text-sm transition-colors hover:bg-surface-subtle/50">
                  <div className="flex min-w-0 items-center gap-2.5">
                    <span className="font-medium text-foreground">{label}</span>
                    <span className="rounded bg-surface-subtle px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">{group}</span>
                  </div>
                  <div className="flex min-w-0 items-center gap-2">
                    {result && (
                      <Badge
                        tone={result.ok ? "success" : "danger"}
                        dot
                        className="max-w-56 truncate font-mono text-[11px]"
                        title={result.detail}
                      >
                        {result.detail}
                      </Badge>
                    )}
                    <Button size="xs" variant="outline" busy={busy === `test:${id}`} onClick={() => testOne(id)}>
                      <PlugsConnected /> Test
                    </Button>
                  </div>
                </div>
              );
            })}
          </div>
        </SectionCard>
      </div>
    </div>
  );
}
