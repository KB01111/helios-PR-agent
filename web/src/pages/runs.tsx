import { useUser } from "@clerk/react";
import {
  ArrowSquareOut,
  ArrowsClockwise,
  CheckCircle,
  Checks,
  Clock,
  GitCommit,
  MagnifyingGlass,
  PlayCircle,
  Robot,
  Terminal,
  Warning,
  X,
} from "@phosphor-icons/react";
import { useMemo, useState } from "react";
import { PageTitle } from "@/components/page";
import { PipelineStages } from "@/components/pipeline-stages";
import {
  Badge,
  Button,
  Card,
  CodeChip,
  CopyButton,
  Dialog,
  Empty,
  ErrorBox,
  FilterBar,
  Input,
  KpiCard,
  PageSkeleton,
  StatusPill,
  Tabs,
  cn,
  relTime,
  useAction,
} from "@/components/ui";
import { useApi, useQuery, type Run } from "@/lib/api";
import { summarizePipeline, useLiveRun, useReviewSettled } from "@/lib/review-tracker";

const STATUS_TONE: Record<string, "success" | "warning" | "danger" | "info" | "neutral"> = {
  succeeded: "success",
  completed: "success",
  completed_no_comment: "success",
  completed_stale: "neutral",
  done: "success",
  queued: "warning",
  approved: "info",
  running: "info",
  failed: "danger",
  error: "danger",
};

function bucketStatus(s: string): "queued" | "running" | "completed" | "failed" | "other" {
  const low = s.toLowerCase();
  if (low === "queued") return "queued";
  if (low === "running" || low === "approved") return "running";
  if (low.startsWith("completed") || low === "succeeded" || low === "done") return "completed";
  if (low === "failed" || low === "error") return "failed";
  return "other";
}

function firstErrorDiagnostic(r: Run): string | null {
  if (typeof r.error === "string" && r.error.trim()) return r.error.trim();
  const match = (r.logs ?? []).find((line) => /error|failed|aborting|exception|traceback/i.test(line));
  return match ?? null;
}

function formatDuration(r: Run): string | null {
  if (typeof r.duration_ms === "number" && Number.isFinite(r.duration_ms)) {
    return r.duration_ms < 1000 ? `${Math.round(r.duration_ms)}ms` : `${(r.duration_ms / 1000).toFixed(1)}s`;
  }
  if (typeof r.duration_s === "number" && Number.isFinite(r.duration_s)) {
    return `${r.duration_s.toFixed(1)}s`;
  }
  if (typeof r.finished_at === "string" && r.created_at) {
    const start = Date.parse(r.created_at);
    const end = Date.parse(r.finished_at);
    if (!Number.isNaN(start) && !Number.isNaN(end) && end >= start) {
      const sec = (end - start) / 1000;
      return sec < 60 ? `${sec.toFixed(1)}s` : `${Math.floor(sec / 60)}m ${Math.round(sec % 60)}s`;
    }
  }
  return null;
}

function DesignRunDetails({ run }: { run: Run }) {
  const coverage = run.design_coverage;
  const shots = run.screenshots?.filter((shot) => shot.url.startsWith("https://github.com/")) ?? [];
  return (
    <section className="grid gap-3 rounded-lg border border-border/80 bg-surface-subtle/60 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">Design review</h3>
        {run.design_comment_url?.startsWith("https://github.com/") && (
          <a className="inline-flex items-center gap-1 text-xs font-medium text-primary-ink underline" href={run.design_comment_url} target="_blank" rel="noreferrer">
            Open PR comment <ArrowSquareOut />
          </a>
        )}
      </div>
      {run.design_review?.summary && <p className="text-sm">{run.design_review.summary}</p>}
      {coverage && (
        <div className="grid gap-1 text-xs text-muted-foreground">
          <p>
            {coverage.planned
              ? `${coverage.captured}/${coverage.planned} views captured · ${coverage.attached} attached · ${coverage.model_images} sent to the model`
              : "Diff-only review"}
          </p>
          {coverage.configured > coverage.planned && <p>{coverage.configured - coverage.planned} views exceeded the capture limit.</p>}
          {coverage.reason && <p>{coverage.reason}</p>}
          {coverage.analysis_reason && <p>{coverage.analysis_reason}</p>}
          {coverage.upload_reason && <p>{coverage.upload_reason}</p>}
          {coverage.failures.length > 0 && (
            <ul className="grid gap-1">
              {coverage.failures.map((item) => (
                <li key={item.name}>`{item.route}` · {item.viewport} · {item.theme} · {item.reason}</li>
              ))}
            </ul>
          )}
        </div>
      )}
      {shots.length > 0 && (
        <ul className="grid gap-2 sm:grid-cols-2">
          {shots.map((shot) => (
            <li key={shot.name}>
              <a className="grid gap-2 rounded-md border border-border bg-card p-2 text-xs hover:border-primary"
                href={shot.url} target="_blank" rel="noreferrer">
                {shot.image_url?.startsWith("https://raw.githubusercontent.com/") && (
                  <img className="h-28 w-full rounded object-contain" src={shot.image_url} alt="" loading="lazy" />
                )}
                <span className="flex items-center justify-between gap-2">
                  <span className="break-all">{shot.route} · {shot.viewport} · {shot.theme}</span>
                  <ArrowSquareOut className="size-3.5 shrink-0" />
                </span>
              </a>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

export default function RunsPage() {
  const api = useApi();
  const { user } = useUser();
  const q = useQuery(async () => {
    const [runs, agents] = await Promise.allSettled([api.runs(200), api.agents()]);
    if (runs.status === "rejected") throw runs.reason;
    const agentNames = new Map<string, string>();
    if (agents.status === "fulfilled") agents.value.forEach((a) => agentNames.set(a.id, a.name));
    return { runs: runs.value, agentNames };
  });
  const { busy, run } = useAction();
  const [tab, setTab] = useState<"all" | "queued" | "running" | "completed" | "failed">("all");
  const [search, setSearch] = useState("");
  const [detail, setDetail] = useState<Run | null>(null);
  const [detailTab, setDetailTab] = useState<"logs" | "json">("logs");
  // Keep the open run's stage checklist current while it is still working.
  useReviewSettled(q.reload);
  const runs = q.data?.runs ?? [];
  const liveRun = useLiveRun(api, detail?.run_id, runs.find((item) => item.run_id === detail?.run_id) ?? detail);
  const agentNames = q.data?.agentNames ?? new Map<string, string>();
  const approver = user?.primaryEmailAddress?.emailAddress ?? user?.username ?? user?.id ?? "dashboard";

  const counts = useMemo(() => {
    const c = { all: runs.length, queued: 0, running: 0, completed: 0, failed: 0 };
    for (const r of runs) {
      const b = bucketStatus(r.status);
      if (b !== "other") c[b]++;
    }
    return c;
  }, [runs]);

  const queuedRuns = useMemo(() => runs.filter((r) => r.status === "queued"), [runs]);

  const visible = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return runs.filter((r) => {
      if (tab !== "all" && bucketStatus(r.status) !== tab) return false;
      if (!needle) return true;
      const agentLabel = (agentNames.get(r.agent_id) ?? r.agent_id).toLowerCase();
      return (
        r.repo.toLowerCase().includes(needle) ||
        `#${r.pr_number}`.includes(needle) ||
        agentLabel.includes(needle) ||
        r.run_id.toLowerCase().includes(needle)
      );
    });
  }, [runs, tab, search, agentNames]);

  const approveAll = async () => {
    const ok = await run(
      "approve-all",
      async () => {
        for (const r of queuedRuns) await api.approveRun(r.run_id, approver);
        return true;
      },
      `Approved ${queuedRuns.length} queued run${queuedRuns.length === 1 ? "" : "s"}`,
    );
    if (ok) await q.reload();
  };

  const approveSingle = async (r: Run) => {
    const updated = await run(r.run_id, () => api.approveRun(r.run_id, approver), "Run approved");
    if (updated) {
      if (detail?.run_id === r.run_id) setDetail(updated);
      await q.reload();
    }
  };

  if (q.loading && !q.data) return <PageSkeleton cards={4} />;

  // The dialog shows the freshest record of an open run, stage checklist included.
  const shown = liveRun.run ?? detail;
  const detailError = shown ? firstErrorDiagnostic(shown) : null;
  const detailDuration = shown ? formatDuration(shown) : null;

  return (
    <div className="grid gap-5">
      <PageTitle
        title="Review runs"
        badge={
          <Badge tone={counts.failed > 0 ? "danger" : counts.queued > 0 ? "warning" : "neutral"} className="tabular-nums">
            {counts.all} recorded
          </Badge>
        }
        description="Pipeline execution log, live diagnostics, and queued runs awaiting manual approval."
        className="mb-0"
        actions={
          <>
            {queuedRuns.length > 1 && (
              <Button busy={busy === "approve-all"} onClick={approveAll}>
                <Checks /> Approve all queued ({queuedRuns.length})
              </Button>
            )}
            <Button variant="outline" onClick={q.reload} busy={q.loading}>
              <ArrowsClockwise /> Refresh
            </Button>
          </>
        }
      />

      <div className="kpi-strip grid grid-cols-2 lg:grid-cols-4">
        <KpiCard
          label="Total runs"
          value={counts.all}
          hint={counts.running > 0 ? `${counts.running} active now` : "Last 200 executions"}
          icon={<PlayCircle />}
          tone="accent"
          onClick={() => setTab("all")}
          selected={tab === "all"}
        />
        <KpiCard
          label="Queued"
          value={counts.queued}
          hint={counts.queued > 0 ? "Waiting for approval" : "Queue clear"}
          icon={<Clock />}
          tone={counts.queued > 0 ? "warning" : "neutral"}
          onClick={() => setTab("queued")}
          selected={tab === "queued"}
        />
        <KpiCard
          label="Completed"
          value={counts.completed}
          hint={counts.all > 0 ? `${Math.round((counts.completed / counts.all) * 100)}% completion rate` : "No runs yet"}
          icon={<CheckCircle />}
          tone="success"
          onClick={() => setTab("completed")}
          selected={tab === "completed"}
        />
        <KpiCard
          label="Failed"
          value={counts.failed}
          hint={counts.failed > 0 ? "Inspect error logs" : "No recent failures"}
          icon={<Warning />}
          tone={counts.failed > 0 ? "danger" : "neutral"}
          onClick={() => setTab("failed")}
          selected={tab === "failed"}
        />
      </div>

      <FilterBar
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <div className="relative w-full sm:w-64">
              <MagnifyingGlass className="pointer-events-none absolute top-2.5 left-3 size-4 text-muted-foreground" />
              <Input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Search repo, #PR, agent, run ID…"
                className="pl-9"
              />
            </div>
            {(tab !== "all" || search.trim().length > 0) && (
              <Button
                size="sm"
                variant="ghost"
                onClick={() => {
                  setTab("all");
                  setSearch("");
                }}
              >
                <X /> Clear
              </Button>
            )}
          </div>
        }
      >
        <Tabs
          value={tab}
          onChange={setTab}
          items={[
            { value: "all", label: "All", count: counts.all },
            { value: "queued", label: "Queued", count: counts.queued },
            { value: "running", label: "Running", count: counts.running },
            { value: "completed", label: "Completed", count: counts.completed },
            { value: "failed", label: "Failed", count: counts.failed },
          ]}
        />
      </FilterBar>

      <Card className="overflow-hidden">
        {q.error ? (
          <div className="p-4">
            <ErrorBox error={q.error} onRetry={q.reload} />
          </div>
        ) : !visible.length ? (
          <Empty
            title={runs.length ? "No runs match your filter" : "No runs recorded yet"}
            icon={<PlayCircle className="size-5" />}
            action={
              runs.length ? (
                <Button
                  variant="outline"
                  onClick={() => {
                    setTab("all");
                    setSearch("");
                  }}
                >
                  Reset filters
                </Button>
              ) : undefined
            }
          >
            {runs.length
              ? "Switch to All statuses or clear the search query."
              : "Runs appear automatically when GitHub webhooks or manual pull request reviews execute."}
          </Empty>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="border-b border-border/80 bg-surface-subtle/70 text-left text-xs text-muted-foreground">
                <tr>
                  <th className="px-4 py-2.5 font-medium">Pull request</th>
                  <th className="px-2.5 py-2.5 font-medium">Commit</th>
                  <th className="px-2.5 py-2.5 font-medium">Agent</th>
                  <th className="px-2.5 py-2.5 font-medium">Status</th>
                  <th className="px-2.5 py-2.5 font-medium">Passes</th>
                  <th className="px-2.5 py-2.5 font-medium">Findings</th>
                  <th className="px-2.5 py-2.5 font-medium">Created</th>
                  <th className="px-4 py-2.5 text-right font-medium">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border/75">
                {visible.map((r) => {
                  const design = r.agent_kind === "design" || Boolean(r.design_review || r.design_coverage);
                  const findingsCount = design ? r.design_review?.observations?.length ?? null
                    : typeof r.findings_count === "number" ? r.findings_count : null;
                  const tone = STATUS_TONE[r.status] ?? "neutral";
                  const bucket = bucketStatus(r.status);
                  const errLine = bucket === "failed" ? firstErrorDiagnostic(r) : null;
                  const duration = formatDuration(r);
                  const agentLabel = agentNames.get(r.agent_id) ?? r.agent_id;

                  return (
                    <tr key={r.run_id} className="transition-colors hover:bg-surface-subtle/45">
                      <td className="px-4 py-3">
                        <div className="flex flex-wrap items-center gap-2">
                          <a
                            href={`https://github.com/${r.repo}/pull/${r.pr_number}`}
                            target="_blank"
                            rel="noreferrer"
                            className="inline-flex items-center gap-1.5 font-mono text-xs font-medium text-foreground hover:text-primary-ink hover:underline"
                          >
                            <span>
                              {r.repo}#{r.pr_number}
                            </span>
                            <ArrowSquareOut className="size-3 text-muted-foreground" />
                          </a>
                          {r.action && (
                            <span className="rounded-md bg-surface-subtle px-1.5 py-0.5 text-[11px] text-muted-foreground ring-1 ring-inset ring-border/70">
                              {r.action}
                            </span>
                          )}
                        </div>
                        {errLine && (
                          <p className="mt-1 max-w-md truncate font-mono text-[11px] text-destructive" title={errLine}>
                            {errLine}
                          </p>
                        )}
                      </td>
                      <td className="px-2.5 py-3">
                        {r.sha ? (
                          <CodeChip icon={<GitCommit />} copyText={String(r.sha)} title={`Copy SHA ${r.sha}`}>
                            {String(r.sha).slice(0, 7)}
                          </CodeChip>
                        ) : (
                          <span className="font-mono text-xs text-muted-foreground">—</span>
                        )}
                      </td>
                      <td className="px-2.5 py-3">
                        <CodeChip icon={<Robot />} className="max-w-44">
                          {agentLabel}
                        </CodeChip>
                        {design && <span className="mt-1 block text-xs text-muted-foreground">Design add-on</span>}
                      </td>
                      <td className="px-2.5 py-3">
                        <StatusPill tone={tone} pulse={bucket === "running" || bucket === "queued"}>
                          {r.status}
                        </StatusPill>
                      </td>
                      <td className="px-2.5 py-3">
                        {(() => {
                          const passes = summarizePipeline(r.pipeline);
                          if (!passes.total) return <span className="font-mono text-xs text-muted-foreground">—</span>;
                          return (
                            <span
                              className="inline-flex items-center gap-1.5 font-mono text-xs tabular-nums"
                              title={`${passes.done} done, ${passes.running} running, ${passes.failed} failed, ${passes.degraded} fallback, ${passes.skipped} skipped`}
                            >
                              <span className={passes.failed > 0 ? "font-medium text-destructive" : "text-foreground"}>
                                {passes.done}/{passes.total}
                              </span>
                              {passes.failed > 0 && <Warning className="size-3 text-destructive" aria-hidden="true" />}
                              {passes.running > 0 && <span className="text-info">live</span>}
                            </span>
                          );
                        })()}
                      </td>
                      <td className="px-2.5 py-3 font-mono text-xs tabular-nums text-muted-foreground">
                        {findingsCount !== null ? (
                          <span className={findingsCount > 0 ? "font-medium text-foreground" : undefined}>{findingsCount} found</span>
                        ) : (
                          "—"
                        )}
                      </td>
                      <td className="px-2.5 py-3 font-mono text-xs tabular-nums text-muted-foreground" title={r.created_at}>
                        <div>{relTime(r.created_at)}</div>
                        {duration && <div className="text-[11px] text-muted-foreground/75">{duration}</div>}
                      </td>
                      <td className="px-4 py-3">
                        <div className="flex justify-end gap-1.5">
                          {r.status === "queued" && (
                            <Button size="xs" busy={busy === r.run_id} onClick={() => void approveSingle(r)}>
                              Approve
                            </Button>
                          )}
                          <Button
                            size="xs"
                            variant="outline"
                            onClick={() => {
                              setDetail(r);
                              setDetailTab("logs");
                            }}
                          >
                            <Terminal /> Logs
                          </Button>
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

      <Dialog
        open={!!detail}
        onClose={() => setDetail(null)}
        title={shown ? `${shown.repo}#${shown.pr_number}` : "Run details"}
        description={shown ? `Run ${shown.run_id} (${agentNames.get(shown.agent_id) ?? shown.agent_id})` : undefined}
        wide
      >
        {shown && (
          <div className="grid gap-4">
            <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
              <div className="rounded-lg border border-border/80 bg-surface-subtle/70 px-3 py-2.5">
                <p className="text-[11px] text-muted-foreground">Status</p>
                <div className="mt-1.5">
                  <StatusPill
                    tone={STATUS_TONE[shown.status] ?? "neutral"}
                    pulse={bucketStatus(shown.status) === "running" || bucketStatus(shown.status) === "queued"}
                  >
                    {shown.status}
                  </StatusPill>
                </div>
              </div>
              <div className="rounded-lg border border-border/80 bg-surface-subtle/70 px-3 py-2.5">
                <p className="text-[11px] text-muted-foreground">Commit</p>
                <div className="mt-1.5">
                  {shown.sha ? (
                    <CodeChip copyText={String(shown.sha)}>{String(shown.sha).slice(0, 10)}</CodeChip>
                  ) : (
                    <span className="font-mono text-xs font-medium text-muted-foreground">—</span>
                  )}
                </div>
              </div>
              <div className="rounded-lg border border-border/80 bg-surface-subtle/70 px-3 py-2.5">
                <p className="text-[11px] text-muted-foreground">Action</p>
                <p className="mt-1.5 truncate font-mono text-xs font-medium text-foreground">{shown.action || "—"}</p>
              </div>
              <div className="rounded-lg border border-border/80 bg-surface-subtle/70 px-3 py-2.5">
                <p className="text-[11px] text-muted-foreground">Created</p>
                <p className="mt-1.5 font-mono text-xs font-medium tabular-nums text-foreground" title={shown.created_at}>
                  {relTime(shown.created_at)}
                  {detailDuration ? ` (${detailDuration})` : ""}
                </p>
              </div>
            </div>

            {(shown.design_review || shown.design_coverage) && <DesignRunDetails run={shown} />}

            {shown.pipeline && <PipelineStages pipeline={shown.pipeline} live={liveRun.live} embedded />}

            {detailError && bucketStatus(shown.status) === "failed" && (
              <div className="flex items-start gap-2.5 rounded-lg border border-destructive/30 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive">
                <Warning className="mt-0.5 size-4 shrink-0" />
                <div className="min-w-0">
                  <p className="font-medium">Failure diagnostic</p>
                  <p className="mt-0.5 break-words font-mono text-[11px] opacity-90">{detailError}</p>
                </div>
              </div>
            )}

            <div className="flex flex-wrap items-center justify-between gap-2">
              <Tabs
                value={detailTab}
                onChange={setDetailTab}
                items={[
                  { value: "logs", label: "Execution logs", count: shown.logs?.length ?? 0 },
                  { value: "json", label: "Raw JSON" },
                ]}
              />
              <div className="flex flex-wrap items-center gap-1.5">
                {shown.status === "queued" && (
                  <Button size="xs" busy={busy === shown.run_id} onClick={() => void approveSingle(shown)}>
                    Approve run
                  </Button>
                )}
                <a href={`https://github.com/${shown.repo}/pull/${shown.pr_number}`} target="_blank" rel="noreferrer">
                  <Button size="xs" variant="outline">
                    GitHub PR <ArrowSquareOut />
                  </Button>
                </a>
                <CopyButton
                  text={detailTab === "logs" ? (shown.logs ?? []).join("\n") : JSON.stringify(shown, null, 2)}
                  label={detailTab === "logs" ? "Copy logs" : "Copy JSON"}
                  size="xs"
                />
              </div>
            </div>

            {detailTab === "logs" ? (
              shown.logs?.length ? (
                <div className="max-h-[50vh] overflow-auto rounded-lg border border-border bg-surface-subtle py-2 font-mono text-xs">
                  {shown.logs.map((line, idx) => {
                    const isErr = /error|failed|aborting|exception|traceback/i.test(line);
                    const isWarn = !isErr && /warn|skip|retry|fallback/i.test(line);
                    return (
                      <div
                        key={idx}
                        className={cn(
                          "flex gap-3 px-3 py-0.5 leading-relaxed",
                          isErr && "bg-destructive/10 text-destructive",
                          isWarn && "bg-warning/10 text-warning",
                        )}
                      >
                        <span className="w-7 shrink-0 text-right text-muted-foreground/55 select-none tabular-nums">{idx + 1}</span>
                        <span className={cn("min-w-0 break-all", !isErr && !isWarn && "text-foreground/90")}>{line}</span>
                      </div>
                    );
                  })}
                </div>
              ) : (
                <p className="rounded-lg border border-dashed border-border bg-surface-subtle/50 p-6 text-center text-xs text-muted-foreground">
                  No execution logs captured for this run yet.
                </p>
              )
            ) : (
              <pre className="max-h-[50vh] overflow-auto rounded-lg border border-border bg-surface-subtle p-3.5 font-mono text-xs leading-relaxed whitespace-pre-wrap text-foreground/90">
                {JSON.stringify(shown, null, 2)}
              </pre>
            )}
          </div>
        )}
      </Dialog>
    </div>
  );
}
