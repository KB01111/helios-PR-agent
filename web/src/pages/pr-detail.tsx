import {
  ArrowLeft,
  ArrowSquareOut,
  ArrowsClockwise,
  CheckCircle,
  FileCode,
  GitPullRequest,
  LinkSimple,
  ShieldCheck,
  Sparkle,
  User,
  Warning,
  Wrench,
} from "@phosphor-icons/react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { PageTitle } from "@/components/page";
import { PipelineStages } from "@/components/pipeline-stages";
import { PrIntelligence, createStaleResponseGuard } from "@/components/pr-intelligence";
import { VisualChangesPanel } from "@/components/visual-changes";
import {
  Badge,
  Button,
  buttonClasses,
  Card,
  CodeChip,
  CopyButton,
  Dialog,
  Empty,
  ErrorBox,
  Field,
  PageSkeleton,
  ScoreRing,
  StatusPill,
  Tabs,
  Textarea,
  cn,
  relTime,
  useAction,
  useToast,
} from "@/components/ui";
import { useApi, useQuery, type Finding, type FixRun, type PrDetail as PrDetailData, type Walkthrough, type WorkflowIntelligence } from "@/lib/api";
import { navigate, useLocation, useSearchParam } from "@/lib/router";
import { trackReviewRun, useLiveRun, useReviewSettled } from "@/lib/review-tracker";
import { AiFixDialog, BAND, FixVerificationList } from "./inbox";

const SEV_TONE = { critical: "danger", major: "warning", minor: "info", nit: "neutral" } as const;
const SEV_EDGE: Record<Finding["severity"], string> = {
  critical: "border-destructive/40",
  major: "border-warning/40",
  minor: "border-border",
  nit: "border-border",
};

function parsePath(path: string): { owner: string; repoName: string; repo: string; prNumber: number } | null {
  const m = /^\/pulls\/([^/]+)\/([^/]+)\/(\d+)$/.exec(path);
  if (!m) return null;
  const owner = decodeURIComponent(m[1]);
  const repoName = decodeURIComponent(m[2]);
  return { owner, repoName, repo: `${owner}/${repoName}`, prNumber: Number(m[3]) };
}

function PatchPreview({ patch }: { patch: string }) {
  return (
    <div className="mt-3 overflow-hidden rounded-lg border border-border bg-surface-subtle">
      <div className="flex items-center justify-between border-b border-border/80 bg-card/60 px-3 py-1.5 text-[11px] text-muted-foreground">
        <span className="inline-flex items-center gap-1.5 font-medium text-foreground/85">
          <FileCode className="size-3.5 text-primary-ink" /> Suggested fix
        </span>
        <CopyButton text={patch} label="Copy fix" size="xs" variant="ghost" />
      </div>
      <pre className="overflow-x-auto py-2 font-mono text-xs leading-relaxed">
        {patch.split("\n").map((line, i) => {
          const isAdd = line.startsWith("+") && !line.startsWith("+++");
          const isDel = line.startsWith("-") && !line.startsWith("---");
          const isHunk = line.startsWith("@@");
          return (
            <div key={i} className={cn("px-3", isAdd && "bg-success/12 text-success", isDel && "bg-destructive/12 text-destructive", isHunk && "bg-info/10 text-info")}>
              {line || " "}
            </div>
          );
        })}
      </pre>
    </div>
  );
}

function effortBadge(wt: Walkthrough | null | undefined): string | null {
  if (!wt) return null;
  const raw = wt.effort_score ?? wt.effort;
  if (raw == null || raw === "") return null;
  const n = typeof raw === "number" ? raw : Number(raw);
  if (!Number.isNaN(n)) return `Effort ${Math.max(1, Math.min(5, Math.round(n)))}/5`;
  return typeof raw === "string" && raw.trim() ? raw.trim() : null;
}

const FINDING_FILTERS = ["open", "resolved", "dismissed", "all"] as const;
type FindingFilter = (typeof FINDING_FILTERS)[number];

export default function PrDetailPage() {
  const { path } = useLocation();
  const api = useApi();
  const { busy, run } = useAction();
  const toast = useToast();
  const parsed = useMemo(() => parsePath(path), [path]);
  const [findingsParam, setFindingsParam] = useSearchParam("findings");
  // The findings tab lives in the URL so a link (or the back button) restores it.
  const findingFilter: FindingFilter = (FINDING_FILTERS as readonly string[]).includes(findingsParam)
    ? (findingsParam as FindingFilter)
    : "open";
  const setFindingFilter = (value: FindingFilter) => setFindingsParam(value === "open" ? "" : value);
  const [dismissTarget, setDismissTarget] = useState<Finding | null>(null);
  const [dismissReason, setDismissReason] = useState("");
  const [fixTarget, setFixTarget] = useState<{ scope: "single" | "all-critical" | "all-major" | "all"; finding?: Finding } | null>(null);
  const [fixPending, setFixPending] = useState(false);
  // Run shown by the pipeline checklist: the one started from this page, else
  // the PR's latest run while it is still working.
  const [startedRunId, setStartedRunId] = useState<string | null>(null);

  const q = useQuery(
    async (): Promise<PrDetailData> => {
      if (!parsed) throw new Error("Invalid pull request path.");
      try {
        return await api.prDetail(parsed.repo, parsed.prNumber);
      } catch (e) {
        // Defensive fallback while the detail endpoint rolls out: compose from the
        // existing readiness + fixes endpoints so the page stays useful.
        const readiness = await api.readiness(parsed.repo, parsed.prNumber).catch(() => null);
        if (!readiness) throw e;
        const fixes = await api.pullFixes(parsed.repo, parsed.prNumber).then((r) => r.items ?? []).catch(() => [] as FixRun[]);
        return { repo: parsed.repo, pr_number: parsed.prNumber, pr: null, readiness, walkthrough: null, latest_design_run: null, fixes, activity: [] };
      }
    },
    [parsed?.repo, parsed?.prNumber],
  );
  const fixesQ = useQuery(
    async () => (parsed ? api.pullFixes(parsed.repo, parsed.prNumber) : { items: [] as FixRun[] }),
    [parsed?.repo, parsed?.prNumber],
  );
  // Helios workflow intelligence with stale-response race protection: switching PRs
  // or triggering overlapping refreshes aborts superseded fetches and discards out-of-order
  // responses so stale PR data can never overwrite the active PR view.
  const workflowGuardRef = useRef<ReturnType<typeof createStaleResponseGuard> | null>(null);
  if (!workflowGuardRef.current) {
    workflowGuardRef.current = createStaleResponseGuard();
  }
  const [workflowData, setWorkflowData] = useState<WorkflowIntelligence | null>(null);
  const [workflowLoading, setWorkflowLoading] = useState(true);
  const parsedKey = parsed ? `${parsed.owner}/${parsed.repoName}#${parsed.prNumber}` : null;

  const reloadWorkflow = useCallback(async () => {
    const guard = workflowGuardRef.current!;
    if (!parsed || !parsedKey) {
      guard.invalidate();
      setWorkflowData(null);
      setWorkflowLoading(false);
      return;
    }
    const { token, signal } = guard.begin(parsedKey);
    setWorkflowLoading(true);
    const next = await api.workflow(parsed.owner, parsed.repoName, parsed.prNumber, { signal });
    if (!guard.isCurrent(token)) return;
    setWorkflowData(next);
    setWorkflowLoading(false);
  }, [api, parsed, parsedKey]);

  useEffect(() => {
    // Immediately clear prior PR's workflow intelligence when navigating between PRs.
    setWorkflowData(null);
    void reloadWorkflow();
    return () => {
      workflowGuardRef.current?.invalidate();
    };
  }, [reloadWorkflow]);

  useReviewSettled(() => {
    void q.reload();
    void fixesQ.reload();
    void reloadWorkflow();
  });
  // Follow the run whose passes the checklist reports: the one started from this
  // page, else the PR's newest run. Declared before the early returns below, so
  // the hook order never depends on whether the detail has loaded yet.
  const latestRun = q.data?.latest_run ?? null;
  const pipelineRun = useLiveRun(api, startedRunId ?? latestRun?.run_id ?? null, latestRun);

  if (!parsed) {
    return (
      <Empty title="Invalid pull request link" icon={<GitPullRequest className="size-5" />} action={<Button onClick={() => navigate("/inbox")}>Back to PR inbox</Button>}>
        Expected /pulls/{"{owner}"}/{"{repo}"}/{"{number}"}.
      </Empty>
    );
  }
  const isStaleDetail = !!q.data && (q.data.repo !== parsed.repo || q.data.pr_number !== parsed.prNumber);
  if ((q.loading && !q.data) || isStaleDetail) return <PageSkeleton cards={3} />;
  if (q.error || !q.data) {
    return (
      <div className="grid gap-4">
        <BackLink />
        <ErrorBox error={q.error ?? "Could not load this pull request."} onRetry={q.reload} />
      </div>
    );
  }

  const detail = q.data;
  const repo = detail.repo || parsed.repo;
  const prNumber = detail.pr_number ?? parsed.prNumber;
  const pr = detail.pr ?? null;
  const readiness = detail.readiness ?? null;
  const report = readiness?.report ?? null;
  const findings = readiness?.findings ?? [];
  const band = report ? (BAND[report.band] ?? BAND.needs_work) : null;
  const openCount = findings.filter((f) => f.state === "open").length;
  const resolvedCount = findings.filter((f) => f.state === "resolved").length;
  const dismissedCount = findings.filter((f) => f.state === "dismissed").length;
  const shownFindings = findings.filter((f) => (findingFilter === "all" ? true : f.state === findingFilter));
  const fixes: FixRun[] = fixesQ.data?.items?.length ? fixesQ.data.items : (detail.fixes ?? []);
  const wt = detail.walkthrough ?? null;
  const walkDiagram = typeof wt?.diagram === "string" && wt.diagram.trim() ? wt.diagram : typeof wt?.sequence_diagram === "string" && wt.sequence_diagram.trim() ? wt.sequence_diagram : null;
  const effort = effortBadge(wt);
  const designRun = detail.latest_design_run ?? null;
  const screenshots = Array.isArray(designRun?.screenshots) ? designRun!.screenshots : [];
  // Specialist passes are reported per review run, so read them from the run the
  // detail endpoint already returns rather than inventing a second fetch.
  const specialists = detail.latest_run?.specialists ?? null;
  // Prefer the run this page started; otherwise follow the PR's newest run so a
  // review kicked off by a webhook still reports its passes live.
  const pipeline = pipelineRun.run?.pipeline ?? null;

  const setState = async (f: Finding, state: "dismissed" | "resolved" | "open", reason?: string) => {
    const ok = await run(f.fingerprint, () => api.setFinding(repo, prNumber, f.fingerprint, state, reason), state === "dismissed" ? "Finding dismissed & taught to repo memory" : `Finding marked ${state}`);
    if (ok) await q.reload();
  };

  const reloadDetail = async () => {
    await Promise.all([q.reload(), fixesQ.reload(), reloadWorkflow()]);
  };

  const startReview = async (forceFull: boolean) => {
    const out = await run(
      forceFull ? "full" : "review",
      () => api.review(repo, prNumber, forceFull),
      forceFull ? "Full re-review queued" : "Review queued",
    );
    if (!out) return;
    if (out.run_id) {
      setStartedRunId(out.run_id);
      trackReviewRun(api, out.run_id, `${repo}#${prNumber}`, toast, () => void reloadDetail(), forceFull);
    }
    void reloadDetail();
  };

  return (
    <div className="grid gap-5">
      <div>
        <BackLink />
        <PageTitle
          title={pr?.title ?? `Pull request #${prNumber}`}
          className="mb-0 border-b-0 pb-0"
          badge={
            <>
              {band && <StatusPill tone={band.tone}>{band.label}</StatusPill>}
              {pr?.draft ? <Badge tone="warning">Draft</Badge> : null}
              {pr?.state ? <Badge>{pr.state}</Badge> : null}
            </>
          }
          meta={
            <>
              <CodeChip>{`${repo}#${prNumber}`}</CodeChip>
              {pr?.author && (
                <span className="inline-flex items-center gap-1 text-xs text-muted-foreground">
                  <User className="size-3.5 opacity-70" /> {pr.author}
                </span>
              )}
              {pr?.head_ref && <CodeChip tone="info">{pr.head_ref}</CodeChip>}
              {pr?.head_ref && pr?.base_ref && <ArrowSquareOut className="size-3.5 text-muted-foreground" aria-hidden="true" />}
              {pr?.base_ref && <CodeChip>{pr.base_ref}</CodeChip>}
              {pr?.head_sha && <CodeChip>{pr.head_sha.slice(0, 8)}</CodeChip>}
              {pr?.updated_at && <span className="font-mono text-[11px] text-muted-foreground">{relTime(pr.updated_at)}</span>}
              {readiness?.activity_stale && <StatusPill tone="warning">Activity updated — recompute recommended</StatusPill>}
            </>
          }
          actions={
            <>
              <Button variant="outline" size="sm" busy={busy === "review"} onClick={() => void startReview(false)}>
                <Sparkle /> Run review
              </Button>
              <Button variant="ghost" size="sm" busy={busy === "full"} onClick={() => void startReview(true)}>
                Full re-review
              </Button>
              {pr?.url && (
                <a href={pr.url} target="_blank" rel="noreferrer" className={buttonClasses("primary", "sm")}>
                  Open on GitHub <ArrowSquareOut />
                </a>
              )}
            </>
          }
        />
      </div>

      {/* Readiness */}
      <Card className="p-5">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="flex min-w-0 items-center gap-4">
            {report ? <ScoreRing score={report.score} size={64} stroke={5} /> : <ScoreRing score={0} size={64} stroke={5} />}
            <div>
              <h2 className="flex items-center gap-2 text-sm font-semibold tracking-tight text-foreground">
                <ShieldCheck className="size-4 text-primary-ink" /> Merge readiness
              </h2>
              <p className="mt-1 text-xs text-muted-foreground">{report ? `${band?.label ?? report.band} · computed ${relTime(report.computed_at ?? null)}` : "No readiness report yet — run a review."}</p>
              <div className="mt-2">
                <Button size="xs" variant="outline" busy={busy === "recompute"} onClick={async () => (await run("recompute", () => api.recompute(repo, prNumber), "Readiness updated")) && void reloadDetail()}>
                  <ArrowsClockwise /> Recompute
                </Button>
              </div>
            </div>
          </div>
        </div>

        {report?.items.length ? (
          <ul className="mt-4 grid gap-2.5 text-sm md:grid-cols-2">
            {report.items.map((it) => (
              <li key={it.code + it.text} className={cn("flex items-start gap-2.5", it.done && "text-muted-foreground line-through")}>
                {it.done ? <CheckCircle className="mt-0.5 size-4 shrink-0 text-success" /> : <Warning className={cn("mt-0.5 size-4 shrink-0", it.kind === "blocker" ? "text-destructive" : it.kind === "should_fix" ? "text-warning" : "text-muted-foreground")} />}
                <span className="min-w-0 flex-1 text-xs leading-relaxed">
                  <Badge tone={it.kind === "blocker" ? "danger" : it.kind === "should_fix" ? "warning" : "neutral"} className="mr-1.5">
                    {it.kind.replace("_", " ")}
                  </Badge>
                  {it.url ? <a href={it.url} target="_blank" rel="noreferrer" className="text-foreground hover:text-primary-ink hover:underline">{it.text}</a> : <span className="text-foreground">{it.text}</span>}
                </span>
              </li>
            ))}
          </ul>
        ) : (
          report && (
            <div className="mt-4 flex items-center gap-2 rounded-lg border border-success/25 bg-success/[0.06] px-3 py-2.5 text-xs font-medium text-success">
              <CheckCircle className="size-4 shrink-0" /> All pre-merge checks passed — no blockers detected.
            </div>
          )
        )}

        {!!readiness?.pre_merge_checks?.length && (
          <div className="mt-4">
            <h3 className="mb-2 text-sm font-semibold text-foreground">Custom pre-merge checks</h3>
            <ul className="grid gap-2 text-xs md:grid-cols-2">
              {readiness.pre_merge_checks.map((c) => (
                <li key={c.name} className="flex items-start justify-between gap-2.5 rounded-lg border border-border/70 bg-surface-subtle/65 px-3 py-2">
                  <div className="min-w-0"><p className="font-medium text-foreground">{c.name}</p>{c.detail && <p className="mt-0.5 text-muted-foreground">{c.detail}</p>}</div>
                  <StatusPill tone={c.passed ? "success" : c.mode === "error" ? "danger" : "warning"}>{c.passed ? "pass" : c.mode}</StatusPill>
                </li>
              ))}
            </ul>
          </div>
        )}

        {!!readiness?.linked_issues?.length && (
          <div className="mt-4">
            <h3 className="mb-2 flex items-center gap-1.5 text-sm font-semibold text-foreground"><LinkSimple className="size-4 text-info" /> Linked issues</h3>
            <ul className="grid gap-2 text-xs md:grid-cols-2">
              {readiness.linked_issues.map((iss) => (
                <li key={iss.number} className="flex items-start justify-between gap-2.5 rounded-lg border border-border/70 bg-surface-subtle/65 px-3 py-2">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <CodeChip tone="info">#{iss.number}</CodeChip>
                      {iss.url ? <a href={iss.url} target="_blank" rel="noreferrer" className="font-medium text-foreground hover:text-primary-ink hover:underline">{iss.title}</a> : <span className="font-medium text-foreground">{iss.title}</span>}
                    </div>
                    {iss.evidence && <p className="mt-1 text-muted-foreground">{iss.evidence}</p>}
                  </div>
                  <StatusPill tone={iss.addressed === "yes" ? "success" : iss.addressed === "partial" ? "warning" : "danger"}>{iss.addressed}</StatusPill>
                </li>
              ))}
            </ul>
          </div>
        )}
      </Card>

      {/* Which review passes ran, and which are still running */}
      <PipelineStages pipeline={pipeline} live={pipelineRun.live} title="Review pipeline" />

      {/* Workflow intelligence */}
      <PrIntelligence
        data={workflowData}
        loading={workflowLoading}
        specialists={specialists}
        owner={parsed.owner}
        repo={parsed.repoName}
        prNumber={parsed.prNumber}
        baseBranch={pr?.base_ref}
        liveHeadSha={pr?.head_sha}
        onActionComplete={reloadDetail}
      />

      {/* Visual Changes & Automated UI Verification */}
      <VisualChangesPanel
        repo={repo}
        prNumber={prNumber}
        liveHeadSha={pr?.head_sha ?? null}
        headFreshnessUnknown={!pr?.head_sha}
        onActionComplete={reloadDetail}
      />

      {/* Walkthrough */}
      <Card className="p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold tracking-tight text-foreground">Walkthrough</h2>
          <div className="flex flex-wrap items-center gap-1.5">
            {effort && <Badge tone="info">{effort}</Badge>}
            {wt?.scope && <Badge>{wt.scope}</Badge>}
            {wt?.reviewed_sha && <CodeChip>{String(wt.reviewed_sha).slice(0, 8)}</CodeChip>}
            {wt?.generated_at && <span className="font-mono text-[11px] text-muted-foreground">{relTime(wt.generated_at)}</span>}
          </div>
        </div>
        {wt?.summary ? (
          <div className="mt-3 grid gap-3 text-sm leading-relaxed text-foreground/90">
            {String(wt.summary).split(/\n{2,}/).map((para, i) => (
              <p key={i} className="whitespace-pre-wrap">{para}</p>
            ))}
          </div>
        ) : (
          <Empty title="No walkthrough yet — run a review" icon={<Sparkle className="size-5" />} action={<Button busy={busy === "review"} onClick={() => void startReview(false)}><Sparkle /> Run review</Button>}>
            The walkthrough summary, effort estimate and per-file changes will appear here after the review finishes.
          </Empty>
        )}
        {!!wt?.highlights?.length && (
          <ul className="mt-4 list-disc space-y-1.5 pl-5 text-sm text-foreground/90">
            {wt.highlights.filter((h): h is string => typeof h === "string" && !!h.trim()).map((h, i) => <li key={i}>{h}</li>)}
          </ul>
        )}
        {!!wt?.file_table?.length && (
          <div className="mt-4 overflow-x-auto rounded-lg border border-border/80">
            <table className="w-full text-left text-xs">
              <thead><tr className="border-b border-border/80 bg-surface-subtle/70 text-muted-foreground"><th className="px-3 py-2 font-medium">File</th><th className="px-3 py-2 font-medium">Changes</th><th className="px-3 py-2 font-medium">Summary</th></tr></thead>
              <tbody>
                {wt.file_table.map((row, i) => {
                  const p = String(row.path ?? row.file ?? "");
                  const desc = String(row.description ?? row.change_summary ?? row.summary ?? "");
                  const adds = typeof row.additions === "number" ? row.additions : null;
                  const dels = typeof row.deletions === "number" ? row.deletions : null;
                  const ch = typeof row.changes === "number" ? row.changes : null;
                  return (
                    <tr key={`${p}-${i}`} className="border-b border-border/60 last:border-0">
                      <td className="px-3 py-2 font-mono text-foreground">{p || "—"}</td>
                      <td className="px-3 py-2 tabular-nums whitespace-nowrap">
                        {adds != null || dels != null ? <><span className="text-success">+{adds ?? 0}</span> <span className="text-destructive">-{dels ?? 0}</span></> : ch != null ? `${ch} lines` : "—"}
                      </td>
                      <td className="px-3 py-2 text-muted-foreground">{desc || "—"}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        {walkDiagram && (
          <details className="mt-4 rounded-lg border border-border/80 bg-surface-subtle/60">
            <summary className="cursor-pointer px-3 py-2 text-xs font-medium text-foreground">Sequence diagram (Mermaid source)</summary>
            <pre className="overflow-x-auto px-3 pb-3 font-mono text-xs leading-relaxed text-foreground/85">{walkDiagram}</pre>
          </details>
        )}
      </Card>

      <div className="grid gap-5 lg:grid-cols-[minmax(0,1.4fr)_minmax(0,0.95fr)]">
        {/* Findings */}
        <div className="grid h-fit gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold tracking-tight text-foreground">Review findings</h2>
            <div className="flex flex-wrap items-center gap-2">
              {openCount > 0 && (
                <Button size="xs" variant="primary" onClick={() => setFixTarget({ scope: findings.some((f) => f.state === "open" && f.severity === "critical") ? "all-critical" : "all" })}>
                  <Wrench /> {findings.some((f) => f.state === "open" && f.severity === "critical") ? "AI Fix critical" : "AI Fix PR"}
                </Button>
              )}
              <Tabs value={findingFilter} onChange={setFindingFilter} items={[
                { value: "open", label: "Open", count: openCount },
                { value: "resolved", label: "Resolved", count: resolvedCount },
                { value: "dismissed", label: "Dismissed", count: dismissedCount },
                { value: "all", label: "All", count: findings.length },
              ]} />
            </div>
          </div>
          <ul className="space-y-3">
            {shownFindings.map((f) => {
              const location = `${f.file}:${f.start_line}${f.end_line > f.start_line ? `-${f.end_line}` : ""}`;
              return (
                <li key={f.fingerprint} className={cn("surface-panel rounded-xl border bg-card p-4 text-sm", SEV_EDGE[f.severity] ?? SEV_EDGE.minor)}>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Badge tone={SEV_TONE[f.severity]}>{f.severity}</Badge><Badge>{f.category}</Badge>
                    {f.source === "tool" && <Badge tone="info"><Wrench className="size-3" /> static scanner</Badge>}
                    {typeof f.confidence === "number" && <span className="font-mono text-[11px] tabular-nums text-muted-foreground">{Math.round(f.confidence * 100)}% conf</span>}
                    {f.state !== "open" && <Badge tone={f.state === "resolved" ? "success" : "neutral"}>{f.state}</Badge>}
                  </div>
                  <p className="mt-2 font-medium text-foreground">{f.title}</p>
                  <div className="mt-1.5">
                    {f.url ? (
                      <a href={f.url} target="_blank" rel="noreferrer" className="inline-flex max-w-full items-center gap-1.5 rounded-md border border-border/80 bg-surface-subtle px-2 py-0.5 font-mono text-xs text-muted-foreground hover:border-primary/40 hover:text-foreground"><span className="truncate">{location}</span><ArrowSquareOut className="size-3 shrink-0" /></a>
                    ) : <CodeChip copyText={location}>{location}</CodeChip>}
                  </div>
                  {f.body && <p className="mt-2.5 text-xs leading-relaxed whitespace-pre-wrap text-foreground/85">{f.body}</p>}
                  {f.suggestion_patch && <PatchPreview patch={f.suggestion_patch} />}
                  {!!f.learning_ids?.length && (
                    <div className="mt-2.5 flex flex-wrap gap-1.5">{f.learning_ids.map((lid) => <Badge key={lid} tone="info" className="font-mono">learning #{lid}</Badge>)}</div>
                  )}
                  <div className="mt-3.5 flex flex-wrap items-center gap-1.5 border-t border-border/70 pt-2.5">
                    {f.state === "open" ? (
                      <>
                        <Button size="xs" variant="primary" onClick={() => setFixTarget({ scope: "single", finding: f })}><Wrench /> AI Fix</Button>
                        <Button size="xs" variant="outline" busy={busy === f.fingerprint} onClick={() => void setState(f, "resolved")}>Mark resolved</Button>
                        <Button size="xs" variant="ghost" disabled={busy === f.fingerprint} onClick={() => { setDismissTarget(f); setDismissReason(""); }}>Dismiss & teach agent</Button>
                      </>
                    ) : (
                      <Button size="xs" variant="ghost" busy={busy === f.fingerprint} onClick={() => void setState(f, "open")}>Reopen</Button>
                    )}
                  </div>
                </li>
              );
            })}
            {!shownFindings.length && (
              <li className="rounded-xl border border-dashed border-border bg-card/60 px-4 py-8 text-center text-xs text-muted-foreground">No {findingFilter === "all" ? "" : findingFilter} findings for this pull request.</li>
            )}
          </ul>
        </div>

        <div className="grid h-fit gap-4">
          {/* Fixes */}
          {fixes.length > 0 && (
            <Card className="p-4">
              <h3 className="mb-2.5 flex items-center gap-1.5 text-sm font-semibold text-foreground"><Wrench className="size-4 text-primary-ink" /> AI coding agent fixes</h3>
              <ul className="space-y-2 text-xs">
                {fixes.slice(0, 8).map((fx) => (
                  <li key={fx.id} className="grid gap-1.5 rounded-lg border border-border/70 bg-surface-subtle/65 px-3 py-2">
                    <div className="flex flex-wrap items-center justify-between gap-1.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <StatusPill tone={fx.status === "completed" ? "success" : fx.status === "preview" ? "info" : fx.status === "failed" ? "danger" : "neutral"}>{fx.status}</StatusPill>
                        <Badge>{fx.mode}</Badge>
                        {fx.commit_sha && <CodeChip>{fx.commit_sha.slice(0, 8)}</CodeChip>}
                      </div>
                      <span className="font-mono text-[11px] text-muted-foreground">{relTime(fx.created_at)}</span>
                    </div>
                    {fx.summary && <p className="leading-relaxed text-foreground/90">{fx.summary}</p>}
                    {fx.error && <p className="text-destructive">{fx.error}</p>}
                    <FixVerificationList verification={fx.verification} iterations={fx.iterations} />
                    <div className="flex flex-wrap items-center gap-1.5">
                      {(fx.files_changed ?? []).map((file) => <CodeChip key={file} className="text-[10px]">{file}</CodeChip>)}
                      {fx.pr_url && <a href={fx.pr_url} target="_blank" rel="noreferrer" className="ml-auto inline-flex items-center gap-1 font-medium text-primary-ink hover:underline">Stacked PR #{fx.pr_number_created ?? ""} <ArrowSquareOut className="size-3" /></a>}
                    </div>
                    {fx.diff && <details><summary className="cursor-pointer text-muted-foreground">Diff</summary><PatchPreview patch={fx.diff} /></details>}
                  </li>
                ))}
              </ul>
            </Card>
          )}

          {/* Design gallery */}
          {screenshots.length > 0 && (
            <Card className="p-4">
              <h3 className="mb-2 text-sm font-semibold text-foreground">Design review screenshots</h3>
              {designRun?.design_review?.summary && <p className="mb-1 text-xs leading-relaxed text-muted-foreground">{designRun.design_review.summary}{designRun.design_review.verdict ? ` — ${designRun.design_review.verdict}` : ""}</p>}
              {designRun?.design_comment_url && <a href={designRun.design_comment_url} target="_blank" rel="noreferrer" className="mb-3 inline-flex items-center gap-1 text-xs font-medium text-primary-ink hover:underline">Design comment <ArrowSquareOut className="size-3" /></a>}
              <div className="grid grid-cols-2 gap-2">
                {screenshots.map((s, i) => {
                  const src = (s as { image_url?: string; url?: string }).image_url ?? (s as { url?: string }).url ?? "";
                  if (!src) return null;
                  return (
                    <figure key={i} className="overflow-hidden rounded-lg border border-border/80 bg-surface-subtle">
                      <img src={src} alt={s.name ?? `Screenshot ${i + 1}`} className="aspect-[4/3] w-full object-cover" loading="lazy" />
                      <figcaption className="px-2 py-1.5 font-mono text-[10px] leading-relaxed break-all text-muted-foreground">
                        {[s.route, s.viewport, s.theme].filter(Boolean).join(" · ") || s.name}
                      </figcaption>
                    </figure>
                  );
                })}
              </div>
              {designRun?.design_coverage && (
                <p className="mt-2 font-mono text-[11px] text-muted-foreground">
                  captured {designRun.design_coverage.captured}/{designRun.design_coverage.planned} · attached {designRun.design_coverage.attached}
                </p>
              )}
            </Card>
          )}
        </div>
      </div>

      <Dialog open={!!dismissTarget} onClose={() => setDismissTarget(null)} title="Dismiss finding & teach repo memory" description={dismissTarget ? `${dismissTarget.file}:${dismissTarget.start_line} — ${dismissTarget.title}` : undefined}>
        <form className="grid gap-3.5" onSubmit={async (e) => { e.preventDefault(); if (!dismissTarget) return; const t = dismissTarget; setDismissTarget(null); await setState(t, "dismissed", dismissReason.trim() || undefined); }}>
          <Field label="Why should the agent ignore this?" hint="Saved as a suppression pattern in this repository's memory.">
            <Textarea value={dismissReason} onChange={(e) => setDismissReason(e.target.value)} placeholder="e.g. Intentional pattern in this codebase." autoFocus />
          </Field>
          <div className="flex justify-end gap-2 border-t border-border/70 pt-3">
            <Button type="button" variant="outline" onClick={() => setDismissTarget(null)}>Cancel</Button>
            <Button type="submit" busy={dismissTarget ? busy === dismissTarget.fingerprint : false}>Dismiss & teach</Button>
          </div>
        </form>
      </Dialog>

      {fixTarget && (
        <AiFixDialog
          repo={repo}
          prNumber={prNumber}
          scope={fixTarget.scope}
          finding={fixTarget.finding}
          pending={fixPending}
          onPendingChange={setFixPending}
          onClose={() => setFixTarget(null)}
          onResult={async () => {
            // Every fix attempt is persisted (preview/failed/no-change too):
            // refresh both the detail payload and the fix history.
            await reloadDetail();
          }}
        />
      )}
    </div>
  );
}

function BackLink() {
  return (
    <button type="button" onClick={() => navigate("/inbox")} className="mb-3 inline-flex cursor-pointer items-center gap-1.5 text-xs font-medium text-muted-foreground transition-colors hover:text-foreground">
      <ArrowLeft className="size-3.5" /> Back to PR inbox
    </button>
  );
}
