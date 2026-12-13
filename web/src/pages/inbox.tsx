import {
  ArrowSquareOut,
  ArrowsClockwise,
  CaretDown,
  CaretRight,
  CheckCircle,
  FileCode,
  GitPullRequest,
  LinkSimple,
  MagnifyingGlass,
  ShieldCheck,
  Sparkle,
  User,
  Warning,
  Wrench,
  X,
} from "@phosphor-icons/react";
import { useMemo, useRef, useState } from "react";
import { PageTitle } from "@/components/page";
import { ReviewPrDialog } from "@/components/review-pr-dialog";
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
  PageSkeleton,
  ScoreRing,
  Select,
  Spinner,
  StatusPill,
  Tabs,
  Textarea,
  cn,
  relTime,
  useAction,
  useToast,
} from "@/components/ui";
import { useApi, useQuery, type Band, type Finding, type FixRun, type FixVerification, type InboxPR } from "@/lib/api";
import { useReviewSettled } from "@/lib/review-tracker";
import { navigate, useSearchParam } from "@/lib/router";

export const BAND: Record<Band, { label: string; tone: "success" | "info" | "warning" | "danger" }> = {
  ready: { label: "Ready", tone: "success" },
  ready_with_nits: { label: "Ready with nits", tone: "info" },
  needs_work: { label: "Needs work", tone: "warning" },
  blocked: { label: "Blocked", tone: "danger" },
};

const VERDICT_LABEL: Record<string, { label: string; tone: "success" | "warning" | "danger" | "neutral" }> = {
  fixed: { label: "Verified fixed", tone: "success" },
  partial: { label: "Partially fixed", tone: "warning" },
  not_fixed: { label: "Not fixed", tone: "danger" },
  unverified: { label: "Not verified", tone: "neutral" },
};

/**
 * Independent-verifier evidence for an AI fix run. Renders nothing for runs
 * recorded before verification existed, so old history never looks verified.
 */
export function FixVerificationList({
  verification,
  iterations,
}: {
  verification?: FixVerification[];
  iterations?: number;
}) {
  if (!verification?.length) return null;
  return (
    <div className="grid gap-1.5 rounded-lg border border-border/80 bg-background/60 p-2.5">
      <p className="flex flex-wrap items-center gap-1.5 font-medium text-foreground">
        Independent verification
        {typeof iterations === "number" && iterations > 1 && (
          <Badge className="tabular-nums">{iterations} attempts</Badge>
        )}
      </p>
      <ul className="grid gap-1.5">
        {verification.map((entry, i) => {
          const meta = VERDICT_LABEL[String(entry.verdict ?? "unverified")] ?? VERDICT_LABEL.unverified;
          return (
            <li key={`${entry.file ?? "file"}-${i}`} className="grid gap-1">
              <div className="flex flex-wrap items-center gap-1.5">
                <StatusPill tone={meta.tone}>{meta.label}</StatusPill>
                <CodeChip>{entry.file ?? "unknown file"}</CodeChip>
                {typeof entry.confidence === "number" && entry.confidence > 0 && (
                  <span className="font-mono text-[11px] text-muted-foreground tabular-nums">
                    {Math.round(entry.confidence * 100)}% confidence
                  </span>
                )}
              </div>
              {!!entry.objections?.length && (
                <ul className="list-disc space-y-0.5 pl-5 text-muted-foreground">
                  {entry.objections.map((objection, j) => (
                    <li key={j}>{objection}</li>
                  ))}
                </ul>
              )}
              {!entry.available && entry.reason && <p className="text-muted-foreground">{entry.reason}</p>}
            </li>
          );
        })}
      </ul>
      <p className="text-[11px] leading-relaxed text-muted-foreground">
        Findings stay open until a later review confirms the fix, even when the verifier reports “fixed”.
      </p>
    </div>
  );
}

/** Row wash for a PR that needs a human: a tint, not a side bar. */
const BAND_WASH: Record<Band, string> = {
  ready: "",
  ready_with_nits: "",
  needs_work: "",
  blocked: "bg-destructive/[0.045]",
};

const SEV_TONE = { critical: "danger", major: "warning", minor: "info", nit: "neutral" } as const;

const SEV_EDGE: Record<Finding["severity"], string> = {
  critical: "border-destructive/40",
  major: "border-warning/40",
  minor: "border-border",
  nit: "border-border",
};

const DISMISS_PRESETS = [
  "Intentional pattern in this codebase",
  "False positive — handled safely elsewhere",
  "Not applicable to this module",
  "Acceptable trade-off for this change",
];

function PatchPreview({ patch }: { patch: string }) {
  const lines = patch.split("\n");
  return (
    <div className="mt-3 overflow-hidden rounded-lg border border-border bg-surface-subtle">
      <div className="flex items-center justify-between border-b border-border/80 bg-card/60 px-3 py-1.5 text-[11px] text-muted-foreground">
        <span className="inline-flex items-center gap-1.5 font-medium text-foreground/85">
          <FileCode className="size-3.5 text-primary-ink" />
          Suggested fix
        </span>
        <CopyButton text={patch} label="Copy fix" size="xs" variant="ghost" />
      </div>
      <pre className="overflow-x-auto py-2 font-mono text-xs leading-relaxed">
        {lines.map((line, i) => {
          const isAdd = line.startsWith("+") && !line.startsWith("+++");
          const isDel = line.startsWith("-") && !line.startsWith("---");
          const isHunk = line.startsWith("@@");
          return (
            <div
              key={i}
              className={cn(
                "px-3",
                isAdd && "bg-success/12 text-success",
                isDel && "bg-destructive/12 text-destructive",
                isHunk && "bg-info/10 text-info",
              )}
            >
              {line || " "}
            </div>
          );
        })}
      </pre>
    </div>
  );
}

export default function InboxPage() {
  const api = useApi();
  const [repo, setRepo] = useSearchParam("repo");
  const [bandParam, setBandParam] = useSearchParam("band");
  const [search, setSearch] = useSearchParam("q");
  const [state, setState] = useState("open");
  // Band and search live in the URL so filtered views can be linked and survive
  // the back button; an unknown band falls back to "all".
  const bandFilter: "all" | Band = (
    ["blocked", "needs_work", "ready_with_nits", "ready"] as readonly string[]
  ).includes(bandParam)
    ? (bandParam as Band)
    : "all";
  const setBandFilter = (value: "all" | Band) => setBandParam(value === "all" ? "" : value);
  const [open, setOpen] = useState<string | null>(null);
  const [reviewOpen, setReviewOpen] = useState(false);

  const q = useQuery(() => api.inbox(repo || undefined, state), [repo, state]);
  const agentsQ = useQuery(() => api.agents());

  // A review started elsewhere (e.g. Overview) settles after navigation; refetch so it shows up here.
  useReviewSettled(q.reload);

  const knownRepos = useMemo(() => {
    const s = new Set<string>();
    for (const a of agentsQ.data ?? []) a.target_repos.forEach((r) => s.add(r));
    for (const pr of q.data?.items ?? []) s.add(pr.repo);
    if (repo) s.add(repo);
    return [...s].sort();
  }, [agentsQ.data, q.data, repo]);

  const items = q.data?.items ?? [];
  const bandCounts = useMemo(() => {
    const c = { all: items.length, blocked: 0, needs_work: 0, ready_with_nits: 0, ready: 0 };
    for (const pr of items) {
      if (pr.band in c) c[pr.band]++;
    }
    return c;
  }, [items]);

  const visible = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return items.filter((pr) => {
      if (bandFilter !== "all" && pr.band !== bandFilter) return false;
      if (!needle) return true;
      return (
        pr.title.toLowerCase().includes(needle) ||
        pr.repo.toLowerCase().includes(needle) ||
        pr.author.toLowerCase().includes(needle) ||
        `#${pr.pr_number}`.includes(needle)
      );
    });
  }, [items, bandFilter, search]);

  const hasFilters = bandFilter !== "all" || search.trim().length > 0 || repo.length > 0;

  if (q.loading && !q.data) return <PageSkeleton cards={2} />;

  return (
    <div className="grid gap-5">
      <PageTitle
        title="PR inbox"
        badge={
          <Badge tone={bandCounts.blocked > 0 ? "danger" : "neutral"} className="tabular-nums">
            {items.length} PR{items.length === 1 ? "" : "s"}
          </Badge>
        }
        description="Triage merge readiness, inspect pre-merge checks, and resolve or dismiss inline review findings."
        className="mb-0"
        actions={
          <>
            <Button variant="outline" onClick={q.reload} busy={q.loading}>
              <ArrowsClockwise /> Refresh
            </Button>
          </>
        }
      />

      <div className="grid gap-3">
        <FilterBar
          actions={
            <div className="flex flex-wrap items-center gap-2">
              <Select value={repo} onChange={(e) => setRepo(e.target.value)} aria-label="Repository filter" className="min-w-48">
                <option value="">All repositories</option>
                {knownRepos.map((r) => (
                  <option key={r} value={r}>
                    {r}
                  </option>
                ))}
              </Select>
              <Select value={state} onChange={(e) => setState(e.target.value)} aria-label="PR state">
                <option value="open">Open PRs</option>
                <option value="closed">Closed / Merged</option>
                <option value="all">All states</option>
              </Select>
              {hasFilters && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => {
                    setBandFilter("all");
                    setSearch("");
                    setRepo("");
                  }}
                >
                  <X /> Clear
                </Button>
              )}
            </div>
          }
        >
          <div className="relative min-w-56 flex-1">
            <MagnifyingGlass className="pointer-events-none absolute top-2.5 left-3 size-4 text-muted-foreground" />
            <Input
              placeholder="Search by PR title, #number, repo, or author…"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              className="pl-9"
            />
          </div>
        </FilterBar>

        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <Tabs
            value={bandFilter}
            onChange={setBandFilter}
            items={[
              { value: "all", label: "All", count: bandCounts.all },
              { value: "blocked", label: "Blocked", count: bandCounts.blocked },
              { value: "needs_work", label: "Needs work", count: bandCounts.needs_work },
              { value: "ready_with_nits", label: "Ready w/ nits", count: bandCounts.ready_with_nits },
              { value: "ready", label: "Ready", count: bandCounts.ready },
            ]}
          />
          <span className="font-mono text-xs tabular-nums text-muted-foreground">
            Showing {visible.length} of {items.length} PR{items.length === 1 ? "" : "s"}
          </span>
        </div>
      </div>

      <Card className="overflow-hidden">
        {q.error ? (
          <div className="p-4">
            <ErrorBox error={q.error} onRetry={q.reload} />
          </div>
        ) : !visible.length ? (
          <Empty
            title={items.length ? "No pull requests match your filters" : "No pull requests in the inbox yet"}
            icon={<GitPullRequest className="size-5" />}
            action={
              items.length ? (
                <Button
                  variant="outline"
                  onClick={() => {
                    setBandFilter("all");
                    setSearch("");
                    setRepo("");
                  }}
                >
                  Clear filters
                </Button>
              ) : (
                <Button onClick={() => setReviewOpen(true)}>
                  <Sparkle /> Review an open PR now
                </Button>
              )
            }
          >
            {items.length
              ? "Switch the readiness band, pick another repository, or clear the search query."
              : "Pull requests arrive automatically from GitHub webhooks, or start an on-demand review for any open PR."}
          </Empty>
        ) : (
          <ul className="divide-y divide-border/80">
            {visible.map((pr) => {
              const key = `${pr.repo}#${pr.pr_number}`;
              return <PrRow key={key} pr={pr} open={open === key} onToggle={() => setOpen(open === key ? null : key)} onChanged={q.reload} />;
            })}
          </ul>
        )}
      </Card>

      <ReviewPrDialog
        open={reviewOpen}
        onClose={() => setReviewOpen(false)}
        repos={knownRepos}
        defaultRepo={repo || undefined}
        onDone={(r, n) => setOpen(`${r}#${n}`)}
      />
    </div>
  );
}

function PrRow({ pr, open, onToggle, onChanged }: { pr: InboxPR; open: boolean; onToggle: () => void; onChanged: () => void }) {
  const api = useApi();
  const { busy, run } = useAction();
  const band = BAND[pr.band] ?? BAND.needs_work;
  const wash = BAND_WASH[pr.band] ?? "";
  const counts = pr.findings_counts;

  return (
    <li className={cn("transition-colors", wash)}>
      <div
        className={cn(
          "flex flex-wrap items-center gap-3 px-4 py-3.5 transition-colors",
          open ? "bg-surface-subtle/60" : "hover:bg-surface-subtle/40",
        )}
      >
        <button onClick={onToggle} className="flex min-w-0 flex-1 cursor-pointer items-center gap-3.5 text-left" aria-expanded={open}>
          <span className="flex size-5 shrink-0 items-center justify-center rounded-md text-muted-foreground">
            {open ? <CaretDown className="size-4" /> : <CaretRight className="size-4" />}
          </span>
          <ScoreRing score={pr.score} size={42} stroke={3.5} />
          <span className="min-w-0 flex-1">
            <span className="block truncate text-sm font-medium text-foreground">{pr.title || `PR #${pr.pr_number}`}</span>
            <span className="mt-1 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
              <CodeChip>{`${pr.repo}#${pr.pr_number}`}</CodeChip>
              <span className="inline-flex items-center gap-1">
                <User className="size-3 opacity-70" />
                {pr.author || "unknown"}
              </span>
              <span className="font-mono text-[11px] tabular-nums">{relTime(pr.updated_at)}</span>
            </span>
          </span>
        </button>

        <div className="flex flex-wrap items-center gap-1.5">
          <StatusPill tone={band.tone}>{band.label}</StatusPill>
          {counts.critical > 0 && (
            <Badge tone="danger" className="tabular-nums">
              {counts.critical} critical
            </Badge>
          )}
          {counts.major > 0 && (
            <Badge tone="warning" className="tabular-nums">
              {counts.major} major
            </Badge>
          )}
          {counts.minor + counts.nit > 0 && (
            <Badge className="tabular-nums">{counts.minor + counts.nit} minor</Badge>
          )}
        </div>

        <div className="flex items-center gap-1">
          <Button
            size="sm"
            variant="outline"
            busy={busy === "review"}
            onClick={async () => (await run("review", () => api.review(pr.repo, pr.pr_number, false), "Review queued")) && onChanged()}
          >
            <Sparkle /> Review
          </Button>
          <Button
            size="sm"
            variant="ghost"
            title="Open PR detail"
            onClick={(e) => {
              e.stopPropagation();
              const [owner, name] = pr.repo.split("/");
              if (owner && name) navigate(`/pulls/${encodeURIComponent(owner)}/${encodeURIComponent(name)}/${pr.pr_number}`);
            }}
          >
            <GitPullRequest /> Detail
          </Button>
          <Button
            size="sm"
            variant="ghost"
            title="Recompute readiness score"
            aria-label="Recompute readiness"
            busy={busy === "recompute"}
            onClick={async () => (await run("recompute", () => api.recompute(pr.repo, pr.pr_number), "Readiness updated")) && onChanged()}
          >
            <ArrowsClockwise />
          </Button>
          <a href={pr.url} target="_blank" rel="noreferrer" aria-label="Open on GitHub">
            <Button size="sm" variant="ghost">
              <ArrowSquareOut />
            </Button>
          </a>
        </div>
      </div>
      {open && <PrDetail pr={pr} onChanged={onChanged} />}
    </li>
  );
}

function PrDetail({ pr, onChanged }: { pr: InboxPR; onChanged: () => void }) {
  const api = useApi();
  const { busy, run } = useAction();
  const q = useQuery(() => api.readiness(pr.repo, pr.pr_number), [pr.repo, pr.pr_number, pr.score]);
  useReviewSettled(q.reload);
  const fixesQ = useQuery(() => api.pullFixes(pr.repo, pr.pr_number), [pr.repo, pr.pr_number]);
  const [findingFilter, setFindingFilter] = useState<"open" | "resolved" | "dismissed" | "all">("open");
  const [dismissTarget, setDismissTarget] = useState<Finding | null>(null);
  const [dismissReason, setDismissReason] = useState("");
  const [fixTarget, setFixTarget] = useState<{
    scope: "single" | "all-critical" | "all-major" | "all";
    finding?: Finding;
  } | null>(null);
  // Kept at the PR level so closing/reopening the dialog cannot start a second
  // fix while the first request is still in flight.
  const [fixPending, setFixPending] = useState(false);

  const setState = async (f: Finding, state: "dismissed" | "resolved" | "open", reason?: string) => {
    const ok = await run(
      f.fingerprint,
      () => api.setFinding(pr.repo, pr.pr_number, f.fingerprint, state, reason),
      state === "dismissed" ? "Finding dismissed & taught to repo memory" : `Finding marked ${state}`,
    );
    if (ok) {
      await q.reload();
      onChanged();
    }
  };

  if (q.loading && !q.data) return <Spinner label="Loading readiness & findings…" />;
  if (q.error) {
    return (
      <div className="border-t border-border/80 bg-surface-subtle/50 p-4">
        <ErrorBox error={q.error} onRetry={q.reload} />
      </div>
    );
  }

  const { report, findings, pre_merge_checks = [], linked_issues = [], activity_stale } = q.data!;
  const openCount = findings.filter((f) => f.state === "open").length;
  const resolvedCount = findings.filter((f) => f.state === "resolved").length;
  const dismissedCount = findings.filter((f) => f.state === "dismissed").length;
  const shownFindings = findings.filter((f) => (findingFilter === "all" ? true : f.state === findingFilter));

  return (
    <div className="grid gap-5 border-t border-border/80 bg-surface-subtle/55 px-5 py-4">
      <div className="flex flex-wrap items-center justify-between gap-2.5 border-b border-border/70 pb-3 text-xs text-muted-foreground">
        <div className="flex flex-wrap items-center gap-2">
          <span>Merge gate</span>
          <CodeChip>{pr.merge_gate}</CodeChip>
          <span className="tabular-nums text-muted-foreground">threshold ≥{pr.score_threshold}</span>
          {activity_stale && <StatusPill tone="warning">Activity updated — recompute recommended</StatusPill>}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {openCount > 0 && (
            <Button
              size="xs"
              variant="primary"
              onClick={() =>
                setFixTarget({
                  scope: findings.some((f) => f.state === "open" && f.severity === "critical") ? "all-critical" : "all",
                })
              }
            >
              <Wrench /> {findings.some((f) => f.state === "open" && f.severity === "critical") ? "AI Fix critical" : "AI Fix PR"}
            </Button>
          )}
          <Button
            size="xs"
            variant="outline"
            busy={busy === "full"}
            onClick={async () => {
              const ok = await run("full", () => api.review(pr.repo, pr.pr_number, true), "Full re-review queued");
              if (ok) {
                await q.reload();
                onChanged();
              }
            }}
          >
            <Sparkle /> Full re-review
          </Button>
        </div>
      </div>

      <div className="grid gap-5 lg:grid-cols-[minmax(0,0.95fr)_minmax(0,1.4fr)]">
        <div className="grid h-fit gap-4">
          <div className="surface-panel rounded-xl border border-border bg-card p-4">
            <h3 className="mb-3 flex items-center gap-2 text-sm font-semibold tracking-tight text-foreground">
              <ShieldCheck className="size-4 text-primary-ink" /> Before you merge
            </h3>
            {report?.items.length ? (
              <ul className="space-y-2.5 text-sm">
                {report.items.map((it) => (
                  <li key={it.code + it.text} className={cn("flex items-start gap-2.5", it.done && "text-muted-foreground line-through")}>
                    {it.done ? (
                      <CheckCircle className="mt-0.5 size-4 shrink-0 text-success" />
                    ) : (
                      <Warning
                        className={cn(
                          "mt-0.5 size-4 shrink-0",
                          it.kind === "blocker" ? "text-destructive" : it.kind === "should_fix" ? "text-warning" : "text-muted-foreground",
                        )}
                      />
                    )}
                    <span className="min-w-0 flex-1 text-xs leading-relaxed">
                      <Badge
                        tone={it.kind === "blocker" ? "danger" : it.kind === "should_fix" ? "warning" : "neutral"}
                        className="mr-1.5"
                      >
                        {it.kind.replace("_", " ")}
                      </Badge>
                      {it.url ? (
                        <a href={it.url} target="_blank" rel="noreferrer" className="text-foreground hover:text-primary-ink hover:underline">
                          {it.text}
                        </a>
                      ) : (
                        <span className="text-foreground">{it.text}</span>
                      )}
                    </span>
                  </li>
                ))}
              </ul>
            ) : (
              <div className="flex items-center gap-2 rounded-lg border border-success/25 bg-success/[0.06] px-3 py-2.5 text-xs font-medium text-success">
                <CheckCircle className="size-4 shrink-0" />
                All pre-merge checks passed — no blockers detected.
              </div>
            )}
          </div>

          {pre_merge_checks.length > 0 && (
            <div className="surface-panel rounded-xl border border-border bg-card p-4">
              <h3 className="mb-2.5 text-sm font-semibold tracking-tight text-foreground">Custom pre-merge checks</h3>
              <ul className="space-y-2 text-xs">
                {pre_merge_checks.map((c) => (
                  <li
                    key={c.name}
                    className="flex items-start justify-between gap-2.5 rounded-lg border border-border/70 bg-surface-subtle/65 px-3 py-2"
                  >
                    <div className="min-w-0">
                      <p className="font-medium text-foreground">{c.name}</p>
                      {c.detail && <p className="mt-0.5 leading-relaxed text-muted-foreground">{c.detail}</p>}
                    </div>
                    <StatusPill tone={c.passed ? "success" : c.mode === "error" ? "danger" : "warning"}>
                      {c.passed ? "pass" : c.mode}
                    </StatusPill>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {linked_issues.length > 0 && (
            <div className="surface-panel rounded-xl border border-border bg-card p-4">
              <h3 className="mb-2.5 flex items-center gap-1.5 text-sm font-semibold tracking-tight text-foreground">
                <LinkSimple className="size-4 text-info" /> Linked issues
              </h3>
              <ul className="space-y-2 text-xs">
                {linked_issues.map((iss) => (
                  <li
                    key={iss.number}
                    className="flex items-start justify-between gap-2.5 rounded-lg border border-border/70 bg-surface-subtle/65 px-3 py-2"
                  >
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <CodeChip tone="info">#{iss.number}</CodeChip>
                        {iss.url ? (
                          <a href={iss.url} target="_blank" rel="noreferrer" className="font-medium text-foreground hover:text-primary-ink hover:underline">
                            {iss.title}
                          </a>
                        ) : (
                          <span className="font-medium text-foreground">{iss.title}</span>
                        )}
                      </div>
                      {iss.evidence && <p className="mt-1 leading-relaxed text-muted-foreground">{iss.evidence}</p>}
                    </div>
                    <StatusPill tone={iss.addressed === "yes" ? "success" : iss.addressed === "partial" ? "warning" : "danger"}>
                      {iss.addressed}
                    </StatusPill>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {(fixesQ.data?.items?.length ?? 0) > 0 && (
            <div className="surface-panel rounded-xl border border-border bg-card p-4">
              <h3 className="mb-2.5 flex items-center gap-1.5 text-sm font-semibold tracking-tight text-foreground">
                <Wrench className="size-4 text-primary-ink" /> AI coding agent fixes
              </h3>
              <ul className="space-y-2 text-xs">
                {(fixesQ.data?.items ?? []).slice(0, 5).map((fx) => (
                  <li
                    key={fx.id}
                    className="grid gap-1.5 rounded-lg border border-border/70 bg-surface-subtle/65 px-3 py-2"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-1.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <StatusPill
                          tone={
                            fx.status === "completed"
                              ? "success"
                              : fx.status === "preview"
                                ? "info"
                                : fx.status === "failed"
                                  ? "danger"
                                  : "neutral"
                          }
                        >
                          {fx.status}
                        </StatusPill>
                        <Badge>{fx.mode}</Badge>
                        {fx.commit_sha && <CodeChip>{fx.commit_sha.slice(0, 8)}</CodeChip>}
                      </div>
                      <span className="font-mono text-[11px] text-muted-foreground">{relTime(fx.created_at)}</span>
                    </div>
                    {fx.summary && <p className="leading-relaxed text-foreground/90">{fx.summary}</p>}
                    {fx.error && <p className="text-destructive">{fx.error}</p>}
                    <div className="flex flex-wrap items-center gap-1.5">
                      {fx.files_changed.map((f) => (
                        <CodeChip key={f} className="text-[10px]">
                          {f}
                        </CodeChip>
                      ))}
                      {fx.pr_url && (
                        <a
                          href={fx.pr_url}
                          target="_blank"
                          rel="noreferrer"
                          className="ml-auto inline-flex items-center gap-1 font-medium text-primary-ink hover:underline"
                        >
                          Stacked PR #{fx.pr_number_created ?? ""} <ArrowSquareOut className="size-3" />
                        </a>
                      )}
                    </div>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>

        <div className="grid h-fit gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-sm font-semibold tracking-tight text-foreground">Review findings</h3>
            <Tabs
              value={findingFilter}
              onChange={setFindingFilter}
              items={[
                { value: "open", label: "Open", count: openCount },
                { value: "resolved", label: "Resolved", count: resolvedCount },
                { value: "dismissed", label: "Dismissed", count: dismissedCount },
                { value: "all", label: "All", count: findings.length },
              ]}
            />
          </div>

          <ul className="space-y-3">
            {shownFindings.map((f) => {
              const location = `${f.file}:${f.start_line}${f.end_line > f.start_line ? `-${f.end_line}` : ""}`;
              return (
                <li
                  key={f.fingerprint}
                  className={cn("surface-panel rounded-xl border bg-card p-4 text-sm", SEV_EDGE[f.severity])}
                >
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Badge tone={SEV_TONE[f.severity]}>{f.severity}</Badge>
                    <Badge>{f.category}</Badge>
                    {f.source === "tool" && (
                      <Badge tone="info">
                        <Wrench className="size-3" /> static scanner
                      </Badge>
                    )}
                    {typeof f.confidence === "number" && (
                      <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
                        {Math.round(f.confidence * 100)}% conf
                      </span>
                    )}
                    {f.state !== "open" && <Badge tone={f.state === "resolved" ? "success" : "neutral"}>{f.state}</Badge>}
                  </div>

                  <p className="mt-2 font-medium text-foreground">{f.title}</p>

                  <div className="mt-1.5">
                    {f.url ? (
                      <a
                        href={f.url}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex max-w-full items-center gap-1.5 rounded-md border border-border/80 bg-surface-subtle px-2 py-0.5 font-mono text-xs text-muted-foreground transition-colors hover:border-primary/40 hover:text-foreground"
                      >
                        <span className="truncate">{location}</span>
                        <ArrowSquareOut className="size-3 shrink-0" />
                      </a>
                    ) : (
                      <CodeChip copyText={location}>{location}</CodeChip>
                    )}
                  </div>

                  {f.body && <p className="mt-2.5 text-xs leading-relaxed whitespace-pre-wrap text-foreground/85">{f.body}</p>}

                  {f.suggestion_patch && <PatchPreview patch={f.suggestion_patch} />}

                  {!!f.learning_ids?.length && (
                    <div className="mt-2.5 flex flex-wrap gap-1.5">
                      {f.learning_ids.map((lid) => (
                        <Badge key={lid} tone="info" className="font-mono">
                          learning #{lid}
                        </Badge>
                      ))}
                    </div>
                  )}

                  <div className="mt-3.5 flex flex-wrap items-center gap-1.5 border-t border-border/70 pt-2.5">
                    {f.state === "open" ? (
                      <>
                        <Button
                          size="xs"
                          variant="primary"
                          onClick={() => setFixTarget({ scope: "single", finding: f })}
                        >
                          <Wrench /> AI Fix
                        </Button>
                        <Button size="xs" variant="outline" busy={busy === f.fingerprint} onClick={() => setState(f, "resolved")}>
                          Mark resolved
                        </Button>
                        <Button
                          size="xs"
                          variant="ghost"
                          disabled={busy === f.fingerprint}
                          onClick={() => {
                            setDismissTarget(f);
                            setDismissReason("");
                          }}
                        >
                          Dismiss & teach agent
                        </Button>
                      </>
                    ) : (
                      <Button size="xs" variant="ghost" busy={busy === f.fingerprint} onClick={() => setState(f, "open")}>
                        Reopen
                      </Button>
                    )}
                  </div>
                </li>
              );
            })}
            {!shownFindings.length && (
              <li className="rounded-xl border border-dashed border-border bg-card/60 px-4 py-8 text-center text-xs text-muted-foreground">
                No {findingFilter === "all" ? "" : findingFilter} findings for this pull request.
              </li>
            )}
          </ul>
        </div>
      </div>

      <Dialog
        open={!!dismissTarget}
        onClose={() => setDismissTarget(null)}
        title="Dismiss finding & teach repo memory"
        description={dismissTarget ? `${dismissTarget.file}:${dismissTarget.start_line} — ${dismissTarget.title}` : undefined}
      >
        <form
          className="grid gap-3.5"
          onSubmit={async (e) => {
            e.preventDefault();
            if (!dismissTarget) return;
            const target = dismissTarget;
            setDismissTarget(null);
            await setState(target, "dismissed", dismissReason.trim() || undefined);
          }}
        >
          <div>
            <p className="mb-2 text-xs font-medium text-muted-foreground">Quick reasons</p>
            <div className="flex flex-wrap gap-1.5">
              {DISMISS_PRESETS.map((preset) => {
                const selected = dismissReason === preset;
                return (
                  <button
                    key={preset}
                    type="button"
                    onClick={() => setDismissReason(preset)}
                    className={cn(
                      "cursor-pointer rounded-full border px-2.5 py-1 text-xs transition-colors",
                      selected
                        ? "border-primary/45 bg-primary/12 text-primary-ink"
                        : "border-border bg-surface-subtle text-foreground/85 hover:border-ring/40 hover:bg-accent",
                    )}
                  >
                    {preset}
                  </button>
                );
              })}
            </div>
          </div>
          <Field label="Why should the agent ignore this?" hint="Saved as a suppression pattern in this repository's memory.">
            <Textarea
              value={dismissReason}
              onChange={(e) => setDismissReason(e.target.value)}
              placeholder="e.g. Raw SQL here is an internal migration script with static inputs only."
              autoFocus
            />
          </Field>
          <div className="flex justify-end gap-2 border-t border-border/70 pt-3">
            <Button type="button" variant="outline" onClick={() => setDismissTarget(null)}>
              Cancel
            </Button>
            <Button type="submit" busy={dismissTarget ? busy === dismissTarget.fingerprint : false}>
              Dismiss & teach
            </Button>
          </div>
        </form>
      </Dialog>

      {fixTarget && (
        <AiFixDialog
          repo={pr.repo}
          prNumber={pr.pr_number}
          scope={fixTarget.scope}
          finding={fixTarget.finding}
          pending={fixPending}
          onPendingChange={setFixPending}
          onClose={() => setFixTarget(null)}
          onResult={async (out) => {
            // Every run is persisted (including previews/failures), so always
            // refresh history; only delivered fixes change readiness/inbox.
            await fixesQ.reload();
            if (out.status === "completed") {
              await q.reload();
              onChanged();
            }
          }}
        />
      )}
    </div>
  );
}

export function AiFixDialog({
  repo,
  prNumber,
  scope,
  finding,
  pending,
  onPendingChange,
  onClose,
  onResult,
}: {
  repo: string;
  prNumber: number;
  scope: "single" | "all-critical" | "all-major" | "all";
  finding?: Finding;
  pending: boolean;
  onPendingChange: (pending: boolean) => void;
  onClose: () => void;
  onResult: (out: FixRun) => Promise<void>;
}) {
  const api = useApi();
  const toast = useToast();
  const { busy, run } = useAction();
  const [instruction, setInstruction] = useState("");
  const [result, setResult] = useState<FixRun | null>(null);
  const inFlightRef = useRef(false);

  const execute = async (mode: "preview" | "stacked" | "push") => {
    if (pending || inFlightRef.current) return;
    inFlightRef.current = true;
    onPendingChange(true);
    try {
      const out = await run(
        `fix:${mode}`,
        () =>
          api.runPullFix(repo, prNumber, {
            fingerprints: finding ? [finding.fingerprint] : undefined,
            scope,
            instruction: instruction.trim() || undefined,
            mode,
          }),
      );
      if (!out) return;
      setResult(out);
      const succeeded = mode === "preview" ? out.status === "preview" : out.status === "completed";
      if (succeeded) {
        toast(
          mode === "preview"
            ? "Generated AI fix preview"
            : mode === "stacked"
              ? "Opened stacked AI fix PR"
              : "Pushed AI fix commit to PR branch",
        );
      } else if (out.status === "failed") {
        toast(out.error || "AI fix failed", "error");
      }
      // Persist history for every saved run, then refresh readiness only for a
      // delivered fix.
      await onResult(out);
    } finally {
      inFlightRef.current = false;
      onPendingChange(false);
    }
  };

  return (
    <Dialog
      open
      onClose={onClose}
      title={finding ? `AI Coding Agent Fix · ${finding.file}:${finding.start_line}` : `AI Coding Agent Fix · PR #${prNumber}`}
      description={
        finding
          ? finding.title
          : scope === "all-critical"
            ? "Generate and apply verified fixes for all open critical findings on this PR."
            : "Generate and apply verified fixes for open findings on this PR."
      }
      wide
    >
      <div className="grid gap-4">
        <Field
          label="Optional extra guidance"
          hint="Leave blank to let the AI coding agent apply the finding's suggested fix or synthesize a minimal patch."
        >
          <Textarea
            value={instruction}
            onChange={(e) => setInstruction(e.target.value)}
            placeholder="e.g. Preserve existing error types and avoid changing public function signatures."
            className="min-h-20 text-xs"
          />
        </Field>

        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" busy={busy === "fix:preview"} disabled={busy !== null || pending} onClick={() => void execute("preview")}>
            <FileCode /> Preview diff
          </Button>
          <Button variant="primary" busy={busy === "fix:stacked"} disabled={busy !== null || pending} onClick={() => void execute("stacked")}>
            <Wrench /> Open stacked fix PR
          </Button>
          <Button variant="subtle" busy={busy === "fix:push"} disabled={busy !== null || pending} onClick={() => void execute("push")}>
            <Sparkle /> Push commit to PR branch
          </Button>
        </div>

        {result && (
          <div className="grid gap-2.5 rounded-xl border border-border bg-surface-subtle/60 p-4 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-1.5">
                <StatusPill
                  tone={
                    result.status === "completed"
                      ? "success"
                      : result.status === "preview"
                        ? "info"
                        : result.status === "failed"
                          ? "danger"
                          : "neutral"
                  }
                >
                  {result.status}
                </StatusPill>
                <Badge>{result.mode}</Badge>
                {result.commit_sha && <CodeChip>{result.commit_sha.slice(0, 8)}</CodeChip>}
                {result.branch && <CodeChip tone="info">{result.branch}</CodeChip>}
              </div>
              {result.pr_url && (
                <a
                  href={result.pr_url}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center gap-1 font-medium text-primary-ink hover:underline"
                >
                  Open stacked PR #{result.pr_number_created ?? ""} <ArrowSquareOut className="size-3.5" />
                </a>
              )}
            </div>

            {result.summary && <p className="leading-relaxed text-foreground">{result.summary}</p>}
            {result.error && <p className="rounded-md border border-destructive/30 bg-destructive/8 p-2.5 text-destructive">{result.error}</p>}
            <FixVerificationList verification={result.verification} iterations={result.iterations} />
            {result.diff && <PatchPreview patch={result.diff} />}
          </div>
        )}

        <div className="flex justify-end border-t border-border/70 pt-3">
          <Button variant="outline" onClick={onClose}>
            Close
          </Button>
        </div>
      </div>
    </Dialog>
  );
}
