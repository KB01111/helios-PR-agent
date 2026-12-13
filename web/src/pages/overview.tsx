import {
  ArrowUpRight,
  ArrowsClockwise,
  BookOpen,
  Brain,
  Check,
  CheckCircle,
  Cpu,
  GitBranch,
  GitFork,
  GitPullRequest,
  HardDrives,
  PlayCircle,
  Prohibit,
  Pulse,
  ShieldCheck,
  ShieldWarning,
  Sparkle,
  Warning,
} from "@phosphor-icons/react";
import { useState, type ReactNode } from "react";
import { PageSection, PageTitle } from "@/components/page";
import { ReviewPrDialog } from "@/components/review-pr-dialog";
import {
  Badge,
  Button,
  Card,
  CardHeader,
  CodeChip,
  ErrorBox,
  FeaturePreviewBadge,
  KpiCard,
  PageSkeleton,
  ProgressBar,
  ScoreRing,
  SectionCard,
  StatusPill,
  cn,
  relTime,
  useAction,
} from "@/components/ui";
import { activeBackendUrl, useApi, useQuery, type Band } from "@/lib/api";
import { useReviewSettled } from "@/lib/review-tracker";
import { navigate } from "@/lib/router";
import { QuickConnectAppButton, startManifest } from "./github-app";

function HealthRow({ ok, label, detail }: { ok: boolean | null; label: string; detail?: ReactNode }) {
  const Icon = ok === null ? Prohibit : ok ? CheckCircle : Warning;
  return (
    <div className="flex items-start justify-between gap-3 px-5 py-2.5">
      <div className="flex min-w-0 items-start gap-2.5">
        <Icon
          className={cn(
            "mt-0.5 size-4 shrink-0",
            ok === null ? "text-muted-foreground" : ok ? "text-success" : "text-warning",
          )}
        />
        <div className="min-w-0">
          <p className="text-sm font-medium text-foreground">{label}</p>
          {detail && <div className="mt-0.5 text-xs break-words text-muted-foreground">{detail}</div>}
        </div>
      </div>
    </div>
  );
}

const BAND_META: { key: Band; label: string; bar: string; dot: string }[] = [
  { key: "ready", label: "Ready", bar: "bg-success", dot: "bg-success" },
  { key: "ready_with_nits", label: "Ready w/ nits", bar: "bg-info", dot: "bg-info" },
  { key: "needs_work", label: "Needs work", bar: "bg-warning", dot: "bg-warning" },
  { key: "blocked", label: "Blocked", bar: "bg-destructive", dot: "bg-destructive" },
];

function runStatusTone(status: string): "success" | "danger" | "warning" | "info" | "neutral" {
  const s = status.toLowerCase();
  if (s === "completed" || s === "succeeded" || s === "done" || s === "completed_no_comment") return "success";
  if (s === "failed" || s === "error") return "danger";
  if (s === "queued") return "warning";
  if (s === "running" || s === "approved") return "info";
  return "neutral";
}

/** Compact sparkline + latest value for one analytics series (gaps skipped). */
function TrendStat({ label, values, suffix = "" }: { label: string; values: (number | null)[]; suffix?: string }) {
  const pts = values.map((v, i) => [i, v] as const).filter((p): p is readonly [number, number] => p[1] !== null);
  const latest = pts.length ? pts[pts.length - 1][1] : null;
  const first = pts.length ? pts[0][1] : null;
  const w = 120;
  const h = 28;
  let path = "";
  if (pts.length >= 2) {
    const ys = pts.map((p) => p[1]);
    const min = Math.min(...ys);
    const span = Math.max(...ys) - min || 1;
    const maxX = Math.max(1, values.length - 1);
    path = pts
      .map(([x, y], i) => `${i ? "L" : "M"}${((x / maxX) * w).toFixed(1)},${(h - 2 - ((y - min) / span) * (h - 4)).toFixed(1)}`)
      .join(" ");
  }
  const delta = latest !== null && first !== null ? Math.round((latest - first) * 10) / 10 : null;
  return (
    <div className="rounded-lg border border-border/70 bg-surface-subtle/50 px-3 py-2">
      <div className="flex items-baseline justify-between text-xs text-muted-foreground">
        <span>{label}</span>
        <strong className="tabular-nums text-foreground">{latest === null ? "—" : `${latest}${suffix}`}</strong>
      </div>
      {path ? (
        <svg viewBox={`0 0 ${w} ${h}`} className="mt-1 h-7 w-full text-primary" preserveAspectRatio="none" aria-hidden>
          <path d={path} fill="none" stroke="currentColor" strokeWidth={1.5} vectorEffect="non-scaling-stroke" />
        </svg>
      ) : (
        <p className="mt-1 text-[11px] text-muted-foreground">Not enough data yet</p>
      )}
      {delta !== null && pts.length >= 2 && (
        <p className="text-[11px] tabular-nums text-muted-foreground">
          {delta > 0 ? "+" : ""}
          {delta}
          {suffix} vs. first day
        </p>
      )}
    </div>
  );
}

export default function OverviewPage() {
  const api = useApi();
  const { busy, run } = useAction();
  const [reviewOpen, setReviewOpen] = useState(false);

  const q = useQuery(async () => {
    const [health, status, app, agents, inbox, runs, analytics, quota, me] = await Promise.allSettled([
      api.health(),
      api.configStatus(),
      api.appHealth(),
      api.agents(),
      api.inbox(),
      api.runs(20),
      api.analytics(),
      api.quota(),
      api.me(),
    ]);
    const v = <T,>(r: PromiseSettledResult<T>) => (r.status === "fulfilled" ? r.value : null);
    const err = [health, status].find((r) => r.status === "rejected") as PromiseRejectedResult | undefined;
    if (err) throw err.reason;
    return {
      health: v(health),
      status: v(status),
      app: v(app),
      agents: v(agents),
      inbox: v(inbox),
      runs: v(runs),
      analytics: v(analytics),
      quota: v(quota),
      me: v(me),
    };
  });

  useReviewSettled(q.reload);

  if (q.loading && !q.data) return <PageSkeleton />;
  if (q.error) return <ErrorBox error={`Backend: ${q.error}`} onRetry={q.reload} />;

  const { health, status, app, agents, inbox, runs, analytics, quota, me } = q.data!;
  const webhookBase = me?.webhookBase ?? activeBackendUrl(me);

  const repos = Array.from(new Set((agents ?? []).flatMap((a) => a.target_repos))).sort();
  const blockedPrs = (inbox?.items ?? []).filter((p) => p.band === "blocked");
  const queuedRuns = (runs ?? []).filter((r) => r.status === "queued");
  const pendingMem = analytics?.memory.by_status.pending ?? 0;
  const llmOk = status ? (status[status.llm_provider as "openrouter"]?.configured ?? status.openrouter.configured) : null;
  const githubReady = Boolean(app?.ok || status?.github.token_set);

  const autoConfigureApp = async () => {
    const res = await run("auto-setup", () => api.autoSetupGitHubApp({ enable_repos: false }), "GitHub App auto-configured");
    if (res) await q.reload();
  };

  const setupSteps = [
    {
      done: Boolean(llmOk),
      label: "Configure AI provider key",
      detail: status ? `${status.llm_provider} (${status.model})` : "",
      to: "/settings",
    },
    {
      done: githubReady,
      label: app?.configured ? "Finish GitHub App setup" : "Connect GitHub App",
      detail: app?.ok
        ? `Connected as @${app.slug}`
        : app?.configured
          ? "Fix webhook & verify App setup"
          : "Creates App, webhook & default agent in one click",
      action:
        !app?.configured && webhookBase
          ? () => startManifest({ webhookBase })
          : app?.configured && !app?.ok
            ? () => void autoConfigureApp()
            : undefined,
      to: "/settings",
    },
    {
      done: repos.length > 0,
      label: "Enable repositories",
      detail: repos.length ? `${repos.length} repositories covered` : "Pick the repositories you want reviewed",
      to: "/repos",
    },
    {
      done: (analytics?.runs.total ?? runs?.length ?? 0) > 0,
      label: "Run your first PR review",
      detail: "Generate structured findings & readiness score",
      action: () => setReviewOpen(true),
    },
  ];
  const setupDoneCount = setupSteps.filter((s) => s.done).length;
  const needsSetup = setupDoneCount < setupSteps.length;
  const nextStepIdx = setupSteps.findIndex((s) => !s.done);

  const bandTotals = analytics?.prs.bands ?? { ready: 0, ready_with_nits: 0, needs_work: 0, blocked: 0 };
  const bandSum = Object.values(bandTotals).reduce((a, b) => a + b, 0);
  const topCategories = Object.entries(analytics?.findings.by_category ?? {})
    .sort((a, b) => b[1] - a[1])
    .slice(0, 5);
  const activeLearnings = analytics?.memory.by_status.active ?? 0;

  return (
    <div className="grid gap-6">
      <PageTitle
        title="Overview"
        description="Merge-readiness telemetry, review triage, and system health across your PR agents."
        className="mb-0"
        meta={
          <>
            <StatusPill tone={health?.ok ? "success" : "warning"} pulse={Boolean(health?.ok)}>
              {health?.ok ? "Backend online" : "Backend degraded"}
            </StatusPill>
            {health?.model && <CodeChip title="Active review model">{health.model}</CodeChip>}
            {app?.ok && app.slug && <CodeChip tone="info">@{app.slug}</CodeChip>}
          </>
        }
        actions={
          <>
            <Button variant="outline" onClick={q.reload} busy={q.loading}>
              <ArrowsClockwise /> Refresh
            </Button>
          </>
        }
      />

      {needsSetup && (
        <Card className="overflow-hidden border-primary/30">
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border/80 bg-primary/[0.04] px-5 py-4">
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <h2 className="text-[15px] font-semibold tracking-tight text-foreground">Getting started</h2>
                <Badge tone="accent" className="tabular-nums">
                  {setupDoneCount}/{setupSteps.length} complete
                </Badge>
              </div>
              <p className="mt-0.5 text-xs text-muted-foreground">
                Finish these steps to activate automated pull request reviews and merge-readiness gating.
              </p>
            </div>
            <div className="w-full max-w-44">
              <ProgressBar value={setupDoneCount} max={setupSteps.length} tone="accent" />
            </div>
          </div>
          <div className="grid gap-2.5 p-4 sm:grid-cols-2 lg:grid-cols-4">
            {setupSteps.map((st, idx) => {
              const isNext = idx === nextStepIdx;
              return (
                <button
                  key={st.label}
                  type="button"
                  onClick={() => (st.action ? st.action() : st.to && navigate(st.to))}
                  className={cn(
                    "group flex cursor-pointer items-start gap-3 rounded-lg border p-3.5 text-left transition-colors",
                    st.done
                      ? "border-success/25 bg-success/[0.04]"
                      : isNext
                        ? "border-primary/45 bg-surface-subtle hover:border-primary/70"
                        : "border-border bg-surface-subtle/50 hover:border-ring/45 hover:bg-surface-subtle",
                  )}
                >
                  <span
                    className={cn(
                      "mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full font-mono text-[11px] font-semibold",
                      st.done
                        ? "bg-success text-white"
                        : isNext
                          ? "bg-primary text-primary-foreground"
                          : "border border-border bg-card text-muted-foreground",
                    )}
                  >
                    {st.done ? <Check className="size-3" /> : idx + 1}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className={cn("block text-xs font-medium", st.done ? "text-muted-foreground line-through" : "text-foreground")}>
                      {st.label}
                    </span>
                    {st.detail && <span className="mt-1 block truncate text-[11px] text-muted-foreground">{st.detail}</span>}
                  </span>
                </button>
              );
            })}
          </div>
        </Card>
      )}

      <div className="kpi-strip grid grid-cols-2 lg:grid-cols-4">
        <KpiCard
          label="Repositories covered"
          value={repos.length}
          hint={`${agents?.length ?? 0} active agent${(agents?.length ?? 0) === 1 ? "" : "s"}`}
          icon={<GitFork />}
          tone="accent"
          onClick={() => navigate("/repos")}
        />
        <KpiCard
          label="Open pull requests"
          value={inbox?.items.length ?? "—"}
          delta={blockedPrs.length > 0 ? { label: `${blockedPrs.length} blocked`, tone: "danger" } : undefined}
          hint={blockedPrs.length > 0 ? "Needs blocker resolution" : "None blocked"}
          icon={<GitPullRequest />}
          tone={blockedPrs.length > 0 ? "danger" : "success"}
          onClick={() => navigate("/inbox")}
        />
        <KpiCard
          label="Avg readiness score"
          value={analytics?.prs.avg_score !== null && analytics?.prs.avg_score !== undefined ? analytics.prs.avg_score : "—"}
          delta={
            analytics?.findings.signal_rate !== null && analytics?.findings.signal_rate !== undefined
              ? { label: `${analytics.findings.signal_rate}% signal`, tone: analytics.findings.signal_rate >= 75 ? "success" : "warning" }
              : undefined
          }
          hint={`${analytics?.findings.total ?? 0} tracked finding${(analytics?.findings.total ?? 0) === 1 ? "" : "s"}`}
          icon={<ShieldCheck />}
          tone="success"
          onClick={() => navigate("/inbox")}
        />
        <KpiCard
          label="Pending actions"
          value={queuedRuns.length + pendingMem}
          hint={`${queuedRuns.length} queued run${queuedRuns.length === 1 ? "" : "s"}, ${pendingMem} memory`}
          icon={<PlayCircle />}
          tone={queuedRuns.length + pendingMem > 0 ? "warning" : "neutral"}
          onClick={() => navigate(queuedRuns.length > 0 ? "/runs" : "/memory")}
        />
      </div>

      {(blockedPrs.length > 0 || queuedRuns.length > 0 || pendingMem > 0) && (
        <SectionCard
          title="Needs attention"
          description="Pull requests, queued runs, and repository learnings waiting on review or approval."
          icon={<ShieldWarning className="text-warning" />}
          badge={
            <Badge tone="warning" className="tabular-nums">
              {blockedPrs.length + (queuedRuns.length > 0 ? 1 : 0) + (pendingMem > 0 ? 1 : 0)} items
            </Badge>
          }
          padded={false}
        >
          <div className="divide-y divide-border/80 text-sm">
            {blockedPrs.slice(0, 3).map((pr) => (
              <div
                key={`${pr.repo}#${pr.pr_number}`}
                className="flex flex-wrap items-center justify-between gap-3 px-5 py-3.5 transition-colors hover:bg-surface-subtle/60"
              >
                <div className="flex min-w-0 flex-1 items-center gap-3.5">
                  <ScoreRing score={pr.score} size={38} stroke={3.5} />
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <p className="truncate font-medium text-foreground">{pr.title || `PR #${pr.pr_number}`}</p>
                      <CodeChip>{`${pr.repo}#${pr.pr_number}`}</CodeChip>
                    </div>
                    <p className="mt-0.5 truncate text-xs text-muted-foreground">
                      {pr.top_blockers[0] || `${pr.blockers_count} blocker${pr.blockers_count === 1 ? "" : "s"}`}
                    </p>
                  </div>
                </div>
                <Button size="sm" variant="outline" onClick={() => navigate(`/inbox?repo=${encodeURIComponent(pr.repo)}`)}>
                  Triage
                </Button>
              </div>
            ))}
            {queuedRuns.length > 0 && (
              <div className="flex flex-wrap items-center justify-between gap-3 px-5 py-3.5 transition-colors hover:bg-surface-subtle/60">
                <div className="flex items-center gap-2.5">
                  <StatusPill tone="warning" pulse>
                    {queuedRuns.length} queued
                  </StatusPill>
                  <span className="text-sm text-foreground">Runs waiting for manual approval</span>
                </div>
                <Button size="sm" variant="outline" onClick={() => navigate("/runs")}>
                  Review queue
                </Button>
              </div>
            )}
            {pendingMem > 0 && (
              <div className="flex flex-wrap items-center justify-between gap-3 px-5 py-3.5 transition-colors hover:bg-surface-subtle/60">
                <div className="flex items-center gap-2.5">
                  <StatusPill tone="info">{pendingMem} pending</StatusPill>
                  <span className="text-sm text-foreground">Extracted repo learnings waiting for approval</span>
                </div>
                <Button size="sm" variant="outline" onClick={() => navigate("/memory")}>
                  Review memory
                </Button>
              </div>
            )}
          </div>
        </SectionCard>
      )}

      {analytics && (
        <div className="grid gap-6 lg:grid-cols-2">
          <SectionCard
            title="Review quality & findings"
            description={`${analytics.findings.total} finding${analytics.findings.total === 1 ? "" : "s"} across ${analytics.prs.total} tracked PR${analytics.prs.total === 1 ? "" : "s"}`}
            icon={<Pulse />}
            actions={
              analytics.findings.signal_rate !== null && (
                <Badge tone={analytics.findings.signal_rate >= 75 ? "success" : "warning"} className="tabular-nums">
                  {analytics.findings.signal_rate}% signal rate
                </Badge>
              )
            }
          >
            <div className="grid gap-5">
              <div>
                <div className="mb-2 flex items-center justify-between text-xs text-muted-foreground">
                  <span className="font-medium text-foreground/90">PR readiness distribution</span>
                  <span className="tabular-nums">{bandSum} tracked</span>
                </div>
                {bandSum > 0 ? (
                  <>
                    <div className="flex h-2.5 gap-0.5 overflow-hidden rounded-full bg-surface-subtle p-0.5 ring-1 ring-border/70">
                      {BAND_META.map((b) => {
                        const pct = (bandTotals[b.key] / bandSum) * 100;
                        return pct > 0 ? (
                          <div
                            key={b.key}
                            className={cn("h-full rounded-full", b.bar)}
                            style={{ width: `${pct}%` }}
                            title={`${b.label}: ${bandTotals[b.key]}`}
                          />
                        ) : null;
                      })}
                    </div>
                    <div className="mt-2.5 flex flex-wrap gap-x-4 gap-y-1.5 text-xs text-muted-foreground">
                      {BAND_META.map((b) => (
                        <span key={b.key} className="inline-flex items-center gap-1.5">
                          <span className={cn("size-2 rounded-full", b.dot)} />
                          <span>{b.label}</span>
                          <strong className="tabular-nums text-foreground">{bandTotals[b.key]}</strong>
                        </span>
                      ))}
                    </div>
                  </>
                ) : (
                  <p className="rounded-lg border border-dashed border-border bg-surface-subtle/50 px-3 py-2.5 text-xs text-muted-foreground">
                    Run a pull request review to populate merge-readiness distribution.
                  </p>
                )}
              </div>

              <dl className="grid grid-cols-2 gap-y-4 border-t border-border/60 pt-4 sm:grid-cols-4 sm:divide-x sm:divide-border/60">
                {(
                  [
                    ["Critical", analytics.findings.by_severity.critical, "bg-destructive"],
                    ["Major", analytics.findings.by_severity.major, "bg-warning"],
                    ["Minor", analytics.findings.by_severity.minor, "bg-info"],
                    ["Nit", analytics.findings.by_severity.nit, "bg-muted-foreground/60"],
                  ] as const
                ).map(([lbl, n, dot]) => (
                  <div key={lbl} className="sm:px-4 sm:first:pl-0">
                    <dt className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                      <span className={cn("size-1.5 rounded-full", dot)} />
                      {lbl}
                    </dt>
                    <dd className="mt-1 text-xl font-semibold tabular-nums text-foreground">{n}</dd>
                  </div>
                ))}
              </dl>

              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/60 pt-4 text-xs text-muted-foreground">
                <div className="flex flex-wrap items-center gap-3">
                  <span>
                    LLM <strong className="tabular-nums text-foreground">{analytics.findings.by_source.llm}</strong>
                  </span>
                  <span>
                    Scanner <strong className="tabular-nums text-foreground">{analytics.findings.by_source.tool}</strong>
                  </span>
                  <span>
                    Memory <strong className="tabular-nums text-foreground">{analytics.findings.by_source.memory}</strong>
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-3">
                  <span>
                    Resolved <strong className="tabular-nums text-success">{analytics.findings.by_state.resolved}</strong>
                  </span>
                  <span>
                    Dismissed <strong className="tabular-nums text-foreground">{analytics.findings.by_state.dismissed}</strong>
                  </span>
                </div>
              </div>

              {(analytics.history?.length ?? 0) >= 2 && (() => {
                const history = analytics.history!;
                const firstDate = history[0]?.date;
                const lastDate = history[history.length - 1]?.date;
                const spanLabel =
                  firstDate && lastDate && firstDate !== lastDate
                    ? `${history.length} snapshots (${firstDate} – ${lastDate})`
                    : `${history.length} snapshots`;
                return (
                  <div className="grid gap-2 border-t border-border/70 pt-4">
                    <p className="text-xs font-medium text-foreground/90">
                      Trend · {spanLabel}
                    </p>
                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                      <TrendStat label="Avg readiness" values={history.map((d) => d.avg_score)} />
                      <TrendStat label="Open PRs" values={history.map((d) => d.prs_open)} />
                      <TrendStat label="Signal rate" suffix="%" values={history.map((d) => d.signal_rate)} />
                    </div>
                  </div>
                );
              })()}

              {topCategories.length > 0 && (
                <div className="grid gap-2 border-t border-border/70 pt-4">
                  <p className="text-xs font-medium text-foreground/90">Top categories</p>
                  {topCategories.map(([cat, count]) => (
                    <div key={cat} className="grid grid-cols-[6.75rem_1fr_2.5rem] items-center gap-2.5 text-xs">
                      <span className="truncate capitalize text-muted-foreground">{cat}</span>
                      <ProgressBar
                        value={count}
                        max={analytics.findings.total || 1}
                        tone={cat === "security" ? "danger" : cat === "bug" ? "warning" : "accent"}
                      />
                      <span className="text-right font-mono font-medium tabular-nums text-foreground">{count}</span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </SectionCard>

          <SectionCard
            title="Learnings & recent runs"
            description={`${activeLearnings} active rule${activeLearnings === 1 ? "" : "s"} and ${analytics.runs.completed}/${analytics.runs.total} completed runs`}
            icon={<Brain />}
            actions={
              <Button size="sm" variant="outline" onClick={() => navigate("/memory")}>
                <Brain /> Memory
              </Button>
            }
          >
            <div className="grid gap-5">
              <div className="grid gap-2">
                <p className="text-xs font-medium text-foreground/90">Most applied conventions</p>
                {analytics.memory.top_learnings.length > 0 ? (
                  <div className="-mx-2 grid divide-y divide-border/60">
                    {analytics.memory.top_learnings.slice(0, 3).map((m) => (
                      <button
                        key={`${m.repo}:${m.id}`}
                        type="button"
                        onClick={() => navigate(`/memory?repo=${encodeURIComponent(m.repo)}`)}
                        className="group flex cursor-pointer items-start justify-between gap-3 rounded-md px-2 py-2.5 text-left text-xs transition-colors hover:bg-accent/50"
                      >
                        <span className="min-w-0 flex-1">
                          <span className="line-clamp-2 font-medium text-foreground">{m.text}</span>
                          <span className="mt-1 inline-block text-[11px] text-muted-foreground">{m.repo}</span>
                        </span>
                        <Badge tone={m.blocking ? "danger" : "neutral"} className="shrink-0 tabular-nums">
                          {m.hits} hits
                        </Badge>
                      </button>
                    ))}
                  </div>
                ) : (
                  <p className="rounded-lg border border-dashed border-border bg-surface-subtle/50 px-3.5 py-3 text-xs leading-relaxed text-muted-foreground">
                    No active repo learnings yet. Bootstrap conventions from repo docs or comment <code>@pr-agent remember</code> on a PR.
                  </p>
                )}
              </div>

              {!!runs?.length && (
                <div className="grid gap-2 border-t border-border/70 pt-4">
                  <div className="flex items-center justify-between">
                    <p className="text-xs font-medium text-foreground/90">Recent runs</p>
                    <button
                      type="button"
                      onClick={() => navigate("/runs")}
                      className="cursor-pointer text-xs font-medium text-primary-ink hover:underline"
                    >
                      View all
                    </button>
                  </div>
                  <div className="divide-y divide-border/70 overflow-hidden rounded-lg border border-border/80 bg-surface-subtle/40">
                    {runs.slice(0, 4).map((r) => {
                      const tone = runStatusTone(r.status);
                      return (
                        <div key={r.run_id} className="flex items-center justify-between gap-2 px-3 py-2.5 text-xs">
                          <span className="min-w-0 truncate font-mono font-medium text-foreground">
                            {r.repo}#{r.pr_number}
                          </span>
                          <span className="flex shrink-0 items-center gap-2.5">
                            <StatusPill tone={tone} pulse={r.status === "running"}>
                              {r.status}
                            </StatusPill>
                            <span className="w-14 text-right font-mono text-[11px] tabular-nums text-muted-foreground">
                              {relTime(r.created_at)}
                            </span>
                          </span>
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          </SectionCard>
        </div>
      )}

      <PageSection
        title="Codebase intelligence"
        description="Structured repository context and learned conventions that sharpen every pull request review."
      >
        <div className="grid gap-4 md:grid-cols-2">
          <SectionCard
            title="Repo Wiki"
            description={`${repos.length} connected repositor${repos.length === 1 ? "y" : "ies"}`}
            icon={<BookOpen />}
            badge={<FeaturePreviewBadge label="New" tone="accent" />}
            actions={
              <Button size="sm" variant="outline" onClick={() => navigate("/wiki")}>
                Open wiki <ArrowUpRight />
              </Button>
            }
          >
            <p className="text-sm leading-relaxed text-muted-foreground">
              Browse live repository facts, detected stack profiles, configuration summaries, and auto-maintained architecture documentation.
            </p>
          </SectionCard>

          <SectionCard
            title="Better Memory"
            description={pendingMem > 0 ? `${pendingMem} pending approval` : "Confidence-scored review rules"}
            icon={<Brain />}
            badge={
              <Badge tone="info" className="tabular-nums">
                {activeLearnings} active
              </Badge>
            }
            actions={
              <Button size="sm" variant="outline" onClick={() => navigate("/memory")}>
                Manage memory <ArrowUpRight />
              </Button>
            }
          >
            <p className="text-sm leading-relaxed text-muted-foreground">
              Curate team conventions, dismissal patterns, and path-scoped guidelines that prevent noisy findings across future PRs.
            </p>
          </SectionCard>
        </div>
      </PageSection>

      <PageSection title="Infrastructure health" description="Backend connectivity, GitHub App permissions, and sandbox compute quota.">
        <div className="grid items-start gap-4 lg:grid-cols-3">
          <SectionCard
            title="Backend"
            description={health ? `Store: ${health.store}` : undefined}
            icon={<HardDrives />}
            badge={<StatusPill tone={health?.ok ? "success" : "warning"}>{health?.ok ? "Healthy" : "Check"}</StatusPill>}
            padded={false}
          >
            <div className="divide-y divide-border/70">
              <HealthRow ok={!!health?.ok} label="API reachable" detail={health ? `Active store: ${health.store}` : undefined} />
              <HealthRow
                ok={status?.auth_required ?? null}
                label="API token required"
                detail={status?.auth_required ? "Protected by BACKEND_API_TOKEN." : "Set BACKEND_API_TOKEN to lock down backend."}
              />
              <HealthRow ok={status?.redis.configured ?? null} label="Persistent store (Redis)" detail={status?.redis.mode} />
              <HealthRow
                ok={llmOk}
                label={`LLM: ${status?.llm_provider ?? "?"}`}
                detail={status?.model ? <span className="font-mono">{status.model}</span> : undefined}
              />
            </div>
          </SectionCard>

          <SectionCard
            title="GitHub App"
            description={app?.name ? `${app.name}${app.slug ? ` (@${app.slug})` : ""}` : "App credentials and webhook delivery"}
            icon={<GitBranch />}
            padded={false}
            actions={
              !app?.configured ? (
                <QuickConnectAppButton webhookBase={webhookBase} size="sm" label="Connect" />
              ) : (
                <>
                  {!app.ok && (
                    <Button size="sm" busy={busy === "auto-setup"} onClick={autoConfigureApp}>
                      <Sparkle /> Auto-fix
                    </Button>
                  )}
                  <Button size="sm" variant="outline" onClick={() => navigate("/settings")}>
                    Manage
                  </Button>
                </>
              )
            }
          >
            <div className="divide-y divide-border/70">
              <HealthRow ok={app ? app.configured : null} label="Credentials" detail={status ? `Auth mode: ${status.github.auth_mode}` : undefined} />
              <HealthRow
                ok={app ? !!app.installations?.length : null}
                label="Installations"
                detail={app?.installations?.map((i) => `${i.account} (${i.repository_selection})`).join(", ") || "None installed yet"}
              />
              <HealthRow
                ok={app ? app.ok : null}
                label="Webhook & permissions"
                detail={app?.webhook_url ? <span className="font-mono">{app.webhook_url}</span> : undefined}
              />
            </div>
            {!!app?.problems?.length && (
              <div className="border-t border-warning/25 bg-warning/[0.06] px-5 py-3">
                <ul className="space-y-1 text-xs text-warning">
                  {app.problems.map((p) => (
                    <li key={p} className="flex items-start gap-2">
                      <Warning className="mt-0.5 size-3.5 shrink-0" />
                      <span>{p}</span>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </SectionCard>

          <SectionCard title="Sandbox quota" description="Monthly vCPU-second usage per provider." icon={<Cpu />}>
            {quota ? (
              <div className="grid gap-4">
                {(
                  [
                    ["Upstash Box", quota.upstash_box],
                    ["Vercel Sandbox", quota.vercel_sandbox],
                  ] as const
                ).map(([name, qv]) => {
                  const pct = qv.limit > 0 ? Math.round((qv.used / qv.limit) * 100) : 0;
                  return (
                    <div key={name} className="grid gap-1.5">
                      <div className="flex items-center justify-between text-xs">
                        <span className="font-medium text-foreground">{name}</span>
                        <span className="tabular-nums text-muted-foreground">
                          {Math.round(qv.used).toLocaleString()} / {Math.round(qv.limit).toLocaleString()}s ({pct}%)
                        </span>
                      </div>
                      <ProgressBar value={qv.used} max={qv.limit} tone={pct >= 90 ? "danger" : pct >= 70 ? "warning" : "info"} />
                    </div>
                  );
                })}
                <p className="border-t border-border/70 pt-3 text-xs leading-relaxed text-muted-foreground">
                  Direct <code>review_only</code> runs consume zero sandbox quota.
                </p>
              </div>
            ) : (
              <p className="rounded-lg border border-dashed border-border bg-surface-subtle/50 px-3.5 py-4 text-xs text-muted-foreground">
                Quota telemetry unavailable.
              </p>
            )}
          </SectionCard>
        </div>
      </PageSection>

      {!!status?.settings.errors.length && (
        <Card className="border-warning/40">
          <CardHeader title="Settings errors" icon={<Warning className="text-warning" />} />
          <ul className="space-y-2 px-5 py-4 text-sm">
            {status.settings.errors.map((e) => (
              <li key={e} className="flex items-start gap-2">
                <Badge tone="warning">error</Badge>
                <span className="text-foreground">{e}</span>
              </li>
            ))}
          </ul>
        </Card>
      )}

      <ReviewPrDialog
        open={reviewOpen}
        onClose={() => setReviewOpen(false)}
        repos={repos}
        onDone={(repo) => navigate(`/inbox?repo=${encodeURIComponent(repo)}`)}
      />
    </div>
  );
}
