import * as React from "react";
import {
  Activity,
  Bot,
  Brain,
  CloudCog,
  Gauge,
  Inbox,
  KeyRound,
  Lightbulb,
  Monitor,
  Moon,
  Plug,
  Rocket,
  ScanSearch,
  Scale,
  Settings as SettingsIcon,
  Sun,
  Workflow,
  type LucideIcon,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Separator } from "@/components/ui/separator";
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarInset,
  SidebarMenu,
  SidebarMenuBadge,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarProvider,
  SidebarRail,
  SidebarTrigger,
} from "@/components/ui/sidebar";
import { Toaster } from "@/components/ui/sonner";
import { Tooltip, TooltipContent, TooltipTrigger, TooltipProvider } from "@/components/ui/tooltip";
import { AsyncButton, ConfirmDialog, StatusDot } from "@/components/common";
import { ErrorBoundary } from "@/components/error-boundary";
import { checkBackend, fetchQuota, loadConfig, refreshAgents, syncRuns } from "@/lib/actions";
import { fetchAppHealth } from "@/lib/cloud";
import { listPrInbox } from "@/lib/cloud-agent";
import { useGh, loadRepos } from "@/lib/github";
import { refreshOAuthStatus } from "@/lib/oauth";
import { forgetSecrets, hydrateFromVault, useVaultHydrated } from "@/lib/session";
import { useApp, type TabId } from "@/lib/store";
import { nextTheme, themeLabel, useThemeEffect } from "@/lib/theme";
import { tauriInvoke } from "@/lib/tauri";
import { BrandMark } from "@/components/brand-mark";

// Each tab page is its own chunk: the shell and active tab load first, and a
// page module is only fetched the first time the user opens that tab.
const AgentsPage = React.lazy(() => import("@/pages/agents").then((m) => ({ default: m.AgentsPage })));
const AutoReviewPage = React.lazy(() => import("@/pages/auto-review").then((m) => ({ default: m.AutoReviewPage })));
const AutonomyPage = React.lazy(() => import("@/pages/autonomy").then((m) => ({ default: m.AutonomyPage })));
const CloudSetupPage = React.lazy(() => import("@/pages/cloud-setup").then((m) => ({ default: m.CloudSetupPage })));
const IntegrationsPage = React.lazy(() => import("@/pages/integrations").then((m) => ({ default: m.IntegrationsPage })));
const MemoryPage = React.lazy(() => import("@/pages/memory").then((m) => ({ default: m.MemoryPage })));
const PrInboxPage = React.lazy(() => import("@/pages/pr-inbox").then((m) => ({ default: m.PrInboxPage })));
const ProvidersPage = React.lazy(() => import("@/pages/providers").then((m) => ({ default: m.ProvidersPage })));
const QuotaPage = React.lazy(() => import("@/pages/quota").then((m) => ({ default: m.QuotaPage })));
const ReviewPage = React.lazy(() => import("@/pages/review").then((m) => ({ default: m.ReviewPage })));
const IntelligencePage = React.lazy(() => import("@/pages/intelligence").then((m) => ({ default: m.IntelligencePage })));
const RunsPage = React.lazy(() => import("@/pages/runs").then((m) => ({ default: m.RunsPage })));
const SettingsPage = React.lazy(() => import("@/pages/settings").then((m) => ({ default: m.SettingsPage })));

function PageLoading({ active = true }: { active?: boolean }) {
  if (!active) return null;
  return (
    <div role="status" className="text-muted-foreground flex h-40 items-center justify-center text-xs">
      Loading page…
    </div>
  );
}

interface TabDef {
  id: TabId;
  label: string;
  title: string;
  sub: React.ReactNode;
  icon: LucideIcon;
  group: "Workspace" | "Operations" | "System";
}

const TABS: TabDef[] = [
  {
    id: "setup",
    label: "Cloud setup",
    title: "Cloud PR Agent setup",
    icon: CloudCog,
    group: "Workspace",
    sub: "5-step guided setup for your always-on Cloud PR Agent, GitHub App, repo memory, and merge gate.",
  },
  {
    id: "inbox",
    label: "PR inbox",
    title: "PR inbox & merge readiness",
    icon: Inbox,
    group: "Workspace",
    sub: "Live mergeability scores, before-you-merge checklists, and inline findings across your open pull requests.",
  },
  {
    id: "memory",
    label: "Memory",
    title: "Repository memory",
    icon: Brain,
    group: "Workspace",
    sub: "Repo-specific learnings, architecture facts, and dismissed false-positive patterns.",
  },
  {
    id: "autoreview",
    label: "Auto review",
    title: "Auto review (Actions Lite)",
    icon: Rocket,
    group: "Workspace",
    sub: "Zero-host GitHub Actions mode: deploy PR Agent workflows and .pr-agent/memory.md directly to repositories.",
  },
  {
    id: "review",
    label: "Review",
    title: "Review",
    icon: ScanSearch,
    group: "Workspace",
    sub: (
      <>
        Model and provider are set in the Review tab · secrets live in memory/session or optional DPAPI vault
      </>
    ),
  },
  {
    id: "agents",
    label: "Agents & sync",
    title: "Agents & repo sync",
    icon: Bot,
    group: "Workspace",
    sub: "Configure Agent v2 profiles, merge gates, path instructions, and .pragent.yaml.",
  },
  {
    id: "runs",
    label: "Runs",
    title: "Background runs",
    icon: Activity,
    group: "Workspace",
    sub: "Runs recorded by the backend while this PC was offline.",
  },
  {
    id: "intelligence",
    label: "Workflow & wiki",
    title: "Workflow intelligence & Repo Wiki",
    icon: Lightbulb,
    group: "Workspace",
    sub: "Helios workflow state and merge gate for a PR, plus Repo Wiki questions — same backend as the web dashboard.",
  },
  {
    id: "autonomy",
    label: "Autonomy",
    title: "Autonomy & escalations",
    icon: Scale,
    group: "Workspace",
    sub: "How much the decision layer may do without asking you.",
  },
  {
    id: "quota",
    label: "Quota",
    title: "Quota & autoscale",
    icon: Gauge,
    group: "Operations",
    sub: "Sandbox vCPU budgets and the scheduled Upstash Box runner.",
  },
  {
    id: "providers",
    label: "Providers",
    title: "Providers",
    icon: Workflow,
    group: "Operations",
    sub: "Install the PR-Agent CLI or drop a zero-host review workflow into a repo.",
  },
  {
    id: "integrations",
    label: "Integrations",
    title: "Integrations",
    icon: Plug,
    group: "Operations",
    sub: "Connect GitHub, Vercel, Upstash and OpenRouter — one click setup per repository.",
  },
  {
    id: "settings",
    label: "Settings",
    title: "Settings",
    icon: SettingsIcon,
    group: "System",
    sub: "Backend connection, GitHub sign-in, session keys, and Windows DPAPI vault.",
  },
];

const GROUPS = ["Workspace", "Operations", "System"] as const;

function AppSidebar({ resolvedTheme }: { resolvedTheme: "light" | "dark" }) {
  const tab = useApp((s) => s.tab);
  const setTab = useApp((s) => s.setTab);
  const backend = useApp((s) => s.backend);
  const escCount = useApp((s) => s.escCount);
  const blockedPrCount = useApp((s) => s.blockedPrCount);
  const theme = useApp((s) => s.theme);
  const setTheme = useApp((s) => s.setTheme);
  const [confirmClear, setConfirmClear] = React.useState(false);

  return (
    <Sidebar collapsible="icon">
      <SidebarHeader>
        <div className="flex items-center gap-2.5 px-2 py-1.5">
          <div className="brand-link flex items-center">
            <BrandMark />
          </div>
          <div className="grid leading-tight group-data-[collapsible=icon]:hidden">
            <span className="text-sm font-semibold">PR Agent</span>
            <span className="text-muted-foreground text-[11px]">Cloud Control · v0.3</span>
          </div>
        </div>
      </SidebarHeader>
      <SidebarContent role="navigation" aria-label="Main">
        {GROUPS.map((g) => (
          <SidebarGroup key={g}>
            <SidebarGroupLabel>{g}</SidebarGroupLabel>
            <SidebarGroupContent>
              <SidebarMenu>
                {TABS.filter((t) => t.group === g).map((t) => {
                  const shortcut = TABS.indexOf(t) + 1;
                  const shortcutLabel = shortcut <= 9 ? `Ctrl+${shortcut}` : null;
                  return (
                    <SidebarMenuItem key={t.id}>
                      <SidebarMenuButton
                        isActive={tab === t.id}
                        tooltip={shortcutLabel ? `${t.label} (${shortcutLabel})` : t.label}
                        aria-current={tab === t.id ? "page" : undefined}
                        aria-keyshortcuts={shortcutLabel ? `Control+${shortcut}` : undefined}
                        onClick={() => setTab(t.id)}
                      >
                        <t.icon />
                        <span>{t.label}</span>
                      </SidebarMenuButton>
                      {t.id === "inbox" && blockedPrCount > 0 ? (
                        <SidebarMenuBadge aria-label="blocked pull requests">{blockedPrCount}</SidebarMenuBadge>
                      ) : null}
                      {t.id === "autonomy" && escCount > 0 ? (
                        <SidebarMenuBadge aria-label="escalations waiting">{escCount}</SidebarMenuBadge>
                      ) : null}
                    </SidebarMenuItem>
                  );
                })}
              </SidebarMenu>
            </SidebarGroupContent>
          </SidebarGroup>
        ))}
      </SidebarContent>
      <SidebarFooter>
        <div className="flex items-center gap-2 px-2 text-xs group-data-[collapsible=icon]:justify-center">
          <StatusDot state={backend.ok === true ? "ok" : backend.ok === false ? "err" : "warn"} />
          <span className="text-muted-foreground truncate group-data-[collapsible=icon]:hidden">
            Backend: <b className="text-foreground font-medium">{backend.label}</b>
          </span>
        </div>
        <SidebarMenu>
          <SidebarMenuItem>
            <SidebarMenuButton
              tooltip={`Theme: ${themeLabel(theme, resolvedTheme)} (click to change)`}
              onClick={() => setTheme(nextTheme(theme))}
            >
              {theme === "dark" ? <Moon /> : theme === "light" ? <Sun /> : <Monitor />}
              <span>Theme: {themeLabel(theme, resolvedTheme)}</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <SidebarMenuButton tooltip="Clear session secrets" onClick={() => setConfirmClear(true)}>
              <KeyRound />
              <span>Clear session secrets</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
        </SidebarMenu>
      </SidebarFooter>
      <SidebarRail />
      <ConfirmDialog
        open={confirmClear}
        onOpenChange={setConfirmClear}
        title="Clear session secrets?"
        description="Signs you out of GitHub in this session and clears every API key held in memory and sessionStorage. Keys saved in the Windows DPAPI vault are not touched."
        confirmLabel="Clear secrets"
        destructive
        onConfirm={forgetSecrets}
      />
    </Sidebar>
  );
}

function TopbarBadge({
  onClick,
  variant,
  title,
  children,
}: {
  onClick: () => void;
  variant: React.ComponentProps<typeof Badge>["variant"];
  title: string;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      title={title}
      className="focus-visible:ring-ring inline-flex cursor-pointer rounded-full focus-visible:ring-2 focus-visible:outline-none"
    >
      <Badge variant={variant} className="hover:opacity-90">
        {children}
      </Badge>
    </button>
  );
}

function Topbar() {
  const tab = useApp((s) => s.tab);
  const setTab = useApp((s) => s.setTab);
  const backend = useApp((s) => s.backend);
  const githubConnected = useApp((s) => !!s.secrets.github);
  const openrouterConnected = useApp((s) => !!s.secrets.openrouter);
  const ghLogin = useGh((s) => s.login);
  const def = TABS.find((t) => t.id === tab) ?? TABS[0];

  const reloadAll = async () => {
    await Promise.all([
      checkBackend(false),
      loadConfig(),
      refreshAgents(),
      syncRuns(),
      fetchQuota(),
      refreshOAuthStatus(),
      listPrInbox({ state: "open" })
        .then((r) => useApp.getState().setBlockedPrCount(r.items.filter((p) => p.band === "blocked").length))
        .catch(() => {}),
    ]);
  };

  return (
    <header className="bg-background/80 sticky top-0 z-10 flex h-16 shrink-0 items-center gap-3 border-b px-4 backdrop-blur">
      <Tooltip>
        <TooltipTrigger asChild>
          <SidebarTrigger />
        </TooltipTrigger>
        <TooltipContent>Toggle sidebar (Ctrl+B)</TooltipContent>
      </Tooltip>
      <Separator orientation="vertical" className="h-6" />
      <div className="min-w-0 flex-1">
        <h1 className="truncate text-base leading-tight font-semibold" title={def.title}>
          {def.title}
        </h1>
        <p className="text-muted-foreground truncate text-xs" title={typeof def.sub === "string" ? def.sub : undefined}>
          {def.sub}
        </p>
      </div>
      <div className="hidden items-center gap-1.5 lg:flex">
        <TopbarBadge
          onClick={() => setTab("setup")}
          variant={githubConnected ? "success" : "outline"}
          title="GitHub connection"
        >
          {githubConnected ? (ghLogin ? `@${ghLogin}` : "GitHub ✓") : "Connect GitHub"}
        </TopbarBadge>
        {openrouterConnected ? (
          <TopbarBadge onClick={() => setTab("integrations")} variant="success" title="OpenRouter connection">
            OpenRouter ✓
          </TopbarBadge>
        ) : null}
        <TopbarBadge
          onClick={() => setTab(backend.ok === true ? "settings" : "setup")}
          variant={backend.ok === true ? "success" : backend.ok === false ? "danger" : "outline"}
          title="Backend status"
        >
          backend: {backend.label}
        </TopbarBadge>
      </div>
      <AsyncButton variant="outline" size="sm" onClick={reloadAll} className="shrink-0">
        Reload
      </AsyncButton>
    </header>
  );
}

export function App() {
  const tab = useApp((s) => s.tab);
  const theme = useApp((s) => s.theme);
  const githubToken = useApp((s) => s.secrets.github);
  const vaultHydrated = useVaultHydrated();
  const mainRef = React.useRef<HTMLElement>(null);
  const [mountedTabs, setMountedTabs] = React.useState<ReadonlySet<TabId>>(
    () => new Set<TabId>([useApp.getState().tab]),
  );

  const resolvedTheme = useThemeEffect(theme);

  // Pages mount lazily on first visit, then stay alive so long-running flows
  // (device sign-in, setup batches, timers) continue in the background.
  const firstTabRun = React.useRef(true);
  React.useEffect(() => {
    setMountedTabs((prev) => (prev.has(tab) ? prev : new Set(prev).add(tab)));
    mainRef.current?.scrollTo({ top: 0 });
    // Move focus with the view so keyboard/screen-reader users land in the new
    // page instead of on <body> (the previous page got hidden under them).
    if (!firstTabRun.current) mainRef.current?.focus({ preventScroll: true });
    firstTabRun.current = false;
  }, [tab]);

  // Ctrl/Cmd+1..9 jumps to the Nth tab, matching the sidebar order.
  React.useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (!(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey) return;
      // Don't switch pages underneath an open modal.
      if (document.querySelector('[role="dialog"][data-state="open"]')) return;
      const n = Number(e.key);
      if (!Number.isInteger(n) || n < 1 || n > 9) return;
      const target = TABS[n - 1];
      if (!target) return;
      e.preventDefault();
      useApp.getState().setTab(target.id);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  // Keep the OS window title in sync with the active tab.
  React.useEffect(() => {
    const def = TABS.find((t) => t.id === tab);
    document.title = def ? `${def.title} · PR Agent Control` : "PR Agent Control";
  }, [tab]);

  // Boot: hydrate Windows DPAPI vault first so BACKEND_API_TOKEN is present before backend requests fire.
  React.useEffect(() => {
    let cancelled = false;
    void (async () => {
      await hydrateFromVault();
      if (cancelled) return;
      const backendCheck = checkBackend(false);
      void loadConfig();
      void refreshAgents();
      void syncRuns();
      void fetchQuota();
      void refreshOAuthStatus();
      const ghTok = useApp.getState().secrets.github;
      if (ghTok) {
        void loadRepos();
        if (!useGh.getState().login) {
          void tauriInvoke<string>("github_login", { token: ghTok })
            .then((login) => {
              if (!cancelled && login && useApp.getState().secrets.github === ghTok) {
                useGh.setState({ login });
              }
            })
            .catch(() => {});
        }
      }

      const backendOk = await backendCheck;
      if (backendOk) {
        const [health] = await Promise.all([
          fetchAppHealth(),
          listPrInbox({ state: "open" })
            .then((r) => {
              if (!cancelled) {
                useApp.getState().setBlockedPrCount(r.items.filter((p) => p.band === "blocked").length);
              }
            })
            .catch(() => {}),
        ]);
        if (!cancelled && health?.configured && health.ok) {
          useApp.getState().setDefaultTab("inbox");
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // Keep the GitHub login badge honest if the token disappears.
  React.useEffect(() => {
    if (!githubToken) useGh.setState({ login: "" });
  }, [githubToken]);

  const pages: { id: TabId; label: string; node: React.ReactNode }[] = [
    { id: "setup", label: "Cloud setup", node: <CloudSetupPage active={tab === "setup"} /> },
    { id: "inbox", label: "PR inbox", node: <PrInboxPage active={tab === "inbox"} /> },
    { id: "memory", label: "Memory", node: <MemoryPage active={tab === "memory"} /> },
    { id: "autoreview", label: "Auto review", node: <AutoReviewPage active={tab === "autoreview"} /> },
    { id: "review", label: "Review", node: <ReviewPage active={tab === "review"} /> },
    { id: "agents", label: "Agents & sync", node: <AgentsPage active={tab === "agents"} /> },
    { id: "runs", label: "Runs", node: <RunsPage active={tab === "runs"} /> },
    { id: "intelligence", label: "Workflow & wiki", node: <IntelligencePage active={tab === "intelligence"} /> },
    { id: "autonomy", label: "Autonomy", node: <AutonomyPage active={tab === "autonomy"} /> },
    { id: "quota", label: "Quota", node: <QuotaPage active={tab === "quota"} /> },
    { id: "providers", label: "Providers", node: <ProvidersPage active={tab === "providers"} /> },
    { id: "integrations", label: "Integrations", node: <IntegrationsPage active={tab === "integrations"} /> },
    { id: "settings", label: "Settings", node: <SettingsPage active={tab === "settings"} /> },
  ];

  return (
    <TooltipProvider delayDuration={200}>
      <a
        href="#main"
        className="focus:bg-background focus:text-foreground sr-only focus:not-sr-only focus:absolute focus:top-2 focus:left-2 focus:z-50 focus:rounded-md focus:px-3 focus:py-2 focus:text-sm focus:shadow-md"
      >
        Skip to content
      </a>
      <SidebarProvider>
        <AppSidebar resolvedTheme={resolvedTheme} />
        <SidebarInset className="h-svh min-w-0 overflow-hidden">
          <Topbar />
          <main
            ref={mainRef}
            id="main"
            tabIndex={-1}
            className="flex-1 overflow-y-auto p-4 outline-none sm:p-6"
          >
            {vaultHydrated ? (
              pages.map((p) =>
                mountedTabs.has(p.id) || tab === p.id ? (
                  <ErrorBoundary key={p.id} label={p.label} active={tab === p.id}>
                    <React.Suspense fallback={<PageLoading active={tab === p.id} />}>{p.node}</React.Suspense>
                  </ErrorBoundary>
                ) : null,
              )
            ) : (
              <div className="text-muted-foreground flex h-40 items-center justify-center text-xs">
                Loading local session…
              </div>
            )}
          </main>
        </SidebarInset>
      </SidebarProvider>
      <Toaster theme={theme === "system" ? "system" : theme} position="bottom-right" richColors closeButton />
    </TooltipProvider>
  );
}
