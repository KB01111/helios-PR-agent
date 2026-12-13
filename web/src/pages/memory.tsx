import {
  Archive,
  BookOpen,
  Brain,
  Buildings,
  Check,
  Checks,
  Clock,
  DownloadSimple,
  FileMagnifyingGlass,
  Flask,
  Gauge,
  GitMerge,
  GithubLogo,
  LinkSimple,
  List,
  MagnifyingGlass,
  PencilSimple,
  Plus,
  Pulse,
  ShieldCheck,
  ShieldWarning,
  Sparkle,
  Stack,
  Trash,
  TreeStructure,
  UploadSimple,
  Warning,
} from "@phosphor-icons/react";
import { useEffect, useMemo, useRef, useState } from "react";
import { PageTitle } from "@/components/page";
import { AddRepoUrlDialog, RepoPicker } from "@/components/repo-picker";
import {
  Badge,
  Button,
  Card,
  CardHeader,
  CodeChip,
  ConfirmDialog,
  CopyButton,
  Dialog,
  Empty,
  ErrorBox,
  Field,
  FilterBar,
  Input,
  KpiCard,
  PageSkeleton,
  ProgressBar,
  SectionCard,
  SegmentedControl,
  Select,
  Spinner,
  StatusPill,
  Switch,
  Tabs,
  Textarea,
  buttonClasses,
  cn,
  relTime,
  useAction,
  useToast,
} from "@/components/ui";
import {
  isValidRepo,
  useApi,
  useQuery,
  type Analytics,
  type MemoryEntry,
  type MemoryHygieneReport,
  type MemoryList,
  type MemoryRecallResult,
} from "@/lib/api";
import { navigate, useSearchParam } from "@/lib/router";
import { buildRepoOptions, enableRepos } from "@/lib/repos";

const KIND_LABEL: Record<MemoryEntry["kind"], string> = {
  learning: "learning",
  dismissed_pattern: "dismissed pattern",
  repo_fact: "repo fact",
  incident: "incident",
};

const KIND_TONE: Record<MemoryEntry["kind"], "info" | "neutral" | "warning" | "danger"> = {
  learning: "info",
  dismissed_pattern: "neutral",
  repo_fact: "warning",
  incident: "danger",
};

type ConfidenceBand = "all" | "high" | "medium" | "low";
type WorkspaceMode = "rules" | "recall" | "hygiene";
type MemoryScope = "repo" | "org";

function normalizeConfidence(c: number): number {
  if (!Number.isFinite(c)) return 0;
  return Math.max(0, Math.min(100, Math.round(c <= 1 ? c * 100 : c)));
}

function confidenceTone(pct: number): "success" | "info" | "warning" | "neutral" {
  if (pct >= 80) return "success";
  if (pct >= 50) return "info";
  if (pct >= 30) return "warning";
  return "neutral";
}

function samplePathFromGlob(glob: string): string {
  const g = glob.trim().replace(/\\/g, "/").replace(/^\.?\//, "");
  if (!g || g === "**" || g === "**/*" || g === "*") return "src/index.ts";
  return g
    .replace(/\*\*\//g, "core/")
    .replace(/\*\*/g, "handler.ts")
    .replace(/\*\.([a-z0-9]+)/gi, "example.$1")
    .replace(/\*/g, "sample")
    .replace(/\?/g, "a");
}

export default function MemoryPage() {
  const api = useApi();
  const q = useQuery(async () => {
    const [agents, appRepos] = await Promise.allSettled([api.agents(), api.appRepos()]);
    if (agents.status === "rejected") throw agents.reason;
    return {
      agents: agents.value,
      appRepos: appRepos.status === "fulfilled" ? appRepos.value : null,
    };
  });
  const [repo, setRepo] = useSearchParam("repo");
  const [scope, setScope] = useState<MemoryScope>("repo");
  const [addUrl, setAddUrl] = useState<{ open: boolean; initial?: string }>({ open: false });
  const addQueue = useRef(Promise.resolve());

  const agents = q.data?.agents ?? [];
  const appRepos = q.data?.appRepos ?? null;
  const installUrl = appRepos?.install_url ?? null;
  const validRepoParam = repo && isValidRepo(repo) ? repo : "";
  const appRepoList = appRepos?.repositories ?? null;
  const options = useMemo(
    () => buildRepoOptions(agents, appRepoList, validRepoParam || undefined),
    [agents, appRepoList, validRepoParam],
  );
  const repos = options.map((o) => o.name);
  const current =
    options.find((o) => validRepoParam && o.name.toLowerCase() === validRepoParam.toLowerCase())?.name ??
    (validRepoParam || repos[0] || "");

  const handleAdd = (repoName: string) => {
    const addition = addQueue.current.then(async () => {
      // Fetch after the previous write so the merged repo list includes it.
      const freshAgents = await api.agents();
      await enableRepos(api, freshAgents, [repoName]);
      await q.reload();
      setRepo(repoName);
    });
    // Keep the queue usable while still returning failures to the caller.
    addQueue.current = addition.catch(() => {});
    return addition;
  };
  const openAddUrl = (initial?: string) => setAddUrl({ open: true, initial });
  const handleAddViaUrl = async (repoName: string) => {
    const existing = options.find((o) => o.name.toLowerCase() === repoName.toLowerCase());
    if (existing?.enabled || (existing?.installed && existing.archived)) {
      setRepo(existing.name);
      return;
    }
    await handleAdd(existing?.name ?? repoName);
  };

  if (q.loading && !q.data) return <PageSkeleton cards={4} />;

  return (
    <div className="grid gap-6">
      <PageTitle
        eyebrow="Intelligence"
        title="Repo memory"
        description="Conventions, architecture facts, incidents, and dismissed false-positive patterns remembered across every pull request review."
        actions={
          <>
            {current && (
              <Button variant="outline" size="sm" onClick={() => navigate(`/wiki?repo=${encodeURIComponent(current)}`)}>
                <BookOpen /> Repo Wiki
              </Button>
            )}
            <RepoPicker
              value={current}
              options={options}
              loading={q.loading}
              disabled={!!q.error}
              installUrl={installUrl}
              onSelect={setRepo}
              onAdd={handleAdd}
              onAddViaUrl={openAddUrl}
            />
            <Button variant="outline" size="sm" disabled={!!q.error} onClick={() => openAddUrl()}>
              <LinkSimple /> Add via URL
            </Button>
          </>
        }
        meta={
          <div className="flex flex-wrap items-center gap-3">
            <SegmentedControl
              value={scope}
              onChange={setScope}
              items={[
                { value: "repo", label: "Repository memory", icon: <Brain /> },
                { value: "org", label: "Org-wide shared memory", icon: <Buildings /> },
              ]}
            />
          </div>
        }
      />

      {q.error ? (
        <ErrorBox error={q.error} onRetry={q.reload} />
      ) : scope === "org" ? (
        <OrgSharedMemory currentRepo={current} repos={repos} onSwitchToRepo={() => setScope("repo")} />
      ) : current ? (
        <RepoMemory repo={current} key={current} />
      ) : (
        <Card>
          <Empty
            title="No repository selected"
            icon={<Brain />}
            action={
              <>
                <Button variant="outline" size="sm" onClick={() => openAddUrl()}>
                  <LinkSimple /> Add via URL
                </Button>
                {installUrl && (
                  <a href={installUrl} target="_blank" rel="noreferrer" className={buttonClasses("outline", "sm")}>
                    <GithubLogo /> Install on GitHub
                  </a>
                )}
                <Button variant="outline" size="sm" onClick={() => navigate("/repos")}>
                  View repositories
                </Button>
              </>
            }
          >
            Search your installed repositories above, paste a repo URL to add one, or enable a repository on the
            Repositories page.
          </Empty>
        </Card>
      )}

      <AddRepoUrlDialog
        open={addUrl.open}
        initialValue={addUrl.initial}
        options={options}
        installUrl={installUrl}
        targetAgentName={agents[0]?.name ?? null}
        onClose={() => setAddUrl((s) => ({ ...s, open: false }))}
        onSubmit={handleAddViaUrl}
      />
    </div>
  );
}

function OrgSharedMemory({
  currentRepo,
  repos,
  onSwitchToRepo,
}: {
  currentRepo: string;
  repos: string[];
  onSwitchToRepo: () => void;
}) {
  const api = useApi();
  const { busy, run } = useAction();

  const orgs = useMemo(() => {
    const s = new Set<string>();
    for (const r of repos) {
      const owner = r.split("/")[0];
      if (owner) s.add(owner);
    }
    if (currentRepo) {
      const owner = currentRepo.split("/")[0];
      if (owner) s.add(owner);
    }
    return [...s].sort();
  }, [repos, currentRepo]);

  const [selectedOrg, setSelectedOrg] = useState(() => (currentRepo ? currentRepo.split("/")[0] : orgs[0] || ""));
  const activeOrg = selectedOrg || orgs[0] || "";

  const [text, setText] = useState("");
  const [kind, setKind] = useState<MemoryEntry["kind"]>("learning");
  const [globs, setGlobs] = useState("**");
  const [blocking, setBlocking] = useState(false);

  const q = useQuery(
    async () => (activeOrg ? api.orgMemory(activeOrg) : { org: "", items: [] }),
    [activeOrg],
  );

  const act = async <T,>(key: string, fn: () => Promise<T>, ok: string) => {
    const done = (await run(key, fn, ok)) !== undefined;
    if (done) await q.reload();
    return done;
  };

  // useQuery keeps the previous org's data while the new org loads; never
  // render or mutate another organization's rules under the active selector.
  const orgData = q.data?.org === activeOrg ? q.data : null;
  const items = orgData?.items ?? [];

  return (
    <div className="grid gap-5">
      <Card className="flex flex-wrap items-center justify-between gap-4 border-primary/25 p-5">
        <div className="flex min-w-0 items-start gap-3">
          <div className="flex size-10 shrink-0 items-center justify-center rounded-xl border border-primary/25 bg-primary/10 text-primary-ink">
            <Buildings className="size-5" />
          </div>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-base font-semibold tracking-tight text-foreground">Org-wide shared memory</h2>
              <StatusPill tone="success">Live inheritance</StatusPill>
            </div>
            <p className="mt-1 max-w-2xl text-sm leading-relaxed text-muted-foreground">
              Rules saved here are automatically inherited during PR reviews for every repository under{" "}
              <code className="font-mono">{activeOrg || "your organization"}</code>. Repo-specific rules override identical org rules.
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {orgs.length > 0 && (
            <Select
              value={activeOrg}
              onChange={(e) => setSelectedOrg(e.target.value)}
              aria-label="Select organization"
              className="min-w-40"
            >
              {orgs.map((o) => (
                <option key={o} value={o}>
                  {o}
                </option>
              ))}
            </Select>
          )}
          <Button variant="outline" size="sm" onClick={onSwitchToRepo}>
            Back to repository memory
          </Button>
        </div>
      </Card>

      {!activeOrg ? (
        <Card>
          <Empty title="No organization detected" icon={<Buildings />}>
            Connect a repository first so PR Agent knows which GitHub organization or owner namespace to scope shared rules to.
          </Empty>
        </Card>
      ) : q.error ? (
        <ErrorBox error={q.error} onRetry={q.reload} />
      ) : (
        <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_21.5rem]">
          <SectionCard
            title={`Shared standards for ${activeOrg}`}
            description="Active rules cascade into every review and recall simulation across this organization."
            icon={<ShieldCheck />}
            badge={<Badge tone="info" className="tabular-nums">{items.length}</Badge>}
            padded={false}
          >
            {q.loading && !orgData ? (
              <div className="p-6">
                <Spinner label={`Loading org rules for ${activeOrg}…`} />
              </div>
            ) : !items.length ? (
              <Empty title={`No org-wide rules for ${activeOrg} yet`} icon={<Buildings />}>
                Add security baselines, logging standards, or architectural invariants on the right to inherit them across all repositories in{" "}
                <code>{activeOrg}</code>.
              </Empty>
            ) : (
              <ul className="divide-y divide-border/70">
                {items.map((rule) => {
                  const pct = normalizeConfidence(rule.confidence);
                  return (
                    <li key={rule.id} className="flex items-start justify-between gap-3 px-5 py-4">
                      <div className="min-w-0 flex-1 grid gap-2">
                        <p className="text-sm leading-relaxed text-foreground">{rule.text}</p>
                        <div className="flex flex-wrap items-center gap-1.5 text-xs">
                          <Badge tone={KIND_TONE[rule.kind] ?? "info"}>{KIND_LABEL[rule.kind] ?? rule.kind}</Badge>
                          {rule.blocking && <Badge tone="danger">blocking</Badge>}
                          {rule.status !== "active" && <Badge tone="neutral">{rule.status}</Badge>}
                          {rule.scope_globs.map((g) => (
                            <CodeChip key={g}>{g}</CodeChip>
                          ))}
                          <Badge tone={confidenceTone(pct)} className="tabular-nums">
                            {pct}%
                          </Badge>
                          <span className="font-mono text-[11px] text-muted-foreground">{rule.hits} hits</span>
                        </div>
                      </div>
                      <div className="flex shrink-0 items-center gap-1">
                        <Button
                          size="xs"
                          variant="ghost"
                          title={rule.status === "archived" ? "Restore" : "Archive"}
                          busy={busy === `org-st:${rule.id}`}
                          onClick={() =>
                            act(
                              `org-st:${rule.id}`,
                              () => api.patchOrgMemory(activeOrg, rule.id, { status: rule.status === "archived" ? "active" : "archived" }),
                              rule.status === "archived" ? "Org rule restored" : "Org rule archived",
                            )
                          }
                        >
                          <Archive />
                        </Button>
                        <Button
                          size="xs"
                          variant="ghost"
                          title="Delete org rule"
                          busy={busy === `org-rm:${rule.id}`}
                          onClick={() =>
                            act(`org-rm:${rule.id}`, () => api.deleteOrgMemory(activeOrg, rule.id), "Deleted org rule")
                          }
                        >
                          <Trash />
                        </Button>
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}
          </SectionCard>

          <Card className="h-fit lg:sticky lg:top-20">
            <CardHeader
              title="Add org-wide rule"
              description={`Applies to all repos under ${activeOrg}.`}
              icon={<Plus />}
            />
            <form
              className="grid gap-3.5 p-4"
              onSubmit={(e) => {
                e.preventDefault();
                if (!text.trim()) return;
                const submittedText = text.trim();
                const scope_globs = globs.split(",").map((g) => g.trim()).filter(Boolean);
                void act(
                  "org-add",
                  () =>
                    api.addOrgMemory(activeOrg, {
                      kind,
                      text: submittedText,
                      scope_globs: scope_globs.length ? scope_globs : ["**"],
                      blocking,
                      confidence: 0.9,
                    }),
                  `Saved org-wide rule for ${activeOrg}`,
                ).then((done) => {
                  // Do not clear text the user typed for a different request
                  // or organization while this save was in flight.
                  if (done) setText((current) => (current.trim() === submittedText ? "" : current));
                });
              }}
            >
              <Field label="Organization rule">
                <Textarea
                  value={text}
                  onChange={(e) => setText(e.target.value)}
                  placeholder="Never log raw JWTs, OAuth tokens, or API keys in structured logs."
                  maxLength={2000}
                />
              </Field>
              <Field label="Kind">
                <Select value={kind} onChange={(e) => setKind(e.target.value as MemoryEntry["kind"])}>
                  {Object.entries(KIND_LABEL).map(([k, v]) => (
                    <option key={k} value={k}>
                      {v}
                    </option>
                  ))}
                </Select>
              </Field>
              <Field label="Applies to" hint="Comma-separated globs across repos">
                <Input value={globs} onChange={(e) => setGlobs(e.target.value)} className="font-mono text-xs" />
              </Field>
              <label className="flex items-center justify-between gap-2 rounded-lg border border-border/80 bg-surface-subtle/60 px-3 py-2.5 text-xs">
                <span>Blocks merge readiness across org</span>
                <Switch checked={blocking} onChange={setBlocking} label="Blocking" />
              </label>
              <Button type="submit" disabled={!text.trim()} busy={busy === "org-add"}>
                <Plus /> Save org rule
              </Button>
            </form>
          </Card>
        </div>
      )}
    </div>
  );
}

interface RepoMemoryData {
  memory: MemoryList;
  analytics: Analytics | null;
}

function RepoMemory({ repo }: { repo: string }) {
  const api = useApi();
  const toast = useToast();
  const q = useQuery<RepoMemoryData>(async () => {
    const [memRes, anaRes] = await Promise.allSettled([api.memory(repo), api.analytics(repo)]);
    if (memRes.status === "rejected") throw memRes.reason;
    return {
      memory: memRes.value,
      analytics: anaRes.status === "fulfilled" ? anaRes.value : null,
    };
  }, [repo]);
  const { busy, run } = useAction();

  // Workspace mode & view states
  const [mode, setMode] = useState<WorkspaceMode>("rules");
  const [show, setShow] = useState<"active" | "pending" | "archived">("active");
  const [kindFilter, setKindFilter] = useState<"all" | MemoryEntry["kind"]>("all");
  const [confFilter, setConfFilter] = useState<ConfidenceBand>("all");
  const [viewLayout, setViewLayout] = useState<"list" | "grouped">("list");
  const [search, setSearch] = useState("");

  // Bulk selection state
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [confirmBulkDelete, setConfirmBulkDelete] = useState(false);

  // Create form state
  const [text, setText] = useState("");
  const [kind, setKind] = useState<MemoryEntry["kind"]>("learning");
  const [globs, setGlobs] = useState("**");
  const [blocking, setBlocking] = useState(false);

  // Recall Simulator state
  const [recallPath, setRecallPath] = useState("");
  const [recallSnippet, setRecallSnippet] = useState("");
  const [recallIncludePending, setRecallIncludePending] = useState(true);

  // Dialog states
  const [editing, setEditing] = useState<MemoryEntry | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<MemoryEntry | null>(null);
  const [importOpen, setImportOpen] = useState(false);
  const [importJson, setImportJson] = useState("");
  const [mdPreview, setMdPreview] = useState<string | null>(null);
  // Bumped after every memory mutation so the hygiene panel reloads its own query.
  const [memoryVersion, setMemoryVersion] = useState(0);

  // Clear stale selections when switching status tabs or repo
  useEffect(() => {
    setSelectedIds([]);
  }, [show, repo]);

  const act = async <T,>(key: string, fn: () => Promise<T>, ok: string) => {
    const done = (await run(key, fn, ok)) !== undefined;
    if (done) {
      await q.reload();
      setMemoryVersion((v) => v + 1);
    }
    return done;
  };

  const openMd = async () => {
    const out = await run("md", () => api.memoryMarkdown(repo));
    if (out) setMdPreview(out.markdown);
  };

  const downloadFile = (content: string, filename: string, mime: string) => {
    const url = URL.createObjectURL(new Blob([content], { type: mime }));
    const a = Object.assign(document.createElement("a"), { href: url, download: filename });
    a.click();
    URL.revokeObjectURL(url);
  };

  const exportJson = () => {
    const payload = (q.data?.memory.items ?? []).map(({ kind: k, text: t, scope_globs, blocking: b, status, confidence }) => ({
      kind: k,
      text: t,
      scope_globs,
      blocking: b,
      status,
      confidence,
    }));
    downloadFile(JSON.stringify(payload, null, 2), `${repo.replace("/", "-")}-memory.json`, "application/json");
    toast(`Exported ${payload.length} entries as JSON`);
  };

  const approveAllPending = async (pendingItems: MemoryEntry[]) => {
    const ok = await run(
      "approve-all",
      async () => {
        for (const item of pendingItems) await api.approveMemory(repo, item.id);
        return true;
      },
      `Approved ${pendingItems.length} pending entr${pendingItems.length === 1 ? "y" : "ies"}`,
    );
    if (ok) {
      setSelectedIds([]);
      await q.reload();
    }
  };

  if (q.loading && !q.data) return <Spinner label={`Loading memory for ${repo}…`} />;
  if (q.error) return <ErrorBox error={q.error} onRetry={q.reload} />;

  const items = q.data!.memory.items;
  const profile = q.data!.memory.profile;
  const analytics = q.data!.analytics;

  const counts = { active: 0, pending: 0, archived: 0 };
  items.forEach((m) => counts[m.status]++);
  const activeItems = items.filter((m) => m.status === "active");
  const pendingItems = items.filter((m) => m.status === "pending");
  const blockingActiveCount = activeItems.filter((m) => m.blocking).length;

  const confPool = activeItems.length ? activeItems : items;
  const avgConfidence = confPool.length
    ? Math.round(confPool.reduce((acc, m) => acc + normalizeConfidence(m.confidence), 0) / confPool.length)
    : null;
  const highConfCount = confPool.filter((m) => normalizeConfidence(m.confidence) >= 80).length;
  const totalHits = items.reduce((acc, m) => acc + m.hits, 0);

  const visible = items.filter((m) => {
    if (m.status !== show) return false;
    if (kindFilter !== "all" && m.kind !== kindFilter) return false;
    const pct = normalizeConfidence(m.confidence);
    if (confFilter === "high" && pct < 80) return false;
    if (confFilter === "medium" && (pct < 50 || pct >= 80)) return false;
    if (confFilter === "low" && pct >= 50) return false;
    if (!search.trim()) return true;
    const needle = search.trim().toLowerCase();
    return (
      m.text.toLowerCase().includes(needle) ||
      m.scope_globs.some((g) => g.toLowerCase().includes(needle)) ||
      m.source.toLowerCase().includes(needle)
    );
  });

  const visibleIdSet = new Set(visible.map((m) => m.id));
  const selectedVisible = visible.filter((m) => selectedIds.includes(m.id));
  const selectedPending = selectedVisible.filter((m) => m.status === "pending");
  const selectedArchivable = selectedVisible.filter((m) => m.status !== "archived");
  const allVisibleSelected = visible.length > 0 && selectedVisible.length === visible.length;

  const toggleSelect = (id: string) => {
    setSelectedIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  const toggleSelectAllVisible = () => {
    if (allVisibleSelected) {
      setSelectedIds((prev) => prev.filter((id) => !visibleIdSet.has(id)));
    } else {
      setSelectedIds((prev) => [...new Set([...prev, ...visible.map((m) => m.id)])]);
    }
  };

  const bulkApprove = async () => {
    if (!selectedPending.length) return;
    const ok = await run(
      "bulk-approve",
      async () => {
        for (const item of selectedPending) await api.approveMemory(repo, item.id);
        return true;
      },
      `Approved ${selectedPending.length} selected entr${selectedPending.length === 1 ? "y" : "ies"}`,
    );
    if (ok) {
      setSelectedIds([]);
      await q.reload();
    }
  };

  const bulkArchive = async () => {
    if (!selectedArchivable.length) return;
    const ok = await run(
      "bulk-archive",
      async () => {
        for (const item of selectedArchivable) await api.patchMemory(repo, item.id, { status: "archived" });
        return true;
      },
      `Archived ${selectedArchivable.length} selected entr${selectedArchivable.length === 1 ? "y" : "ies"}`,
    );
    if (ok) {
      setSelectedIds([]);
      await q.reload();
    }
  };

  const bulkDelete = async () => {
    if (!selectedVisible.length) return;
    const ok = await run(
      "bulk-delete",
      async () => {
        for (const item of selectedVisible) await api.deleteMemory(repo, item.id);
        return true;
      },
      `Deleted ${selectedVisible.length} selected entr${selectedVisible.length === 1 ? "y" : "ies"}`,
    );
    if (ok) {
      setConfirmBulkDelete(false);
      setSelectedIds([]);
      await q.reload();
    }
  };

  const groupedVisible = (() => {
    const map = new Map<string, MemoryEntry[]>();
    for (const m of visible) {
      const key = m.scope_globs[0] || "**";
      const arr = map.get(key) ?? [];
      arr.push(m);
      map.set(key, arr);
    }
    return [...map.entries()].sort((a, b) => {
      if (a[0] === "**") return -1;
      if (b[0] === "**") return 1;
      return b[1].length - a[1].length;
    });
  })();

  const openInRecall = (entry: MemoryEntry) => {
    setRecallPath(samplePathFromGlob(entry.scope_globs[0] || "**"));
    setMode("recall");
  };

  return (
    <>
      {/* Live Memory Health & Signal KPI Strip */}
      <div className="kpi-strip grid grid-cols-2 lg:grid-cols-5">
        <KpiCard
          label="Active learnings"
          value={counts.active}
          hint={blockingActiveCount > 0 ? `${blockingActiveCount} blocking merge` : `${totalHits} total rule hits`}
          icon={<Brain />}
          tone="info"
          onClick={() => {
            setMode("rules");
            setShow("active");
          }}
        />
        <KpiCard
          label="Pending approvals"
          value={counts.pending}
          hint={counts.pending > 0 ? "Click to review & approve" : "Queue is clear"}
          icon={<Checks />}
          tone={counts.pending > 0 ? "warning" : "success"}
          delta={counts.pending > 0 ? { label: "Needs triage", tone: "warning" } : undefined}
          onClick={() => {
            setMode("rules");
            setShow("pending");
          }}
        />
        <KpiCard
          label="Avg confidence"
          value={avgConfidence !== null ? `${avgConfidence}%` : "—"}
          hint={confPool.length ? `${highConfCount}/${confPool.length} high confidence (≥80%)` : "No entries scored yet"}
          icon={<Gauge />}
          tone={avgConfidence !== null && avgConfidence >= 80 ? "success" : "accent"}
        />
        <KpiCard
          label="Review signal rate"
          value={
            analytics?.findings.signal_rate !== null && analytics?.findings.signal_rate !== undefined
              ? `${analytics.findings.signal_rate}%`
              : "—"
          }
          hint={
            analytics
              ? `${analytics.findings.by_source.memory ?? 0} memory findings · ${analytics.findings.total} total`
              : "Populates after PR reviews"
          }
          icon={<Pulse />}
          tone="success"
        />
        <KpiCard
          label="Bootstrap freshness"
          value={profile?.bootstrapped_at ? relTime(profile.bootstrapped_at) : "Not synced"}
          hint={
            profile?.languages?.length
              ? `${profile.languages.slice(0, 2).join(", ")}${profile.frameworks?.length ? ` · ${profile.frameworks[0]}` : ""}`
              : "Bootstrap docs to seed facts"
          }
          icon={<Clock />}
          tone={profile?.bootstrapped_at ? "neutral" : "warning"}
          onClick={() => void act("boot", () => api.bootstrapMemory(repo), "Bootstrapped rules from repo docs")}
        />
      </div>

      {/* Mode Switcher + Repo Actions Bar */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <Tabs
          value={mode}
          onChange={setMode}
          items={[
            { value: "rules", label: "Rules & learnings", count: items.length, icon: <Brain /> },
            { value: "recall", label: "Test recall", icon: <Flask /> },
            { value: "hygiene", label: "Hygiene & conflicts", icon: <ShieldWarning /> },
          ]}
        />
        <div className="flex flex-wrap items-center gap-1.5">
          <Button
            size="sm"
            variant="outline"
            busy={busy === "boot"}
            onClick={() => act("boot", () => api.bootstrapMemory(repo), "Bootstrapped rules from repo docs")}
          >
            <Sparkle /> Bootstrap docs
          </Button>
          <Button size="sm" variant="ghost" busy={busy === "md"} onClick={openMd}>
            <DownloadSimple /> memory.md
          </Button>
          <Button size="sm" variant="ghost" onClick={exportJson} title="Export JSON">
            Export
          </Button>
          <Button size="sm" variant="ghost" onClick={() => setImportOpen(true)} title="Import JSON">
            <UploadSimple /> Import
          </Button>
        </div>
      </div>

      {/* MODE 1: RULES & LEARNINGS (Full CRUD + Confidence + Bulk Triage + Grouped View) */}
      {mode === "rules" && (
        <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_21.5rem]">
          <Card className="overflow-hidden">
            <CardHeader
              title={repo}
              description={
                profile?.languages?.length
                  ? `Detected: ${profile.languages.join(", ")}${profile.frameworks?.length ? ` · ${profile.frameworks.join(", ")}` : ""}`
                  : "Bootstrap from CONTRIBUTING.md, AGENTS.md, or manifests to auto-seed repo facts."
              }
              icon={<Brain />}
              actions={
                <SegmentedControl
                  value={viewLayout}
                  onChange={setViewLayout}
                  items={[
                    { value: "list", label: "List", icon: <List /> },
                    { value: "grouped", label: "By scope", icon: <TreeStructure /> },
                  ]}
                />
              }
            />

            {/* Status Tabs + Search + Kind & Confidence Filters */}
            <div className="grid gap-3 border-b border-border/80 bg-surface-subtle/50 px-4 py-3.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <Tabs
                  value={show}
                  onChange={setShow}
                  items={[
                    { value: "active", label: "Active", count: counts.active },
                    { value: "pending", label: "Pending", count: counts.pending },
                    { value: "archived", label: "Archived", count: counts.archived },
                  ]}
                />
                {show === "pending" && pendingItems.length > 1 && (
                  <Button size="xs" busy={busy === "approve-all"} onClick={() => approveAllPending(pendingItems)}>
                    <Checks /> Approve all ({pendingItems.length})
                  </Button>
                )}
              </div>

              <FilterBar className="border-0 bg-transparent p-0">
                <div className="relative min-w-48 flex-1">
                  <MagnifyingGlass className="pointer-events-none absolute top-2.5 left-3 size-4 text-muted-foreground" />
                  <Input
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                    placeholder="Search rules, globs, or source…"
                    className="pl-9"
                  />
                </div>
                <Select
                  value={kindFilter}
                  onChange={(e) => setKindFilter(e.target.value as "all" | MemoryEntry["kind"])}
                  aria-label="Filter by kind"
                >
                  <option value="all">All kinds</option>
                  {Object.entries(KIND_LABEL).map(([k, v]) => (
                    <option key={k} value={k}>
                      {v}
                    </option>
                  ))}
                </Select>
                <Select
                  value={confFilter}
                  onChange={(e) => setConfFilter(e.target.value as ConfidenceBand)}
                  aria-label="Filter by confidence"
                >
                  <option value="all">Any confidence</option>
                  <option value="high">High (≥ 80%)</option>
                  <option value="medium">Medium (50–79%)</option>
                  <option value="low">Low (&lt; 50%)</option>
                </Select>
              </FilterBar>

              {/* Bulk Selection & Triage Bar */}
              {visible.length > 0 && (
                <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/70 pt-2.5 text-xs">
                  <label className="inline-flex cursor-pointer items-center gap-2 text-muted-foreground select-none hover:text-foreground">
                    <input
                      type="checkbox"
                      checked={allVisibleSelected}
                      onChange={toggleSelectAllVisible}
                      aria-label="Select all visible entries"
                      className="size-3.5 rounded border-border accent-primary"
                    />
                    <span>
                      {selectedVisible.length > 0
                        ? `${selectedVisible.length} of ${visible.length} selected`
                        : `Select all visible (${visible.length})`}
                    </span>
                  </label>

                  {selectedVisible.length > 0 && (
                    <div className="flex flex-wrap items-center gap-1.5">
                      {selectedPending.length > 0 && (
                        <Button size="xs" variant="primary" busy={busy === "bulk-approve"} onClick={bulkApprove}>
                          <Check /> Approve ({selectedPending.length})
                        </Button>
                      )}
                      {selectedArchivable.length > 0 && (
                        <Button size="xs" variant="outline" busy={busy === "bulk-archive"} onClick={bulkArchive}>
                          <Archive /> Archive ({selectedArchivable.length})
                        </Button>
                      )}
                      <Button size="xs" variant="destructive" onClick={() => setConfirmBulkDelete(true)}>
                        <Trash /> Delete ({selectedVisible.length})
                      </Button>
                      <Button size="xs" variant="ghost" onClick={() => setSelectedIds([])}>
                        Clear
                      </Button>
                    </div>
                  )}
                </div>
              )}
            </div>

            {/* Memory Entry List or Grouped-by-Scope View */}
            {visible.length === 0 ? (
              <Empty title={items.some((m) => m.status === show) ? "No entries match your filter" : `No ${show} entries yet`} icon={<Brain />}>
                {show === "active" && !items.length
                  ? "Add a rule on the right, bootstrap from docs, or mention @pr-agent remember in a PR."
                  : "Try clearing your search, kind, or confidence filter."}
              </Empty>
            ) : viewLayout === "list" ? (
              <ul className="divide-y divide-border/70">
                {visible.map((m) => (
                  <MemoryRow
                    key={m.id}
                    entry={m}
                    checked={selectedIds.includes(m.id)}
                    onToggle={() => toggleSelect(m.id)}
                    busy={busy}
                    onApprove={() => act(`ok:${m.id}`, () => api.approveMemory(repo, m.id), "Approved")}
                    onEdit={() => setEditing(m)}
                    onArchive={() => act(`ar:${m.id}`, () => api.patchMemory(repo, m.id, { status: "archived" }), "Archived")}
                    onRestore={() => act(`re:${m.id}`, () => api.patchMemory(repo, m.id, { status: "active" }), "Restored")}
                    onDelete={() => setConfirmDelete(m)}
                    onTestRecall={() => openInRecall(m)}
                  />
                ))}
              </ul>
            ) : (
              <div className="divide-y divide-border/80">
                {groupedVisible.map(([groupGlob, entries]) => (
                  <div key={groupGlob}>
                    <div className="flex items-center justify-between gap-2 bg-surface-subtle/45 px-4 py-2 text-xs">
                      <div className="flex items-center gap-2">
                        <TreeStructure className="size-3.5 text-muted-foreground" />
                        <CodeChip tone={groupGlob === "**" ? "neutral" : "info"}>{groupGlob}</CodeChip>
                        <span className="text-muted-foreground">{groupGlob === "**" ? "Repository-wide" : "Scoped rules"}</span>
                      </div>
                      <span className="font-mono text-[11px] tabular-nums text-muted-foreground">{entries.length}</span>
                    </div>
                    <ul className="divide-y divide-border/70">
                      {entries.map((m) => (
                        <MemoryRow
                          key={m.id}
                          entry={m}
                          checked={selectedIds.includes(m.id)}
                          onToggle={() => toggleSelect(m.id)}
                          busy={busy}
                          onApprove={() => act(`ok:${m.id}`, () => api.approveMemory(repo, m.id), "Approved")}
                          onEdit={() => setEditing(m)}
                          onArchive={() => act(`ar:${m.id}`, () => api.patchMemory(repo, m.id, { status: "archived" }), "Archived")}
                          onRestore={() => act(`re:${m.id}`, () => api.patchMemory(repo, m.id, { status: "active" }), "Restored")}
                          onDelete={() => setConfirmDelete(m)}
                          onTestRecall={() => openInRecall(m)}
                        />
                      ))}
                    </ul>
                  </div>
                ))}
              </div>
            )}
          </Card>

          {/* Teach the Agent Form Card */}
          <Card className="h-fit lg:sticky lg:top-20">
            <CardHeader title="Teach the agent" description="New rules apply immediately to future reviews on matching paths." icon={<Plus />} />
            <form
              className="grid gap-3.5 p-4"
              onSubmit={(e) => {
                e.preventDefault();
                if (!text.trim()) return;
                const scope_globs = globs
                  .split(",")
                  .map((g) => g.trim())
                  .filter(Boolean);
                void act(
                  "add",
                  () => api.addMemory(repo, { kind, text: text.trim(), scope_globs: scope_globs.length ? scope_globs : ["**"], blocking }),
                  "Saved to repo memory",
                ).then((done) => done && setText(""));
              }}
            >
              <Field label="Rule or convention">
                <Textarea value={text} onChange={(e) => setText(e.target.value)} placeholder="Never log raw request bodies in api/ handlers." maxLength={2000} />
              </Field>
              <Field label="Kind">
                <Select value={kind} onChange={(e) => setKind(e.target.value as MemoryEntry["kind"])}>
                  {Object.entries(KIND_LABEL).map(([k, v]) => (
                    <option key={k} value={k}>
                      {v}
                    </option>
                  ))}
                </Select>
              </Field>
              <Field label="Applies to" hint="Comma-separated file globs (e.g. backend/**, **/*.py)">
                <Input value={globs} onChange={(e) => setGlobs(e.target.value)} className="font-mono text-xs" />
              </Field>
              <label className="flex items-center justify-between gap-2 rounded-lg border border-border/80 bg-surface-subtle/60 px-3 py-2.5 text-xs">
                <span>Blocks merge readiness when violated</span>
                <Switch checked={blocking} onChange={setBlocking} label="Blocking" />
              </label>
              <Button type="submit" disabled={!text.trim()} busy={busy === "add"}>
                <Plus /> Add to memory
              </Button>
            </form>
          </Card>
        </div>
      )}

      {/* MODE 2: RECALL SIMULATOR ("Test Recall") */}
      {mode === "recall" && (
        <RecallSimulator
          repo={repo}
          items={items}
          filePath={recallPath}
          setFilePath={setRecallPath}
          snippet={recallSnippet}
          setSnippet={setRecallSnippet}
          includePending={recallIncludePending}
          setIncludePending={setRecallIncludePending}
          onEdit={(entry) => setEditing(entry)}
        />
      )}

      {/* MODE 3: MEMORY HYGIENE & CONFLICT RADAR */}
      {mode === "hygiene" && (
        <HygieneRadar
          repo={repo}
          refreshKey={memoryVersion}
          busy={busy}
          onEdit={(entry) => setEditing(entry)}
          onArchive={(entry) => void act(`ar:${entry.id}`, () => api.patchMemory(repo, entry.id, { status: "archived" }), "Archived")}
          onDelete={(entry) => setConfirmDelete(entry)}
          onReload={q.reload}
        />
      )}

      {/* Dialogs (100% preserved) */}
      {editing && (
        <EditMemoryDialog
          entry={editing}
          busy={busy === `edit:${editing.id}`}
          onClose={() => setEditing(null)}
          onSave={async (patch) => {
            const ok = await act(`edit:${editing.id}`, () => api.patchMemory(repo, editing.id, patch), "Memory updated");
            if (ok) setEditing(null);
          }}
        />
      )}

      <ConfirmDialog
        open={!!confirmDelete}
        onClose={() => setConfirmDelete(null)}
        onConfirm={async () => {
          if (!confirmDelete) return;
          const ok = await act(`rm:${confirmDelete.id}`, () => api.deleteMemory(repo, confirmDelete.id), "Memory deleted");
          if (ok) setConfirmDelete(null);
        }}
        title="Delete memory entry?"
        description={confirmDelete?.text}
        confirmLabel="Delete"
        destructive
        busy={confirmDelete ? busy === `rm:${confirmDelete.id}` : false}
      />

      <ConfirmDialog
        open={confirmBulkDelete}
        onClose={() => setConfirmBulkDelete(false)}
        onConfirm={bulkDelete}
        title={`Delete ${selectedVisible.length} selected memor${selectedVisible.length === 1 ? "y" : "ies"}?`}
        description="This permanently removes the selected entries from repository memory and cannot be undone."
        confirmLabel={`Delete ${selectedVisible.length}`}
        destructive
        busy={busy === "bulk-delete"}
      />

      <Dialog
        open={importOpen}
        onClose={() => setImportOpen(false)}
        title={`Import memory into ${repo}`}
        description="Paste a JSON array of memory entries (exported from another repo or backup)."
        wide
      >
        <form
          className="grid gap-3"
          onSubmit={async (e) => {
            e.preventDefault();
            try {
              const parsed = JSON.parse(importJson);
              const list = Array.isArray(parsed) ? parsed : Array.isArray(parsed?.items) ? parsed.items : null;
              if (!list) throw new Error("Expected a JSON array of memory entries.");
              const ok = await act("import", () => api.importMemory(repo, list), `Imported memory entries`);
              if (ok) {
                setImportJson("");
                setImportOpen(false);
              }
            } catch (err) {
              toast((err as Error).message, "error");
            }
          }}
        >
          <Textarea
            value={importJson}
            onChange={(e) => setImportJson(e.target.value)}
            placeholder='[{"kind": "learning", "text": "Use parameterized SQL queries", "scope_globs": ["backend/**"], "blocking": true}]'
            className="min-h-44 font-mono text-xs"
          />
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => setImportOpen(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={!importJson.trim()} busy={busy === "import"}>
              <UploadSimple /> Import entries
            </Button>
          </div>
        </form>
      </Dialog>

      <Dialog
        open={mdPreview !== null}
        onClose={() => setMdPreview(null)}
        title={`${repo} · .pr-agent/memory.md`}
        description="Commit this file to .pr-agent/memory.md to share memory with GitHub Actions-lite workflows."
        wide
      >
        <div className="grid gap-3">
          <pre className="max-h-80 overflow-auto rounded-lg border border-border/80 bg-surface-subtle/75 p-3.5 font-mono text-xs whitespace-pre-wrap">
            {mdPreview ?? ""}
          </pre>
          <div className="flex flex-wrap justify-end gap-2">
            <CopyButton text={mdPreview ?? ""} label="Copy Markdown" />
            <Button
              onClick={() => {
                if (mdPreview !== null) downloadFile(mdPreview, `${repo.replace("/", "-")}-memory.md`, "text/markdown");
              }}
            >
              <DownloadSimple /> Download .md
            </Button>
          </div>
        </div>
      </Dialog>
    </>
  );
}

function MemoryRow({
  entry: m,
  checked,
  onToggle,
  busy,
  onApprove,
  onEdit,
  onArchive,
  onRestore,
  onDelete,
  onTestRecall,
}: {
  entry: MemoryEntry;
  checked: boolean;
  onToggle: () => void;
  busy: string | null;
  onApprove: () => void;
  onEdit: () => void;
  onArchive: () => void;
  onRestore: () => void;
  onDelete: () => void;
  onTestRecall: () => void;
}) {
  const pct = normalizeConfidence(m.confidence);
  const cTone = confidenceTone(pct);

  return (
    <li className={cn("flex items-start gap-3 px-4 py-3.5 transition-colors hover:bg-surface-subtle/45", checked && "bg-primary/5")}>
      <input
        type="checkbox"
        checked={checked}
        onChange={onToggle}
        aria-label={`Select memory: ${m.text.slice(0, 48)}`}
        className="mt-1 size-3.5 shrink-0 cursor-pointer rounded border-border accent-primary"
      />
      <div className="min-w-0 flex-1">
        <p className="text-sm leading-relaxed break-words text-foreground">{m.text}</p>

        {/* Metadata + Scope Globs + Confidence Meter */}
        <div className="mt-2 flex flex-wrap items-center gap-1.5 text-xs">
          <Badge tone={KIND_TONE[m.kind] ?? "info"}>{KIND_LABEL[m.kind] ?? m.kind}</Badge>
          {m.blocking && <Badge tone="danger">blocking</Badge>}
          {m.scope_globs.map((g) => (
            <CodeChip key={g} copyText={g}>
              {g}
            </CodeChip>
          ))}
        </div>

        <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1.5 text-[11px] text-muted-foreground">
          {/* Confidence meter */}
          <div className="inline-flex items-center gap-1.5" title={`Confidence score: ${pct}%`}>
            <div className="w-14">
              <ProgressBar value={pct} max={100} tone={cTone} className="h-1.5" />
            </div>
            <span className="font-mono font-medium tabular-nums text-foreground/85">{pct}%</span>
          </div>
          <span>source: {m.source}</span>
          <span className="tabular-nums">
            {m.hits} hit{m.hits === 1 ? "" : "s"}
          </span>
          <span>{relTime(m.created_at)}</span>
        </div>
      </div>

      <div className="flex shrink-0 flex-wrap items-center gap-1">
        {m.status === "pending" && (
          <Button size="xs" busy={busy === `ok:${m.id}`} onClick={onApprove}>
            <Check /> Approve
          </Button>
        )}
        <Button size="xs" variant="ghost" aria-label="Test in recall simulator" title="Test in Recall Simulator" onClick={onTestRecall}>
          <Flask />
        </Button>
        <Button size="xs" variant="ghost" aria-label="Edit" title="Edit entry" onClick={onEdit}>
          <PencilSimple />
        </Button>
        {m.status !== "archived" ? (
          <Button size="xs" variant="ghost" aria-label="Archive" title="Archive" busy={busy === `ar:${m.id}`} onClick={onArchive}>
            <Archive />
          </Button>
        ) : (
          <Button size="xs" variant="ghost" busy={busy === `re:${m.id}`} onClick={onRestore}>
            Restore
          </Button>
        )}
        <Button size="xs" variant="ghost" aria-label="Delete" title="Delete" onClick={onDelete}>
          <Trash />
        </Button>
      </div>
    </li>
  );
}

function RecallSimulator({
  repo,
  items,
  filePath,
  setFilePath,
  snippet,
  setSnippet,
  includePending,
  setIncludePending,
  onEdit,
}: {
  repo: string;
  items: MemoryEntry[];
  filePath: string;
  setFilePath: (v: string) => void;
  snippet: string;
  setSnippet: (v: string) => void;
  includePending: boolean;
  setIncludePending: (v: boolean) => void;
  onEdit: (m: MemoryEntry) => void;
}) {
  const api = useApi();
  const [includeOrg, setIncludeOrg] = useState(true);
  const [result, setResult] = useState<MemoryRecallResult | null>(null);
  const [simError, setSimError] = useState<string | null>(null);
  const [simLoading, setSimLoading] = useState(false);
  const requestSeq = useRef(0);

  const samplePaths = useMemo(() => {
    const out = new Set<string>();
    for (const m of items) {
      if (m.status === "archived") continue;
      for (const g of m.scope_globs) {
        if (g !== "**" && g !== "*") out.add(samplePathFromGlob(g));
        if (out.size >= 5) break;
      }
      if (out.size >= 5) break;
    }
    if (!out.size) {
      out.add("src/auth/jwt.ts");
      out.add("backend/api/routes.py");
      out.add("web/src/App.tsx");
    }
    return [...out];
  }, [items]);

  const effectivePaths = useMemo(
    () =>
      filePath
        .split(/[,\n]+/)
        .map((p) => p.trim())
        .filter(Boolean),
    [filePath],
  );

  const runSimulation = async (overridePath?: string) => {
    const paths = overridePath ? [overridePath] : effectivePaths;
    // Production recall only fires for changed paths; a snippet alone is not
    // an exact simulation.
    if (!paths.length) {
      requestSeq.current += 1;
      setResult(null);
      setSimError(null);
      setSimLoading(false);
      return;
    }
    const seq = ++requestSeq.current;
    setSimLoading(true);
    setSimError(null);
    try {
      const out = await api.simulateMemoryRecall(repo, {
        changed_paths: paths,
        diff_text: snippet,
        include_pending: includePending,
        include_org: includeOrg,
      });
      if (seq === requestSeq.current) setResult(out);
    } catch (err) {
      if (seq === requestSeq.current) setSimError((err as Error).message);
    } finally {
      if (seq === requestSeq.current) setSimLoading(false);
    }
  };

  useEffect(() => {
    if (!effectivePaths.length) {
      requestSeq.current += 1;
      setResult(null);
      setSimError(null);
      setSimLoading(false);
      return;
    }
    const timer = window.setTimeout(() => {
      void runSimulation();
    }, 280);
    return () => {
      window.clearTimeout(timer);
      // Invalidate any response for this input as soon as it is superseded.
      requestSeq.current += 1;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [repo, filePath, snippet, includePending, includeOrg]);

  const matches = result?.matches ?? [];
  const includedCount = matches.filter((m) => m.included).length;

  return (
    <div className="grid gap-5 lg:grid-cols-[22rem_minmax(0,1fr)]">
      <SectionCard
        title="Recall Simulator"
        description="Runs the exact backend retrieval & scoring engine (dry-run, zero hit mutation)."
        icon={<Flask />}
        badge={<StatusPill tone="success">Live engine</StatusPill>}
      >
        <div className="grid gap-4">
          <Field label="Changed file path(s) (required)" hint="Comma- or newline-separated paths to match against scope_globs.">
            <Textarea
              value={filePath}
              onChange={(e) => setFilePath(e.target.value)}
              placeholder="e.g. src/auth/jwt.ts"
              className="min-h-20 font-mono text-xs"
            />
          </Field>

          <div className="flex flex-wrap gap-1.5">
            {samplePaths.map((p) => (
              <button
                key={p}
                type="button"
                onClick={() => setFilePath(p)}
                className="cursor-pointer rounded-md border border-border/80 bg-surface-subtle px-2 py-1 font-mono text-[11px] text-foreground/85 transition-colors hover:border-primary/40 hover:text-foreground"
              >
                {p}
              </button>
            ))}
          </div>

          <Field label="Optional diff or code snippet" hint="Boosts rules via camelCase & keyword overlap with changed code.">
            <Textarea
              value={snippet}
              onChange={(e) => setSnippet(e.target.value)}
              placeholder="Paste a hunk or symbol names (e.g. getUserToken, sql query, logger.info)…"
              className="min-h-24 font-mono text-xs"
            />
          </Field>

          <div className="grid gap-2">
            <label className="flex items-center justify-between gap-2 rounded-lg border border-border/80 bg-surface-subtle/50 px-3 py-2 text-xs">
              <span>Include pending approvals</span>
              <Switch checked={includePending} onChange={setIncludePending} label="Include pending" />
            </label>
            <label className="flex items-center justify-between gap-2 rounded-lg border border-border/80 bg-surface-subtle/50 px-3 py-2 text-xs">
              <span>Include inherited org rules</span>
              <Switch checked={includeOrg} onChange={setIncludeOrg} label="Include org rules" />
            </label>
          </div>

          {result && (
            <div className="grid gap-1.5 rounded-lg border border-border/80 bg-surface-subtle/60 p-3 text-xs">
              <div className="flex items-center justify-between">
                <span className="text-muted-foreground">Prompt char budget</span>
                <span className="tabular-nums text-foreground">
                  {result.used_chars.toLocaleString()} / {result.max_chars.toLocaleString()}
                </span>
              </div>
              <ProgressBar value={result.used_chars} max={result.max_chars} tone={result.used_chars > result.max_chars * 0.85 ? "warning" : "info"} className="h-1.5" />
            </div>
          )}
        </div>
      </SectionCard>

      <SectionCard
        title="Matched review rules"
        description={
          result
            ? `${includedCount} of ${result.candidate_count} candidate rule${result.candidate_count === 1 ? "" : "s"} would inject into the reviewer prompt.`
            : "Enter at least one changed file path on the left to simulate exact backend recall."
        }
        icon={<FileMagnifyingGlass />}
        badge={
          simLoading ? (
            <Badge tone="info">Simulating…</Badge>
          ) : result ? (
            <StatusPill tone={includedCount > 0 ? "success" : "neutral"}>
              {includedCount} rule{includedCount === 1 ? "" : "s"} fired
            </StatusPill>
          ) : undefined
        }
        padded={false}
      >
        {simError ? (
          <div className="p-4">
            <ErrorBox error={simError} onRetry={() => void runSimulation()} />
          </div>
        ) : !effectivePaths.length ? (
          <Empty title="Add a changed file path to test recall" icon={<Flask />}>
            Exact recall requires at least one changed path. Pick a sample path on the left or type any path from{" "}
            <span className="font-mono">{repo}</span>; the optional snippet then boosts matching rules.
          </Empty>
        ) : matches.length === 0 ? (
          <Empty title="No memory rules matched this input" icon={<FileMagnifyingGlass />}>
            No active{includePending ? " or pending" : ""} rules matched <code>{filePath}</code>.
          </Empty>
        ) : (
          <ul className="divide-y divide-border/70">
            {matches.map((m) => {
              const entry = m.entry;
              const pct = normalizeConfidence(entry.confidence);
              return (
                <li key={`${m.inherited_org ?? "repo"}-${entry.id}`} className={cn("grid gap-2.5 px-5 py-4", !m.included && "opacity-55")}>
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <p className="max-w-3xl text-sm leading-relaxed text-foreground">{entry.text}</p>
                    <div className="flex items-center gap-1.5">
                      <Badge tone={m.included ? "accent" : "neutral"} className="tabular-nums">
                        score {m.score.toFixed(2)}
                      </Badge>
                      {!m.inherited_org && (
                        <Button size="xs" variant="ghost" onClick={() => onEdit(entry)} title="Edit rule">
                          <PencilSimple /> Edit
                        </Button>
                      )}
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5 text-xs">
                    <Badge tone={KIND_TONE[entry.kind]}>{KIND_LABEL[entry.kind]}</Badge>
                    {m.inherited_org && <Badge tone="info">org: {m.inherited_org}</Badge>}
                    {entry.blocking && <Badge tone="danger">blocking</Badge>}
                    {entry.status === "pending" && <Badge tone="warning">pending</Badge>}
                    {!m.included && <Badge tone="neutral">budget exceeded</Badge>}
                    <Badge tone={confidenceTone(pct)} className="tabular-nums">
                      {pct}% conf
                    </Badge>
                    {m.matched_globs.map((g) => (
                      <CodeChip key={g} tone={m.specific_match ? "accent" : "neutral"}>
                        matched: {g}
                      </CodeChip>
                    ))}
                    {m.matched_keywords.map((kw) => (
                      <Badge key={kw} tone="info">
                        kw: {kw}
                      </Badge>
                    ))}
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </SectionCard>
    </div>
  );
}

function HygieneRadar({
  repo,
  refreshKey,
  busy,
  onEdit,
  onArchive,
  onDelete,
  onReload,
}: {
  repo: string;
  refreshKey: number;
  busy: string | null;
  onEdit: (m: MemoryEntry) => void;
  onArchive: (m: MemoryEntry) => void;
  onDelete: (m: MemoryEntry) => void;
  onReload: () => Promise<void>;
}) {
  const api = useApi();
  const { busy: hBusy, run } = useAction();
  const hq = useQuery<MemoryHygieneReport>(() => api.memoryHygiene(repo, 14), [repo, refreshKey]);

  const mergePair = async (a: MemoryEntry, b: MemoryEntry) => {
    const out = await run(
      `merge:${a.id}:${b.id}`,
      () => api.mergeMemories(repo, { keep_id: a.id, merge_ids: [b.id], archive_merged: true }),
      "Merged overlapping rules into one canonical entry",
    );
    if (out) {
      await Promise.all([hq.reload(), onReload()]);
    }
  };

  const runDecay = async () => {
    const out = await run(
      "decay",
      () => api.decayMemories(repo, { stale_days: 14, decay_step: 0.15, archive_below: 0.35 }),
      "Applied confidence decay to stale zero-hit rules",
    );
    if (out) {
      await Promise.all([hq.reload(), onReload()]);
    }
  };

  if (hq.loading && !hq.data) return <Spinner label={`Analyzing memory hygiene for ${repo}…`} />;
  if (hq.error) return <ErrorBox error={hq.error} onRetry={hq.reload} />;

  const report = hq.data!;
  const duplicatePairs = report.duplicate_pairs;
  const contradictions = report.contradictions;
  const pruningCandidates = [
    ...new Map([...report.low_confidence, ...report.stale_entries].map((m) => [m.id, m])).values(),
  ];
  // Decay only touches active, non-blocking, zero-hit entries at least 14 days old.
  const decayableCount = report.stale_entries.filter(
    (m) => m.status === "active" && !m.blocking && m.hits === 0 && m.age_days >= 14,
  ).length;

  return (
    <div className="grid gap-5">
      {/* Live Hygiene Summary Strip */}
      <div className="kpi-strip grid md:grid-cols-4">
        <KpiCard
          label="Memory health"
          value={`${report.health_score}/100`}
          hint={`${report.total_active_and_pending} active & pending entries`}
          icon={<ShieldCheck />}
          tone={report.health_score >= 80 ? "success" : report.health_score >= 55 ? "warning" : "danger"}
        />
        <KpiCard
          label="Overlapping pairs"
          value={duplicatePairs.length}
          hint="One-click merge combines scopes & hits"
          icon={<GitMerge />}
          tone={duplicatePairs.length ? "warning" : "success"}
        />
        <KpiCard
          label="Contradictions"
          value={contradictions.length}
          hint="Conflicting rules on overlapping paths"
          icon={<Warning />}
          tone={contradictions.length ? "danger" : "success"}
        />
        <KpiCard
          label="Stale zero-hit"
          value={report.stale_entries.length}
          hint="Unused rules > 14 days old"
          icon={<Stack />}
          tone={report.stale_entries.length ? "info" : "success"}
        />
      </div>

      {/* Contradictions Panel (when detected) */}
      {contradictions.length > 0 && (
        <SectionCard
          title="Potential contradictions"
          description="Rules with overlapping file scopes and opposing directives (e.g. always vs never) on the same topics."
          icon={<Warning />}
          badge={<Badge tone="danger">{contradictions.length} conflict{contradictions.length === 1 ? "" : "s"}</Badge>}
        >
          <div className="grid gap-3">
            {contradictions.map(({ a, b, shared_topics, polarity_a, polarity_b }) => (
              <div key={`${a.id}-${b.id}`} className="grid gap-2.5 rounded-xl border border-destructive/35 bg-destructive/6 p-3.5 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Badge tone="danger">{polarity_a} vs {polarity_b}</Badge>
                    {shared_topics.map((t) => (
                      <CodeChip key={t}>{t}</CodeChip>
                    ))}
                  </div>
                  <div className="flex gap-1">
                    <Button size="xs" variant="outline" onClick={() => onEdit(a)}>
                      Edit first
                    </Button>
                    <Button size="xs" variant="ghost" busy={busy === `ar:${b.id}`} onClick={() => onArchive(b)}>
                      Archive second
                    </Button>
                  </div>
                </div>
                <div className="grid gap-1.5 sm:grid-cols-2">
                  <div className="rounded-md border border-border/70 bg-card p-2.5">
                    <span className="mb-1 block font-mono text-[10px] uppercase text-muted-foreground">{polarity_a} · {a.scope_globs.join(", ")}</span>
                    <p className="text-foreground">{a.text}</p>
                  </div>
                  <div className="rounded-md border border-border/70 bg-card p-2.5">
                    <span className="mb-1 block font-mono text-[10px] uppercase text-muted-foreground">{polarity_b} · {b.scope_globs.join(", ")}</span>
                    <p className="text-foreground">{b.text}</p>
                  </div>
                </div>
              </div>
            ))}
          </div>
        </SectionCard>
      )}

      {/* Duplicates + Stale/Low-Confidence Grid */}
      <div className="grid gap-5 lg:grid-cols-2">
        <SectionCard
          title="Overlapping rules"
          description="Consolidate duplicate learnings into a single canonical rule with combined globs & hit telemetry."
          icon={<GitMerge />}
          badge={<Badge tone={duplicatePairs.length ? "warning" : "success"}>{duplicatePairs.length} found</Badge>}
        >
          {duplicatePairs.length ? (
            <div className="grid gap-3">
              {duplicatePairs.map(({ a, b, similarity }) => (
                <div key={`${a.id}-${b.id}`} className="grid gap-2.5 rounded-xl border border-warning/30 bg-warning/6 p-3.5 text-xs">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <Badge tone="warning" className="tabular-nums">
                      ~{similarity}% token overlap
                    </Badge>
                    <div className="flex gap-1">
                      <Button
                        size="xs"
                        variant="primary"
                        busy={hBusy === `merge:${a.id}:${b.id}`}
                        onClick={() => void mergePair(a, b)}
                      >
                        <GitMerge /> Merge into first
                      </Button>
                      <Button size="xs" variant="ghost" busy={busy === `ar:${b.id}`} onClick={() => onArchive(b)}>
                        Archive second
                      </Button>
                    </div>
                  </div>
                  <div className="grid gap-1.5">
                    <p className="rounded-md border border-border/70 bg-card p-2 text-foreground">{a.text}</p>
                    <p className="rounded-md border border-border/70 bg-card p-2 text-foreground/85">{b.text}</p>
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <Empty title="No overlapping rules detected" icon={<ShieldCheck />}>
              All active and pending entries in <span className="font-mono">{repo}</span> have distinct wording.
            </Empty>
          )}
        </SectionCard>

        <SectionCard
          title="Low-confidence & stale candidates"
          description="Entries scoring below 60% confidence or with zero hits after 14 days."
          icon={<ShieldWarning />}
          badge={<Badge tone={pruningCandidates.length ? "info" : "success"}>{pruningCandidates.length}</Badge>}
          actions={
            decayableCount > 0 ? (
              <Button size="xs" variant="outline" busy={hBusy === "decay"} onClick={() => void runDecay()}>
                Decay stale ({decayableCount})
              </Button>
            ) : undefined
          }
        >
          {pruningCandidates.length ? (
            <ul className="divide-y divide-border/70">
              {pruningCandidates.slice(0, 8).map((m) => {
                const pct = normalizeConfidence(m.confidence);
                return (
                  <li key={m.id} className="flex items-start justify-between gap-3 py-3 first:pt-0 last:pb-0">
                    <div className="min-w-0 flex-1">
                      <p className="text-xs leading-relaxed text-foreground">{m.text}</p>
                      <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                        {pct < 60 && (
                          <Badge tone="warning" className="tabular-nums">
                            {pct}% conf
                          </Badge>
                        )}
                        {m.hits === 0 && <Badge tone="neutral">0 hits</Badge>}
                        <span className="text-[11px] text-muted-foreground">{relTime(m.created_at)}</span>
                      </div>
                    </div>
                    <div className="flex shrink-0 gap-1">
                      <Button size="xs" variant="ghost" aria-label="Edit" onClick={() => onEdit(m)}>
                        <PencilSimple />
                      </Button>
                      <Button size="xs" variant="ghost" aria-label="Archive" busy={busy === `ar:${m.id}`} onClick={() => onArchive(m)}>
                        <Archive />
                      </Button>
                      <Button size="xs" variant="ghost" aria-label="Delete" onClick={() => onDelete(m)}>
                        <Trash />
                      </Button>
                    </div>
                  </li>
                );
              })}
            </ul>
          ) : (
            <Empty title="Memory health looks sharp" icon={<ShieldCheck />}>
              No low-confidence or stale zero-hit rules need pruning right now.
            </Empty>
          )}
        </SectionCard>
      </div>
    </div>
  );
}

function EditMemoryDialog({
  entry,
  busy,
  onClose,
  onSave,
}: {
  entry: MemoryEntry;
  busy: boolean;
  onClose: () => void;
  onSave: (patch: Partial<MemoryEntry>) => Promise<void>;
}) {
  const [text, setText] = useState(entry.text);
  const [kind, setKind] = useState<MemoryEntry["kind"]>(entry.kind);
  const [globs, setGlobs] = useState(entry.scope_globs.join(", "));
  const [confidence, setConfidence] = useState(() => normalizeConfidence(entry.confidence));
  const [confidenceTouched, setConfidenceTouched] = useState(false);
  const [blocking, setBlocking] = useState(entry.blocking);

  return (
    <Dialog open onClose={onClose} title="Edit memory entry">
      <form
        className="grid gap-3.5"
        onSubmit={(e) => {
          e.preventDefault();
          if (!text.trim()) return;
          const scope_globs = globs
            .split(",")
            .map((g) => g.trim())
            .filter(Boolean);
          void onSave({
            text: text.trim(),
            kind,
            scope_globs: scope_globs.length ? scope_globs : ["**"],
            // Only send confidence when the slider was actually moved; a
            // text-only edit must not round 0.599 up to 0.60.
            ...(confidenceTouched ? { confidence: Math.round(confidence) / 100 } : {}),
            blocking,
          });
        }}
      >
        <Field label="Rule or fact">
          <Textarea value={text} onChange={(e) => setText(e.target.value)} maxLength={2000} />
        </Field>
        <Field label="Kind">
          <Select value={kind} onChange={(e) => setKind(e.target.value as MemoryEntry["kind"])}>
            {Object.entries(KIND_LABEL).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </Select>
        </Field>
        <Field label="Applies to" hint="Comma-separated globs">
          <Input value={globs} onChange={(e) => setGlobs(e.target.value)} className="font-mono text-xs" />
        </Field>
        <Field label={`Confidence: ${confidence}%`}>
          <div className="flex h-9 items-center gap-2.5 rounded-lg border border-input bg-surface-subtle/80 px-3">
            <input
              type="range"
              min={0}
              max={100}
              value={confidence}
              onChange={(e) => {
                setConfidence(Number(e.target.value));
                setConfidenceTouched(true);
              }}
              className="flex-1 accent-primary"
            />
            <span className="w-10 text-right font-mono text-xs font-semibold tabular-nums text-foreground">{confidence}%</span>
          </div>
        </Field>
        <label className="flex items-center justify-between gap-2 rounded-lg border border-border/80 bg-surface-subtle/60 px-3 py-2 text-xs">
          <span>Blocks merge readiness when violated</span>
          <Switch checked={blocking} onChange={setBlocking} label="Blocking" />
        </label>
        <div className="flex justify-end gap-2 border-t border-border/80 pt-3">
          <Button type="button" variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" disabled={!text.trim()} busy={busy}>
            Save changes
          </Button>
        </div>
      </form>
    </Dialog>
  );
}
