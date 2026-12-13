import {
  ArrowSquareOut,
  ArrowUpRight,
  ArrowsClockwise,
  BookBookmark,
  BookOpen,
  CaretDoubleLeft,
  CaretDoubleRight,
  CaretRight,
  ChatText,
  CheckCircle,
  Clock,
  ClockCounterClockwise,
  Cube,
  DownloadSimple,
  Faders,
  FileCode,
  FileText,
  GitBranch,
  GitFork,
  GitPullRequest,
  Graph,
  MagnifyingGlass,
  PaperPlaneTilt,
  ShieldCheck,
  ShieldWarning,
  SlidersHorizontal,
  Sparkle,
  Stack,
  Warning,
} from "@phosphor-icons/react";
import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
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
  FeaturePreviewBadge,
  Field,
  Input,
  KeyValueList,
  PageSkeleton,
  ProgressBar,
  ScoreRing,
  SectionCard,
  SegmentedControl,
  Select,
  Spinner,
  StatusPill,
  Switch,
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
  type AppRepo,
  type MemoryEntry,
  type MemoryList,
  type RepoConfig,
  type RepoPull,
  type WikiIndex,
  type WikiState,
} from "@/lib/api";
import { navigate, useSearchParam } from "@/lib/router";

type WikiSectionId = "overview" | "architecture" | "conventions" | "policy" | "incidents" | "changelog" | "source";

interface WikiSectionMeta {
  id: WikiSectionId;
  group: "Architecture" | "Engineering knowledge" | "Governance & history";
  title: string;
  shortTitle: string;
  description: string;
  icon: typeof BookOpen;
  previewBadge?: string;
}

const WIKI_SECTIONS: WikiSectionMeta[] = [
  {
    id: "overview",
    group: "Architecture",
    title: "Overview & tech stack",
    shortTitle: "Overview & stack",
    description: "Repository profile, detected stack, review health, and active knowledge coverage.",
    icon: BookOpen,
  },
  {
    id: "architecture",
    group: "Architecture",
    title: "Architecture & module map",
    shortTitle: "Architecture map",
    description: "Interactive module graph derived from repository scopes, conventions, and system layers.",
    icon: Graph,
    previewBadge: "Preview",
  },
  {
    id: "conventions",
    group: "Engineering knowledge",
    title: "Conventions & discovered facts",
    shortTitle: "Conventions & facts",
    description: "Verified repository facts and coding conventions grouped by file scope.",
    icon: BookBookmark,
  },
  {
    id: "policy",
    group: "Engineering knowledge",
    title: "Review policy & .pragent.yaml",
    shortTitle: "Review policy",
    description: "Effective merge gates, pre-merge checks, and path-scoped reviewer configuration.",
    icon: ShieldCheck,
  },
  {
    id: "incidents",
    group: "Governance & history",
    title: "Incidents & gotchas",
    shortTitle: "Incidents & gotchas",
    description: "Recorded production gotchas alongside recurring review finding hotspots.",
    icon: ShieldWarning,
  },
  {
    id: "changelog",
    group: "Governance & history",
    title: "PR changelog & auto-sync trail",
    shortTitle: "PR changelog",
    description: "Pull request stream paired with upcoming automated wiki section sync tracking.",
    icon: ClockCounterClockwise,
    previewBadge: "Preview",
  },
  {
    id: "source",
    group: "Governance & history",
    title: "Raw memory.md source",
    shortTitle: "memory.md source",
    description: "Portable Markdown export ready to commit to .pr-agent/memory.md.",
    icon: FileCode,
  },
];

const WIKI_GROUPS: WikiSectionMeta["group"][] = ["Architecture", "Engineering knowledge", "Governance & history"];

interface AutoMaintenanceSettings {
  autoUpdateOnMerge: boolean;
  driftAlerts: boolean;
  syncPolicyChanges: boolean;
  cadence: "every_merge" | "daily" | "weekly";
  ignoredPaths: string;
}

function normalizeConfidence(c: number): number {
  if (!Number.isFinite(c)) return 0;
  return Math.max(0, Math.min(100, Math.round(c <= 1 ? c * 100 : c)));
}

function confidenceTone(pct: number): "success" | "info" | "warning" | "neutral" {
  if (pct >= 80) return "success";
  if (pct >= 60) return "info";
  if (pct >= 40) return "warning";
  return "neutral";
}

function toYaml(value: unknown, indent = 0): string {
  const pad = "  ".repeat(indent);
  if (value === null || value === undefined) return "null";
  if (typeof value === "boolean" || typeof value === "number") return String(value);
  if (typeof value === "string") {
    if (value === "" || /[:#\n"'{}[\],&*!?|>%@`]/.test(value) || /^\s|\s$/.test(value)) {
      return JSON.stringify(value);
    }
    return value;
  }
  if (Array.isArray(value)) {
    if (!value.length) return "[]";
    return value
      .map((item) => {
        if (item && typeof item === "object") {
          const rendered = toYaml(item, indent + 1).trimStart();
          return `${pad}- ${rendered}`;
        }
        return `${pad}- ${toYaml(item, indent + 1)}`;
      })
      .join("\n");
  }
  if (typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>);
    if (!entries.length) return "{}";
    return entries
      .map(([k, v]) => {
        if (v && typeof v === "object" && (!Array.isArray(v) || v.length > 0)) {
          if (Array.isArray(v)) {
            return `${pad}${k}:\n${toYaml(v, indent + 1)}`;
          }
          if (Object.keys(v as Record<string, unknown>).length === 0) {
            return `${pad}${k}: {}`;
          }
          return `${pad}${k}:\n${toYaml(v, indent + 1)}`;
        }
        return `${pad}${k}: ${toYaml(v, indent + 1)}`;
      })
      .join("\n");
  }
  return String(value);
}

function downloadText(content: string, filename: string, mime: string) {
  const url = URL.createObjectURL(new Blob([content], { type: mime }));
  const a = Object.assign(document.createElement("a"), { href: url, download: filename });
  a.click();
  URL.revokeObjectURL(url);
}

interface ModuleNode {
  id: string;
  label: string;
  glob: string;
  role: string;
  entries: MemoryEntry[];
  kind: "core" | "module" | "layer";
  x: number;
  y: number;
  isPreview: boolean;
}

function extractModuleKey(glob: string): string | null {
  const cleaned = glob.trim().replace(/^\.?\//, "");
  if (!cleaned || cleaned === "**" || cleaned === "*" || cleaned === "**/*") return null;
  const parts = cleaned.split("/").filter(Boolean);
  if (!parts.length) return null;
  if (parts[0].includes("*")) {
    const ext = parts[parts.length - 1].replace(/^\*\./, "");
    return ext && !ext.includes("*") ? `*.${ext}` : null;
  }
  if (parts[0] === "src" && parts[1] && !parts[1].includes("*")) {
    return `src/${parts[1]}`;
  }
  return parts[0];
}

function buildModuleGraph(
  repo: string,
  items: MemoryEntry[],
  languages: string[],
  frameworks: string[],
  wikiIndex?: WikiIndex | null,
): { nodes: ModuleNode[]; isPreview: boolean } {
  const activeItems = items.filter((m) => m.status !== "archived");
  const repoShort = repo.split("/")[1] || repo;
  const globalEntries = activeItems.filter((m) => m.scope_globs.some((g) => g === "**" || g === "*" || g === "**/*"));

  // Prefer real indexed repository modules when Repo Wiki has been indexed
  if (wikiIndex && wikiIndex.modules.length > 0) {
    const coords: [number, number][] = [
      [155, 84],
      [605, 84],
      [125, 224],
      [635, 224],
      [215, 336],
      [545, 336],
    ];
    const topMods = wikiIndex.modules.filter((m) => m.id !== "(root)").slice(0, 6);
    const langsSummary = wikiIndex.languages.slice(0, 3).map((l) => l.name).join(", ");
    const nodes: ModuleNode[] = [
      {
        id: "__core__",
        label: repoShort,
        glob: "**",
        role: langsSummary ? `${wikiIndex.file_count} files · ${langsSummary}` : `${wikiIndex.file_count} indexed files`,
        entries: globalEntries.length ? globalEntries : activeItems,
        kind: "core",
        x: 380,
        y: 196,
        isPreview: false,
      },
      ...topMods.map((mod, i) => {
        const [x, y] = coords[i] ?? [380, 340];
        const modEntries = activeItems.filter((m) => mod.memory_ids.includes(m.id));
        return {
          id: mod.id,
          label: mod.label,
          glob: mod.glob,
          role: `${mod.file_count} files · ${mod.primary_language}${modEntries.length ? ` · ${modEntries.length} rules` : ""}`,
          entries: modEntries,
          kind: "module" as const,
          x,
          y,
          isPreview: false,
        };
      }),
    ];
    return { nodes, isPreview: false };
  }

  const buckets = new Map<string, { globs: Set<string>; entries: MemoryEntry[] }>();

  for (const item of activeItems) {
    const keys = new Set<string>();
    for (const g of item.scope_globs) {
      const key = extractModuleKey(g);
      if (key) keys.add(key);
    }
    if (!keys.size) continue;
    for (const key of keys) {
      const cur = buckets.get(key) ?? { globs: new Set<string>(), entries: [] };
      item.scope_globs.forEach((g) => cur.globs.add(g));
      cur.entries.push(item);
      buckets.set(key, cur);
    }
  }

  if (buckets.size >= 2) {
    const sorted = [...buckets.entries()]
      .sort((a, b) => b[1].entries.length - a[1].entries.length)
      .slice(0, 6);

    const coords: [number, number][] = [
      [155, 84],
      [605, 84],
      [125, 224],
      [635, 224],
      [215, 336],
      [545, 336],
    ];

    const nodes: ModuleNode[] = [
      {
        id: "__core__",
        label: repoShort,
        glob: "**",
        role: languages.length ? languages.slice(0, 3).join(", ") : "Repository core",
        entries: globalEntries.length ? globalEntries : activeItems,
        kind: "core",
        x: 380,
        y: 196,
        isPreview: false,
      },
      ...sorted.map(([key, bucket], i) => {
        const [x, y] = coords[i] ?? [380, 340];
        const blockingCount = bucket.entries.filter((e) => e.blocking).length;
        const incidentCount = bucket.entries.filter((e) => e.kind === "incident").length;
        const role = incidentCount
          ? `${bucket.entries.length} rules · ${incidentCount} incident${incidentCount === 1 ? "" : "s"}`
          : blockingCount
            ? `${bucket.entries.length} rules · ${blockingCount} blocking`
            : `${bucket.entries.length} scoped rule${bucket.entries.length === 1 ? "" : "s"}`;
        return {
          id: key,
          label: key,
          glob: [...bucket.globs].slice(0, 2).join(", "),
          role,
          entries: bucket.entries,
          kind: "module" as const,
          x,
          y,
          isPreview: false,
        };
      }),
    ];
    return { nodes, isPreview: false };
  }

  // Fallback Preview Blueprint Map when repo doesn't yet have ≥2 path-scoped modules
  const stackHint = [...languages.slice(0, 2), ...frameworks.slice(0, 2)].join(" / ") || "Application core";
  const previewNodes: ModuleNode[] = [
    {
      id: "__core__",
      label: repoShort,
      glob: "**",
      role: stackHint,
      entries: activeItems,
      kind: "core",
      x: 380,
      y: 196,
      isPreview: true,
    },
    {
      id: "preview-ui",
      label: "Client & API Edge",
      glob: "web/**, api/**",
      role: "Request handlers & UI shell",
      entries: activeItems.filter((m) => m.scope_globs.some((g) => /web|ui|frontend|api|routes/i.test(g))),
      kind: "layer",
      x: 155,
      y: 92,
      isPreview: true,
    },
    {
      id: "preview-domain",
      label: "Domain & Services",
      glob: "src/**, services/**",
      role: "Business logic & workflows",
      entries: activeItems.filter((m) => m.scope_globs.some((g) => /src|service|core|domain|backend/i.test(g))),
      kind: "layer",
      x: 605,
      y: 92,
      isPreview: true,
    },
    {
      id: "preview-data",
      label: "Data & Persistence",
      glob: "db/**, models/**",
      role: "Schemas, migrations & cache",
      entries: activeItems.filter((m) => m.scope_globs.some((g) => /db|sql|model|store|migration/i.test(g))),
      kind: "layer",
      x: 165,
      y: 306,
      isPreview: true,
    },
    {
      id: "preview-ci",
      label: "Config & Quality Gates",
      glob: ".pragent.yaml, .github/**",
      role: "Review policy & CI checks",
      entries: activeItems.filter((m) => m.kind === "incident" || m.blocking),
      kind: "layer",
      x: 595,
      y: 306,
      isPreview: true,
    },
  ];
  return { nodes: previewNodes, isPreview: true };
}

function inferAffectedWikiSections(pr: RepoPull): WikiSectionId[] {
  const text = `${pr.title} ${pr.head_ref} ${pr.base_ref}`.toLowerCase();
  const out = new Set<WikiSectionId>();
  if (/(arch|refactor|module|router|schema|migrate|worker|api|service|core)/.test(text)) out.add("architecture");
  if (/(fix|bug|hotfix|revert|crash|race|leak|security|auth|incident)/.test(text)) out.add("incidents");
  if (/(config|yaml|policy|gate|ci|lint|workflow|rule)/.test(text)) out.add("policy");
  if (/(feat|add|support|convention|style|docs|readme|ui|page)/.test(text)) out.add("conventions");
  if (!out.size) out.add("overview");
  return [...out];
}

interface WikiDataBundle {
  memory: MemoryList | null;
  memoryError: string | null;
  markdown: string | null;
  config: RepoConfig | null;
  analytics: Analytics | null;
  pulls: RepoPull[];
  pullsError: string | null;
}

interface QaAnswer {
  id: string;
  question: string;
  summary: string;
  matches: { label: string; detail: string; section: WikiSectionId; badge?: string }[];
}

export default function WikiPage() {
  const api = useApi();
  const [repoParam, setRepoParam] = useSearchParam("repo");
  const [typedRepo, setTypedRepo] = useState("");

  const reposQ = useQuery(async () => {
    const [agentsRes, appReposRes] = await Promise.allSettled([api.agents(), api.appRepos()]);
    const appRepoMap = new Map<string, AppRepo>();
    const set = new Set<string>();
    if (agentsRes.status === "fulfilled") {
      agentsRes.value.forEach((a) => a.target_repos.forEach((r) => set.add(r)));
    }
    if (appReposRes.status === "fulfilled") {
      appReposRes.value.repositories.forEach((r) => {
        set.add(r.full_name);
        appRepoMap.set(r.full_name, r);
      });
    }
    if (agentsRes.status === "rejected" && appReposRes.status === "rejected") {
      throw agentsRes.reason;
    }
    return {
      repos: [...set].sort(),
      appRepoMap,
      installUrl: appReposRes.status === "fulfilled" ? appReposRes.value.install_url : null,
      appConfigured: appReposRes.status === "fulfilled" ? appReposRes.value.configured : false,
    };
  });

  const repos = useMemo(() => {
    const base = reposQ.data?.repos ?? [];
    if (repoParam && isValidRepo(repoParam) && !base.includes(repoParam)) {
      return [repoParam, ...base].sort();
    }
    return base;
  }, [reposQ.data?.repos, repoParam]);

  const currentRepo = repoParam || repos[0] || "";
  const appRepo = currentRepo ? reposQ.data?.appRepoMap.get(currentRepo) ?? null : null;

  const openTypedRepo = (e: FormEvent) => {
    e.preventDefault();
    const cleaned = typedRepo.trim();
    if (!isValidRepo(cleaned)) return;
    setRepoParam(cleaned);
    setTypedRepo("");
  };

  if (reposQ.loading && !reposQ.data) {
    return <PageSkeleton cards={3} />;
  }

  return (
    <div className="grid gap-6">
      <PageTitle
        eyebrow="Intelligence"
        title="Repo Wiki"
        badge={<FeaturePreviewBadge label="AI-maintained · Preview" />}
        description="Living architecture documentation, discovered conventions, review policy, and PR sync trail grounded in live repository intelligence."
        actions={
          <>
            <form onSubmit={openTypedRepo} className="flex items-center gap-1.5">
              <Input
                value={typedRepo}
                onChange={(e) => setTypedRepo(e.target.value)}
                placeholder="owner/name"
                aria-label="Open repository wiki"
                aria-invalid={!!typedRepo && !isValidRepo(typedRepo)}
                className="w-40"
              />
              <Button type="submit" variant="outline" disabled={!isValidRepo(typedRepo)}>
                Open
              </Button>
            </form>
            <Select
              value={currentRepo}
              onChange={(e) => setRepoParam(e.target.value)}
              aria-label="Select repository"
              className="min-w-52"
            >
              {!repos.length && <option value="">No repositories</option>}
              {repos.map((r) => (
                <option key={r} value={r}>
                  {r}
                </option>
              ))}
            </Select>
          </>
        }
      />

      {reposQ.error ? (
        <ErrorBox error={reposQ.error} onRetry={reposQ.reload} />
      ) : currentRepo ? (
        <WikiWorkspace key={currentRepo} repo={currentRepo} appRepo={appRepo} />
      ) : (
        <Card>
          <Empty
            title="Connect a repository to open its Repo Wiki"
            icon={<BookOpen />}
            action={
              <>
                <Button onClick={() => navigate("/repos")}>
                  <GitFork /> Open Repositories
                </Button>
                <Button variant="outline" onClick={() => navigate("/settings")}>
                  Configure GitHub App
                </Button>
              </>
            }
          >
            Enter any <code>owner/name</code> above, or connect your GitHub App on the Repositories page to generate live architecture guides and review documentation.
          </Empty>
        </Card>
      )}
    </div>
  );
}

function WikiWorkspace({ repo, appRepo }: { repo: string; appRepo: AppRepo | null }) {
  const api = useApi();
  const { busy, run } = useAction();
  const wikiQ = useQuery<WikiState>(() => api.wiki(repo), [repo]);

  const [autoUpdateOnMerge, setAutoUpdateOnMerge] = useState(false);
  const [ignoredPathsInput, setIgnoredPathsInput] = useState(
    "dist/**, build/**, node_modules/**, .venv/**, target/**, **/*.lock, docs/generated/**",
  );
  const settingsInitialized = useRef(false);

  // Seed the enable form from the repository's saved settings (including when
  // the wiki is currently disabled) so re-enabling preserves custom exclusions.
  useEffect(() => {
    if (!wikiQ.data || settingsInitialized.current) return;
    settingsInitialized.current = true;
    setAutoUpdateOnMerge(Boolean(wikiQ.data.settings.auto_update_on_merge));
    setIgnoredPathsInput(wikiQ.data.settings.ignored_paths.join(", "));
  }, [wikiQ.data]);

  if (wikiQ.loading && !wikiQ.data) {
    return <Spinner label={`Checking Repo Wiki status for ${repo}…`} />;
  }
  if (wikiQ.error) {
    return <ErrorBox error={wikiQ.error} onRetry={wikiQ.reload} />;
  }

  const wikiState = wikiQ.data!;
  const enabled = wikiState.settings.enabled;

  const enableWiki = async (indexImmediately: boolean) => {
    const ignored_paths = ignoredPathsInput
      .split(/[,\n]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    await run(
      indexImmediately ? "enable-and-index" : "enable",
      async () => {
        await api.saveWikiSettings(repo, {
          enabled: true,
          auto_update_on_merge: autoUpdateOnMerge,
          ignored_paths,
        });
        if (indexImmediately) {
          await api.indexWiki(repo, true);
        }
        return true;
      },
      indexImmediately
        ? `Enabled Repo Wiki and indexed ${repo}`
        : `Enabled Repo Wiki for ${repo}`,
    );
    // Settings may have been saved even when the subsequent index call failed;
    // always re-read so the UI reflects the persisted enabled state.
    await wikiQ.reload();
  };

  if (!enabled) {
    return (
      <Card className="overflow-hidden">
        <div className="border-b border-border/80 bg-surface-subtle/50 px-6 py-5">
          <div className="flex flex-wrap items-start justify-between gap-4">
            <div className="flex items-start gap-3.5">
              <div className="flex size-11 shrink-0 items-center justify-center rounded-xl border border-primary/25 bg-primary/10 text-primary-ink">
                <BookOpen className="size-5" />
              </div>
              <div>
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="text-base font-semibold tracking-tight text-foreground">
                    Set up Repo Wiki for <span className="font-mono">{repo}</span>
                  </h2>
                  <Badge tone="neutral">Indexing off</Badge>
                </div>
                <p className="mt-1 max-w-2xl text-sm leading-relaxed text-muted-foreground">
                  Repo Wiki is strictly opt-in per repository. Nothing is fetched, indexed, or synced for{" "}
                  <code className="font-mono">{repo}</code> until you manually enable it below.
                </p>
              </div>
            </div>
          </div>
        </div>

        <div className="grid gap-5 p-6 lg:grid-cols-[minmax(0,1fr)_22rem]">
          <div className="grid gap-4">
            <div className="grid gap-2.5 sm:grid-cols-3">
              {[
                {
                  title: "Codebase tree & modules",
                  desc: "Scans the default branch tree to map real modules, languages, and entrypoints.",
                },
                {
                  title: "Manifests & commands",
                  desc: "Reads README, CONTRIBUTING, package.json, pyproject.toml, and Cargo.toml.",
                },
                {
                  title: "Grounded Wiki Q&A",
                  desc: "Answers architecture and convention questions grounded in indexed modules & memory.",
                },
              ].map((item) => (
                <div key={item.title} className="rounded-xl border border-border/80 bg-surface-subtle/40 p-3.5">
                  <div className="text-xs font-semibold text-foreground">{item.title}</div>
                  <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{item.desc}</p>
                </div>
              ))}
            </div>

            <Field label="Ignored paths" hint="Comma-separated globs excluded from repository indexing.">
              <Input
                value={ignoredPathsInput}
                onChange={(e) => setIgnoredPathsInput(e.target.value)}
                className="font-mono text-xs"
              />
            </Field>

            <label className="flex items-center justify-between gap-3 rounded-lg border border-border/80 bg-surface-subtle/50 px-3.5 py-3 text-sm">
              <div>
                <div className="font-medium text-foreground">Auto-refresh index when PRs merge</div>
                <div className="text-xs text-muted-foreground">
                  Re-index changed modules automatically after a pull request merges into the default branch.
                </div>
              </div>
              <Switch
                checked={autoUpdateOnMerge}
                onChange={setAutoUpdateOnMerge}
                label="Auto-refresh on merge"
              />
            </label>
          </div>

          <div className="flex flex-col justify-between gap-4 rounded-xl border border-border/80 bg-surface-subtle/45 p-5">
            <div className="grid gap-2">
              <div className="text-sm font-semibold text-foreground">Ready to enable?</div>
              <p className="text-xs leading-relaxed text-muted-foreground">
                You can re-index manually, adjust ignored paths, clear the cached index, or disable Repo Wiki for{" "}
                <code className="font-mono">{repo}</code> at any time.
              </p>
              {wikiState.has_index && (
                <Badge tone="info" className="w-fit">
                  Previous index cached on backend
                </Badge>
              )}
            </div>
            <div className="grid gap-2">
              <Button
                busy={busy === "enable-and-index"}
                disabled={busy !== null}
                onClick={() => void enableWiki(true)}
              >
                <Sparkle /> Enable Repo Wiki &amp; Index Now
              </Button>
              <Button
                variant="outline"
                busy={busy === "enable"}
                disabled={busy !== null}
                onClick={() => void enableWiki(false)}
              >
                <BookOpen /> Enable only (index later)
              </Button>
            </div>
          </div>
        </div>
      </Card>
    );
  }

  return (
    <WikiWorkspaceContent
      repo={repo}
      appRepo={appRepo}
      wikiState={wikiState}
      onReloadWiki={wikiQ.reload}
      onDisable={async () => {
        const ok = await run(
          "disable-wiki",
          () => api.saveWikiSettings(repo, { enabled: false }),
          `Disabled Repo Wiki for ${repo}`,
        );
        if (ok) await wikiQ.reload();
      }}
    />
  );
}

function WikiWorkspaceContent({
  repo,
  appRepo,
  wikiState,
  onReloadWiki,
  onDisable,
}: {
  repo: string;
  appRepo: AppRepo | null;
  wikiState: WikiState;
  onReloadWiki: () => Promise<void>;
  onDisable: () => void | Promise<void>;
}) {
  const api = useApi();
  const toast = useToast();
  const { busy, run } = useAction();

  const [section, setSection] = useState<WikiSectionId>("overview");
  const [treeSearch, setTreeSearch] = useState("");
  const [rightRailOpen, setRightRailOpen] = useState(true);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [maintSettings, setMaintSettings] = useState<AutoMaintenanceSettings>(() => ({
    autoUpdateOnMerge: wikiState.settings.auto_update_on_merge,
    driftAlerts: wikiState.settings.drift_alerts,
    syncPolicyChanges: wikiState.settings.sync_policy_changes,
    cadence: wikiState.settings.cadence,
    ignoredPaths: wikiState.settings.ignored_paths.join(", "),
  }));
  const [selectedModuleId, setSelectedModuleId] = useState<string>("__core__");
  const [archView, setArchView] = useState<"graph" | "directory">("graph");
  const [includeDismissed, setIncludeDismissed] = useState(false);
  const [includePendingFacts, setIncludePendingFacts] = useState(true);
  const [policyView, setPolicyView] = useState<"structured" | "yaml" | "json">("structured");
  const [prStateFilter, setPrStateFilter] = useState<"all" | "open" | "closed">("all");
  const [qaInput, setQaInput] = useState("");
  const [qaHistory, setQaHistory] = useState<QaAnswer[]>([]);

  useEffect(() => {
    setMaintSettings({
      autoUpdateOnMerge: wikiState.settings.auto_update_on_merge,
      driftAlerts: wikiState.settings.drift_alerts,
      syncPolicyChanges: wikiState.settings.sync_policy_changes,
      cadence: wikiState.settings.cadence,
      ignoredPaths: wikiState.settings.ignored_paths.join(", "),
    });
  }, [wikiState.settings]);

  useEffect(() => {
    setSelectedModuleId("__core__");
    setQaHistory([]);
  }, [repo]);

  const wikiIndex = wikiState.index;

  const runIndex = async (force = true) => {
    const out = await run("index", () => api.indexWiki(repo, force));
    if (out) {
      toast(
        out.index.unchanged
          ? `Wiki index is already up to date (${out.index.file_count} files)`
          : `Indexed ${out.index.file_count} files across ${out.index.module_count} modules`,
      );
      await onReloadWiki();
    }
  };

  const q = useQuery<WikiDataBundle>(async () => {
    const [memRes, mdRes, cfgRes, anaRes, pullsRes] = await Promise.allSettled([
      api.memory(repo),
      api.memoryMarkdown(repo),
      api.repoConfig(repo),
      api.analytics(repo),
      api.repoPulls(repo, "all"),
    ]);
    return {
      memory: memRes.status === "fulfilled" ? memRes.value : null,
      memoryError: memRes.status === "rejected" ? (memRes.reason as Error).message : null,
      markdown: mdRes.status === "fulfilled" ? mdRes.value.markdown : null,
      config: cfgRes.status === "fulfilled" ? cfgRes.value : null,
      analytics: anaRes.status === "fulfilled" ? anaRes.value : null,
      pulls: pullsRes.status === "fulfilled" ? pullsRes.value.items : [],
      pullsError: pullsRes.status === "rejected" ? (pullsRes.reason as Error).message : null,
    };
  }, [repo]);

  const syncRepoFacts = async () => {
    const out = await run("sync", () => api.bootstrapMemory(repo));
    if (out) {
      toast(
        out.created.length
          ? `Synced ${out.created.length} new repo fact${out.created.length === 1 ? "" : "s"} (${out.skipped} unchanged)`
          : `Repo facts are up to date (${out.skipped} existing)`,
      );
      await q.reload();
    }
  };

  const bundle: WikiDataBundle = q.data ?? {
    memory: null,
    memoryError: null,
    markdown: null,
    config: null,
    analytics: null,
    pulls: [],
    pullsError: null,
  };

  const items = bundle.memory?.items ?? [];
  const profile = bundle.memory?.profile;
  const languages = profile?.languages ?? [];
  const frameworks = profile?.frameworks ?? [];
  const activeItems = useMemo(() => items.filter((m) => m.status === "active"), [items]);
  const pendingItems = useMemo(() => items.filter((m) => m.status === "pending"), [items]);
  const repoFacts = useMemo(() => items.filter((m) => m.kind === "repo_fact" && m.status !== "archived"), [items]);
  const learnings = useMemo(() => items.filter((m) => m.kind === "learning" && m.status !== "archived"), [items]);
  const incidents = useMemo(() => items.filter((m) => m.kind === "incident" && m.status !== "archived"), [items]);
  const openPulls = useMemo(() => bundle.pulls.filter((p) => p.state === "open"), [bundle.pulls]);

  const moduleGraph = useMemo(
    () => buildModuleGraph(repo, items, languages, frameworks, wikiIndex),
    [repo, items, languages, frameworks, wikiIndex],
  );

  const selectedModule =
    moduleGraph.nodes.find((n) => n.id === selectedModuleId) ?? moduleGraph.nodes[0];

  // Searchable tree filtering (matches section metadata + live data hits)
  const treeMatches = useMemo(() => {
    const needle = treeSearch.trim().toLowerCase();
    const map = new Map<WikiSectionId, number>();
    if (!needle) return map;

    const factHits = items.filter(
      (m) =>
        m.status !== "archived" &&
        (m.text.toLowerCase().includes(needle) || m.scope_globs.some((g) => g.toLowerCase().includes(needle))),
    );
    const incidentHits = factHits.filter((m) => m.kind === "incident").length;
    const convHits = factHits.filter((m) => m.kind !== "incident").length;
    const prHits = bundle.pulls.filter(
      (p) => p.title.toLowerCase().includes(needle) || p.head_ref.toLowerCase().includes(needle) || p.author.toLowerCase().includes(needle),
    ).length;
    const cfgHits = bundle.config && JSON.stringify(bundle.config.config).toLowerCase().includes(needle) ? 1 : 0;
    const stackHits = [...languages, ...frameworks].filter((s) => s.toLowerCase().includes(needle)).length;
    const mdHits = bundle.markdown && bundle.markdown.toLowerCase().includes(needle) ? 1 : 0;

    if (stackHits) map.set("overview", stackHits);
    if (factHits.length) map.set("architecture", factHits.length);
    if (convHits) map.set("conventions", convHits);
    if (cfgHits) map.set("policy", cfgHits);
    if (incidentHits) map.set("incidents", incidentHits);
    if (prHits) map.set("changelog", prHits);
    if (mdHits) map.set("source", mdHits);
    return map;
  }, [treeSearch, items, bundle.pulls, bundle.config, bundle.markdown, languages, frameworks]);

  const filteredSections = useMemo(() => {
    const needle = treeSearch.trim().toLowerCase();
    if (!needle) return WIKI_SECTIONS;
    return WIKI_SECTIONS.filter(
      (s) =>
        s.title.toLowerCase().includes(needle) ||
        s.description.toLowerCase().includes(needle) ||
        treeMatches.has(s.id),
    );
  }, [treeSearch, treeMatches]);

  const currentMeta = WIKI_SECTIONS.find((s) => s.id === section) ?? WIKI_SECTIONS[0];

  const sectionCounts: Partial<Record<WikiSectionId, number>> = {
    architecture: moduleGraph.nodes.length - 1,
    conventions: repoFacts.length + learnings.length,
    incidents: incidents.length,
    changelog: bundle.pulls.length,
  };

  const outlineItems = useMemo(() => {
    switch (section) {
      case "overview":
        return [
          { id: "wiki-overview-summary", label: "Repository profile" },
          { id: "wiki-overview-stack", label: "Detected tech stack" },
          { id: "wiki-overview-health", label: "Review health & coverage" },
          { id: "wiki-overview-prs", label: "Active pull requests" },
        ];
      case "architecture":
        return [
          { id: "wiki-arch-graph", label: "Interactive module graph" },
          { id: "wiki-arch-inspector", label: "Selected module inspector" },
        ];
      case "conventions":
        return [
          { id: "wiki-conv-controls", label: "Scope filters" },
          { id: "wiki-conv-groups", label: "Rules by file scope" },
        ];
      case "policy":
        return [
          { id: "wiki-policy-summary", label: "Effective policy summary" },
          { id: "wiki-policy-source", label: "Configuration source" },
        ];
      case "incidents":
        return [
          { id: "wiki-inc-recorded", label: "Recorded incidents" },
          { id: "wiki-inc-hotspots", label: "Recurring finding hotspots" },
        ];
      case "changelog":
        return [
          { id: "wiki-chg-sync", label: "Auto-sync status" },
          { id: "wiki-chg-feed", label: "Pull request trail" },
        ];
      case "source":
        return [{ id: "wiki-src-md", label: ".pr-agent/memory.md" }];
    }
  }, [section]);

  const samplePrompts = useMemo(() => {
    const firstGlob = items.find((m) => m.scope_globs.some((g) => g !== "**"))?.scope_globs[0];
    return [
      firstGlob ? `What rules apply to ${firstGlob}?` : "What conventions are active in this repo?",
      "What are the top recurring review issues?",
      "How is merge readiness configured?",
      "Summarize recent PR activity",
    ];
  }, [items]);

  const submitQuestion = async (promptText?: string) => {
    const text = (promptText ?? qaInput).trim();
    if (!text) return;
    if (!promptText) setQaInput("");
    const res = await run("ask", () => api.askWiki(repo, text));
    // A failed/refused request must surface as an error, not as a locally
    // synthesized successful answer.
    if (!res) return;
    const ans: QaAnswer = {
      id: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
      question: text,
      summary: res.answer,
      matches: res.references.map((r) => ({
        label: r.label,
        detail: r.detail,
        section: (WIKI_SECTIONS.some((s) => s.id === r.section) ? r.section : "overview") as WikiSectionId,
        badge: r.badge,
      })),
    };
    setQaHistory((prev) => [ans, ...prev].slice(0, 6));
  };

  if (q.loading && !q.data) {
    return <Spinner label={`Loading Repo Wiki for ${repo}…`} />;
  }

  return (
    <>
      {/* Mobile/Tablet Section Picker */}
      <div className="flex flex-wrap items-center gap-2 lg:hidden">
        <Select
          value={section}
          onChange={(e) => setSection(e.target.value as WikiSectionId)}
          aria-label="Wiki section"
          className="flex-1"
        >
          {WIKI_SECTIONS.map((s) => (
            <option key={s.id} value={s.id}>
              {s.title}
            </option>
          ))}
        </Select>
        <Button size="sm" variant="primary" busy={busy === "index"} onClick={() => void runIndex(true)}>
          <Sparkle /> {wikiIndex ? "Re-index" : "Index"}
        </Button>
        <Button size="sm" variant="outline" busy={busy === "sync"} onClick={syncRepoFacts}>
          <ArrowsClockwise /> Sync facts
        </Button>
        <Button size="sm" variant="outline" onClick={() => setRightRailOpen((v) => !v)}>
          <ChatText /> Ask Wiki
        </Button>
      </div>

      {/* Main 3-Pane Editorial Workspace */}
      <div
        className={cn(
          "grid items-start gap-5",
          rightRailOpen
            ? "lg:grid-cols-[15.25rem_minmax(0,1fr)] xl:grid-cols-[15.25rem_minmax(0,1fr)_18.25rem]"
            : "lg:grid-cols-[15.25rem_minmax(0,1fr)]",
        )}
      >
        {/* LEFT PANE: Wiki Sidebar & Tree */}
        <aside className="hidden lg:sticky lg:top-20 lg:grid lg:gap-4">
          {/* Auto-Maintenance Status Card */}
          <Card className="p-3.5">
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <div className="flex items-center gap-1.5">
                  <StatusPill tone={maintSettings.autoUpdateOnMerge ? "success" : "neutral"} pulse={maintSettings.autoUpdateOnMerge}>
                    {maintSettings.autoUpdateOnMerge ? "Auto-sync ready" : "Auto-sync paused"}
                  </StatusPill>
                </div>
                <p className="mt-2 text-xs font-medium text-foreground">Auto-maintained on PR merge</p>
                <p className="mt-0.5 text-[11px] leading-relaxed text-muted-foreground">
                  {profile?.bootstrapped_at
                    ? `Facts synced ${relTime(profile.bootstrapped_at)}`
                    : "Not bootstrapped yet — sync repo docs to index facts."}
                </p>
              </div>
              <FeaturePreviewBadge label="Preview" tone="info" />
            </div>

            <div className="mt-3 flex items-center gap-1.5">
              <Button size="xs" variant="primary" className="flex-1" busy={busy === "sync"} onClick={syncRepoFacts}>
                <ArrowsClockwise /> Sync repo facts
              </Button>
              <Button
                size="xs"
                variant="outline"
                aria-label="Auto-maintenance settings"
                title="Auto-maintenance settings"
                onClick={() => setSettingsOpen(true)}
              >
                <Faders />
              </Button>
            </div>
          </Card>

          {/* Searchable Hierarchical Wiki Tree */}
          <Card className="overflow-hidden">
            <div className="border-b border-border/80 p-2.5">
              <div className="relative">
                <MagnifyingGlass className="pointer-events-none absolute top-2.5 left-2.5 size-3.5 text-muted-foreground" />
                <Input
                  value={treeSearch}
                  onChange={(e) => setTreeSearch(e.target.value)}
                  placeholder="Filter wiki pages…"
                  aria-label="Filter wiki pages"
                  className="h-8 pl-8 text-xs"
                />
              </div>
            </div>

            <nav aria-label="Wiki sections" className="grid gap-3 p-2.5">
              {WIKI_GROUPS.map((group) => {
                const groupItems = filteredSections.filter((s) => s.group === group);
                if (!groupItems.length) return null;
                return (
                  <div key={group} className="grid gap-0.5">
                    <div className="px-2 pb-1 text-[11px] font-medium text-muted-foreground">{group}</div>
                    {groupItems.map((item) => {
                      const Icon = item.icon;
                      const active = section === item.id;
                      const matchCount = treeMatches.get(item.id);
                      const count = sectionCounts[item.id];
                      return (
                        <button
                          key={item.id}
                          type="button"
                          onClick={() => setSection(item.id)}
                          aria-current={active ? "page" : undefined}
                          className={cn(
                            "group relative flex w-full cursor-pointer items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs transition-colors",
                            active
                              ? "bg-surface-elevated font-medium text-foreground ring-1 ring-border/80"
                              : "text-muted-foreground hover:bg-surface-subtle hover:text-foreground",
                          )}
                        >
                          {active && <span className="absolute top-1.5 bottom-1.5 left-0 w-0.5 rounded-full bg-primary" />}
                          <Icon className={cn("size-3.5 shrink-0", active ? "text-primary-ink" : "text-muted-foreground group-hover:text-foreground")} />
                          <span className="min-w-0 flex-1 truncate">{item.shortTitle}</span>
                          {matchCount !== undefined ? (
                            <Badge tone="accent" className="px-1.5 py-0 text-[10px]">
                              {matchCount}
                            </Badge>
                          ) : count !== undefined && count > 0 ? (
                            <span className="font-mono text-[11px] tabular-nums text-muted-foreground">{count}</span>
                          ) : null}
                        </button>
                      );
                    })}
                  </div>
                );
              })}
              {!filteredSections.length && (
                <p className="px-2 py-4 text-center text-xs text-muted-foreground">No sections match "{treeSearch}".</p>
              )}
            </nav>

            <div className="flex items-center justify-between gap-2 border-t border-border/80 bg-surface-subtle/50 px-3 py-2.5 text-xs">
              <button
                type="button"
                onClick={() => navigate(`/memory?repo=${encodeURIComponent(repo)}`)}
                className="inline-flex cursor-pointer items-center gap-1 font-medium text-muted-foreground transition-colors hover:text-foreground"
              >
                Edit in Memory <ArrowUpRight className="size-3" />
              </button>
              <button
                type="button"
                onClick={() => navigate(`/inbox?repo=${encodeURIComponent(repo)}`)}
                className="inline-flex cursor-pointer items-center gap-1 font-medium text-muted-foreground transition-colors hover:text-foreground"
              >
                PR Inbox <ArrowUpRight className="size-3" />
              </button>
            </div>
          </Card>
        </aside>

        {/* CENTER PANE: Editorial Reading Canvas */}
        <article className="min-w-0 grid gap-5">
          {/* Breadcrumb + Provenance Strip */}
          <Card className="overflow-hidden">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border/80 bg-surface-subtle/55 px-5 py-3">
              <div className="flex min-w-0 flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                <span className="font-mono font-medium text-foreground">{repo}</span>
                <CaretRight className="size-3.5 shrink-0 opacity-60" />
                <span>{currentMeta.group}</span>
                <CaretRight className="size-3.5 shrink-0 opacity-60" />
                <span className="font-medium text-foreground">{currentMeta.title}</span>
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                <Button size="xs" variant="outline" onClick={() => setSettingsOpen(true)}>
                  <SlidersHorizontal /> Auto-sync
                </Button>
                <Button size="xs" variant="ghost" onClick={onDisable} title="Turn the wiki off for this repository">
                  Disable wiki
                </Button>
                <Button
                  size="xs"
                  variant="ghost"
                  onClick={() => setRightRailOpen((v) => !v)}
                  title={rightRailOpen ? "Hide outline & assistant" : "Show outline & assistant"}
                >
                  {rightRailOpen ? <CaretDoubleRight /> : <CaretDoubleLeft />}
                  <span className="hidden sm:inline">{rightRailOpen ? "Hide rail" : "Ask Wiki"}</span>
                </Button>
              </div>
            </div>

            <div className="px-6 py-5">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2.5">
                    <h2 className="text-xl font-semibold tracking-tight text-foreground">{currentMeta.title}</h2>
                    {currentMeta.previewBadge && <FeaturePreviewBadge label={currentMeta.previewBadge} />}
                  </div>
                  <p className="mt-1.5 max-w-[68ch] text-sm leading-relaxed text-muted-foreground">{currentMeta.description}</p>
                </div>

                <div className="hidden lg:flex items-center gap-2">
                  <Button size="sm" variant="primary" busy={busy === "index"} onClick={() => void runIndex(true)}>
                    <Sparkle /> {wikiIndex ? "Re-index repo" : "Index repository"}
                  </Button>
                  <Button size="sm" variant="outline" busy={busy === "sync"} onClick={syncRepoFacts}>
                    <ArrowsClockwise /> Sync facts
                  </Button>
                </div>
              </div>

              {/* Grounding provenance bar */}
              <div className="mt-4 flex flex-wrap items-center gap-2 border-t border-border/70 pt-3.5 text-xs">
                {wikiIndex ? (
                  <StatusPill tone="success">
                    Indexed {wikiIndex.file_count} files · {wikiIndex.module_count} modules
                    {wikiIndex.indexed_sha ? ` (${wikiIndex.indexed_sha.slice(0, 7)})` : ""}
                  </StatusPill>
                ) : (
                  <StatusPill tone="warning">
                    Not indexed yet — click Index repository
                  </StatusPill>
                )}
                <StatusPill tone={activeItems.length > 0 ? "info" : "neutral"}>
                  {activeItems.length} active fact{activeItems.length === 1 ? "" : "s"}
                  {pendingItems.length > 0 ? ` (+${pendingItems.length} pending)` : ""}
                </StatusPill>
                {bundle.config && (
                  <Badge tone={bundle.config.source === "repo" ? "info" : "neutral"}>
                    {bundle.config.source === "repo" ? `${bundle.config.filename ?? "Repository config"} active` : "Default policy"}
                  </Badge>
                )}
                {wikiIndex?.indexed_at && (
                  <Badge tone="neutral">
                    <Clock className="size-3" /> Indexed {relTime(wikiIndex.indexed_at)}
                  </Badge>
                )}
                <Badge tone={wikiState.settings.auto_update_on_merge ? "success" : "neutral"}>
                  Auto-sync on merge: {wikiState.settings.auto_update_on_merge ? "On" : "Off"}
                </Badge>
              </div>
            </div>
          </Card>

          {bundle.memoryError && <ErrorBox error={`Could not load repo memory: ${bundle.memoryError}`} onRetry={q.reload} />}

          {/* SECTION 1: OVERVIEW & TECH STACK */}
          {section === "overview" && (
            <div className="grid gap-5">
              <SectionCard
                title="Repository profile"
                description="Live repository metadata, detected runtime stack, and knowledge coverage."
                icon={<GitFork />}
                actions={
                  appRepo?.html_url && (
                    <a href={appRepo.html_url} target="_blank" rel="noreferrer">
                      <Button size="xs" variant="outline">
                        Open on GitHub <ArrowSquareOut />
                      </Button>
                    </a>
                  )
                }
              >
                <div id="wiki-overview-summary" className="grid gap-5 sm:grid-cols-2">
                  <div className="space-y-3">
                    {wikiIndex?.pages?.overview?.summary ? (
                      <div className="max-w-[64ch] whitespace-pre-line text-sm leading-relaxed text-foreground/90">
                        {wikiIndex.pages.overview.summary}
                      </div>
                    ) : (
                      <p className="max-w-[64ch] text-sm leading-relaxed text-foreground/90">
                        <span className="font-mono font-medium">{repo}</span>{" "}
                        {languages.length
                          ? `is indexed primarily as a ${languages.join(", ")} codebase${frameworks.length ? ` built with ${frameworks.join(", ")}` : ""}.`
                          : "has Repo Wiki enabled. Click Index repository to scan the file tree, detect modules, and generate an overview."}
                      </p>
                    )}
                    <div className="flex flex-wrap gap-1.5">
                      {appRepo && <Badge tone={appRepo.private ? "neutral" : "info"}>{appRepo.private ? "Private repo" : "Public repo"}</Badge>}
                      {appRepo?.default_branch && <CodeChip icon={<GitBranch />}>{appRepo.default_branch}</CodeChip>}
                      {appRepo?.account && <Badge tone="neutral">Owner: {appRepo.account}</Badge>}
                    </div>
                  </div>

                  <KeyValueList
                    items={[
                      { label: "Grounded knowledge", value: `${activeItems.length} active / ${items.length} total`, mono: true },
                      { label: "Blocking rules", value: `${activeItems.filter((m) => m.blocking).length}`, mono: true },
                      { label: "Open pull requests", value: `${openPulls.length}`, mono: true },
                      {
                        label: "Last fact bootstrap",
                        value: profile?.bootstrapped_at ? relTime(profile.bootstrapped_at) : "Never",
                      },
                    ]}
                  />
                </div>

                {/* Tech stack pills */}
                <div id="wiki-overview-stack" className="mt-5 border-t border-border/70 pt-4">
                  <div className="mb-2.5 flex items-center justify-between gap-2">
                    <h3 className="text-xs font-semibold text-foreground">Detected languages & frameworks</h3>
                    {!languages.length && !frameworks.length && (
                      <Button size="xs" variant="subtle" busy={busy === "sync"} onClick={syncRepoFacts}>
                        <Sparkle /> Detect stack now
                      </Button>
                    )}
                  </div>
                  {languages.length || frameworks.length ? (
                    <div className="flex flex-wrap gap-2">
                      {languages.map((lang) => (
                        <CodeChip key={`lang-${lang}`} tone="accent">
                          {lang}
                        </CodeChip>
                      ))}
                      {frameworks.map((fw) => (
                        <CodeChip key={`fw-${fw}`} tone="info">
                          {fw}
                        </CodeChip>
                      ))}
                    </div>
                  ) : (
                    <p className="text-xs text-muted-foreground">
                      No stack fingerprint recorded yet. Sync repo facts to parse manifests, README, CONTRIBUTING.md, and AGENTS.md.
                    </p>
                  )}
                </div>
              </SectionCard>

              {/* Review health & coverage */}
              <div id="wiki-overview-health" className="grid gap-5 md:grid-cols-2">
                <SectionCard
                  title="Review health snapshot"
                  description="Per-repository pull request readiness and signal telemetry."
                  icon={<ShieldCheck />}
                >
                  {bundle.analytics ? (
                    <div className="grid gap-4">
                      <div className="flex items-center gap-4">
                        <ScoreRing score={bundle.analytics.prs.avg_score ?? 0} size={56} stroke={5} />
                        <div className="min-w-0">
                          <div className="text-sm font-semibold text-foreground">
                            {bundle.analytics.prs.avg_score !== null ? `Average readiness ${bundle.analytics.prs.avg_score}/100` : "No scored PRs yet"}
                          </div>
                          <p className="mt-0.5 text-xs text-muted-foreground">
                            {bundle.analytics.prs.total} tracked PR{bundle.analytics.prs.total === 1 ? "" : "s"} ({bundle.analytics.prs.open} open,{" "}
                            {bundle.analytics.prs.merged} merged)
                          </p>
                          {bundle.analytics.findings.signal_rate !== null && (
                            <p className="mt-1 font-mono text-xs text-success tabular-nums">
                              {bundle.analytics.findings.signal_rate}% finding signal rate
                            </p>
                          )}
                        </div>
                      </div>
                      <div className="grid grid-cols-2 gap-2.5 border-t border-border/70 pt-3.5 text-xs">
                        <div className="rounded-lg border border-border/70 bg-surface-subtle/60 px-3 py-2">
                          <div className="text-muted-foreground">Total findings</div>
                          <div className="mt-0.5 font-mono text-base font-semibold tabular-nums text-foreground">
                            {bundle.analytics.findings.total}
                          </div>
                        </div>
                        <div className="rounded-lg border border-border/70 bg-surface-subtle/60 px-3 py-2">
                          <div className="text-muted-foreground">Memory-driven hits</div>
                          <div className="mt-0.5 font-mono text-base font-semibold tabular-nums text-info">
                            {bundle.analytics.findings.by_source.memory ?? 0}
                          </div>
                        </div>
                      </div>
                    </div>
                  ) : (
                    <p className="text-xs text-muted-foreground">Analytics will populate after PR reviews run on this repository.</p>
                  )}
                </SectionCard>

                <SectionCard
                  title="Knowledge inventory"
                  description="Distribution of live facts powering this wiki."
                  icon={<Stack />}
                  actions={
                    <Button size="xs" variant="ghost" onClick={() => setSection("conventions")}>
                      Browse all
                    </Button>
                  }
                >
                  <div className="grid gap-3">
                    {(
                      [
                        { label: "Repo facts", count: repoFacts.length, tone: "warning" as const },
                        { label: "Learnings & conventions", count: learnings.length, tone: "info" as const },
                        { label: "Incidents & gotchas", count: incidents.length, tone: "danger" as const },
                        {
                          label: "Dismissed patterns",
                          count: items.filter((m) => m.kind === "dismissed_pattern" && m.status !== "archived").length,
                          tone: "neutral" as const,
                        },
                      ] as const
                    ).map((row) => (
                      <div key={row.label} className="grid gap-1">
                        <div className="flex items-center justify-between text-xs">
                          <span className="text-muted-foreground">{row.label}</span>
                          <span className="font-mono font-medium tabular-nums text-foreground">{row.count}</span>
                        </div>
                        <ProgressBar value={row.count} max={Math.max(1, activeItems.length + pendingItems.length)} tone={row.tone} />
                      </div>
                    ))}
                  </div>
                </SectionCard>
              </div>

              {/* Active Pull Requests */}
              <SectionCard
                title="Open pull requests"
                description="Current branches in flight that will trigger wiki updates upon merge."
                icon={<GitPullRequest />}
                actions={
                  <Button size="xs" variant="outline" onClick={() => setSection("changelog")}>
                    View full changelog
                  </Button>
                }
                padded={false}
              >
                <div id="wiki-overview-prs">
                  {bundle.pullsError ? (
                    <div className="p-4 text-xs text-muted-foreground">
                      Could not fetch live GitHub pull requests ({bundle.pullsError}). Ensure the GitHub App is installed on {repo}.
                    </div>
                  ) : openPulls.length ? (
                    <ul className="divide-y divide-border/70">
                      {openPulls.slice(0, 5).map((pr) => (
                        <li key={pr.number} className="flex flex-wrap items-center justify-between gap-3 px-5 py-3 text-sm">
                          <div className="min-w-0 flex-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <CodeChip tone="accent">#{pr.number}</CodeChip>
                              <a href={pr.url} target="_blank" rel="noreferrer" className="truncate font-medium text-foreground hover:underline">
                                {pr.title}
                              </a>
                              {pr.draft && <Badge>draft</Badge>}
                            </div>
                            <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                              <span>@{pr.author}</span>
                              <span className="font-mono text-[11px]">
                                {pr.head_ref} → {pr.base_ref}
                              </span>
                              <span>Updated {relTime(pr.updated_at)}</span>
                            </div>
                          </div>
                          <a href={pr.url} target="_blank" rel="noreferrer" aria-label={`Open PR #${pr.number} on GitHub`}>
                            <Button size="xs" variant="ghost">
                              <ArrowSquareOut />
                            </Button>
                          </a>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <Empty title="No open pull requests right now" icon={<GitPullRequest />}>
                      When pull requests open on <span className="font-mono">{repo}</span>, they appear here alongside their affected wiki sections.
                    </Empty>
                  )}
                </div>
              </SectionCard>
            </div>
          )}

          {/* SECTION 2: ARCHITECTURE & MODULE MAP */}
          {section === "architecture" && (
            <div className="grid gap-5">
              <SectionCard
                title="System module map"
                description={
                  moduleGraph.isPreview
                    ? "Preview architectural blueprint — add path-scoped rules or sync repo facts to map real repository modules."
                    : `Interactive dependency topology derived from ${moduleGraph.nodes.length - 1} real path scopes in ${repo}.`
                }
                icon={<Graph />}
                badge={moduleGraph.isPreview ? <FeaturePreviewBadge label="Preview blueprint" /> : <Badge tone="success">Live scopes</Badge>}
                actions={
                  <SegmentedControl
                    value={archView}
                    onChange={setArchView}
                    items={[
                      { value: "graph", label: "Graph" },
                      { value: "directory", label: "Directory" },
                    ]}
                  />
                }
              >
                <div id="wiki-arch-graph">
                  {archView === "graph" ? (
                    <div className="overflow-hidden rounded-xl border border-border/80 bg-surface-subtle/70">
                      <svg
                        viewBox="0 0 760 392"
                        className="h-auto w-full select-none"
                        role="img"
                        aria-label={`Architecture module graph for ${repo}`}
                      >
                        <defs>
                          <pattern id="wiki-grid" width="24" height="24" patternUnits="userSpaceOnUse">
                            <circle cx="1.5" cy="1.5" r="1" fill="currentColor" className="text-border" />
                          </pattern>
                        </defs>
                        <rect width="760" height="392" fill="url(#wiki-grid)" opacity="0.65" />

                        {/* Edges from center core to each module */}
                        {moduleGraph.nodes
                          .filter((n) => n.id !== "__core__")
                          .map((node) => {
                            const core = moduleGraph.nodes[0];
                            const isSelected = selectedModule?.id === node.id || selectedModule?.id === "__core__";
                            const mx = (core.x + node.x) / 2;
                            const my = (core.y + node.y) / 2 - 14;
                            return (
                              <g key={`edge-${node.id}`}>
                                <path
                                  d={`M ${core.x} ${core.y} Q ${mx} ${my} ${node.x} ${node.y}`}
                                  fill="none"
                                  stroke="currentColor"
                                  strokeWidth={isSelected ? 2.2 : 1.3}
                                  strokeDasharray={node.isPreview ? "5 4" : undefined}
                                  className={cn(
                                    "transition-all duration-200",
                                    isSelected ? "text-primary-ink" : "text-border",
                                  )}
                                />
                                <circle
                                  cx={mx}
                                  cy={my + 6}
                                  r={3}
                                  className={cn(isSelected ? "fill-primary" : "fill-muted-foreground/40")}
                                />
                              </g>
                            );
                          })}

                        {/* Nodes */}
                        {moduleGraph.nodes.map((node) => {
                          const selected = selectedModule?.id === node.id;
                          const isCore = node.kind === "core";
                          const w = isCore ? 178 : 164;
                          const h = isCore ? 66 : 62;
                          return (
                            <g
                              key={node.id}
                              transform={`translate(${node.x - w / 2}, ${node.y - h / 2})`}
                              onClick={() => setSelectedModuleId(node.id)}
                              className="cursor-pointer"
                              role="button"
                              tabIndex={0}
                              onKeyDown={(e) => {
                                if (e.key === "Enter" || e.key === " ") {
                                  e.preventDefault();
                                  setSelectedModuleId(node.id);
                                }
                              }}
                            >
                              <rect
                                width={w}
                                height={h}
                                rx={12}
                                className={cn(
                                  "transition-all duration-150",
                                  selected
                                    ? "fill-card stroke-primary"
                                    : isCore
                                      ? "fill-card stroke-info/60"
                                      : "fill-card stroke-border hover:stroke-primary/60",
                                )}
                                strokeWidth={selected ? 2.2 : 1.2}
                              />
                              <rect
                                x={10}
                                y={11}
                                width={6}
                                height={h - 22}
                                rx={3}
                                className={cn(
                                  isCore
                                    ? "fill-primary"
                                    : node.entries.some((e) => e.kind === "incident")
                                      ? "fill-destructive"
                                      : node.entries.length > 0
                                        ? "fill-info"
                                        : "fill-muted-foreground/40",
                                )}
                              />
                              <text
                                x={26}
                                y={28}
                                className="fill-foreground text-[12.5px] font-semibold"
                                style={{ fontFamily: "var(--font-sans)" }}
                              >
                                {node.label.length > 18 ? `${node.label.slice(0, 17)}…` : node.label}
                              </text>
                              <text
                                x={26}
                                y={46}
                                className="fill-muted-foreground text-[10.5px]"
                                style={{ fontFamily: "var(--font-mono)" }}
                              >
                                {node.role.length > 22 ? `${node.role.slice(0, 21)}…` : node.role}
                              </text>
                            </g>
                          );
                        })}
                      </svg>

                      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/70 bg-card/80 px-4 py-2.5 text-xs text-muted-foreground">
                        <span>Click any module node to inspect its scoped rules, facts, and risk signals.</span>
                        <div className="flex items-center gap-3">
                          <span className="inline-flex items-center gap-1.5">
                            <span className="size-2 rounded-full bg-primary" /> Core
                          </span>
                          <span className="inline-flex items-center gap-1.5">
                            <span className="size-2 rounded-full bg-info" /> Scoped rules
                          </span>
                          <span className="inline-flex items-center gap-1.5">
                            <span className="size-2 rounded-full bg-destructive" /> Incidents
                          </span>
                        </div>
                      </div>
                    </div>
                  ) : (
                    <div className="grid gap-3 sm:grid-cols-2">
                      {moduleGraph.nodes.map((node) => {
                        const selected = selectedModule?.id === node.id;
                        return (
                          <button
                            key={node.id}
                            type="button"
                            onClick={() => setSelectedModuleId(node.id)}
                            className={cn(
                              "flex cursor-pointer flex-col gap-2 rounded-xl border p-4 text-left transition-colors",
                              selected ? "border-primary/60 bg-primary/5" : "border-border bg-surface-subtle/40 hover:border-border/90",
                            )}
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="text-sm font-semibold text-foreground">{node.label}</span>
                              <Badge tone={node.entries.length ? "info" : "neutral"}>{node.entries.length} rules</Badge>
                            </div>
                            <CodeChip className="w-fit">{node.glob}</CodeChip>
                            <p className="text-xs text-muted-foreground">{node.role}</p>
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>
              </SectionCard>

              {/* Selected Module Inspector */}
              {selectedModule && (
                <SectionCard
                  title={`Module: ${selectedModule.label}`}
                  description={selectedModule.role}
                  icon={<Cube />}
                  badge={selectedModule.isPreview ? <FeaturePreviewBadge label="Preview layer" tone="info" /> : <CodeChip>{selectedModule.glob}</CodeChip>}
                  actions={
                    <Button size="xs" variant="outline" onClick={() => navigate(`/memory?repo=${encodeURIComponent(repo)}`)}>
                      Add rule for scope
                    </Button>
                  }
                >
                  <div id="wiki-arch-inspector" className="grid gap-3">
                    {selectedModule.entries.length ? (
                      selectedModule.entries.map((entry) => {
                        const pct = normalizeConfidence(entry.confidence);
                        return (
                          <div
                            key={entry.id}
                            className="flex flex-wrap items-start justify-between gap-3 rounded-lg border border-border/80 bg-surface-subtle/40 p-3.5"
                          >
                            <div className="min-w-0 flex-1">
                              <p className="text-sm leading-relaxed text-foreground">{entry.text}</p>
                              <div className="mt-2 flex flex-wrap items-center gap-1.5">
                                <Badge tone={entry.kind === "incident" ? "danger" : entry.kind === "repo_fact" ? "warning" : "info"}>
                                  {entry.kind.replace("_", " ")}
                                </Badge>
                                {entry.blocking && <Badge tone="danger">blocking</Badge>}
                                {entry.scope_globs.map((g) => (
                                  <CodeChip key={g} copyText={g}>
                                    {g}
                                  </CodeChip>
                                ))}
                              </div>
                            </div>
                            <div className="flex items-center gap-2 text-xs">
                              <Badge tone={confidenceTone(pct)} className="tabular-nums">
                                {pct}% conf
                              </Badge>
                            </div>
                          </div>
                        );
                      })
                    ) : (
                      <Empty
                        title={`No scoped rules linked to ${selectedModule.label} yet`}
                        icon={<Cube />}
                        action={
                          <Button size="sm" variant="outline" busy={busy === "sync"} onClick={syncRepoFacts}>
                            <ArrowsClockwise /> Sync repo facts
                          </Button>
                        }
                      >
                        Add path-scoped rules in Repo Memory (e.g. <code>{selectedModule.glob}</code>) and they will automatically appear on this architecture node.
                      </Empty>
                    )}
                  </div>
                </SectionCard>
              )}
            </div>
          )}

          {/* SECTION 3: CONVENTIONS & DISCOVERED FACTS */}
          {section === "conventions" && (
            <ConventionsSection
              repo={repo}
              items={items}
              includeDismissed={includeDismissed}
              setIncludeDismissed={setIncludeDismissed}
              includePending={includePendingFacts}
              setIncludePending={setIncludePendingFacts}
              busySync={busy === "sync"}
              onSync={syncRepoFacts}
            />
          )}

          {/* SECTION 4: REVIEW POLICY & .PRAGENT.YAML */}
          {section === "policy" && (
            <PolicySection repo={repo} appRepo={appRepo} config={bundle.config} policyView={policyView} setPolicyView={setPolicyView} />
          )}

          {/* SECTION 5: INCIDENTS & GOTCHAS */}
          {section === "incidents" && (
            <IncidentsSection repo={repo} incidents={incidents} analytics={bundle.analytics} />
          )}

          {/* SECTION 6: PR CHANGELOG & AUTO-SYNC TRAIL */}
          {section === "changelog" && (
            <ChangelogSection
              repo={repo}
              pulls={bundle.pulls}
              pullsError={bundle.pullsError}
              prStateFilter={prStateFilter}
              setPrStateFilter={setPrStateFilter}
              maintSettings={maintSettings}
              onOpenSettings={() => setSettingsOpen(true)}
              onJumpSection={setSection}
            />
          )}

          {/* SECTION 7: RAW MEMORY.MD SOURCE */}
          {section === "source" && (
            <SectionCard
              title=".pr-agent/memory.md"
              description="Live Markdown rendering of this repository's approved knowledge base."
              icon={<FileCode />}
              actions={
                bundle.markdown !== null && (
                  <>
                    <CopyButton text={bundle.markdown} label="Copy Markdown" />
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => downloadText(bundle.markdown ?? "", `${repo.replace("/", "-")}-memory.md`, "text/markdown")}
                    >
                      <DownloadSimple /> Download .md
                    </Button>
                  </>
                )
              }
            >
              <div id="wiki-src-md">
                {bundle.markdown ? (
                  <div className="overflow-hidden rounded-xl border border-border/80 bg-surface-subtle/70">
                    <div className="flex items-center justify-between border-b border-border/70 px-3.5 py-2 font-mono text-[11px] text-muted-foreground">
                      <span>.pr-agent/memory.md</span>
                      <span>
                        {bundle.markdown.split("\n").length} lines · {bundle.markdown.length} chars
                      </span>
                    </div>
                    <pre className="max-h-[34rem] overflow-auto p-4 font-mono text-xs leading-relaxed text-foreground/90 whitespace-pre-wrap">
                      {bundle.markdown}
                    </pre>
                  </div>
                ) : (
                  <Empty
                    title="No memory.md content generated yet"
                    icon={<FileText />}
                    action={
                      <Button size="sm" busy={busy === "sync"} onClick={syncRepoFacts}>
                        <ArrowsClockwise /> Sync repo facts
                      </Button>
                    }
                  >
                    Bootstrap repository facts or add rules in Memory to generate a portable <code>.pr-agent/memory.md</code> file.
                  </Empty>
                )}
              </div>
            </SectionCard>
          )}
        </article>

        {/* RIGHT PANE: Outline + Ask Repo Wiki Assistant */}
        {rightRailOpen && (
          <aside className="grid gap-4 lg:col-span-2 xl:col-span-1 xl:sticky xl:top-20">
            {/* On This Page Outline */}
            <Card className="p-4">
              <div className="mb-2.5 flex items-center justify-between">
                <h3 className="text-xs font-semibold text-foreground">On this page</h3>
                <span className="font-mono text-[11px] text-muted-foreground">{outlineItems.length}</span>
              </div>
              <ul className="grid gap-1 border-l border-border/80 pl-3 text-xs">
                {outlineItems.map((it) => (
                  <li key={it.id}>
                    <button
                      type="button"
                      onClick={() => document.getElementById(it.id)?.scrollIntoView({ behavior: "smooth", block: "start" })}
                      className="cursor-pointer py-1 text-left text-muted-foreground transition-colors hover:text-foreground"
                    >
                      {it.label}
                    </button>
                  </li>
                ))}
              </ul>
              <div className="mt-4 border-t border-border/70 pt-3">
                <KeyValueList
                  items={[
                    { label: "Active rules", value: activeItems.length, mono: true },
                    { label: "Pending review", value: pendingItems.length, mono: true },
                    { label: "Tracked PRs", value: bundle.pulls.length, mono: true },
                  ]}
                />
              </div>
            </Card>

            {/* Ask Repo Wiki Interactive Preview Assistant */}
            <Card className="overflow-hidden">
              <div className="flex items-start justify-between gap-2 border-b border-border/80 bg-surface-subtle/60 px-4 py-3">
                <div className="flex items-center gap-2">
                  <ChatText className="size-4 text-primary-ink" />
                  <h3 className="text-xs font-semibold text-foreground">Ask Repo Wiki</h3>
                </div>
                <FeaturePreviewBadge label="Preview" />
              </div>

              <div className="grid gap-3 p-3.5">
                <p className="text-[11px] leading-relaxed text-muted-foreground">
                  Answers come from the backend: the indexed module map, overview, and active repo memories, written up by the configured LLM when one is available (keyword matches otherwise). It does not read full file contents.
                </p>

                {/* Sample prompts */}
                <div className="flex flex-wrap gap-1.5">
                  {samplePrompts.map((prompt) => (
                    <button
                      key={prompt}
                      type="button"
                      onClick={() => submitQuestion(prompt)}
                      className="cursor-pointer rounded-md border border-border/80 bg-surface-subtle px-2 py-1 text-left text-[11px] text-foreground/85 transition-colors hover:border-primary/40 hover:text-foreground"
                    >
                      {prompt}
                    </button>
                  ))}
                </div>

                {/* Ask form */}
                <form
                  className="flex gap-1.5"
                  onSubmit={(e) => {
                    e.preventDefault();
                    submitQuestion();
                  }}
                >
                  <Input
                    value={qaInput}
                    onChange={(e) => setQaInput(e.target.value)}
                    placeholder="Ask about rules, policy, PRs…"
                    aria-label="Ask Repo Wiki"
                    className="h-8 text-xs"
                  />
                  <Button type="submit" size="sm" disabled={!qaInput.trim()} aria-label="Send question">
                    <PaperPlaneTilt />
                  </Button>
                </form>

                {/* Answer stream */}
                {qaHistory.length > 0 && (
                  <div className="grid max-h-80 gap-2.5 overflow-y-auto pt-1">
                    {qaHistory.map((ans) => (
                      <div key={ans.id} className="grid gap-2 rounded-lg border border-border/80 bg-surface-subtle/50 p-3 text-xs">
                        <div className="font-medium text-foreground">{ans.question}</div>
                        <p className="leading-relaxed text-muted-foreground">{ans.summary}</p>
                        {ans.matches.length > 0 && (
                          <div className="grid gap-1.5">
                            {ans.matches.map((m, idx) => (
                              <button
                                key={`${ans.id}-${idx}`}
                                type="button"
                                onClick={() => setSection(m.section)}
                                className="cursor-pointer rounded-md border border-border/70 bg-card p-2 text-left transition-colors hover:border-primary/40"
                              >
                                <div className="flex items-center justify-between gap-1.5">
                                  <span className="truncate font-mono text-[11px] font-medium text-primary-ink">{m.label}</span>
                                  {m.badge && <Badge className="px-1.5 py-0 text-[10px]">{m.badge}</Badge>}
                                </div>
                                <p className="mt-1 line-clamp-2 text-[11px] leading-relaxed text-foreground/85">{m.detail}</p>
                              </button>
                            ))}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </Card>
          </aside>
        )}
      </div>

      {/* Auto-Maintenance Settings Dialog (Preview config saved in localStorage) */}
      <Dialog
        open={settingsOpen}
        onClose={() => setSettingsOpen(false)}
        title="Auto-maintenance settings"
        description={`Configure how PR Agent keeps ${repo}'s Repo Wiki synchronized on merged pull requests.`}
      >
        <div className="grid gap-4">
          <div className="flex items-start justify-between gap-3 rounded-lg border border-info/30 bg-info/8 p-3 text-xs text-foreground/90">
            <p className="leading-relaxed">
              Background wiki sync jobs are upcoming. Preferences saved here are stored locally in your browser as a preview configuration.
            </p>
            <FeaturePreviewBadge label="Preview" tone="info" />
          </div>

          <label className="flex items-center justify-between gap-3 rounded-lg border border-border/80 bg-surface-subtle/50 px-3.5 py-3 text-sm">
            <div>
              <div className="font-medium text-foreground">Auto-update wiki on PR merge</div>
              <div className="text-xs text-muted-foreground">Refresh architecture map and module summaries after merges to default branch.</div>
            </div>
            <Switch
              checked={maintSettings.autoUpdateOnMerge}
              onChange={(v) => setMaintSettings((s) => ({ ...s, autoUpdateOnMerge: v }))}
              label="Auto-update wiki on PR merge"
            />
          </label>

          <label className="flex items-center justify-between gap-3 rounded-lg border border-border/80 bg-surface-subtle/50 px-3.5 py-3 text-sm">
            <div>
              <div className="font-medium text-foreground">Documentation drift alerts</div>
              <div className="text-xs text-muted-foreground">Flag pull requests that introduce breaking architectural changes without doc updates.</div>
            </div>
            <Switch
              checked={maintSettings.driftAlerts}
              onChange={(v) => setMaintSettings((s) => ({ ...s, driftAlerts: v }))}
              label="Documentation drift alerts"
            />
          </label>

          <label className="flex items-center justify-between gap-3 rounded-lg border border-border/80 bg-surface-subtle/50 px-3.5 py-3 text-sm">
            <div>
              <div className="font-medium text-foreground">Track .pragent.yaml policy diffs</div>
              <div className="text-xs text-muted-foreground">Record merge gate and pre-merge check changes inside the Wiki changelog.</div>
            </div>
            <Switch
              checked={maintSettings.syncPolicyChanges}
              onChange={(v) => setMaintSettings((s) => ({ ...s, syncPolicyChanges: v }))}
              label="Track policy diffs"
            />
          </label>

          <Field label="Sync cadence">
            <Select
              value={maintSettings.cadence}
              onChange={(e) => setMaintSettings((s) => ({ ...s, cadence: e.target.value as AutoMaintenanceSettings["cadence"] }))}
            >
              <option value="every_merge">On every merged PR</option>
              <option value="daily">Daily rollup</option>
              <option value="weekly">Weekly digest</option>
            </Select>
          </Field>

          <Field label="Ignored paths" hint="Comma-separated globs excluded from automated wiki regeneration.">
            <Input
              value={maintSettings.ignoredPaths}
              onChange={(e) => setMaintSettings((s) => ({ ...s, ignoredPaths: e.target.value }))}
              className="font-mono text-xs"
            />
          </Field>

          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/80 pt-3">
            {wikiIndex ? (
              <Button
                variant="ghost"
                size="sm"
                busy={busy === "clear-idx"}
                onClick={async () => {
                  const ok = await run("clear-idx", () => api.clearWikiIndex(repo), "Cleared cached wiki index");
                  if (ok) await onReloadWiki();
                }}
              >
                Clear cached index
              </Button>
            ) : (
              <span />
            )}
            <div className="flex gap-2">
              <Button variant="outline" onClick={() => setSettingsOpen(false)}>
                Cancel
              </Button>
              <Button
                busy={busy === "save-wiki-settings"}
                onClick={async () => {
                  const ignored_paths = maintSettings.ignoredPaths
                    .split(/[,\n]+/)
                    .map((s) => s.trim())
                    .filter(Boolean);
                  const saved = await run(
                    "save-wiki-settings",
                    () =>
                      api.saveWikiSettings(repo, {
                        enabled: true,
                        auto_update_on_merge: maintSettings.autoUpdateOnMerge,
                        drift_alerts: maintSettings.driftAlerts,
                        sync_policy_changes: maintSettings.syncPolicyChanges,
                        cadence: maintSettings.cadence,
                        ignored_paths,
                      }),
                    "Saved Repo Wiki settings",
                  );
                  if (saved) {
                    await onReloadWiki();
                    setSettingsOpen(false);
                  }
                }}
              >
                Save settings
              </Button>
            </div>
          </div>
        </div>
      </Dialog>
    </>
  );
}

function ConventionsSection({
  repo,
  items,
  includeDismissed,
  setIncludeDismissed,
  includePending,
  setIncludePending,
  busySync,
  onSync,
}: {
  repo: string;
  items: MemoryEntry[];
  includeDismissed: boolean;
  setIncludeDismissed: (v: boolean) => void;
  includePending: boolean;
  setIncludePending: (v: boolean) => void;
  busySync: boolean;
  onSync: () => void;
}) {
  const filtered = useMemo(() => {
    return items.filter((m) => {
      if (m.status === "archived") return false;
      if (!includePending && m.status === "pending") return false;
      if (m.kind === "incident") return false;
      if (!includeDismissed && m.kind === "dismissed_pattern") return false;
      return true;
    });
  }, [items, includeDismissed, includePending]);

  const grouped = useMemo(() => {
    const map = new Map<string, MemoryEntry[]>();
    for (const m of filtered) {
      const primaryScope = m.scope_globs[0] || "**";
      const list = map.get(primaryScope) ?? [];
      list.push(m);
      map.set(primaryScope, list);
    }
    return [...map.entries()].sort((a, b) => {
      if (a[0] === "**") return -1;
      if (b[0] === "**") return 1;
      return b[1].length - a[1].length;
    });
  }, [filtered]);

  return (
    <div className="grid gap-5">
      <Card id="wiki-conv-controls" className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
        <div className="flex flex-wrap items-center gap-4 text-xs">
          <label className="flex items-center gap-2 text-muted-foreground">
            <Switch checked={includePending} onChange={setIncludePending} label="Include pending" />
            <span>Include pending approvals</span>
          </label>
          <label className="flex items-center gap-2 text-muted-foreground">
            <Switch checked={includeDismissed} onChange={setIncludeDismissed} label="Include dismissed patterns" />
            <span>Include dismissed patterns</span>
          </label>
        </div>
        <Button size="xs" variant="outline" onClick={() => navigate(`/memory?repo=${encodeURIComponent(repo)}`)}>
          Curate in Memory <ArrowUpRight />
        </Button>
      </Card>

      <div id="wiki-conv-groups" className="grid gap-4">
        {grouped.length ? (
          grouped.map(([scope, entries]) => (
            <SectionCard
              key={scope}
              title={scope === "**" ? "Repository-wide conventions" : `Scope: ${scope}`}
              icon={<BookBookmark />}
              badge={<Badge tone="neutral">{entries.length} entr{entries.length === 1 ? "y" : "ies"}</Badge>}
              padded={false}
            >
              <ul className="divide-y divide-border/70">
                {entries.map((m) => {
                  const pct = normalizeConfidence(m.confidence);
                  return (
                    <li key={m.id} className="grid gap-2 px-5 py-3.5">
                      <p className="max-w-[74ch] text-sm leading-relaxed text-foreground">{m.text}</p>
                      <div className="flex flex-wrap items-center gap-1.5 text-xs">
                        <Badge tone={m.kind === "repo_fact" ? "warning" : m.kind === "dismissed_pattern" ? "neutral" : "info"}>
                          {m.kind.replace("_", " ")}
                        </Badge>
                        {m.status === "pending" && <Badge tone="warning">pending approval</Badge>}
                        {m.blocking && <Badge tone="danger">blocking</Badge>}
                        {m.scope_globs.map((g) => (
                          <CodeChip key={g} copyText={g}>
                            {g}
                          </CodeChip>
                        ))}
                        <Badge tone={confidenceTone(pct)} className="tabular-nums">
                          {pct}% confidence
                        </Badge>
                        <span className="text-muted-foreground">
                          {m.hits} hit{m.hits === 1 ? "" : "s"} · {m.source} · {relTime(m.created_at)}
                        </span>
                      </div>
                    </li>
                  );
                })}
              </ul>
            </SectionCard>
          ))
        ) : (
          <Card>
            <Empty
              title="No conventions or facts discovered yet"
              icon={<BookBookmark />}
              action={
                <>
                  <Button size="sm" busy={busySync} onClick={onSync}>
                    <ArrowsClockwise /> Sync repo facts
                  </Button>
                  <Button size="sm" variant="outline" onClick={() => navigate(`/memory?repo=${encodeURIComponent(repo)}`)}>
                    Add rule manually
                  </Button>
                </>
              }
            >
              Bootstrap from repository docs or add conventions in Memory to populate this engineering guide.
            </Empty>
          </Card>
        )}
      </div>
    </div>
  );
}

function PolicySection({
  repo,
  appRepo,
  config,
  policyView,
  setPolicyView,
}: {
  repo: string;
  appRepo: AppRepo | null;
  config: RepoConfig | null;
  policyView: "structured" | "yaml" | "json";
  setPolicyView: (v: "structured" | "yaml" | "json") => void;
}) {
  const cfg = config?.config ?? {};
  const yamlText = useMemo(() => toYaml(cfg), [cfg]);
  const jsonText = useMemo(() => JSON.stringify(cfg, null, 2), [cfg]);

  const scalarEntries = Object.entries(cfg).filter(([, v]) => v === null || typeof v !== "object");
  const objectEntries = Object.entries(cfg).filter(([, v]) => v !== null && typeof v === "object");

  const branch = appRepo?.default_branch || "main";
  const githubEditUrl =
    config?.source === "repo"
      ? `https://github.com/${repo}/edit/${encodeURIComponent(branch)}/${encodeURIComponent(config.filename ?? ".pragent.yaml")}`
      : `https://github.com/${repo}/new/${encodeURIComponent(branch)}?filename=.pragent.yaml`;

  return (
    <div className="grid gap-5">
      <SectionCard
        title="Effective review policy"
        description={
          config
            ? config.source === "repo"
              ? `Loaded from ${config.filename ?? "the repository"}.`
              : "No supported configuration found in repository — showing active agent defaults."
            : "Repository configuration could not be loaded."
        }
        icon={<ShieldCheck />}
        badge={
          config && (
            <Badge tone={config.source === "repo" ? "success" : "neutral"}>
              {config.source === "repo" ? `${config.filename ?? "Repository config"} active` : "Default config"}
            </Badge>
          )
        }
        actions={
          <>
            <SegmentedControl
              value={policyView}
              onChange={setPolicyView}
              items={[
                { value: "structured", label: "Structured" },
                { value: "yaml", label: "YAML" },
                { value: "json", label: "JSON" },
              ]}
            />
            <a href={githubEditUrl} target="_blank" rel="noreferrer">
              <Button size="xs" variant="outline">
                {config?.source === "repo" ? "Edit on GitHub" : "Create .pragent.yaml"} <ArrowSquareOut />
              </Button>
            </a>
          </>
        }
      >
        <div id="wiki-policy-summary">
          {!config ? (
            <Empty title="Policy configuration unavailable" icon={<ShieldCheck />}>
              Ensure the GitHub App has read access to <span className="font-mono">{repo}</span> or configure defaults on the Repositories page.
            </Empty>
          ) : policyView === "structured" ? (
            <div className="grid gap-4">
              {scalarEntries.length > 0 && (
                <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
                  {scalarEntries.map(([k, v]) => (
                    <div key={k} className="rounded-lg border border-border/80 bg-surface-subtle/50 p-3">
                      <div className="font-mono text-[11px] text-muted-foreground">{k}</div>
                      <div className="mt-1 font-mono text-sm font-semibold text-foreground">
                        {typeof v === "boolean" ? (v ? "enabled" : "disabled") : String(v ?? "—")}
                      </div>
                    </div>
                  ))}
                </div>
              )}

              {objectEntries.length > 0 && (
                <div className="grid gap-3">
                  {objectEntries.map(([k, v]) => (
                    <div key={k} className="rounded-xl border border-border/80 bg-surface-subtle/40 p-3.5">
                      <div className="mb-2 flex items-center justify-between gap-2">
                        <span className="font-mono text-xs font-semibold text-foreground">{k}</span>
                        {Array.isArray(v) && <Badge>{v.length} items</Badge>}
                      </div>
                      <pre className="overflow-x-auto font-mono text-xs leading-relaxed text-foreground/85 whitespace-pre-wrap">
                        {toYaml(v)}
                      </pre>
                    </div>
                  ))}
                </div>
              )}

              {!scalarEntries.length && !objectEntries.length && (
                <p className="text-xs text-muted-foreground">Effective configuration object is empty.</p>
              )}
            </div>
          ) : (
            <div id="wiki-policy-source" className="grid gap-3">
              <div className="flex justify-end">
                <CopyButton text={policyView === "yaml" ? yamlText : jsonText} label={`Copy ${policyView.toUpperCase()}`} />
              </div>
              <pre className="max-h-[30rem] overflow-auto rounded-xl border border-border/80 bg-surface-subtle/75 p-4 font-mono text-xs leading-relaxed text-foreground/90 whitespace-pre-wrap">
                {policyView === "yaml" ? yamlText : jsonText}
              </pre>
            </div>
          )}
        </div>
      </SectionCard>
    </div>
  );
}

function IncidentsSection({ repo, incidents, analytics }: { repo: string; incidents: MemoryEntry[]; analytics: Analytics | null }) {
  const topCategories = useMemo(
    () =>
      Object.entries(analytics?.findings.by_category ?? {})
        .sort((a, b) => b[1] - a[1])
        .slice(0, 6),
    [analytics],
  );
  const maxCat = topCategories[0]?.[1] ?? 1;
  const severities = analytics?.findings.by_severity;

  return (
    <div className="grid gap-5">
      <SectionCard
        title="Recorded incidents & gotchas"
        description="Known regressions, footguns, and production lessons that reviewers guard against."
        icon={<Warning />}
        actions={
          <Button size="xs" variant="outline" onClick={() => navigate(`/memory?repo=${encodeURIComponent(repo)}`)}>
            Record incident
          </Button>
        }
        padded={false}
      >
        <div id="wiki-inc-recorded">
          {incidents.length ? (
            <ul className="divide-y divide-border/70">
              {incidents.map((m) => {
                const pct = normalizeConfidence(m.confidence);
                return (
                  <li key={m.id} className="grid gap-2 px-5 py-4">
                    <div className="flex items-start gap-2.5">
                      <ShieldWarning className="mt-0.5 size-4 shrink-0 text-destructive" />
                      <p className="max-w-[74ch] text-sm leading-relaxed text-foreground">{m.text}</p>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5 pl-6 text-xs">
                      {m.blocking && <Badge tone="danger">blocks merge</Badge>}
                      {m.status === "pending" && <Badge tone="warning">pending</Badge>}
                      {m.scope_globs.map((g) => (
                        <CodeChip key={g} copyText={g}>
                          {g}
                        </CodeChip>
                      ))}
                      <Badge tone={confidenceTone(pct)} className="tabular-nums">
                        {pct}% conf
                      </Badge>
                      <span className="text-muted-foreground">
                        {m.hits} prevented hits · {relTime(m.created_at)}
                      </span>
                    </div>
                  </li>
                );
              })}
            </ul>
          ) : (
            <Empty title="No incidents recorded for this repository" icon={<CheckCircle />}>
              Capture post-mortem lessons as <code>incident</code> entries in Repo Memory so PR Agent flags recurring failure modes automatically.
            </Empty>
          )}
        </div>
      </SectionCard>

      <SectionCard
        title="Recurring review hotspots"
        description="Top finding categories and severities from live repository analytics."
        icon={<ShieldWarning />}
      >
        <div id="wiki-inc-hotspots" className="grid gap-5 md:grid-cols-2">
          <div className="grid gap-3">
            <h3 className="text-xs font-semibold text-foreground">Top finding categories</h3>
            {topCategories.length ? (
              topCategories.map(([cat, count]) => (
                <div key={cat} className="grid gap-1">
                  <div className="flex items-center justify-between text-xs">
                    <span className="font-mono text-foreground">{cat}</span>
                    <span className="tabular-nums text-muted-foreground">{count}</span>
                  </div>
                  <ProgressBar value={count} max={maxCat} tone="accent" />
                </div>
              ))
            ) : (
              <p className="text-xs text-muted-foreground">No finding categories recorded for {repo} yet.</p>
            )}
          </div>

          <div className="grid gap-3">
            <h3 className="text-xs font-semibold text-foreground">Severity breakdown</h3>
            {severities ? (
              <div className="grid grid-cols-2 gap-2.5">
                {(
                  [
                    { label: "Critical", val: severities.critical, cls: "text-destructive border-destructive/25 bg-destructive/8" },
                    { label: "Major", val: severities.major, cls: "text-warning border-warning/25 bg-warning/8" },
                    { label: "Minor", val: severities.minor, cls: "text-info border-info/25 bg-info/8" },
                    { label: "Nit", val: severities.nit, cls: "text-muted-foreground border-border bg-surface-subtle" },
                  ] as const
                ).map((tile) => (
                  <div key={tile.label} className={cn("rounded-lg border px-3 py-2.5", tile.cls)}>
                    <div className="text-[11px] font-medium">{tile.label}</div>
                    <div className="mt-0.5 font-mono text-lg font-semibold tabular-nums">{tile.val}</div>
                  </div>
                ))}
              </div>
            ) : (
              <p className="text-xs text-muted-foreground">Severity metrics appear once PR reviews complete.</p>
            )}
          </div>
        </div>
      </SectionCard>
    </div>
  );
}

function ChangelogSection({
  repo,
  pulls,
  pullsError,
  prStateFilter,
  setPrStateFilter,
  maintSettings,
  onOpenSettings,
  onJumpSection,
}: {
  repo: string;
  pulls: RepoPull[];
  pullsError: string | null;
  prStateFilter: "all" | "open" | "closed";
  setPrStateFilter: (v: "all" | "open" | "closed") => void;
  maintSettings: AutoMaintenanceSettings;
  onOpenSettings: () => void;
  onJumpSection: (id: WikiSectionId) => void;
}) {
  const visiblePulls = useMemo(() => {
    if (prStateFilter === "all") return pulls;
    return pulls.filter((p) => p.state === prStateFilter);
  }, [pulls, prStateFilter]);

  return (
    <div className="grid gap-5">
      <Card id="wiki-chg-sync" className="flex flex-wrap items-center justify-between gap-3 p-4">
        <div className="flex min-w-0 items-start gap-3">
          <div className="flex size-8 shrink-0 items-center justify-center rounded-lg border border-primary/25 bg-primary/10 text-primary-ink">
            <Sparkle className="size-4" />
          </div>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-sm font-semibold text-foreground">PR-driven wiki auto-sync</span>
              <FeaturePreviewBadge label="Preview" />
            </div>
            <p className="mt-0.5 text-xs leading-relaxed text-muted-foreground">
              Live pull requests below are mapped to the wiki pages they touch. Automated post-merge documentation rewrites are{" "}
              {maintSettings.autoUpdateOnMerge ? `scheduled (${maintSettings.cadence.replace("_", " ")})` : "currently paused"} in your preview config.
            </p>
          </div>
        </div>
        <Button size="xs" variant="outline" onClick={onOpenSettings}>
          <Faders /> Configure sync
        </Button>
      </Card>

      <SectionCard
        title="Pull request stream"
        description="Live pull requests fetched from GitHub with projected wiki section impact."
        icon={<ClockCounterClockwise />}
        actions={
          <SegmentedControl
            value={prStateFilter}
            onChange={setPrStateFilter}
            items={[
              { value: "all", label: "All", count: pulls.length },
              { value: "open", label: "Open", count: pulls.filter((p) => p.state === "open").length },
              { value: "closed", label: "Closed", count: pulls.filter((p) => p.state !== "open").length },
            ]}
          />
        }
        padded={false}
      >
        <div id="wiki-chg-feed">
          {pullsError ? (
            <div className="p-5 text-xs text-muted-foreground">
              Could not load pull requests for {repo}: {pullsError}
            </div>
          ) : visiblePulls.length ? (
            <ul className="divide-y divide-border/70">
              {visiblePulls.map((pr) => {
                const affected = inferAffectedWikiSections(pr);
                return (
                  <li key={pr.number} className="grid gap-2.5 px-5 py-4">
                    <div className="flex flex-wrap items-start justify-between gap-2">
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <CodeChip tone="accent">#{pr.number}</CodeChip>
                          <a href={pr.url} target="_blank" rel="noreferrer" className="text-sm font-medium text-foreground hover:underline">
                            {pr.title}
                          </a>
                          <Badge tone={pr.state === "open" ? "success" : "neutral"}>{pr.state}</Badge>
                          {pr.draft && <Badge>draft</Badge>}
                        </div>
                        <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                          <span>@{pr.author}</span>
                          <span className="font-mono text-[11px]">
                            {pr.head_ref} → {pr.base_ref}
                          </span>
                          <span>Updated {relTime(pr.updated_at)}</span>
                        </div>
                      </div>
                      <a href={pr.url} target="_blank" rel="noreferrer" aria-label={`Open PR #${pr.number}`}>
                        <Button size="xs" variant="ghost">
                          <ArrowSquareOut />
                        </Button>
                      </a>
                    </div>

                    {/* Preview Wiki Sync Impact */}
                    <div className="flex flex-wrap items-center gap-1.5 rounded-lg border border-border/70 bg-surface-subtle/50 px-3 py-2 text-xs">
                      <span className="text-muted-foreground">Wiki sections mapped:</span>
                      {affected.map((secId) => {
                        const meta = WIKI_SECTIONS.find((s) => s.id === secId);
                        if (!meta) return null;
                        return (
                          <button
                            key={secId}
                            type="button"
                            onClick={() => onJumpSection(secId)}
                            className="cursor-pointer rounded-md border border-border/80 bg-card px-2 py-0.5 text-[11px] font-medium text-foreground transition-colors hover:border-primary/40 hover:text-primary-ink"
                          >
                            {meta.shortTitle}
                          </button>
                        );
                      })}
                      <FeaturePreviewBadge label="Auto-sync preview" tone="info" className="ml-auto" />
                    </div>
                  </li>
                );
              })}
            </ul>
          ) : (
            <Empty title="No pull requests match this filter" icon={<GitPullRequest />}>
              Pull request history for <span className="font-mono">{repo}</span> will appear here once PRs exist on GitHub.
            </Empty>
          )}
        </div>
      </SectionCard>
    </div>
  );
}
