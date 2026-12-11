import {
  ChatText,
  Copy,
  GitFork,
  Lightning,
  Palette,
  PencilSimple,
  Plus,
  Robot,
  Shield,
  ShieldCheck,
  Sparkle,
  Terminal,
  Trash,
  Wrench,
} from "@phosphor-icons/react";
import { useMemo, useState } from "react";
import { PageTitle } from "@/components/page";
import { DEFAULT_DESIGN_SETTINGS, DesignSettingsFields, normalizeMaxScreenshots } from "@/components/design-settings";
import {
  Badge,
  Button,
  Card,
  CodeChip,
  ConfirmDialog,
  Dialog,
  Empty,
  ErrorBox,
  Field,
  Input,
  KpiCard,
  PageSkeleton,
  Select,
  StatusPill,
  Switch,
  Textarea,
  cn,
  useAction,
} from "@/components/ui";
import { isValidRepo, useApi, useQuery, type Agent } from "@/lib/api";

const BLANK: Agent = {
  id: "",
  name: "",
  system_prompt: "",
  target_repos: [],
  trigger: "on_commit",
  trigger_label: null,
  runtime_mode: "review_only",
  profile: "chill",
  memory_enabled: true,
  merge_gate: "advisory",
  score_threshold: 85,
  path_instructions: [],
  tools: ["security"],
  chat_enabled: true,
  autofix: "suggest",
  agent_kind: "code",
};

const TEMPLATES: { label: string; desc: string; icon: typeof Robot; tags: string[]; patch: Partial<Agent> }[] = [
  {
    label: "Balanced reviewer",
    desc: "Chill profile, advisory gate ≥85, repo memory + built-in static security scanner.",
    icon: Sparkle,
    tags: ["chill", "advisory ≥85", "security"],
    patch: { name: "Balanced reviewer", profile: "chill", merge_gate: "advisory", score_threshold: 85, tools: ["security"], memory_enabled: true, chat_enabled: true },
  },
  {
    label: "Strict security gate",
    desc: "Assertive profile, required Check Run gate ≥90, security + secrets scanning.",
    icon: Shield,
    tags: ["assertive", "required ≥90", "secrets"],
    patch: {
      name: "Strict security gate",
      profile: "assertive",
      merge_gate: "required",
      score_threshold: 90,
      tools: ["security", "secrets"],
      system_prompt: "Prioritize authentication, authorization, input validation, and secret-handling risks.",
    },
  },
  {
    label: "On-demand label reviewer",
    desc: "Only reviews PRs tagged with `ai-review` to minimize noise on busy repos.",
    icon: Lightning,
    tags: ["label: ai-review", "assertive", "advisory ≥80"],
    patch: { name: "On-demand reviewer", trigger: "on_label", trigger_label: "ai-review", profile: "assertive", merge_gate: "advisory", score_threshold: 80, tools: ["security"] },
  },
  {
    label: "Design add-on",
    desc: "Review visual changes, themes, and responsive layouts. Connect a sandbox for screenshots.",
    icon: Palette,
    tags: ["UI", "advisory"],
    patch: { name: "Design review", agent_kind: "design", merge_gate: "off", tools: [], chat_enabled: false, memory_enabled: false, autofix: "off" },
  },
];

const BUILTIN_TOOLS = [
  { id: "security", label: "Built-in security & secrets scanner" },
  { id: "ruff", label: "ruff" },
  { id: "eslint", label: "eslint" },
  { id: "tsc", label: "tsc" },
  { id: "clippy", label: "clippy" },
  { id: "gitleaks", label: "gitleaks" },
  { id: "semgrep", label: "semgrep" },
  { id: "actionlint", label: "actionlint" },
];

const BUILTIN_TOOL_IDS = new Set(BUILTIN_TOOLS.map((b) => b.id));

const RUNTIME_LABEL: Record<Agent["runtime_mode"], string> = {
  review_only: "Review only",
  interactive: "Upstash Box",
  ephemeral: "Vercel Sandbox",
};

const TRIGGER_LABEL = (a: Agent) => {
  if (a.trigger === "on_label") return `Label: ${a.trigger_label || "—"}`;
  if (a.trigger === "on_commit") return "Every push";
  return "Manual only";
};

function designSandboxLabel(agent: Agent) {
  const design = agent.design;
  if (design?.enabled === false) return "Paused";
  if (!design?.screenshots || design.sandbox === "none") return "Diff only";
  if (design.sandbox === "vercel") return "Vercel Sandbox";
  if (design.sandbox === "box") return "Upstash Box";
  return RUNTIME_LABEL[agent.runtime_mode];
}

export default function AgentsPage() {
  const api = useApi();
  const q = useQuery(async () => {
    const [agents, appRepos] = await Promise.allSettled([api.agents(), api.appRepos()]);
    if (agents.status === "rejected") throw agents.reason;
    return {
      agents: agents.value,
      installedRepos: appRepos.status === "fulfilled" ? appRepos.value.repositories.map((r) => r.full_name).sort() : [],
    };
  });
  const { busy, run } = useAction();
  const [editing, setEditing] = useState<Agent | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<Agent | null>(null);

  const stats = useMemo(() => {
    const list = q.data?.agents ?? [];
    const repoSet = new Set<string>();
    let requiredGates = 0;
    for (const a of list) {
      if (a.merge_gate === "required") requiredGates += 1;
      for (const r of a.target_repos) repoSet.add(r.toLowerCase());
    }
    return { total: list.length, coveredRepos: repoSet.size, requiredGates };
  }, [q.data]);

  const doDelete = async () => {
    if (!confirmDelete) return;
    const target = confirmDelete;
    const ok = await run(`del:${target.id}`, () => api.deleteAgent(target.id), `Deleted agent “${target.name}”`);
    if (ok) {
      setConfirmDelete(null);
      await q.reload();
    }
  };

  if (q.loading && !q.data) return <PageSkeleton cards={3} />;

  return (
    <div className="grid gap-5">
      <PageTitle
        eyebrow="Platform"
        title="Agents"
        badge={
          q.data ? (
            <StatusPill tone={stats.total > 0 ? "accent" : "neutral"}>
              <span className="font-mono tabular-nums">{stats.total}</span> configured
            </StatusPill>
          ) : undefined
        }
        description="Configure code reviewers and design add-ons for your pull requests."
        actions={
          <Button onClick={() => setEditing({ ...BLANK })}>
            <Plus /> New agent
          </Button>
        }
      />

      {q.error ? (
        <ErrorBox error={q.error} onRetry={q.reload} />
      ) : !q.data?.agents.length ? (
        <Card className="overflow-hidden">
          <Empty
            title="No agents configured yet"
            icon={<Robot />}
            action={
              <Button onClick={() => setEditing({ ...BLANK, ...TEMPLATES[0].patch })}>
                <Plus /> Create balanced reviewer
              </Button>
            }
          >
            Start from a template below or enable a repository on the Repositories page to auto-create a default reviewer.
          </Empty>
          <div className="grid gap-3 border-t border-border/80 bg-surface-subtle/40 p-5 md:grid-cols-3">
            {TEMPLATES.map((tpl) => {
              const Icon = tpl.icon;
              return (
                <button
                  key={tpl.label}
                  type="button"
                  onClick={() => setEditing({ ...BLANK, ...tpl.patch })}
                  className="group flex cursor-pointer flex-col gap-2 rounded-xl border border-border bg-card p-4 text-left transition-colors hover:border-primary/45 hover:bg-surface-elevated"
                >
                  <div className="flex items-center gap-2.5">
                    <span className="flex size-8 shrink-0 items-center justify-center rounded-lg border border-primary/25 bg-primary/10 text-primary-ink">
                      <Icon className="size-4" />
                    </span>
                    <span className="text-sm font-semibold text-foreground group-hover:text-primary-ink">{tpl.label}</span>
                  </div>
                  <p className="text-xs leading-relaxed text-muted-foreground">{tpl.desc}</p>
                  <div className="mt-auto flex flex-wrap gap-1 pt-1">
                    {tpl.tags.map((t) => (
                      <Badge key={t} className="font-mono text-[11px]">
                        {t}
                      </Badge>
                    ))}
                  </div>
                </button>
              );
            })}
          </div>
        </Card>
      ) : (
        <>
          <div className="grid gap-3 sm:grid-cols-3">
            <KpiCard
              label="Active fleet"
              value={stats.total}
              hint="Autonomous review profiles ready on webhooks & manual runs"
              icon={<Robot />}
              tone="accent"
            />
            <KpiCard
              label="Covered repositories"
              value={stats.coveredRepos}
              hint="Unique repositories targeted across all agents"
              icon={<GitFork />}
              tone="info"
            />
            <KpiCard
              label="Required merge gates"
              value={stats.requiredGates}
              hint={stats.requiredGates ? "Agents blocking merge below threshold" : "All agents currently advisory or off"}
              icon={<ShieldCheck />}
              tone={stats.requiredGates ? "warning" : "neutral"}
            />
          </div>

          <div className="grid gap-4 md:grid-cols-2">
            {q.data.agents.map((a) => {
              const gateTone = a.merge_gate === "required" ? "warning" : a.merge_gate === "advisory" ? "success" : "neutral";
              return (
                <Card key={a.id} className="flex flex-col overflow-hidden transition-colors hover:border-border/90">
                  <div className="flex items-start justify-between gap-3 px-5 pt-5">
                    <div className="flex min-w-0 items-start gap-3">
                      <span className="mt-0.5 flex size-9 shrink-0 items-center justify-center rounded-lg border border-primary/25 bg-primary/10 text-primary-ink">
                        <Robot className="size-4" />
                      </span>
                      <div className="min-w-0">
                        <h2 className="truncate text-[15px] font-semibold tracking-tight text-foreground">{a.name}</h2>
                        <div className="mt-1">
                          <CodeChip copyText={a.id} className="text-[11px] text-muted-foreground">
                            {a.id}
                          </CodeChip>
                        </div>
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-0.5">
                      <Button size="xs" variant="ghost" title="Edit agent" aria-label="Edit" onClick={() => setEditing({ ...BLANK, ...a })}>
                        <PencilSimple />
                      </Button>
                      <Button
                        size="xs"
                        variant="ghost"
                        title="Duplicate agent"
                        aria-label="Duplicate"
                        onClick={() => setEditing({ ...BLANK, ...a, id: "", name: `${a.name} (copy)` })}
                      >
                        <Copy />
                      </Button>
                      <Button size="xs" variant="ghost" title="Delete agent" aria-label="Delete" onClick={() => setConfirmDelete(a)}>
                        <Trash />
                      </Button>
                    </div>
                  </div>

                  {/* Structured Policy Strip */}
                  <div className="mx-5 mt-4 grid grid-cols-3 divide-x divide-border/80 rounded-lg border border-border/80 bg-surface-subtle/60">
                    <div className="px-3 py-2">
                      <span className="block text-[11px] text-muted-foreground">Trigger</span>
                      <span className="mt-0.5 block truncate text-xs font-medium text-foreground">{TRIGGER_LABEL(a)}</span>
                    </div>
                    <div className="px-3 py-2">
                      <span className="block text-[11px] text-muted-foreground">{a.agent_kind === "design" ? "Agent type" : "Merge gate"}</span>
                      <span className="mt-0.5 flex items-center gap-1 font-mono text-xs font-medium tabular-nums">
                        <Badge tone={gateTone} dot className="px-1.5 py-0 text-[11px]">
                          {a.agent_kind === "design" ? "Design add-on" : a.merge_gate}
                          {a.agent_kind !== "design" && a.merge_gate !== "off" ? ` ≥${a.score_threshold}` : ""}
                        </Badge>
                      </span>
                    </div>
                    <div className="px-3 py-2">
                      <span className="block text-[11px] text-muted-foreground">{a.agent_kind === "design" ? "Capture" : "Profile / runtime"}</span>
                      <span className="mt-0.5 block truncate text-xs font-medium text-foreground">
                        {a.agent_kind === "design" ? designSandboxLabel(a) : `${a.profile} (${RUNTIME_LABEL[a.runtime_mode]})`}
                      </span>
                    </div>
                  </div>

                  {/* Capabilities & tools */}
                  {a.agent_kind !== "design" && <div className="mt-3.5 flex flex-wrap gap-1.5 px-5">
                    {a.memory_enabled && <Badge tone="info">memory</Badge>}
                    {a.chat_enabled && (
                      <Badge>
                        <ChatText className="size-3" /> @chat
                      </Badge>
                    )}
                    <Badge>autofix: {a.autofix}</Badge>
                    {a.tools.includes("security") && (
                      <Badge tone="accent">
                        <Shield className="size-3" /> security scan
                      </Badge>
                    )}
                    {a.tools
                      .filter((t) => t !== "security")
                      .slice(0, 3)
                      .map((t) => (
                        <Badge key={t} className="font-mono">
                          {t}
                        </Badge>
                      ))}
                    {a.tools.filter((t) => t !== "security").length > 3 && (
                      <Badge className="font-mono">+{a.tools.filter((t) => t !== "security").length - 3} tools</Badge>
                    )}
                    {a.path_instructions.length > 0 && (
                      <Badge className="font-mono tabular-nums">
                        {a.path_instructions.length} path rule{a.path_instructions.length > 1 ? "s" : ""}
                      </Badge>
                    )}
                  </div>}

                  {a.system_prompt && (
                    <div className="mx-5 mt-3 rounded-lg border border-border/70 bg-surface-subtle/40 px-3 py-2 text-xs leading-relaxed text-muted-foreground">
                      <p className="line-clamp-2">“{a.system_prompt}”</p>
                    </div>
                  )}

                  {/* Target repos footer */}
                  <div className="mt-auto pt-4">
                    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/80 bg-surface-subtle/35 px-5 py-3 text-xs">
                      {a.target_repos.length ? (
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-mono font-medium tabular-nums text-foreground">
                            {a.target_repos.length} repo{a.target_repos.length > 1 ? "s" : ""}
                          </span>
                          {a.target_repos.slice(0, 4).map((r) => (
                            <CodeChip key={r} className="text-[11px]">
                              {r}
                            </CodeChip>
                          ))}
                          {a.target_repos.length > 4 && (
                            <span className="font-mono text-[11px] tabular-nums text-muted-foreground">+{a.target_repos.length - 4} more</span>
                          )}
                        </div>
                      ) : (
                        <div className="flex w-full items-center justify-between gap-2 text-muted-foreground">
                          <span>No repositories assigned yet</span>
                          <Button size="xs" variant="ghost" onClick={() => setEditing({ ...BLANK, ...a })}>
                            Assign repos
                          </Button>
                        </div>
                      )}
                    </div>
                  </div>
                </Card>
              );
            })}
          </div>
        </>
      )}

      {editing && (
        <AgentEditor
          initial={editing}
          installedRepos={q.data?.installedRepos ?? []}
          onClose={() => setEditing(null)}
          onSaved={() => (setEditing(null), void q.reload())}
        />
      )}

      <ConfirmDialog
        open={!!confirmDelete}
        onClose={() => setConfirmDelete(null)}
        onConfirm={doDelete}
        title={`Delete agent “${confirmDelete?.name ?? ""}”?`}
        description="Repositories targeted only by this agent will stop receiving automated reviews until assigned to another agent."
        confirmLabel="Delete agent"
        destructive
        busy={confirmDelete ? busy === `del:${confirmDelete.id}` : false}
      />
    </div>
  );
}

function AgentEditor({
  initial,
  installedRepos,
  onClose,
  onSaved,
}: {
  initial: Agent;
  installedRepos: string[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const api = useApi();
  const { busy, run } = useAction();
  const [a, setA] = useState<Agent>(() => ({
    ...initial,
    trigger: initial.agent_kind === "design" && initial.trigger === "manual" ? "on_commit" : initial.trigger,
    tools: initial.tools.filter((t) => BUILTIN_TOOL_IDS.has(t)),
  }));
  const [repos, setRepos] = useState(initial.target_repos.join("\n"));
  const [design, setDesign] = useState(() => ({ ...DEFAULT_DESIGN_SETTINGS, ...initial.design }));
  const [customTools, setCustomTools] = useState(() =>
    initial.tools.filter((t) => !BUILTIN_TOOL_IDS.has(t)).join(", "),
  );
  const set = <K extends keyof Agent>(k: K, v: Agent[K]) => setA((x) => ({ ...x, [k]: v }));

  const repoList = repos
    .split(/[\s,]+/)
    .map((r) => r.trim())
    .filter(Boolean);
  const repoSet = new Set(repoList.map((r) => r.toLowerCase()));
  const badRepos = repoList.filter((r) => !isValidRepo(r));
  const isNew = !initial.id;
  const isDesign = a.agent_kind === "design";
  const valid = Boolean(a.name.trim()) && !badRepos.length && (a.trigger !== "on_label" || Boolean(a.trigger_label?.trim()));

  const toggleInstalledRepo = (name: string) => {
    const low = name.toLowerCase();
    const next = repoSet.has(low) ? repoList.filter((r) => r.toLowerCase() !== low) : [...repoList, name];
    setRepos(next.join("\n"));
  };

  const toggleTool = (toolId: string) => {
    const has = a.tools.includes(toolId);
    set("tools", has ? a.tools.filter((t) => t !== toolId) : [...a.tools, toolId]);
  };

  const save = async () => {
    const builtinTools = a.tools.filter((t) => BUILTIN_TOOL_IDS.has(t));
    const extraTools = customTools
      .split(/[\s,]+/)
      .map((t) => t.trim().toLowerCase())
      .filter(Boolean);
    const body: Agent = {
      ...a,
      name: a.name.trim(),
      target_repos: Array.from(new Set(repoList)),
      tools: Array.from(new Set([...builtinTools, ...extraTools])),
      trigger_label: a.trigger === "on_label" ? (a.trigger_label ?? "").trim() : null,
      path_instructions: a.path_instructions.filter((p) => p.path.trim() && p.instructions.trim()),
    };
    if (isDesign) {
      body.design = {
        ...design,
        max_screenshots: normalizeMaxScreenshots(design.max_screenshots),
        routes: design.routes.map((route) => route.trim()).filter(Boolean),
        ui_globs: design.ui_globs.map((glob) => glob.trim()).filter(Boolean),
        preview_url: design.preview_url.trim() || DEFAULT_DESIGN_SETTINGS.preview_url,
      };
      body.merge_gate = "off";
      body.autofix = "off";
      body.chat_enabled = false;
      body.memory_enabled = false;
      body.tools = [];
    }
    const out = await run("save", () => (isNew ? api.createAgent(body) : api.updateAgent(body)), isNew ? "Agent created" : "Agent saved");
    if (out) onSaved();
  };

  return (
    <Dialog
      open
      onClose={onClose}
      title={isNew ? "New agent" : `Edit ${initial.name}`}
      description={isDesign ? "Design add-ons post an advisory review on UI changes." : undefined}
      wide
    >
      <form
        className="grid gap-5"
        onSubmit={(e) => {
          e.preventDefault();
          if (valid) void save();
        }}
      >
        {isNew && (
          <div className="grid gap-2">
            <span className="text-xs font-medium text-muted-foreground">Quick-start templates</span>
            <div className="grid gap-2 sm:grid-cols-3">
              {TEMPLATES.map((tpl) => {
                const Icon = tpl.icon;
                return (
                  <button
                    key={tpl.label}
                    type="button"
                    onClick={() => {
                      const patchTools = tpl.patch.tools;
                      setA((prev) => ({
                        ...prev,
                        agent_kind: "code",
                        ...tpl.patch,
                        ...(tpl.patch.agent_kind === "design" && prev.trigger === "manual" ? { trigger: "on_commit" } : {}),
                        ...(patchTools ? { tools: patchTools.filter((t) => BUILTIN_TOOL_IDS.has(t)) } : {}),
                      }));
                      if (patchTools) {
                        setCustomTools(patchTools.filter((t) => !BUILTIN_TOOL_IDS.has(t)).join(", "));
                      }
                    }}
                    className="flex cursor-pointer flex-col gap-1 rounded-lg border border-border bg-surface-subtle/60 px-3 py-2.5 text-left text-xs transition-colors hover:border-primary/45 hover:bg-surface-elevated"
                  >
                    <span className="flex items-center gap-1.5 font-semibold text-foreground">
                      <Icon className="size-3.5 text-primary-ink" /> {tpl.label}
                    </span>
                    <span className="line-clamp-2 text-[11px] leading-relaxed text-muted-foreground">{tpl.desc}</span>
                  </button>
                );
              })}
            </div>
          </div>
        )}

        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Agent name">
            <Input value={a.name} onChange={(e) => set("name", e.target.value)} placeholder="Core reviewer" required maxLength={80} />
          </Field>
          {isNew && (
            <Field label="Agent type">
              <Select value={a.agent_kind ?? "code"} onChange={(e) => {
                const kind = e.target.value as Agent["agent_kind"];
                setA((previous) => ({
                  ...previous,
                  agent_kind: kind,
                  trigger: kind === "design" && previous.trigger === "manual" ? "on_commit" : previous.trigger,
                }));
              }}>
                <option value="code">Code reviewer</option>
                <option value="design">Design add-on</option>
              </Select>
            </Field>
          )}
          <Field label="Trigger">
            <Select value={a.trigger} onChange={(e) => set("trigger", e.target.value as Agent["trigger"])}>
              <option value="on_commit">Every push to a PR</option>
              <option value="on_label">When a label is added</option>
              {!isDesign && <option value="manual">Manual only</option>}
            </Select>
          </Field>
          {a.trigger === "on_label" && (
            <Field label="Trigger label">
              <Input value={a.trigger_label ?? ""} onChange={(e) => set("trigger_label", e.target.value)} placeholder="ai-review" className="font-mono" />
            </Field>
          )}
          {!isDesign && <>
          <Field label="Review profile" hint="chill = fewer, high-confidence comments · assertive = thorough">
            <Select value={a.profile} onChange={(e) => set("profile", e.target.value as Agent["profile"])}>
              <option value="chill">chill (recommended)</option>
              <option value="assertive">assertive</option>
            </Select>
          </Field>
          <Field label="Merge gate" hint="required = failing GitHub Check Run below threshold">
            <Select value={a.merge_gate} onChange={(e) => set("merge_gate", e.target.value as Agent["merge_gate"])}>
              <option value="off">off</option>
              <option value="advisory">advisory (neutral check)</option>
              <option value="required">required (blocks merge)</option>
            </Select>
          </Field>
          <Field label={`Score threshold: ${a.score_threshold}/100`}>
            <div className="flex h-9 items-center gap-2.5 rounded-lg border border-input bg-surface-subtle/80 px-3">
              <input
                type="range"
                min={0}
                max={100}
                value={a.score_threshold}
                onChange={(e) => set("score_threshold", Number(e.target.value))}
                className="flex-1 accent-primary"
              />
              <span className="w-8 text-right font-mono text-xs font-semibold tabular-nums text-foreground">{a.score_threshold}</span>
            </div>
          </Field>
          <Field label="Autofix mode">
            <Select value={a.autofix} onChange={(e) => set("autofix", e.target.value as Agent["autofix"])}>
              <option value="off">off</option>
              <option value="suggest">committable suggestion blocks</option>
              <option value="stacked">stacked fix PR</option>
              <option value="push">push to PR branch</option>
            </Select>
          </Field>
          <Field label="Execution runtime">
            <Select value={a.runtime_mode} onChange={(e) => set("runtime_mode", e.target.value as Agent["runtime_mode"])}>
              <option value="review_only">review only (zero sandbox quota)</option>
              <option value="interactive">interactive (Upstash Box)</option>
              <option value="ephemeral">ephemeral (Vercel Sandbox)</option>
            </Select>
          </Field>
          </>}
        </div>

        {isDesign && <DesignSettingsFields value={design} onChange={setDesign} />}

        {!isDesign && <>
        <div className="flex flex-wrap gap-x-6 gap-y-3 rounded-lg border border-border/80 bg-surface-subtle/60 px-4 py-3 text-sm">
          <label className="flex cursor-pointer items-center gap-2 text-foreground">
            <Switch checked={a.memory_enabled} onChange={(v) => set("memory_enabled", v)} label="Repo memory" /> Repo memory
          </label>
          <label className="flex cursor-pointer items-center gap-2 text-foreground">
            <Switch checked={a.chat_enabled} onChange={(v) => set("chat_enabled", v)} label="@pr-agent chat" /> @pr-agent PR chat
          </label>
        </div>

        <div className="grid gap-2">
          <div className="flex items-center gap-1.5 text-xs font-medium text-foreground/90">
            <Wrench className="size-3.5 text-muted-foreground" />
            <span>Scanners & tools</span>
          </div>
          <div className="flex flex-wrap gap-1.5">
            {BUILTIN_TOOLS.map((t) => {
              const active = a.tools.includes(t.id);
              return (
                <button
                  key={t.id}
                  type="button"
                  onClick={() => toggleTool(t.id)}
                  className={cn(
                    "cursor-pointer rounded-full border px-2.5 py-1 text-xs font-medium transition-colors",
                    active
                      ? "border-primary/60 bg-primary/12 text-primary-ink"
                      : "border-border bg-surface-subtle/60 text-muted-foreground hover:border-border/90 hover:text-foreground",
                  )}
                >
                  {active ? "✓ " : "+ "}
                  {t.label}
                </button>
              );
            })}
          </div>
          <Input value={customTools} onChange={(e) => setCustomTools(e.target.value)} placeholder="Other custom tools (comma-separated)…" className="mt-1 font-mono" />
        </div>
        </>}

        <div className="grid gap-2">
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-medium text-foreground/90">Target repositories</span>
            <span className="font-mono text-[11px] tabular-nums text-muted-foreground">{repoList.length} selected</span>
          </div>
          {installedRepos.length > 0 && (
            <div className="flex max-h-28 flex-wrap gap-1.5 overflow-y-auto rounded-lg border border-border/80 bg-surface-subtle/50 p-2.5">
              {installedRepos.map((r) => {
                const active = repoSet.has(r.toLowerCase());
                return (
                  <button
                    key={r}
                    type="button"
                    onClick={() => toggleInstalledRepo(r)}
                    className={cn(
                      "cursor-pointer rounded-md border px-2 py-0.5 font-mono text-xs transition-colors",
                      active
                        ? "border-primary/60 bg-primary/12 text-primary-ink"
                        : "border-border bg-card text-muted-foreground hover:text-foreground",
                    )}
                  >
                    {active ? "✓ " : "+ "}
                    {r}
                  </button>
                );
              })}
            </div>
          )}
          <Field label="" hint={badRepos.length ? <span className="text-destructive">Invalid: {badRepos.join(", ")}</span> : "Enter owner/name, one per line. Leave empty to target all repositories."}>
            <Textarea value={repos} onChange={(e) => setRepos(e.target.value)} placeholder="octo/api" className="font-mono text-xs" />
          </Field>
        </div>

        {!isDesign && <>
        <Field label="Extra review instructions">
          <Textarea value={a.system_prompt} onChange={(e) => set("system_prompt", e.target.value)} placeholder="Anything the reviewer should always enforce across these repositories." />
        </Field>

        <div className="grid gap-2">
          <div className="flex items-center justify-between">
            <span className="flex items-center gap-1.5 text-xs font-medium text-foreground/90">
              <Terminal className="size-3.5 text-muted-foreground" />
              Path-specific instructions
            </span>
            <Button type="button" size="xs" variant="outline" onClick={() => set("path_instructions", [...a.path_instructions, { path: "", instructions: "" }])}>
              <Plus /> Add rule
            </Button>
          </div>
          {a.path_instructions.map((p, i) => (
            <div key={i} className="grid gap-2 sm:grid-cols-[12rem_1fr_auto]">
              <Input
                placeholder="src/**/*.ts"
                value={p.path}
                onChange={(e) => set("path_instructions", a.path_instructions.map((x, j) => (j === i ? { ...x, path: e.target.value } : x)))}
                className="font-mono text-xs"
              />
              <Input
                placeholder="Instructions for matching files"
                value={p.instructions}
                onChange={(e) => set("path_instructions", a.path_instructions.map((x, j) => (j === i ? { ...x, instructions: e.target.value } : x)))}
              />
              <Button type="button" size="sm" variant="ghost" aria-label="Remove" onClick={() => set("path_instructions", a.path_instructions.filter((_, j) => j !== i))}>
                <Trash />
              </Button>
            </div>
          ))}
        </div>
        </>}

        <div className="flex justify-end gap-2 border-t border-border/80 pt-4">
          <Button type="button" variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" disabled={!valid} busy={busy === "save"}>
            {isNew ? "Create agent" : "Save changes"}
          </Button>
        </div>
      </form>
    </Dialog>
  );
}
