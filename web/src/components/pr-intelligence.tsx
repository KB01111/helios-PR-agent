// Helios "Workflow intelligence" section for the PR detail page.
//
// Honesty rules (backend contract still rolling out — every field optional):
// - null / field-less payloads render an explicit "not available" state; progress,
//   percentages and success are never inferred or simulated.
// - The only success-looking gate state is the literal status "MERGE_READY".
// - Unknown coverage is labelled "Coverage unknown", unknown/absent values say
//   "Not reported" rather than being guessed.
import { CheckCircle, ShieldCheck, Warning } from "@phosphor-icons/react";
import { Badge, Card, CodeChip, KeyValueList, Skeleton, StatusPill, relTime, type Tone } from "@/components/ui";
import type { WorkflowEvent, WorkflowIntelligence, WorkflowSpecialists } from "@/lib/api";

const MAX_EVENTS = 20;

function clean(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function humanize(value: string): string {
  return value.replace(/[_-]+/g, " ").trim();
}

/** Friendly names for the specialist roles the engine reports. */
const ROLE_LABELS: Record<string, string> = {
  security_reviewer: "Security",
  performance_reviewer: "Performance",
  test_and_regression_agent: "Regression tests",
  architecture_reviewer: "Architecture",
};

function roleLabel(role: string): string {
  return ROLE_LABELS[role] ?? humanize(role);
}

/** Epoch seconds or ms, or a date string -> epoch ms; null when unparseable/absent. */
function eventTimeMs(ev: WorkflowEvent): number | null {
  const at = ev.at;
  if (typeof at === "number" && Number.isFinite(at)) return Math.round(at < 1e12 ? at * 1000 : at);
  if (typeof at === "string" && at.trim()) {
    const t = Date.parse(at);
    return Number.isNaN(t) ? null : t;
  }
  return null;
}

function eventTimeLabel(ev: WorkflowEvent): string {
  const ms = eventTimeMs(ev);
  if (ms != null) return relTime(new Date(ms).toISOString());
  if (typeof ev.at === "string" && ev.at.trim()) return ev.at.trim();
  return typeof ev.at === "number" ? String(ev.at) : "—";
}

function formatRemaining(value: unknown): string | null {
  if (value == null) return null;
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : null;
  if (typeof value === "string") return value.trim() || null;
  if (typeof value === "boolean") return String(value);
  try {
    const s = JSON.stringify(value);
    return s && s !== "{}" && s !== "[]" ? s : null;
  } catch {
    return null;
  }
}

function riskTone(band: string | null): Tone {
  const b = (band ?? "").toLowerCase();
  if (!b || b === "unknown") return "neutral";
  if (b.includes("critical") || b.includes("high")) return "danger";
  if (b.includes("medium") || b.includes("moderate") || b.includes("elevated")) return "warning";
  if (b.includes("low") || b.includes("minimal")) return "success";
  return "neutral";
}

function providerStateTone(state: string | null): Tone {
  const s = (state ?? "").toLowerCase();
  if (!s) return "neutral";
  if (["completed", "complete", "passed", "pass", "approved", "done", "reviewed", "success"].includes(s)) return "success";
  if (["failed", "error", "blocked", "rejected"].includes(s)) return "danger";
  if (["pending", "running", "queued", "in_progress", "in progress"].includes(s)) return "warning";
  return "neutral";
}

function countBy(values: (string | null)[]): [string, number][] {
  const counts = new Map<string, number>();
  for (const v of values) {
    const key = v ?? "unknown";
    counts.set(key, (counts.get(key) ?? 0) + 1);
  }
  return [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
}

/**
 * Focused review passes for the PR's latest run (opt-in per repo).
 * Renders nothing when the engine did not report a plan, and says so plainly
 * when it reported one that was switched off.
 */
export function SpecialistPasses({ specialists }: { specialists: WorkflowSpecialists | null | undefined }) {
  if (!specialists || typeof specialists !== "object") return null;
  const run = Array.isArray(specialists.roles_run) ? specialists.roles_run.filter(Boolean) : [];
  const failed = Array.isArray(specialists.roles_failed) ? specialists.roles_failed.filter(Boolean) : [];
  const skipped = Array.isArray(specialists.roles_skipped) ? specialists.roles_skipped.filter(Boolean) : [];
  const added = typeof specialists.findings_added === "number" ? specialists.findings_added : null;
  const riskBand = clean(specialists.risk_band);
  const enabled = specialists.enabled === true;

  return (
    <section aria-label="Specialist review passes">
      <h3 className="text-sm font-semibold text-foreground">Specialist passes</h3>
      {!enabled ? (
        <p className="mt-2 text-xs text-muted-foreground">
          Off for this repository — reviews use the single-pass engine
          {skipped.length ? ` with guidance for: ${skipped.map(roleLabel).join(", ")}` : ""}. Enable
          <span className="font-medium text-foreground"> Deep specialist passes</span> in the repository config to add focused
          security, performance, regression and architecture passes.
        </p>
      ) : (
        <div className="mt-2 grid gap-2 text-xs">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-muted-foreground">Ran:</span>
            {run.length ? (
              run.map((role) => (
                <Badge key={role} tone="success">
                  {roleLabel(role)}
                </Badge>
              ))
            ) : (
              <span className="text-muted-foreground">
                no focused pass was justified by this diff
              </span>
            )}
            {failed.map((role) => (
              <Badge key={role} tone="warning">
                {roleLabel(role)} unavailable
              </Badge>
            ))}
          </div>
          {skipped.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-muted-foreground">Guidance only:</span>
              {skipped.map((role) => (
                <Badge key={role}>{roleLabel(role)}</Badge>
              ))}
            </div>
          )}
          <p className="text-muted-foreground">
            {riskBand ? `Risk band ${riskBand}. ` : ""}
            {added === null
              ? "Added findings were not reported."
              : `${added} candidate finding${added === 1 ? "" : "s"} from focused passes, before deduplication.`}
          </p>
        </div>
      )}
    </section>
  );
}

/** True only when the payload actually reports something verifiable. */
function hasWorkflowData(data: WorkflowIntelligence): boolean {
  return (
    !!clean(data.stage) ||
    !!clean(data.head_sha) ||
    data.generation != null ||
    !!clean(data.risk_band) ||
    typeof data.coverage_complete === "boolean" ||
    (Array.isArray(data.coverage_gaps) && data.coverage_gaps.length > 0) ||
    (Array.isArray(data.external_providers) && data.external_providers.length > 0) ||
    (Array.isArray(data.unified_findings) && data.unified_findings.length > 0) ||
    (Array.isArray(data.events) && data.events.length > 0) ||
    data.gate != null ||
    data.budget != null
  );
}

export function PrIntelligence({
  data,
  loading = false,
  specialists = null,
}: {
  data: WorkflowIntelligence | null | undefined;
  loading?: boolean;
  specialists?: WorkflowSpecialists | null;
}) {
  if (loading && data == null) {
    return (
      <Card className="p-5" aria-busy="true">
        <span className="sr-only">Loading workflow intelligence…</span>
        <div className="flex items-center gap-2">
          <Skeleton className="size-4 rounded-full" />
          <Skeleton className="h-4 w-44" />
        </div>
        <div className="mt-4 grid gap-2.5">
          <Skeleton className="h-4 w-full max-w-md" />
          <Skeleton className="h-4 w-3/4 max-w-sm" />
          <Skeleton className="h-4 w-1/2 max-w-xs" />
        </div>
      </Card>
    );
  }

  if (!data || !hasWorkflowData(data)) {
    return (
      <Card className="p-5">
        <h2 className="flex items-center gap-2 text-sm font-semibold tracking-tight text-foreground">
          <ShieldCheck className="size-4 text-primary-ink" aria-hidden="true" /> Workflow intelligence
        </h2>
        {specialists ? (
          <div className="mt-3 border-t border-border/70 pt-3">
            <SpecialistPasses specialists={specialists} />
          </div>
        ) : null}
        <p className="mt-3 flex items-start gap-1.5 border-t border-border/70 pt-3 text-xs text-muted-foreground">
          <Warning className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
          <span>
            No verified workflow state for this pull request, so nothing is inferred here. Stage, gate and coverage appear
            once the backend reports them.
          </span>
        </p>
      </Card>
    );
  }

  const stage = clean(data.stage);
  const headSha = clean(data.head_sha);
  const riskBand = clean(data.risk_band);
  const gaps = (Array.isArray(data.coverage_gaps) ? data.coverage_gaps : []).filter((g): g is string => typeof g === "string" && !!g.trim());
  const coverageKnown = typeof data.coverage_complete === "boolean";
  const coverageIncomplete = data.coverage_complete === false || gaps.length > 0;

  const providers = Array.isArray(data.external_providers) ? data.external_providers : null;
  const findings = Array.isArray(data.unified_findings) ? data.unified_findings : null;
  const validationCounts = findings ? countBy(findings.map((f) => clean(f.validation_state))) : [];
  const remediationCounts = findings ? countBy(findings.map((f) => clean(f.remediation_state))) : [];

  const gateStatus = clean(data.gate?.status);
  const isMergeReady = gateStatus === "MERGE_READY";
  const gateTone: Tone = isMergeReady
    ? "success"
    : gateStatus
      ? /block|fail|reject|not[_ ]ready|deny/i.test(gateStatus)
        ? "danger"
        : "warning"
      : "neutral";
  const blockers = Array.isArray(data.gate?.blockers) ? data.gate.blockers : [];
  const incomplete = (Array.isArray(data.gate?.incomplete) ? data.gate.incomplete : []).filter(
    (g): g is string => typeof g === "string" && !!g.trim(),
  );

  const budgetMode = clean(data.budget?.mode);
  const budgetRemaining = formatRemaining(data.budget?.remaining);

  const events = (Array.isArray(data.events) ? data.events : [])
    .map((ev, i) => ({ ev, i, ms: eventTimeMs(ev) }))
    .sort((a, b) => {
      if (a.ms != null && b.ms != null) return b.ms - a.ms || a.i - b.i;
      if (a.ms != null) return -1;
      if (b.ms != null) return 1;
      return a.i - b.i;
    })
    .slice(0, MAX_EVENTS);

  return (
    <Card className="p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h2 className="flex items-center gap-2 text-sm font-semibold tracking-tight text-foreground">
            <ShieldCheck className="size-4 text-primary-ink" aria-hidden="true" /> Workflow intelligence
          </h2>
          <p className="mt-1 text-xs text-muted-foreground">Verified workflow state reported by the backend for this pull request.</p>
        </div>
        {gateStatus ? (
          <StatusPill tone={gateTone} icon={isMergeReady ? <CheckCircle aria-hidden="true" /> : undefined}>
            {gateStatus}
          </StatusPill>
        ) : (
          <StatusPill tone="neutral">Gate status unknown</StatusPill>
        )}
      </div>

      <KeyValueList
        className="mt-3"
        items={[
          {
            label: "Current stage",
            value: stage ? <Badge tone="info">{humanize(stage)}</Badge> : <span className="text-muted-foreground">Not reported</span>,
          },
          {
            label: "Head SHA",
            value: headSha ? (
              <CodeChip copyText={headSha} title={headSha}>
                {headSha.slice(0, 8)}
              </CodeChip>
            ) : (
              <span className="text-muted-foreground">Not reported</span>
            ),
          },
          {
            label: "Generation",
            value:
              data.generation != null ? (
                <span className="tabular-nums">{String(data.generation)}</span>
              ) : (
                <span className="text-muted-foreground">Not reported</span>
              ),
          },
          {
            label: "Risk band",
            value: riskBand ? <Badge tone={riskTone(riskBand)}>{humanize(riskBand)}</Badge> : <span className="text-muted-foreground">Not reported</span>,
          },
          {
            label: "Coverage",
            value: !coverageKnown ? (
              <Badge tone="warning">Coverage unknown</Badge>
            ) : data.coverage_complete ? (
              <Badge tone="success">Complete</Badge>
            ) : (
              <Badge tone="warning">Incomplete</Badge>
            ),
          },
          { label: "Budget mode", value: budgetMode ?? <span className="text-muted-foreground">Not reported</span> },
          {
            label: "Budget remaining",
            value: budgetRemaining ? <span className="tabular-nums">{budgetRemaining}</span> : <span className="text-muted-foreground">Not reported</span>,
          },
        ]}
      />

      <div className="mt-5 grid gap-5 md:grid-cols-2">
        {/* External reviewers */}
        <section aria-label="External reviewer providers">
          <h3 className="text-sm font-semibold text-foreground">External reviewers</h3>
          {providers == null ? (
            <p className="mt-2 text-xs text-muted-foreground">External provider states not reported.</p>
          ) : providers.length === 0 ? (
            <p className="mt-2 text-xs text-muted-foreground">No external providers reported for this PR.</p>
          ) : (
            <ul className="mt-2 grid gap-2 text-xs">
              {providers.map((p, i) => {
                const state = clean(p.state);
                return (
                  <li
                    key={`${clean(p.provider) ?? "provider"}-${i}`}
                    className="flex items-center justify-between gap-2.5 rounded-lg border border-border/70 bg-surface-subtle/65 px-3 py-2"
                  >
                    <span className="min-w-0 truncate font-medium text-foreground">{clean(p.provider) ?? "Unknown provider"}</span>
                    <StatusPill tone={providerStateTone(state)}>{state ?? "state not reported"}</StatusPill>
                  </li>
                );
              })}
            </ul>
          )}
        </section>

        {/* Unified findings */}
        <section aria-label="Unified findings">
          <h3 className="text-sm font-semibold text-foreground">Unified findings</h3>
          {findings == null ? (
            <p className="mt-2 text-xs text-muted-foreground">Unified findings not reported.</p>
          ) : findings.length === 0 ? (
            <p className="mt-2 text-xs text-muted-foreground">0 unified findings reported.</p>
          ) : (
            <div className="mt-2 grid gap-2.5 text-xs">
              <p className="text-muted-foreground">
                {findings.length} unified {findings.length === 1 ? "finding" : "findings"} reported
              </p>
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="font-medium text-foreground">Validation:</span>
                {validationCounts.map(([state, n]) => (
                  <Badge key={state} className="tabular-nums">
                    {humanize(state)} ×{n}
                  </Badge>
                ))}
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="font-medium text-foreground">Remediation:</span>
                {remediationCounts.map(([state, n]) => (
                  <Badge key={state} className="tabular-nums">
                    {humanize(state)} ×{n}
                  </Badge>
                ))}
              </div>
            </div>
          )}
        </section>

        {/* Gate */}
        <section aria-label="Merge gate">
          <h3 className="flex flex-wrap items-center gap-2 text-sm font-semibold text-foreground">
            Merge gate
            {data.gate_mode ? (
              <span className="rounded border border-border/80 px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground">
                {data.gate_mode === "enforce"
                  ? data.gate_mode_source === "repo"
                    ? "enforced"
                    : "enforced (default)"
                  : "shadow (advisory)"}
              </span>
            ) : null}
          </h3>
          {data.collection ? (
            <p className="mt-1 text-[11px] text-muted-foreground">
              External review collection: {data.collection.state.replace(/_/g, " ")}
              {data.collection.state === "collected"
                ? ` · ${data.collection.complete ? "complete" : "incomplete"} · ${data.collection.finding_count ?? 0} finding(s)`
                : ""}
            </p>
          ) : null}
          {!gateStatus && blockers.length === 0 && incomplete.length === 0 ? (
            <p className="mt-2 text-xs text-muted-foreground">Gate status unknown — no gate reported for this PR.</p>
          ) : (
            <div className="mt-2 grid gap-2.5 text-xs">
              <p className="flex flex-wrap items-center gap-2">
                <span className="text-muted-foreground">Status:</span>
                {gateStatus ? (
                  <StatusPill tone={gateTone} icon={isMergeReady ? <CheckCircle aria-hidden="true" /> : undefined}>
                    {gateStatus}
                  </StatusPill>
                ) : (
                  <span className="font-medium text-foreground">Not reported</span>
                )}
              </p>
              {blockers.length > 0 ? (
                <ul className="grid gap-1.5">
                  {blockers.map((b, i) => {
                    const code = clean(b.code);
                    const text = clean(b.text) ?? code ?? "Blocker reported";
                    return (
                      <li key={`${code ?? "blocker"}-${i}`} className="flex items-start gap-2 rounded-lg border border-destructive/25 bg-destructive/[0.06] px-3 py-2">
                        <Warning className="mt-0.5 size-3.5 shrink-0 text-destructive" aria-hidden="true" />
                        <span className="min-w-0 leading-relaxed text-foreground">
                          {code && (
                            <Badge tone="danger" className="mr-1.5 font-mono">
                              {code}
                            </Badge>
                          )}
                          {text}
                        </span>
                      </li>
                    );
                  })}
                </ul>
              ) : (
                <p className="text-muted-foreground">No blockers were reported in the gate payload.</p>
              )}
              {incomplete.length > 0 && (
                <div>
                  <p className="font-medium text-foreground">Incomplete</p>
                  <ul className="mt-1.5 list-disc space-y-1 pl-5 text-muted-foreground">
                    {incomplete.map((g, i) => (
                      <li key={`${g}-${i}`}>{g}</li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}
        </section>

        {/* Coverage */}
        <section aria-label="Coverage">
          <h3 className="text-sm font-semibold text-foreground">Coverage</h3>
          {gaps.length > 0 ? (
            <div className="mt-2 rounded-lg border border-warning/30 bg-warning/[0.06] px-3 py-2.5 text-xs">
              <p className="flex items-center gap-1.5 font-medium text-warning">
                <Warning className="size-3.5 shrink-0" aria-hidden="true" /> Coverage gaps reported
              </p>
              <ul className="mt-1.5 list-disc space-y-1 pl-5 text-foreground/90">
                {gaps.map((g, i) => (
                  <li key={`${g}-${i}`}>{g}</li>
                ))}
              </ul>
            </div>
          ) : coverageIncomplete ? (
            <p className="mt-2 flex items-start gap-1.5 rounded-lg border border-warning/30 bg-warning/[0.06] px-3 py-2.5 text-xs font-medium text-warning">
              <Warning className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" /> Coverage incomplete — no specific gaps were listed.
            </p>
          ) : data.coverage_complete === true ? (
            <p className="mt-2 flex items-center gap-1.5 rounded-lg border border-success/25 bg-success/[0.06] px-3 py-2.5 text-xs font-medium text-success">
              <CheckCircle className="size-3.5 shrink-0" aria-hidden="true" /> Coverage reported complete.
            </p>
          ) : (
            <p className="mt-2 flex items-start gap-1.5 rounded-lg border border-warning/30 bg-warning/[0.06] px-3 py-2.5 text-xs font-medium text-warning">
              <Warning className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
              <span>Coverage unknown — the workflow payload did not report whether coverage is complete.</span>
            </p>
          )}
        </section>
      </div>

      {specialists ? (
        <div className="mt-5 border-t border-border/70 pt-4">
          <SpecialistPasses specialists={specialists} />
        </div>
      ) : null}

      {/* Timeline */}
      <section aria-label="Workflow timeline" className="mt-5">
        <h3 className="text-sm font-semibold text-foreground">Workflow timeline</h3>
        {events.length === 0 ? (
          <p className="mt-2 text-xs text-muted-foreground">No workflow events reported.</p>
        ) : (
          <ol className="mt-2.5 grid gap-2 text-xs">
            {events.map(({ ev, i, ms }) => (
              <li key={i} className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
                <Badge tone="info" className="font-mono">
                  {clean(ev.kind) ?? "event"}
                </Badge>
                <time dateTime={ms != null ? new Date(ms).toISOString() : undefined} className="font-mono text-[11px] tabular-nums text-muted-foreground">
                  {eventTimeLabel(ev)}
                </time>
                <span className="min-w-0 flex-1 text-foreground/90">{clean(ev.summary) ?? <span className="text-muted-foreground">No summary reported.</span>}</span>
              </li>
            ))}
          </ol>
        )}
      </section>
    </Card>
  );
}
