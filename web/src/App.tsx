import { Show, SignIn, UserButton, useUser } from "@clerk/react";
import {
  BookOpen,
  Brain,
  CaretRight,
  Gear,
  GitFork,
  GitPullRequest,
  HardDrives,
  List,
  MagnifyingGlass,
  Monitor,
  Moon,
  PlayCircle,
  Robot,
  ShieldCheck,
  ShieldWarning,
  Sparkle,
  SquaresFour,
  Sun,
  Users,
  X,
} from "@phosphor-icons/react";
import { useEffect, useState, type ReactNode } from "react";
import { CommandPalette } from "./components/command-palette";
import { ReviewPrDialog } from "./components/review-pr-dialog";
import {
  Badge,
  Button,
  Card,
  CodeChip,
  CopyButton,
  ErrorBox,
  FeaturePreviewBadge,
  ScoreRing,
  Select,
  Spinner,
  StatusPill,
  cn,
} from "./components/ui";
import { getSelectedBackend, selectBackend, useApi, useQuery, type BackendId, type Me } from "./lib/api";
import { navigate, useLocation } from "./lib/router";
import { useTheme, type ThemeMode } from "./lib/theme";
import AgentsPage from "./pages/agents";
import GithubAppCallback from "./pages/github-app";
import InboxPage from "./pages/inbox";
import MemoryPage from "./pages/memory";
import OverviewPage from "./pages/overview";
import ReposPage from "./pages/repos";
import RunsPage from "./pages/runs";
import PrDetailPage from "./pages/pr-detail";
import SettingsPage from "./pages/settings";
import TeamPage from "./pages/team";
import WikiPage from "./pages/wiki";

type NavKey = "overview" | "inbox" | "runs" | "wiki" | "memory" | "repos" | "agents" | "team" | "settings";

interface NavItem {
  key: NavKey;
  path: string;
  label: string;
  section: "Review" | "Intelligence" | "Platform";
  icon: typeof Robot;
  pill?: string;
  page: () => ReactNode;
}

const NAV: NavItem[] = [
  { key: "overview", path: "/", label: "Overview", section: "Review", icon: SquaresFour, page: () => <OverviewPage /> },
  { key: "inbox", path: "/inbox", label: "PR Inbox", section: "Review", icon: GitPullRequest, page: () => <InboxPage /> },
  { key: "runs", path: "/runs", label: "Review Runs", section: "Review", icon: PlayCircle, page: () => <RunsPage /> },
  { key: "wiki", path: "/wiki", label: "Repo Wiki", section: "Intelligence", icon: BookOpen, pill: "New", page: () => <WikiPage /> },
  { key: "memory", path: "/memory", label: "Memory", section: "Intelligence", icon: Brain, page: () => <MemoryPage /> },
  { key: "repos", path: "/repos", label: "Repositories", section: "Platform", icon: GitFork, page: () => <ReposPage /> },
  { key: "agents", path: "/agents", label: "Agents", section: "Platform", icon: Robot, page: () => <AgentsPage /> },
  { key: "team", path: "/team", label: "Team & access", section: "Platform", icon: Users, page: () => <TeamPage /> },
  { key: "settings", path: "/settings", label: "Settings", section: "Platform", icon: Gear, page: () => <SettingsPage /> },
];

const NAV_SECTIONS: ("Review" | "Intelligence" | "Platform")[] = ["Review", "Intelligence", "Platform"];

export default function App() {
  return (
    <>
      <Show when="signed-out">
        <SignedOutLanding />
      </Show>
      <Show when="signed-in">
        <Gate />
      </Show>
    </>
  );
}

function BrandMark({ size = "sm" }: { size?: "sm" | "lg" }) {
  const dim = size === "lg" ? "size-10 rounded-xl" : "size-8 rounded-lg";
  return (
    <div
      className={cn(
        "relative flex shrink-0 items-center justify-center bg-primary text-primary-foreground shadow-[inset_0_1px_0_0_rgba(255,255,255,0.28),0_2px_8px_-2px_color-mix(in_oklch,var(--primary)_55%,transparent)]",
        dim,
      )}
      aria-hidden="true"
    >
      <svg viewBox="0 0 24 24" className={size === "lg" ? "size-5" : "size-4"} fill="none" stroke="currentColor" strokeWidth="2.1">
        <circle cx="7" cy="6.5" r="2.2" />
        <circle cx="7" cy="17.5" r="2.2" />
        <circle cx="17" cy="17.5" r="2.2" />
        <path d="M7 8.7v6.6" strokeLinecap="round" />
        <path d="M17 15.3V11a3.5 3.5 0 0 0-3.5-3.5H11" strokeLinecap="round" />
        <path d="m13 5.5-2 2 2 2" strokeLinecap="round" strokeLinejoin="round" />
      </svg>
    </div>
  );
}

function Brand({ large }: { large?: boolean }) {
  return (
    <div className="flex items-center gap-2.5">
      <BrandMark size={large ? "lg" : "sm"} />
      <div className="leading-tight">
        <span className={cn("block font-semibold tracking-tight text-foreground", large ? "text-xl" : "text-sm")}>PR Agent</span>
        <span className="block text-[11px] text-muted-foreground">{large ? "Code Review & Repo Intelligence" : "Control plane"}</span>
      </div>
    </div>
  );
}

function SignedOutLanding() {
  const [theme, setTheme] = useTheme();
  const pillars = [
    {
      icon: ShieldCheck,
      title: "Automated Reviews",
      description: "Line-level diffs, static security scanning, and configurable merge readiness gates on every commit.",
    },
    {
      icon: BookOpen,
      title: "AI Repo Wiki",
      description: "Architecture docs, module guides, and system diagrams automatically kept in sync with merged PRs.",
    },
    {
      icon: Brain,
      title: "Adaptive Memory",
      description: "Persistent team rules, path-scoped learnings, and dismissed-pattern suppression across repositories.",
    },
  ];

  return (
    <div className="relative grid min-h-full bg-background lg:grid-cols-[1.15fr_0.85fr]">
      <div className="auth-showcase-glow relative flex flex-col justify-between border-b border-border/80 px-6 py-8 sm:px-10 lg:border-r lg:border-b-0 lg:px-14 lg:py-12">
        <div className="flex items-center justify-between gap-4">
          <Brand large />
          <div className="lg:hidden">
            <ThemeToggle theme={theme} setTheme={setTheme} />
          </div>
        </div>

        <div className="my-10 max-w-xl">
          <StatusPill tone="accent" className="mb-4">
            Autonomous code intelligence
          </StatusPill>
          <h1 className="text-3xl font-semibold tracking-tight text-foreground sm:text-4xl sm:leading-[1.14]">
            Code review intelligence built for high-velocity teams.
          </h1>
          <p className="mt-4 max-w-lg text-sm leading-relaxed text-muted-foreground sm:text-[15px]">
            Catch production bugs before merge, keep repository documentation alive automatically, and compound your team’s review standards over time.
          </p>

          {/* Grounded preview panel illustrating real product artifacts */}
          <div className="surface-panel mt-7 overflow-hidden rounded-xl border border-border bg-card">
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-surface-subtle/60 px-4 py-2.5">
              <div className="flex items-center gap-2">
                <GitPullRequest className="size-3.5 text-primary-ink" />
                <span className="font-mono text-xs font-medium text-foreground">acme/payments-api#418</span>
                <Badge tone="warning">1 major</Badge>
              </div>
              <div className="flex items-center gap-2">
                <span className="text-[11px] text-muted-foreground">Readiness</span>
                <ScoreRing score={91} size={34} stroke={3} />
              </div>
            </div>
            <div className="grid gap-3 p-4">
              <div className="rounded-lg border border-border/70 bg-surface-subtle p-3 font-mono text-xs leading-relaxed">
                <div className="text-muted-foreground">src/webhooks/stripe.ts:84</div>
                <div className="mt-1 rounded bg-destructive/10 px-2 py-0.5 text-destructive">
                  - if (sig !== expectedSig) return c.text(&quot;bad&quot;, 401);
                </div>
                <div className="mt-0.5 rounded bg-success/10 px-2 py-0.5 text-success">
                  + if (!timingSafeEqual(sig, expectedSig)) return c.text(&quot;bad&quot;, 401);
                </div>
              </div>
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                <span className="text-muted-foreground">Matched team rule from Memory + linked Wiki section</span>
                <div className="flex items-center gap-1.5">
                  <CodeChip tone="info">wiki/webhooks</CodeChip>
                  <CodeChip tone="accent">mem:auth-timing</CodeChip>
                </div>
              </div>
            </div>
          </div>

          <div className="mt-7 grid gap-4 sm:grid-cols-3">
            {pillars.map(({ icon: Icon, title, description }) => (
              <div key={title} className="grid content-start gap-1.5">
                <div className="flex items-center gap-2 text-foreground">
                  <Icon className="size-4 text-primary-ink" />
                  <span className="text-sm font-semibold tracking-tight">{title}</span>
                </div>
                <p className="text-xs leading-relaxed text-muted-foreground">{description}</p>
              </div>
            ))}
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/70 pt-5 text-xs text-muted-foreground">
          <span>GitHub App + Webhook control plane</span>
          <span className="font-mono">Structured reviews · Wiki · Memory</span>
        </div>
      </div>

      <div className="relative flex flex-col items-center justify-center bg-surface-subtle/40 px-6 py-10 sm:px-10">
        <div className="absolute top-6 right-6 hidden lg:block">
          <ThemeToggle theme={theme} setTheme={setTheme} />
        </div>
        <div className="grid w-full max-w-md justify-items-center gap-5">
          <div className="text-center">
            <h2 className="text-lg font-semibold tracking-tight text-foreground">Sign in to your control plane</h2>
            <p className="mt-1 text-xs text-muted-foreground">Access your repositories, review runs, wiki, and adaptive memory.</p>
          </div>
          <SignIn routing="hash" />
        </div>
      </div>
    </div>
  );
}

/** Signed in with Clerk, but is this user on the Worker's allowlist? */
function Gate() {
  const api = useApi();
  const me = useQuery(() => api.me());
  if (me.loading && !me.data) {
    return (
      <div className="grid min-h-full place-items-center bg-background p-4">
        <Spinner label="Checking access…" />
      </div>
    );
  }
  if (me.error) {
    return (
      <div className="grid min-h-full place-items-center bg-background p-4">
        <div className="w-full max-w-md">
          <ErrorBox error={me.error} onRetry={me.reload} />
        </div>
      </div>
    );
  }
  if (!me.data?.authorized) return <NotAllowed userId={me.data?.userId ?? ""} />;
  return <Shell me={me.data} />;
}

function NotAllowed({ userId }: { userId: string }) {
  return (
    <div className="grid min-h-full place-items-center bg-background p-4">
      <Card className="max-w-lg p-6">
        <div className="flex items-center gap-2.5 text-warning">
          <ShieldWarning className="size-5" />
          <h1 className="text-base font-semibold tracking-tight text-foreground">Not on the allowlist</h1>
        </div>
        <p className="mt-3 text-sm leading-relaxed text-muted-foreground">
          You are signed in, but this dashboard only lets allowlisted users manage the PR agent. Add your Clerk user id to the Worker’s{" "}
          <code>ALLOWED_USER_IDS</code> variable and redeploy:
        </p>
        <div className="mt-4 flex items-center gap-2">
          <pre className="min-w-0 flex-1 overflow-x-auto rounded-lg border border-border bg-surface-subtle px-3 py-2 font-mono text-xs select-all">
            {userId}
          </pre>
          <CopyButton text={userId} label="Copy" />
        </div>
        <div className="mt-5 flex justify-end">
          <UserButton />
        </div>
      </Card>
    </div>
  );
}

function BackendSwitch({ me, compact = false }: { me: Me; compact?: boolean }) {
  const backends = me.backends ?? [];
  if (backends.length < 2) return null;
  const chosen = getSelectedBackend();
  const current = backends.some((b) => b.id === chosen) ? chosen! : (me.defaultBackend ?? backends[0].id);

  if (compact) {
    return (
      <div className="inline-flex items-center gap-1.5">
        <HardDrives className="size-3.5 shrink-0 text-muted-foreground" />
        <Select
          value={current}
          onChange={(e) => selectBackend(e.target.value as BackendId)}
          aria-label="Backend"
          className="h-8 max-w-44 py-0 text-xs"
        >
          {backends.map((b) => (
            <option key={b.id} value={b.id}>
              {b.label}
              {b.ready ? "" : " (no token)"}
            </option>
          ))}
        </Select>
      </div>
    );
  }

  return (
    <label className="grid min-w-0 gap-1 text-xs text-muted-foreground">
      Backend
      <Select
        value={current}
        onChange={(e) => selectBackend(e.target.value as BackendId)}
        aria-label="Backend"
        className="h-8 w-full min-w-0 text-xs"
      >
        {backends.map((b) => (
          <option key={b.id} value={b.id}>
            {b.label}
            {b.ready ? "" : " (no token)"}
          </option>
        ))}
      </Select>
    </label>
  );
}

function ThemeToggle({ theme, setTheme }: { theme: ThemeMode; setTheme: (t: ThemeMode) => void }) {
  const opts: { id: ThemeMode; icon: typeof Sun; label: string }[] = [
    { id: "light", icon: Sun, label: "Light theme" },
    { id: "dark", icon: Moon, label: "Dark theme" },
    { id: "system", icon: Monitor, label: "System theme" },
  ];
  return (
    <div className="inline-flex shrink-0 items-center rounded-lg border border-border bg-surface-subtle p-0.5" role="group" aria-label="Theme">
      {opts.map(({ id, icon: Icon, label }) => (
        <button
          key={id}
          type="button"
          onClick={() => setTheme(id)}
          aria-label={label}
          title={label}
          className={cn(
            "inline-flex size-6.5 cursor-pointer items-center justify-center rounded-md transition-colors",
            theme === id ? "bg-card text-foreground shadow-2xs ring-1 ring-border/70" : "text-muted-foreground hover:text-foreground",
          )}
        >
          <Icon className="size-3.5" />
        </button>
      ))}
    </div>
  );
}

function Shell({ me }: { me: Me }) {
  const { path } = useLocation();
  const { user } = useUser();
  const api = useApi();
  const [open, setOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [reviewOpen, setReviewOpen] = useState(false);
  const [theme, setTheme] = useTheme();
  const isCallback = path === "/github-app/callback";
  const isPrDetail = /^\/pulls\/[^/]+\/[^/]+\/\d+$/.test(path);
  const inboxItem = NAV.find((n) => n.key === "inbox")!;
  const active = isPrDetail ? inboxItem : (NAV.find((n) => n.path === path) ?? NAV[0]);

  // Lightweight background telemetry for sidebar badges + command palette repos
  const summary = useQuery(async () => {
    const [health, analytics, agents] = await Promise.allSettled([api.health(), api.analytics(), api.agents()]);
    const v = <T,>(r: PromiseSettledResult<T>) => (r.status === "fulfilled" ? r.value : null);
    return { health: v(health), analytics: v(analytics), agents: v(agents) };
  }, [path]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((v) => !v);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const repos = Array.from(new Set((summary.data?.agents ?? []).flatMap((a) => a.target_repos))).sort();
  const blockedPrs = summary.data?.analytics?.prs.bands.blocked ?? 0;
  const queuedRuns = summary.data?.analytics?.runs.queued ?? 0;
  const pendingMem = summary.data?.analytics?.memory.by_status.pending ?? 0;
  const healthOk = summary.data?.health?.ok;
  const modelName = summary.data?.health?.model;

  const badgeFor = (key: NavKey): { count: number; tone: string } | null => {
    if (key === "inbox" && blockedPrs > 0) return { count: blockedPrs, tone: "bg-destructive/15 text-destructive ring-1 ring-destructive/25" };
    if (key === "runs" && queuedRuns > 0) return { count: queuedRuns, tone: "bg-warning/15 text-warning ring-1 ring-warning/25" };
    if (key === "memory" && pendingMem > 0) return { count: pendingMem, tone: "bg-primary/15 text-primary-ink ring-1 ring-primary/25" };
    return null;
  };

  const navContent = (
    <div className="flex flex-1 flex-col gap-5 overflow-y-auto px-3 py-4">
      {NAV_SECTIONS.map((section) => {
        const sectionItems = NAV.filter((n) => n.section === section);
        return (
          <div key={section} className="grid gap-1">
            <div className="px-2.5 pb-1 text-[11px] font-medium text-muted-foreground/75">{section}</div>
            <nav className="grid gap-0.5" aria-label={section}>
              {sectionItems.map(({ key, path: p, label, icon: Icon, pill }) => {
                const isActive = p === active.path && !isCallback;
                const b = badgeFor(key);
                return (
                  <a
                    key={p}
                    href={p}
                    onClick={(e) => {
                      if (e.metaKey || e.ctrlKey) return;
                      e.preventDefault();
                      navigate(p);
                      setOpen(false);
                    }}
                    aria-current={isActive ? "page" : undefined}
                    className={cn(
                      "group relative flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-[13.5px] transition-colors",
                      isActive
                        ? "bg-sidebar-accent font-medium text-sidebar-accent-foreground"
                        : "text-muted-foreground hover:bg-sidebar-accent/60 hover:text-foreground",
                    )}
                  >
                    {isActive && <span className="absolute top-2 bottom-2 left-0 w-0.5 rounded-full bg-primary" aria-hidden="true" />}
                    <Icon className={cn("size-4 shrink-0 transition-colors", isActive ? "text-primary-ink" : "text-muted-foreground group-hover:text-foreground")} />
                    <span className="flex-1 truncate">{label}</span>
                    {pill && <FeaturePreviewBadge label={pill} className="px-1.5 py-0 text-[10px]" />}
                    {b && (
                      <span className={cn("rounded-full px-1.5 py-0.5 font-mono text-[11px] leading-none font-semibold tabular-nums", b.tone)}>
                        {b.count}
                      </span>
                    )}
                  </a>
                );
              })}
            </nav>
          </div>
        );
      })}
    </div>
  );

  const sidebarFooter = (
    <div className="flex min-w-0 flex-col gap-2.5 overflow-hidden border-t border-sidebar-border px-3 py-3">
      <div className="lg:hidden">
        <BackendSwitch me={me} />
      </div>
      {summary.data?.health && (
        <div
          className="flex min-w-0 items-center gap-2 rounded-lg border border-border/70 bg-surface-subtle/80 px-2.5 py-1.5 text-[11px] text-muted-foreground"
          title={modelName}
        >
          <span className="relative flex size-2 shrink-0">
            {healthOk && <span className="absolute inline-flex size-full animate-ping rounded-full bg-success opacity-50" />}
            <span className={cn("relative inline-flex size-2 rounded-full", healthOk ? "bg-success" : "bg-destructive")} />
          </span>
          <span className="min-w-0 flex-1 truncate font-mono text-foreground/85">{modelName || "backend online"}</span>
        </div>
      )}
      <div className="flex min-w-0 items-center justify-between gap-2 text-xs">
        <span
          className="min-w-0 flex-1 truncate text-muted-foreground"
          title={user?.primaryEmailAddress?.emailAddress ?? user?.username ?? ""}
        >
          {user?.primaryEmailAddress?.emailAddress ?? user?.username}
        </span>
        <div className="md:hidden">
          <ThemeToggle theme={theme} setTheme={setTheme} />
        </div>
      </div>
    </div>
  );

  return (
    <div className="flex min-h-full bg-background">
      {/* Desktop Sidebar */}
      <aside className="sticky top-0 hidden h-screen w-60 shrink-0 flex-col overflow-hidden border-r border-sidebar-border bg-sidebar md:flex">
        <div className="flex h-14 items-center border-b border-sidebar-border px-4">
          <a
            href="/"
            onClick={(e) => {
              if (e.metaKey || e.ctrlKey) return;
              e.preventDefault();
              navigate("/");
            }}
            className="outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <Brand />
          </a>
        </div>
        {navContent}
        {sidebarFooter}
      </aside>

      {/* Mobile Slide-Over Drawer */}
      {open && (
        <div className="fixed inset-0 z-40 bg-black/60 backdrop-blur-[2px] md:hidden" onClick={() => setOpen(false)}>
          <aside className="flex h-full w-68 flex-col overflow-hidden border-r border-sidebar-border bg-sidebar" onClick={(e) => e.stopPropagation()}>
            <div className="flex h-14 items-center justify-between border-b border-sidebar-border px-4">
              <Brand />
              <Button variant="ghost" size="xs" aria-label="Close menu" onClick={() => setOpen(false)}>
                <X />
              </Button>
            </div>
            {navContent}
            {sidebarFooter}
          </aside>
        </div>
      )}

      {/* Main Column */}
      <div className="ambient-canvas-glow flex min-w-0 flex-1 flex-col">
        {/* Top Utility Bar */}
        <header className="sticky top-0 z-30 flex h-14 items-center gap-2.5 border-b border-border/80 bg-background/85 px-4 backdrop-blur-md sm:px-6">
          <Button variant="ghost" size="xs" className="md:hidden" aria-label="Open menu" onClick={() => setOpen(true)}>
            <List />
          </Button>

          {/* Route breadcrumb */}
          <div className="flex min-w-0 items-center gap-1.5 text-sm">
            <span className="hidden text-muted-foreground sm:inline">{isCallback ? "Platform" : active.section}</span>
            <CaretRight className="hidden size-3.5 text-muted-foreground/60 sm:inline" />
            <span className="truncate font-semibold tracking-tight text-foreground">
              {isCallback ? "GitHub App Setup" : isPrDetail ? "Pull request" : active.label}
            </span>
          </div>

          {/* Right Utility Controls */}
          <div className="ml-auto flex items-center gap-2">
            {/* Cmd+K Search Trigger */}
            <button
              type="button"
              onClick={() => setPaletteOpen(true)}
              aria-label="Quick search"
              className="flex h-8 cursor-pointer items-center gap-2 rounded-lg border border-border bg-surface-subtle/80 px-2.5 text-xs text-muted-foreground transition-colors hover:border-ring/50 hover:text-foreground sm:w-52 lg:w-64"
            >
              <MagnifyingGlass className="size-3.5 shrink-0" />
              <span className="hidden flex-1 truncate text-left sm:inline">Search repos, wiki, PRs…</span>
              <kbd className="hidden sm:inline-flex">⌘K</kbd>
            </button>

            {/* Backend Switcher (desktop) */}
            <div className="hidden lg:block">
              <BackendSwitch me={me} compact />
            </div>

            {/* Quick Review PR CTA */}
            <Button size="sm" onClick={() => setReviewOpen(true)}>
              <Sparkle />
              <span className="hidden sm:inline">Review PR</span>
            </Button>

            {/* Theme Switcher (desktop) */}
            <div className="hidden md:block">
              <ThemeToggle theme={theme} setTheme={setTheme} />
            </div>

            {/* Clerk User Menu */}
            <div className="ml-0.5 flex shrink-0 items-center">
              <UserButton />
            </div>
          </div>
        </header>

        <main className="min-w-0 flex-1">
          <div className="mx-auto w-full max-w-[1360px] p-4 sm:p-6 lg:p-8">{isCallback ? <GithubAppCallback /> : isPrDetail ? <PrDetailPage key={path} /> : active.page()}</div>
        </main>
      </div>

      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        repos={repos}
        onOpenReviewPr={() => setReviewOpen(true)}
        theme={theme}
        setTheme={setTheme}
      />

      <ReviewPrDialog
        open={reviewOpen}
        onClose={() => setReviewOpen(false)}
        repos={repos}
        onDone={(repo) => navigate(`/inbox?repo=${encodeURIComponent(repo)}`)}
        onSettled={() => void summary.reload()}
      />
    </div>
  );
}
