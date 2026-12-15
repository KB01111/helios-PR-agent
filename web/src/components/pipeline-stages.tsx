// "Review pipeline" checklist: which passes ran for one review run, live.
//
// Honesty rules mirrored from the backend stage record:
// - a stage is `done` only when its work happened; `degraded` means a fallback
//   was used, `failed` means it errored, `skipped` means it never got its turn.
// - a run recorded before stage tracking has no payload at all: say so instead
//   of implying the review was clean.
import {
  CheckCircle,
  Circle,
  CircleNotch,
  MinusCircle,
  Warning,
} from "@phosphor-icons/react";
import { Badge, Card, cn, relTime } from "@/components/ui";
import { summarizePipeline } from "@/lib/review-tracker";
import type { PipelineStage, PipelineState } from "@/lib/api";

const STATUS_META = {
  done: { label: "done", tone: "success", icon: CheckCircle },
  running: { label: "running", tone: "info", icon: CircleNotch },
  failed: { label: "failed", tone: "danger", icon: Warning },
  degraded: { label: "fallback", tone: "warning", icon: Warning },
  skipped: { label: "skipped", tone: "neutral", icon: MinusCircle },
  pending: { label: "pending", tone: "neutral", icon: Circle },
} as const;

function formatDuration(ms: unknown): string | null {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0) return null;
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.floor(ms / 60_000)}m ${Math.round((ms % 60_000) / 1000)}s`;
}

function countChips(counts: Record<string, unknown> | undefined): string[] {
  if (!counts || typeof counts !== "object") return [];
  return Object.entries(counts)
    .filter(([, v]) => typeof v === "number" || typeof v === "string")
    .filter(([, v]) => v !== "" && v !== null && v !== false)
    .map(([k, v]) => `${k.replace(/_/g, " ")}: ${String(v)}`);
}

function StageRow({ stage }: { stage: PipelineStage }) {
  const status = String(stage.status ?? "pending").toLowerCase();
  const meta = STATUS_META[status as keyof typeof STATUS_META] ?? STATUS_META.pending;
  const Icon = meta.icon;
  const duration = formatDuration(stage.duration_ms);
  const chips = countChips(stage.counts);

  return (
    <li className="flex items-start gap-2.5 py-2">
      <Icon
        className={cn(
          "mt-0.5 size-4 shrink-0",
          status === "done" && "text-success",
          status === "running" && "text-info motion-safe:animate-spin",
          status === "failed" && "text-destructive",
          status === "degraded" && "text-warning",
          (status === "skipped" || status === "pending") && "text-muted-foreground/70",
        )}
        aria-hidden="true"
      />
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <span className={cn("text-xs font-medium", status === "pending" || status === "skipped" ? "text-muted-foreground" : "text-foreground")}>
            {stage.label || stage.id}
          </span>
          <Badge tone={meta.tone} className="shrink-0">
            {meta.label}
          </Badge>
          {duration && <span className="font-mono text-[11px] tabular-nums text-muted-foreground">{duration}</span>}
          {stage.finished_at && status !== "pending" && status !== "running" && (
            <span className="font-mono text-[11px] text-muted-foreground/80">{relTime(stage.finished_at)}</span>
          )}
        </div>
        {stage.detail && (
          <p className={cn("mt-0.5 text-[11px] leading-relaxed", status === "failed" ? "text-destructive" : "text-muted-foreground")}>
            {stage.detail}
          </p>
        )}
        {chips.length > 0 && (
          <p className="mt-1 flex flex-wrap gap-x-2.5 gap-y-0.5 font-mono text-[11px] tabular-nums text-muted-foreground">
            {chips.map((chip) => (
              <span key={chip}>{chip}</span>
            ))}
          </p>
        )}
      </div>
    </li>
  );
}

/**
 * Per-pass checklist for one review run.
 *
 * `live` marks a run that is still working: the caller polls and passes fresh
 * payloads, and the header says "live" so a partial list is not mistaken for a
 * finished one.
 */
export function PipelineStages({
  pipeline,
  live = false,
  title = "Review pipeline",
  className,
  embedded = false,
}: {
  pipeline: PipelineState | null | undefined;
  live?: boolean;
  title?: string;
  className?: string;
  embedded?: boolean;
}) {
  const stages = Array.isArray(pipeline?.stages)
    ? pipeline!.stages!.filter((s): s is PipelineStage => !!s && typeof s === "object")
    : [];
  const counts = summarizePipeline(pipeline);
  const body = (() => {
    if (!stages.length) {
      return (
        <p className="mt-2 rounded-lg border border-dashed border-border bg-surface-subtle/50 px-3 py-2.5 text-xs text-muted-foreground">
          No stage record for this run. Runs recorded before stage tracking report only their final status; the
          execution log above is the full account.
        </p>
      );
    }
    return (
      <ul className="mt-2 divide-y divide-border/60">
        {stages.map((stage) => (
          <StageRow key={stage.id} stage={stage} />
        ))}
      </ul>
    );
  })();

  const header = (
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="text-sm font-semibold tracking-tight text-foreground">{title}</h2>
        {stages.length > 0 && (
          <Badge tone={counts.failed > 0 ? "danger" : counts.running > 0 || live ? "info" : counts.degraded > 0 ? "warning" : "success"} className="tabular-nums">
            {counts.done}/{counts.total} passes done
          </Badge>
        )}
        {counts.failed > 0 && <Badge tone="danger" className="tabular-nums">{counts.failed} failed</Badge>}
        {counts.degraded > 0 && <Badge tone="warning" className="tabular-nums">{counts.degraded} fallback</Badge>}
        {live && (
          <span className="inline-flex items-center gap-1 text-[11px] font-medium text-info">
            <CircleNotch className="size-3 motion-safe:animate-spin" aria-hidden="true" /> live
          </span>
        )}
      </div>
      {pipeline?.updated_at && (
        <span className="font-mono text-[11px] text-muted-foreground">updated {relTime(pipeline.updated_at)}</span>
      )}
    </div>
  );

  if (embedded) {
    return (
      <section aria-label={title} className={cn("border-t border-border/70 pt-4", className)}>
        {header}
        {body}
      </section>
    );
  }
  return (
    <Card className={cn("p-5", className)}>
      {header}
      {body}
    </Card>
  );
}
