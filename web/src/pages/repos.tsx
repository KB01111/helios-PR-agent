import {
  ArrowSquareOut,
  ArrowsClockwise,
  BookOpen,
  Brain,
  CheckCircle,
  FileCode,
  GitBranch,
  GitFork,
  GitPullRequest,
  Lock,
  MagnifyingGlass,
  Plus,
  Robot,
  ShieldCheck,
  Sparkle,
  Trash,
  Warning,
} from "@phosphor-icons/react";
import { useEffect, useMemo, useRef, useState } from "react";
import { PageTitle } from "@/components/page";
import {
  Badge,
  Button,
  Card,
  CodeChip,
  CopyButton,
  Dialog,
  Empty,
  ErrorBox,
  Field,
  FilterBar,
  Input,
  KpiCard,
  PageSkeleton,
  SectionCard,
  SegmentedControl,
  Select,
  Spinner,
  StatusPill,
  Switch,
  Tabs,
  cn,
  useAction,
  useToast,
} from "@/components/ui";
import { activeBackendUrl, isValidRepo, useApi, useQuery, type Agent, type Api, type AutoSetupResult } from "@/lib/api";
import { navigate, useLocation } from "@/lib/router";
import { QuickConnectAppButton } from "./github-app";

const NEW_AGENT = "__new__";

/** Default agent created the first time a repo is enabled with no agents yet. */
const DEFAULT_AGENT: Partial<Agent> = {
  name: "Default reviewer",
  trigger: "on_commit",
  runtime_mode: "review_only",
  profile: "chill",
  merge_gate: "advisory",
  score_threshold: 85,
  memory_enabled: true,
  chat_enabled: true,
  autofix: "suggest",
  tools: ["security"],
  target_repos: [],
};

interface ConfigDraft {
  profile: "chill" | "assertive";
  merge_gate: "off" | "advisory" | "required";
  score_threshold: number;
  drafts: boolean;
  auto_labels: boolean;
  static_security: boolean;
  /** Opt-in focused review passes (extra LLM calls per review). */
  deep_specialists: boolean;
  pre_merge_checks: { name: string; instructions: string; mode: "warning" | "error" }[];
}

export function renderStarterYaml(c: ConfigDraft): string {
  const esc = (s: string) => s.replace(/\\/g, "\\\\").replace(/"/g, '\\"');
  const lines = [
    "# PR Agent configuration — read from the base branch of each PR.",
    `profile: ${c.profile}            # chill = fewer, higher-confidence comments; assertive = more`,
    `merge_gate: ${c.merge_gate}      # off | advisory (neutral check) | required (fails below threshold)`,
    `score_threshold: ${c.score_threshold}`,
    "",
    "auto_review:",
    "  enabled: true",
    `  drafts: ${c.drafts}`,
    '  ignore_title_keywords: ["WIP", "do not review"]',
    "",
    "path_filters:",
    '  exclude: ["**/*.lock", "dist/**", "**/*.min.js"]',
    "",
    "path_instructions:",
    '  - path: "**/*.test.*"',
    '    instructions: "Focus on missing edge cases; do not nitpick style."',
    "",
    "labels:",
    `  enabled: ${c.auto_labels}`,
    `  auto_apply: ${c.auto_labels}`,
    "",
    `tools: [${c.static_security ? '"security"' : ""}]`,
    "",
    "specialists:",
    "  # Focused security/performance/regression/architecture passes (extra LLM calls)",
    `  enabled: ${c.deep_specialists}`,
    "  max_passes: 2",
    "",
    "memory:",
    "  enabled: true",
    "  auto_approve: false",
    "",
    "chat:",
    "  enabled: true",
  ];
  const validChecks = c.pre_merge_checks.filter((p) => p.name.trim());
  if (validChecks.length) {
    lines.push("", "pre_merge_checks:");
    for (const p of validChecks) {
      lines.push(`  - name: "${esc(p.name.trim())}"`);
      lines.push(`    mode: ${p.mode}`);
      lines.push(`    instructions: "${esc((p.instructions || p.name).trim())}"`);
    }
  }
  return lines.join("\n") + "\n";
}

export function starterConfig(profile: "chill" | "assertive" = "chill") {
  return renderStarterYaml({
    profile,
    merge_gate: "advisory",
    score_threshold: 85,
    drafts: false,
    auto_labels: false,
    static_security: true,
    deep_specialists: false,
    pre_merge_checks: [],
  });
}

/** Repos the agent manages are the union of every agent's target_repos. */
async function setRepos(api: Api, agents: Agent[], repos: string[], agentId: string, enable: boolean): Promise<true> {
  if (enable) {
    let agent = agents.find((a) => a.id === agentId);
    if (!agent) agent = await api.createAgent({ ...DEFAULT_AGENT, target_repos: [] });
    const next = Array.from(new Set([...agent.target_repos, ...repos]));
    await api.updateAgent({ ...agent, target_repos: next });
    return true;
  }
  const drop = new Set(repos.map((r) => r.toLowerCase()));
  for (const a of agents) {
    const next = a.target_repos.filter((r) => !drop.has(r.toLowerCase()));
    if (next.length !== a.target_repos.length) await api.updateAgent({ ...a, target_repos: next });
  }
  return true;
}

export default function ReposPage() {
  const api = useApi();
  const toast = useToast();
  const { search } = useLocation();
  const { busy, run } = useAction();
  const q = useQuery(async () => {
    const [app, agents, me] = await Promise.all([api.appRepos(), api.agents(), api.me().catch(() => null)]);
    return { app, agents, me };
  });
  const [filter, setFilter] = useState("");
  const [view, setView] = useState<"all" | "enabled" | "disabled">("all");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [agentId, setAgentId] = useState<string>("");
  const [manual, setManual] = useState("");
  const [configFor, setConfigFor] = useState<string | null>(null);
  const [autoResult, setAutoResult] = useState<AutoSetupResult | null>(null);
  const autoRanRef = useRef(false);

  const runAutoConfigure = async (silentIfNoop = false) => {
    const res = await run("auto-setup", () => api.autoSetupGitHubApp({ enable_repos: false }));
    if (!res) return;
    if (!res.configured) return;
    const didWork = res.webhook_fixed || res.agent_created;
    if (didWork || !silentIfNoop) {
      setAutoResult(res);
      const bits: string[] = [];
      if (res.webhook_fixed) bits.push("webhook configured");
      if (res.agent_created) bits.push("default reviewer created");
      toast(bits.length ? `GitHub App configured: ${bits.join(", ")}` : "GitHub App connected — pick the repositories you want to enable below");
    }
    await q.reload();
  };

  // Automatically verify/configure webhook & default agent right after GitHub App installation (?installed=1).
  // Never auto-enables repositories — only repositories the user explicitly enables are added.
  useEffect(() => {
    if (!q.data || autoRanRef.current) return;
    const params = new URLSearchParams(search);
    const justInstalled = params.get("installed") === "1";

    if (justInstalled) {
      autoRanRef.current = true;
      history.replaceState(null, "", "/repos");
      void runAutoConfigure(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [q.data, search]);

  const rows = useMemo(() => {
    if (!q.data) return [];
    const { app, agents } = q.data;
    const byRepo = new Map<string, { name: string; private?: boolean; archived?: boolean; url?: string; branch?: string | null; installed: boolean }>();
    for (const r of app.repositories) {
      byRepo.set(r.full_name.toLowerCase(), { name: r.full_name, private: r.private, archived: r.archived, url: r.html_url, branch: r.default_branch, installed: true });
    }
    for (const a of agents) {
      for (const r of a.target_repos) {
        if (!byRepo.has(r.toLowerCase())) byRepo.set(r.toLowerCase(), { name: r, installed: false, url: `https://github.com/${r}` });
      }
    }
    return [...byRepo.values()]
      .map((r) => ({ ...r, agents: agents.filter((a) => a.target_repos.some((t) => t.toLowerCase() === r.name.toLowerCase())) }))
      .sort((a, b) => a.name.localeCompare(b.name));
  }, [q.data]);

  if (q.loading && !q.data) return <PageSkeleton cards={3} />;
  if (q.error) return <ErrorBox error={q.error} onRetry={q.reload} />;
  const { app, agents, me } = q.data!;
  const webhookBase = me?.webhookBase ?? activeBackendUrl(me);
  const target = agentId || agents[0]?.id || NEW_AGENT;
  const enabledCount = rows.filter((r) => r.agents.length).length;
  const installedCount = rows.filter((r) => r.installed).length;
  const visible = rows.filter((r) => {
    if (!r.name.toLowerCase().includes(filter.toLowerCase())) return false;
    if (view === "enabled" && !r.agents.length) return false;
    if (view === "disabled" && r.agents.length) return false;
    return true;
  });

  const toggle = (name: string) =>
    setSelected((s) => {
      const n = new Set(s);
      if (n.has(name)) n.delete(name);
      else n.add(name);
      return n;
    });

  const apply = async (repos: string[], enable: boolean) => {
    const ok = await run(
      `${enable ? "on" : "off"}:${repos.join(",")}`,
      () => setRepos(api, agents, repos, target, enable),
      `${enable ? "Enabled" : "Disabled"} ${repos.length === 1 ? repos[0] : `${repos.length} repositories`}`,
    );
    if (ok !== undefined) {
      setSelected(new Set());
      await q.reload();
    }
  };

  const allVisibleSelected = visible.length > 0 && visible.every((r) => selected.has(r.name));

  return (
    <div className="grid gap-5">
      <PageTitle
        eyebrow="Platform"
        title="Repositories"
        badge={
          <StatusPill tone={enabledCount > 0 ? "success" : "neutral"}>
            <span className="tabular-nums">
              {enabledCount}/{rows.length}
            </span>{" "}
            active
          </StatusPill>
        }
        description="Manage which GitHub repositories receive automated PR reviews, inspect .pragent.yaml policies, and jump directly into PR Inbox, Repo Wiki, or Memory."
        actions={
          <>
            {app.configured && app.problems.length > 0 && (
              <Button variant="outline" busy={busy === "auto-setup"} onClick={() => void runAutoConfigure(false)}>
                <Sparkle /> Auto-configure
              </Button>
            )}
            <Button variant="outline" onClick={q.reload} busy={q.loading}>
              <ArrowsClockwise /> Refresh
            </Button>
            {app.install_url ? (
              <a href={app.install_url} target="_blank" rel="noreferrer">
                <Button>
                  <Plus /> Install on GitHub <ArrowSquareOut />
                </Button>
              </a>
            ) : (
              <QuickConnectAppButton webhookBase={webhookBase} />
            )}
          </>
        }
      />

      {autoResult && (
        <Card className="border-success/35 bg-success/8 p-4 text-sm">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="flex items-start gap-2.5">
              <CheckCircle className="mt-0.5 size-4 shrink-0 text-success" />
              <div>
                <div className="flex flex-wrap items-center gap-2">
                  <p className="font-semibold text-foreground">GitHub App connected & configured</p>
                  {autoResult.slug && <CodeChip tone="accent">@{autoResult.slug}</CodeChip>}
                </div>
                <p className="mt-1 text-xs leading-relaxed text-muted-foreground">
                  {autoResult.webhook_fixed ? "Webhook URL configured. " : ""}
                  {autoResult.agent_created ? `Created "${autoResult.agent_name || "Default reviewer"}". ` : ""}
                  Select the specific repositories you want reviewed below and click Enable.
                </p>
              </div>
            </div>
            <Button size="xs" variant="ghost" onClick={() => setAutoResult(null)}>
              Dismiss
            </Button>
          </div>
        </Card>
      )}

      {!app.configured && (
        <Card className="border-primary/30 bg-card p-5">
          <div className="flex flex-wrap items-center justify-between gap-4">
            <div className="flex items-start gap-3">
              <div className="mt-0.5 flex size-9 shrink-0 items-center justify-center rounded-lg border border-primary/25 bg-primary/10 text-primary-ink">
                <Sparkle className="size-4" />
              </div>
              <div className="min-w-0">
                <p className="text-sm font-semibold text-foreground">Connect GitHub App in 1 click</p>
                <p className="mt-0.5 max-w-2xl text-xs leading-relaxed text-muted-foreground">
                  Automatically creates your GitHub App, stores encrypted credentials, sets up webhooks, and creates a default reviewer — then you pick which repos to enable.
                </p>
              </div>
            </div>
            <div className="flex flex-wrap gap-2">
              <QuickConnectAppButton webhookBase={webhookBase} size="sm" label="Connect & auto-configure" />
              <Button size="sm" variant="outline" onClick={() => navigate("/settings")}>
                Open Settings
              </Button>
            </div>
          </div>
        </Card>
      )}

      {app.problems.length > 0 && (
        <div className="grid gap-2">
          {app.problems.map((p) => (
            <div key={p} className="flex items-center gap-2.5 rounded-xl border border-warning/30 bg-warning/10 px-4 py-2.5 text-sm text-warning">
              <Warning className="size-4 shrink-0" />
              <span>{p}</span>
            </div>
          ))}
        </div>
      )}

      <div className="kpi-strip grid sm:grid-cols-3">
        <KpiCard
          label="Active repositories"
          value={enabledCount}
          hint={rows.length ? `${rows.length - enabledCount} disabled of ${rows.length} discovered` : "No repositories discovered yet"}
          icon={<GitFork />}
          tone={enabledCount > 0 ? "success" : "neutral"}
        />
        <KpiCard
          label="GitHub App access"
          value={app.configured ? installedCount : "Off"}
          hint={app.configured ? "Repositories visible via App installation" : "Connect the GitHub App for webhook delivery"}
          icon={<ShieldCheck />}
          tone={app.configured ? "info" : "warning"}
          onClick={!app.configured ? () => navigate("/settings") : undefined}
        />
        <KpiCard
          label="Review agents"
          value={agents.length}
          hint={agents.length ? "Click to manage review profiles & merge gates" : "Default reviewer created on first enable"}
          icon={<Robot />}
          tone="accent"
          onClick={() => navigate("/agents")}
        />
      </div>

      <FilterBar
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <div className="flex items-center gap-2">
              <span className="hidden text-xs whitespace-nowrap text-muted-foreground xl:inline">Assign to</span>
              <Select value={target} onChange={(e) => setAgentId(e.target.value)} aria-label="Enable with agent" className="h-8 min-w-48 text-xs">
                {agents.map((a) => (
                  <option key={a.id} value={a.id}>
                    {a.name}
                  </option>
                ))}
                <option value={NEW_AGENT}>+ New “Default reviewer” agent</option>
              </Select>
            </div>
            {selected.size > 0 && (
              <div className="flex items-center gap-1.5 border-l border-border/80 pl-2">
                <Button size="sm" busy={busy?.startsWith("on:")} onClick={() => apply([...selected], true)}>
                  Enable {selected.size}
                </Button>
                <Button size="sm" variant="outline" busy={busy?.startsWith("off:")} onClick={() => apply([...selected], false)}>
                  Disable
                </Button>
                <Button size="xs" variant="ghost" onClick={() => setSelected(new Set())}>
                  Clear
                </Button>
              </div>
            )}
          </div>
        }
      >
        <div className="relative min-w-56 flex-1">
          <MagnifyingGlass className="pointer-events-none absolute top-2.5 left-3 size-4 text-muted-foreground" />
          <Input placeholder="Search repositories…" value={filter} onChange={(e) => setFilter(e.target.value)} className="h-9 bg-card pl-9" />
        </div>
        <Tabs
          value={view}
          onChange={setView}
          items={[
            { value: "all", label: "All", count: rows.length },
            { value: "enabled", label: "Enabled", count: enabledCount },
            { value: "disabled", label: "Disabled", count: rows.length - enabledCount },
          ]}
        />
      </FilterBar>

      <Card className="overflow-hidden">
        {visible.length === 0 ? (
          <Empty
            title={rows.length ? "No repositories match" : "No repositories yet"}
            icon={<GitFork />}
            action={
              rows.length ? (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => {
                    setFilter("");
                    setView("all");
                  }}
                >
                  Clear filters
                </Button>
              ) : undefined
            }
          >
            {rows.length
              ? "Clear your filter or switch tabs to see other repositories."
              : "Install the GitHub App on repositories with Install on GitHub, then click Refresh."}
          </Empty>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="border-b border-border/80 bg-surface-subtle/60 text-left text-xs text-muted-foreground">
                <tr>
                  <th className="w-10 px-4 py-2.5">
                    <input
                      type="checkbox"
                      aria-label="Select all"
                      className="size-3.5 cursor-pointer rounded accent-primary"
                      checked={allVisibleSelected}
                      onChange={(e) => setSelected(e.target.checked ? new Set(visible.map((r) => r.name)) : new Set())}
                    />
                  </th>
                  <th className="px-2 py-2.5 font-medium">Repository</th>
                  <th className="px-2 py-2.5 font-medium">Status & assigned agents</th>
                  <th className="px-4 py-2.5 text-right font-medium">Workspace & actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border/70">
                {visible.map((r) => {
                  const [owner, repoName] = r.name.includes("/") ? r.name.split("/") : ["", r.name];
                  const isEnabled = r.agents.length > 0;
                  return (
                    <tr key={r.name} className={cn("transition-colors hover:bg-surface-subtle/50", selected.has(r.name) && "bg-primary/5")}>
                      <td className="px-4 py-3.5">
                        <input
                          type="checkbox"
                          aria-label={`Select ${r.name}`}
                          className="size-3.5 cursor-pointer rounded accent-primary"
                          checked={selected.has(r.name)}
                          onChange={() => toggle(r.name)}
                        />
                      </td>
                      <td className="px-2 py-3.5">
                        <div className="flex flex-wrap items-center gap-2">
                          <a href={r.url} target="_blank" rel="noreferrer" className="group inline-flex items-center gap-1 font-mono text-[13px] hover:text-primary-ink">
                            {owner && <span className="text-muted-foreground group-hover:text-primary-ink/80">{owner}/</span>}
                            <span className="font-semibold text-foreground group-hover:text-primary-ink group-hover:underline">{repoName}</span>
                          </a>
                          {r.private && <Lock className="size-3.5 text-muted-foreground" aria-label="private" />}
                          {r.branch && (
                            <CodeChip icon={<GitBranch />} className="text-[11px]">
                              {r.branch}
                            </CodeChip>
                          )}
                          {r.archived && <Badge>archived</Badge>}
                          {!r.installed && app.configured && <Badge tone="warning">App not installed</Badge>}
                        </div>
                      </td>
                      <td className="px-2 py-3.5">
                        <div className="flex flex-wrap items-center gap-1.5">
                          {isEnabled ? (
                            r.agents.map((a) => (
                              <Badge key={a.id} tone="success" dot>
                                {a.name}
                              </Badge>
                            ))
                          ) : (
                            <Badge tone="neutral">Not enabled</Badge>
                          )}
                        </div>
                      </td>
                      <td className="px-4 py-3.5">
                        <div className="flex flex-wrap items-center justify-end gap-1">
                          <Button
                            size="xs"
                            variant="ghost"
                            title="PR inbox for this repo"
                            aria-label={`PR inbox for ${r.name}`}
                            onClick={() => navigate(`/inbox?repo=${encodeURIComponent(r.name)}`)}
                          >
                            <GitPullRequest /> PRs
                          </Button>
                          <Button
                            size="xs"
                            variant="ghost"
                            title="AI Repo Wiki"
                            aria-label={`Repo Wiki for ${r.name}`}
                            onClick={() => navigate(`/wiki?repo=${encodeURIComponent(r.name)}`)}
                          >
                            <BookOpen /> Wiki
                            <span className="rounded-full bg-primary/14 px-1.5 py-0.2 text-[10px] font-medium text-primary-ink">New</span>
                          </Button>
                          <Button
                            size="xs"
                            variant="ghost"
                            title="Repo memory"
                            aria-label={`Memory for ${r.name}`}
                            onClick={() => navigate(`/memory?repo=${encodeURIComponent(r.name)}`)}
                          >
                            <Brain /> Memory
                          </Button>
                          <Button
                            size="xs"
                            variant="ghost"
                            title="View or build .pragent.yaml"
                            aria-label={`Config for ${r.name}`}
                            onClick={() => setConfigFor(r.name)}
                          >
                            <FileCode /> Config
                          </Button>
                          <span className="mx-1 hidden h-4 w-px bg-border/80 sm:inline-block" />
                          {isEnabled ? (
                            <Button size="xs" variant="outline" busy={busy === `off:${r.name}`} onClick={() => apply([r.name], false)}>
                              Disable
                            </Button>
                          ) : (
                            <Button size="xs" busy={busy === `on:${r.name}`} onClick={() => apply([r.name], true)}>
                              Enable
                            </Button>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      <SectionCard
        icon={<Plus />}
        title="Add a repository by name"
        description="Enable a repository accessed via the backend's personal access token (PAT) or outside the current App installation."
      >
        <form
          className="flex flex-col gap-2.5 sm:flex-row sm:items-start"
          onSubmit={(e) => {
            e.preventDefault();
            const repo = manual.trim();
            if (!isValidRepo(repo)) return;
            void apply([repo], true).then(() => setManual(""));
          }}
        >
          <div className="flex-1">
            <Input
              placeholder="owner/name"
              value={manual}
              onChange={(e) => setManual(e.target.value)}
              aria-invalid={!!manual && !isValidRepo(manual)}
              className="font-mono"
            />
            {manual && !isValidRepo(manual) && (
              <p className="mt-1 text-xs text-destructive">Use the GitHub format owner/repository.</p>
            )}
          </div>
          <Button type="submit" disabled={!isValidRepo(manual)} busy={busy === `on:${manual.trim()}`}>
            <Plus /> Enable
          </Button>
        </form>
      </SectionCard>

      <RepoConfigDialog repo={configFor} branch={rows.find((r) => r.name === configFor)?.branch ?? null} onClose={() => setConfigFor(null)} />
    </div>
  );
}

function RepoConfigDialog({ repo, branch, onClose }: { repo: string | null; branch: string | null; onClose: () => void }) {
  const api = useApi();
  const q = useQuery(async () => (repo ? api.repoConfig(repo) : null), [repo]);
  const [tab, setTab] = useState<"effective" | "builder">("builder");
  const [draft, setDraft] = useState<ConfigDraft>({
    profile: "chill",
    merge_gate: "advisory",
    score_threshold: 85,
    drafts: false,
    auto_labels: true,
    static_security: true,
    deep_specialists: false,
    pre_merge_checks: [{ name: "Tests or verification included", instructions: "Non-trivial logic changes include unit tests or clear verification notes.", mode: "warning" }],
  });

  const yaml = useMemo(() => renderStarterYaml(draft), [draft]);
  const createUrl = repo
    ? `https://github.com/${repo}/new/${encodeURIComponent(branch || "main")}?filename=.pragent.yaml&value=${encodeURIComponent(yaml)}`
    : "#";

  return (
    <Dialog
      open={!!repo}
      onClose={onClose}
      title={`${repo ?? ""} · Repository configuration`}
      description="Configure repository-level review profiles, static security scanning, auto-labels, and custom pre-merge checks."
      wide
    >
      {q.loading ? (
        <Spinner label="Loading effective repository configuration…" />
      ) : q.error ? (
        <ErrorBox error={q.error} onRetry={q.reload} />
      ) : q.data ? (
        <div className="grid gap-4 text-sm">
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border/80 bg-surface-subtle/60 px-3.5 py-2.5">
            <div className="flex flex-wrap items-center gap-2">
              {q.data.source === "repo" ? (
                <StatusPill tone="success">{q.data.filename ?? "Repository config"} active on {branch || "default branch"}</StatusPill>
              ) : (
                <StatusPill tone="neutral">Using agent defaults</StatusPill>
              )}
            </div>
            <SegmentedControl
              value={tab}
              onChange={setTab}
              items={[
                { value: "builder", label: "YAML Builder" },
                { value: "effective", label: "Effective JSON" },
              ]}
            />
          </div>

          {tab === "effective" ? (
            <div className="grid gap-2">
              <div className="flex items-center justify-between">
                <span className="text-xs font-medium text-muted-foreground">Resolved configuration used at review time</span>
                <CopyButton text={JSON.stringify(q.data.config, null, 2)} label="Copy JSON" size="xs" />
              </div>
              <pre className="max-h-96 overflow-auto rounded-lg border border-border/80 bg-surface-subtle p-4 font-mono text-xs leading-relaxed">
                {JSON.stringify(q.data.config, null, 2)}
              </pre>
            </div>
          ) : (
            <div className="grid gap-4">
              <div className="grid gap-3 sm:grid-cols-3">
                <Field label="Profile">
                  <Select value={draft.profile} onChange={(e) => setDraft((d) => ({ ...d, profile: e.target.value as ConfigDraft["profile"] }))}>
                    <option value="chill">chill (high confidence)</option>
                    <option value="assertive">assertive (thorough)</option>
                  </Select>
                </Field>
                <Field label="Merge gate">
                  <Select value={draft.merge_gate} onChange={(e) => setDraft((d) => ({ ...d, merge_gate: e.target.value as ConfigDraft["merge_gate"] }))}>
                    <option value="off">off</option>
                    <option value="advisory">advisory</option>
                    <option value="required">required</option>
                  </Select>
                </Field>
                <Field label={`Score threshold: ${draft.score_threshold}/100`}>
                  <div className="flex h-9 items-center gap-2.5 rounded-lg border border-input bg-surface-subtle/80 px-3">
                    <input
                      type="range"
                      min={0}
                      max={100}
                      value={draft.score_threshold}
                      onChange={(e) => setDraft((d) => ({ ...d, score_threshold: Number(e.target.value) }))}
                      className="flex-1 accent-primary"
                    />
                    <span className="w-8 text-right font-mono text-xs font-semibold tabular-nums text-foreground">{draft.score_threshold}</span>
                  </div>
                </Field>
              </div>

              <div className="flex flex-wrap gap-x-6 gap-y-2.5 rounded-lg border border-border/80 bg-surface-subtle/60 px-4 py-3 text-xs">
                <label className="flex cursor-pointer items-center gap-2 text-foreground">
                  <Switch checked={draft.static_security} onChange={(v) => setDraft((d) => ({ ...d, static_security: v }))} label="Static security scanner" />
                  Static security scanner
                </label>
                <label className="flex cursor-pointer items-center gap-2 text-foreground">
                  <Switch checked={draft.auto_labels} onChange={(v) => setDraft((d) => ({ ...d, auto_labels: v }))} label="Auto-apply PR labels" />
                  Auto-apply effort/security labels
                </label>
                <label className="flex cursor-pointer items-center gap-2 text-foreground">
                  <Switch checked={draft.drafts} onChange={(v) => setDraft((d) => ({ ...d, drafts: v }))} label="Review draft PRs" />
                  Review draft PRs
                </label>
                <label className="flex cursor-pointer items-center gap-2 text-foreground">
                  <Switch
                    checked={draft.deep_specialists}
                    onChange={(v) => setDraft((d) => ({ ...d, deep_specialists: v }))}
                    label="Deep specialist passes"
                  />
                  Deep specialist passes
                  <span className="text-muted-foreground">(security, performance, regression)</span>
                </label>
              </div>

              <div className="grid gap-2">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-medium text-foreground/90">Custom pre-merge checks</span>
                  <Button
                    type="button"
                    size="xs"
                    variant="outline"
                    onClick={() =>
                      setDraft((d) => ({
                        ...d,
                        pre_merge_checks: [...d.pre_merge_checks, { name: "", instructions: "", mode: "warning" }],
                      }))
                    }
                  >
                    <Plus /> Add check
                  </Button>
                </div>
                {draft.pre_merge_checks.map((chk, idx) => (
                  <div key={idx} className="grid gap-2 sm:grid-cols-[10rem_1fr_6.5rem_auto]">
                    <Input
                      placeholder="Check name"
                      value={chk.name}
                      onChange={(e) =>
                        setDraft((d) => ({
                          ...d,
                          pre_merge_checks: d.pre_merge_checks.map((x, j) => (j === idx ? { ...x, name: e.target.value } : x)),
                        }))
                      }
                    />
                    <Input
                      placeholder="What must be true before merge?"
                      value={chk.instructions}
                      onChange={(e) =>
                        setDraft((d) => ({
                          ...d,
                          pre_merge_checks: d.pre_merge_checks.map((x, j) => (j === idx ? { ...x, instructions: e.target.value } : x)),
                        }))
                      }
                    />
                    <Select
                      value={chk.mode}
                      onChange={(e) =>
                        setDraft((d) => ({
                          ...d,
                          pre_merge_checks: d.pre_merge_checks.map((x, j) => (j === idx ? { ...x, mode: e.target.value as "warning" | "error" } : x)),
                        }))
                      }
                    >
                      <option value="warning">warning</option>
                      <option value="error">error</option>
                    </Select>
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      aria-label="Remove check"
                      onClick={() => setDraft((d) => ({ ...d, pre_merge_checks: d.pre_merge_checks.filter((_, j) => j !== idx) }))}
                    >
                      <Trash />
                    </Button>
                  </div>
                ))}
              </div>

              <div>
                <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
                  <span className="text-xs font-medium text-muted-foreground">Live .pragent.yaml preview</span>
                  <div className="flex gap-2">
                    <CopyButton text={yaml} label="Copy YAML" size="xs" />
                    <a href={createUrl} target="_blank" rel="noreferrer">
                      <Button size="xs">
                        Commit on GitHub <ArrowSquareOut />
                      </Button>
                    </a>
                  </div>
                </div>
                <pre className="max-h-56 overflow-auto rounded-lg border border-border/80 bg-surface-subtle p-3.5 font-mono text-xs leading-relaxed">
                  {yaml}
                </pre>
              </div>
            </div>
          )}
        </div>
      ) : null}
    </Dialog>
  );
}
