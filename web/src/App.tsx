import { Show, SignIn, UserButton, useUser } from "@clerk/react";
import {
  BookOpen,
  Brain,
  CaretRight,
  CircleNotch,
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
  ShieldWarning,
  Sparkle,
  SquaresFour,
  Sun,
  Users,
  X,
} from "@phosphor-icons/react";
import { Component, Suspense, lazy, useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from "react";
import {
  Badge,
  Button,
  Card,
  CopyButton,
  ErrorBox,
  FeaturePreviewBadge,
  PageSkeleton,
  Select,
  Spinner,
  cn,
} from "./components/ui";
import { getSelectedBackend, selectBackend, useApi, useQuery, type BackendId, type Me } from "./lib/api";
import { DATA_CHANGED_EVENT } from "./lib/events";
import { navigate, useLocation } from "./lib/router";
import { REVIEW_SETTLED_EVENT, useActiveReviews } from "./lib/review-tracker";
import { useTheme, type ThemeMode } from "./lib/theme";

// Route-level code splitting: the shell loads first and each page (plus the
// command palette / review dialog) is fetched the first time it is opened.
const CommandPalette = lazy(() =>
  import("./components/command-palette").then((m) => ({ default: m.CommandPalette })),
);
const ReviewPrDialog = lazy(() =>
  import("./components/review-pr-dialog").then((m) => ({ default: m.ReviewPrDialog })),
);
const AgentsPage = lazy(() => import("./pages/agents"));
const GithubAppCallback = lazy(() => import("./pages/github-app"));
const InboxPage = lazy(() => import("./pages/inbox"));
const MemoryPage = lazy(() => import("./pages/memory"));
const OverviewPage = lazy(() => import("./pages/overview"));
const ReposPage = lazy(() => import("./pages/repos"));
const RunsPage = lazy(() => import("./pages/runs"));
const PrDetailPage = lazy(() => import("./pages/pr-detail"));
const SettingsPage = lazy(() => import("./pages/settings"));
const TeamPage = lazy(() => import("./pages/team"));
const WikiPage = lazy(() => import("./pages/wiki"));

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

/** Keeps a failed lazy chunk (e.g. after a deploy) from blanking the whole shell. */
class RouteErrorBoundary extends Component<
  { resetKey: string; fallback?: ReactNode; children: ReactNode },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidUpdate(prev: { resetKey: string }) {
    if (prev.resetKey !== this.props.resetKey && this.state.error) this.setState({ error: null });
  }

  render() {
    if (!this.state.error) return this.props.children;
    if (this.props.fallback !== undefined) return this.props.fallback;
    return (
      <ErrorBox
        error={`This page failed to load: ${this.state.error.message || "unknown error"}`}
        onRetry={() => window.location.reload()}
      />
    );
  }
}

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
  const lg = size === "lg";
  const delay = (ms: number) => ({ "--d": ms }) as CSSProperties;
  return (
    <div
      className={cn(
        "brand-mark relative flex shrink-0 items-center justify-center overflow-hidden bg-gradient-to-br from-[#0f172a] via-[#1e3a8a] to-[#1e1b4b] text-white shadow-[0_6px_16px_-6px_rgb(15_23_42/0.75),inset_0_1px_0_rgb(255_255_255/0.12)]",
        lg ? "size-11 rounded-[13px]" : "size-8 rounded-[10px]",
      )}
      aria-hidden="true"
    >
      <span className="pointer-events-none absolute inset-x-0 top-0 h-1/2 bg-gradient-to-t from-white/12 to-transparent" />
      <svg viewBox="88 80 336 338" className={cn("relative", lg ? "size-6" : "size-[18px]")} fill="none">
        <g stroke="currentColor" strokeWidth="30" strokeLinecap="round" strokeLinejoin="round">
          <path className="brand-draw" pathLength={1} style={delay(0)} d="M164 188V324" />
          <path className="brand-draw" pathLength={1} style={delay(220)} d="M348 190V236a80 80 0 0 1-80 80H164" />
          <circle className="brand-node" style={delay(80)} cx="164" cy="142" r="38" />
          <circle className="brand-node" style={delay(160)} cx="164" cy="370" r="38" />
        </g>
        <g className="brand-node" style={delay(520)}>
          <circle cx="348" cy="142" r="54" fill="currentColor" />
          <path className="brand-check" d="M326 142l16 16 30-32" stroke="#3b82f6" strokeWidth="24" strokeLinecap="round" strokeLinejoin="round" />
        </g>
      </svg>
    </div>
  );
}
function Brand({ large }: { large?: boolean }) {
  return (
    <div className="brand-link flex items-center gap-2.5">
      <BrandMark size={large ? "lg" : "sm"} />
      <div className="leading-tight">
        <span className={cn("block font-semibold tracking-tight text-foreground", large ? "text-xl" : "text-sm")}>PR Agent</span>
        {!large && <span className="block text-[11px] text-muted-foreground">Control plane</span>}
      </div>
    </div>
  );
}

function SignedOutLanding() {
  const [theme, setTheme] = useTheme();
  const pillars = [
    {
      title: "Automated Reviews",
      description: "Line-level diffs, static security scanning, and configurable merge readiness gates on every commit.",
    },
    {
      title: "AI Repo Wiki",
      description: "Architecture docs, module guides, and system diagrams automatically kept in sync with merged PRs.",
    },
    {
      title: "Adaptive Memory",
      description: "Persistent team rules, path-scoped learnings, and dismissed-pattern suppression across repositories.",
    },
  ];

  return (
    <div className="relative grid min-h-full bg-background lg:grid-cols-[1.15fr_0.85fr]">
      <div className="relative flex flex-col justify-between overflow-hidden border-b border-border px-6 py-8 sm:px-10 lg:border-r lg:border-b-0 lg:px-14 lg:py-12">
        <div className="hero-glow" aria-hidden="true" />
        <div className="flex items-center justify-between gap-4">
          <Brand large />
          <div className="lg:hidden">
            <ThemeToggle theme={theme} setTheme={setTheme} />
          </div>
        </div>

        <div className="my-10 max-w-xl">
          <h1 style={{ "--i": 1 } as CSSProperties} className="animate-rise-in text-3xl font-semibold tracking-tight text-balance text-foreground sm:text-4xl sm:leading-[1.14]">
            Code review intelligence built for high-velocity teams.
          </h1>
          <p style={{ "--i": 2 } as CSSProperties} className="animate-rise-in mt-4 max-w-lg text-sm leading-relaxed text-muted-foreground sm:text-[15px]">
            Catch production bugs before merge, keep repository documentation alive automatically, and compound your team’s review standards over time.
          </p>

          <div style={{ "--i": 3 } as CSSProperties} className="animate-rise-in surface-panel mt-8 overflow-hidden rounded-lg border border-border bg-card">
            <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-2.5">
              <span className="font-mono text-xs font-medium text-foreground">acme/payments-api#418</span>
              <Badge tone="warning">1 major</Badge>
            </div>
            <div className="p-4 font-mono text-xs leading-relaxed">
              <div className="text-muted-foreground">src/webhooks/stripe.ts:84</div>
              <div className="mt-2 rounded bg-destructive/10 px-2 py-0.5 text-destructive">
                - if (sig !== expectedSig) return c.text(&quot;bad&quot;, 401);
              </div>
              <div className="mt-0.5 rounded bg-success/10 px-2 py-0.5 text-success">
                + if (!timingSafeEqual(sig, expectedSig)) return c.text(&quot;bad&quot;, 401);
              </div>
            </div>
          </div>

          <dl style={{ "--i": 4 } as CSSProperties} className="animate-rise-in mt-8 divide-y divide-border border-y border-border text-sm">
            {pillars.map(({ title, description }) => (
              <div key={title} className="grid gap-1 py-3 sm:grid-cols-[10rem_1fr] sm:gap-6">
                <dt className="font-medium text-foreground">{title}</dt>
                <dd className="text-muted-foreground">{description}</dd>
              </div>
            ))}
          </dl>
        </div>
      </div>

      <div className="relative flex flex-col items-center justify-center bg-background px-6 py-10 sm:px-10">
        <div className="absolute top-6 right-6 hidden lg:block">
          <ThemeToggle theme={theme} setTheme={setTheme} />
        </div>
        <div style={{ "--i": 2 } as CSSProperties} className="animate-rise-in grid w-full max-w-md justify-items-center gap-5">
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
          <h1 className="text-base font-semibold tracking-tight text-foreground">Ask for access</h1>
        </div>
        <p className="mt-3 text-sm leading-relaxed text-muted-foreground">
          You are signed in, but this workspace has not added your account yet. Ask an owner to invite you
          from <span className="font-medium text-foreground">Team &amp; access</span>, or switch to an account that
          already has access.
        </p>
        <div className="mt-5 flex flex-wrap items-center justify-between gap-3">
          <UserButton />
          <CopyButton text={userId} label="Copy account ID" size="sm" variant="outline" />
        </div>
        <details className="mt-5 rounded-lg border border-border/80 bg-surface-subtle/60 px-3.5 py-2.5 text-xs text-muted-foreground">
          <summary className="cursor-pointer font-medium text-foreground/85">Self-hosted or single-operator setup?</summary>
          <p className="mt-2 leading-relaxed">
            Add this account ID to the Worker&apos;s <code>ALLOWED_USER_IDS</code> variable and redeploy, or
            set the Worker&apos;s <code>SELF_SERVE_ORGS=1</code> and redeploy. Self-serve access requires an active Clerk organization.
          </p>
          <pre className="mt-2 overflow-x-auto rounded border border-border bg-background px-2 py-1 font-mono text-[11px] select-all">
            {userId}
          </pre>
        </details>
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
  const activeReviews = useActiveReviews();
  const drawerRef = useRef<HTMLElement | null>(null);
  const menuButtonRef = useRef<HTMLButtonElement | null>(null);
  const paletteOpenRef = useRef(paletteOpen);
  paletteOpenRef.current = paletteOpen;
  const isCallback = path === "/github-app/callback";
  const prMatch = /^\/pulls\/([^/]+)\/([^/]+)\/(\d+)$/.exec(path);
  const isPrDetail = prMatch !== null;
  const prContext = prMatch
    ? `${decodeURIComponent(prMatch[1])}/${decodeURIComponent(prMatch[2])}#${prMatch[3]}`
    : null;
  const inboxItem = NAV.find((n) => n.key === "inbox")!;
  const active = isPrDetail ? inboxItem : (NAV.find((n) => n.path === path) ?? NAV[0]);

  // Lightweight background telemetry for sidebar badges + command palette repos.
  // Loaded once instead of on every navigation, then refreshed when a mutation
  // lands, when a review settles, or when navigation finds the snapshot stale.
  const summary = useQuery(async () => {
    const [health, analytics, agents] = await Promise.allSettled([api.health(), api.analytics(), api.agents()]);
    const v = <T,>(r: PromiseSettledResult<T>) => (r.status === "fulfilled" ? r.value : null);
    return { health: v(health), analytics: v(analytics), agents: v(agents) };
  }, []);
  const summaryLoadedAt = useRef(Date.now());
  useEffect(() => {
    // Only a load that returned at least one value counts as fresh; an
    // all-failed summary must retry on the next navigation.
    if (summary.data && (summary.data.health || summary.data.analytics || summary.data.agents)) {
      summaryLoadedAt.current = Date.now();
    }
  }, [summary.data]);
  useEffect(() => {
    if (Date.now() - summaryLoadedAt.current >= 30_000) void summary.reload();
  }, [path, summary.reload]);
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const refresh = () => {
      clearTimeout(timer);
      timer = setTimeout(() => void summary.reload(), 250);
    };
    window.addEventListener(DATA_CHANGED_EVENT, refresh);
    window.addEventListener(REVIEW_SETTLED_EVENT, refresh);
    return () => {
      clearTimeout(timer);
      window.removeEventListener(DATA_CHANGED_EVENT, refresh);
      window.removeEventListener(REVIEW_SETTLED_EVENT, refresh);
    };
  }, [summary.reload]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((v) => {
          if (!v) setOpen(false);
          return !v;
        });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // Mobile drawer: keep keyboard focus inside it, close on Escape or desktop breakpoint,
  // and restore focus to the menu button. Mirrors the Dialog primitive's behaviour.
  useEffect(() => {
    if (!open) return;
    const desktopMq = typeof window.matchMedia === "function" ? window.matchMedia("(min-width: 768px)") : null;
    if (desktopMq?.matches) {
      setOpen(false);
      return;
    }
    const onDesktopChange = (e: MediaQueryListEvent) => {
      if (e.matches) setOpen(false);
    };
    desktopMq?.addEventListener?.("change", onDesktopChange);
    const drawer = drawerRef.current;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const focusables = () =>
      drawer
        ? Array.from(
            drawer.querySelectorAll<HTMLElement>(
              'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])',
            ),
          )
        : [];
    (focusables()[0] ?? drawer)?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (paletteOpenRef.current) return;
      if (e.key === "Escape") {
        e.preventDefault();
        setOpen(false);
        return;
      }
      if (e.key !== "Tab" || !drawer) return;
      const items = focusables();
      if (!items.length) {
        e.preventDefault();
        drawer.focus();
        return;
      }
      if (!drawer.contains(document.activeElement)) {
        e.preventDefault();
        items[0].focus();
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    window.addEventListener("keydown", onKey);
    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener("keydown", onKey);
      desktopMq?.removeEventListener?.("change", onDesktopChange);
      if (!paletteOpenRef.current && !desktopMq?.matches) {
        (previous ?? menuButtonRef.current)?.focus();
      }
    };
  }, [open]);

  const repos = useMemo(
    () => Array.from(new Set((summary.data?.agents ?? []).flatMap((a) => a.target_repos))).sort(),
    [summary.data?.agents],
  );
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
            <div className="px-2.5 pb-1 text-[11px] font-medium tracking-wide text-muted-foreground/80 uppercase">{section}</div>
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
                      "group relative flex items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-[13.5px] transition-[background-color,color,transform] duration-150 active:scale-[0.985]",
                      isActive
                        ? "bg-sidebar-accent font-medium text-sidebar-accent-foreground"
                        : "text-muted-foreground hover:bg-sidebar-accent/60 hover:text-foreground",
                    )}
                  >
                    {isActive && <span aria-hidden className="animate-badge-pop absolute inset-y-1.5 -left-1.5 w-[3px] rounded-full bg-primary" />}
                    <Icon className={cn("size-4 shrink-0 transition-[color,transform] duration-200", isActive ? "text-primary-ink" : "text-muted-foreground group-hover:-translate-y-px group-hover:scale-110 group-hover:text-foreground")} />
                    <span className="flex-1 truncate">{label}</span>
                    {pill && <FeaturePreviewBadge label={pill} className="px-1.5 py-0 text-[10px]" />}
                    {b && (
                      <span key={b.count} className={cn("animate-badge-pop rounded-full px-1.5 py-0.5 font-mono text-[11px] leading-none font-semibold tabular-nums", b.tone)}>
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
            <span className={cn("relative inline-flex size-2 rounded-full", healthOk ? "bg-success" : "bg-destructive")} />
            {healthOk && <span className="absolute inline-flex size-2 animate-ping rounded-full bg-success opacity-50" />}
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
            className="brand-link rounded-lg outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <Brand />
          </a>
        </div>
        {navContent}
        {sidebarFooter}
      </aside>

      {/* Mobile Slide-Over Drawer */}
      {open && (
        <div
          className="animate-fade-in fixed inset-0 z-40 bg-black/60 backdrop-blur-[2px] md:hidden"
          onClick={() => setOpen(false)}
          onKeyDown={(e) => e.key === "Escape" && setOpen(false)}
        >
          <aside
            ref={drawerRef}
            role="dialog"
            aria-modal="true"
            aria-label="Navigation"
            className="animate-slide-in-left flex h-full w-68 flex-col overflow-hidden border-r border-sidebar-border bg-sidebar shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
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
      <div className="flex min-w-0 flex-1 flex-col">
        {/* Top Utility Bar */}
        <header className="sticky top-0 z-30 flex h-14 items-center gap-2.5 border-b border-border/80 bg-background/80 px-4 backdrop-blur-md supports-[backdrop-filter]:bg-background/70 sm:px-6">
          <Button
            ref={menuButtonRef}
            variant="ghost"
            size="xs"
            className="md:hidden"
            aria-label="Open menu"
            aria-expanded={open}
            onClick={() => setOpen(true)}
          >
            <List />
          </Button>

          {/* Route breadcrumb */}
          <div className="flex min-w-0 items-center gap-1.5 text-sm">
            <span className="hidden text-muted-foreground sm:inline">{isCallback ? "Platform" : active.section}</span>
            <CaretRight className="hidden size-3.5 text-muted-foreground/60 sm:inline" />
            <span className="truncate font-semibold tracking-tight text-foreground">
              {isCallback ? "GitHub App Setup" : (prContext ?? active.label)}
            </span>
          </div>

          {/* Right Utility Controls */}
          <div className="ml-auto flex items-center gap-2">
            {activeReviews.length > 0 && (
              <a
                href="/runs"
                onClick={(e) => {
                  if (e.metaKey || e.ctrlKey) return;
                  e.preventDefault();
                  navigate("/runs");
                }}
                title={`Waiting on ${activeReviews.join(", ")}`}
                className="hidden items-center gap-1.5 rounded-full border border-warning/35 bg-warning/10 px-2.5 py-1 text-xs font-medium text-warning transition-colors hover:bg-warning/16 sm:inline-flex"
              >
                <CircleNotch className="size-3 animate-spin" />
                {activeReviews.length === 1 ? "Review running" : `${activeReviews.length} reviews running`}
              </a>
            )}
            {/* Cmd+K Search Trigger */}
            <button
              type="button"
              onClick={() => {
                setOpen(false);
                setPaletteOpen(true);
              }}
              aria-label="Quick search"
              className="flex h-8 cursor-pointer items-center gap-2 rounded-lg border border-border bg-surface-subtle/80 px-2.5 text-xs text-muted-foreground transition-colors hover:border-ring/50 hover:text-foreground sm:w-52 lg:w-64"
            >
              <MagnifyingGlass className="size-3.5 shrink-0" />
              <span className="hidden flex-1 truncate text-left sm:inline">Search PRs, repos, pages…</span>
              <kbd className="hidden sm:inline-flex">⌘K</kbd>
            </button>

            {/* Backend Switcher (desktop) */}
            <div className="hidden lg:block">
              <BackendSwitch me={me} compact />
            </div>

            {/* Quick Review PR CTA */}
            <Button size="sm" aria-label="Review a pull request" onClick={() => setReviewOpen(true)}>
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
          <div key={path} className="animate-page-in mx-auto w-full max-w-[1360px] p-4 sm:p-6 lg:p-8">
            <RouteErrorBoundary resetKey={path}>
              <Suspense fallback={<PageSkeleton />}>
                {isCallback ? <GithubAppCallback /> : isPrDetail ? <PrDetailPage key={path} /> : active.page()}
              </Suspense>
            </RouteErrorBoundary>
          </div>
        </main>
      </div>

      {paletteOpen && (
        <RouteErrorBoundary resetKey="palette" fallback={null}>
          <Suspense fallback={null}>
            <CommandPalette
              open
              onClose={() => setPaletteOpen(false)}
              repos={repos}
              onOpenReviewPr={() => setReviewOpen(true)}
              theme={theme}
              setTheme={setTheme}
            />
          </Suspense>
        </RouteErrorBoundary>
      )}

      {reviewOpen && (
        <RouteErrorBoundary resetKey="review-dialog" fallback={null}>
          <Suspense fallback={null}>
            <ReviewPrDialog
              open
              onClose={() => setReviewOpen(false)}
              repos={repos}
              onDone={(repo) => navigate(`/inbox?repo=${encodeURIComponent(repo)}`)}
              onSettled={() => void summary.reload()}
            />
          </Suspense>
        </RouteErrorBoundary>
      )}
    </div>
  );
}
