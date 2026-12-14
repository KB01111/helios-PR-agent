/**
 * Desktop Visual Changes panel (Section 13 parity with web VisualChangesPanel).
 *
 * Uses the shared backend visual verification contract, supports side-by-side,
 * draggable slider, diff, heatmap, and overlay comparison modes, route/viewport/
 * theme/changed-only filters, historical head switcher, re-verify, and SHA-bound
 * human approval with strict stale-response invalidation when switching PRs.
 */
import * as React from "react";
import { CheckCircle2, Eye, RefreshCw, ShieldCheck, AlertTriangle } from "lucide-react";
import { AsyncButton, Hint, InlineNotice, Section } from "@/components/common";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  approvePullVisual,
  getPullVisual,
  triggerPullVisualVerify,
  type DesktopPullVisualResponse,
  type DesktopVisualCheckpoint,
} from "@/lib/api";
import { useApp } from "@/lib/store";
import { toastErr, toastOk } from "@/lib/toast";
import { errText } from "@/lib/tauri";

type CompareMode = "side-by-side" | "slider" | "diff" | "heatmap" | "overlay";

function artifactUrl(baseUrl: string, path: string | undefined, publicUrl: string | undefined, privateRepo: boolean): string | null {
  if (!privateRepo && publicUrl) return publicUrl;
  if (!path) return null;
  const cleanBase = baseUrl.replace(/\/+$/, "");
  return `${cleanBase}${path.startsWith("/") ? path : `/${path}`}`;
}

export function DesktopVisualChangesSection({
  repo,
  prNumber,
  enabled,
}: {
  repo: string;
  prNumber: number;
  enabled: boolean;
}) {
  const backendUrl = useApp((s) => s.backendUrl);
  const [data, setData] = React.useState<DesktopPullVisualResponse | null>(null);
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const [selectedHead, setSelectedHead] = React.useState("");
  const [mode, setMode] = React.useState<CompareMode>("side-by-side");
  const [routeFilter, setRouteFilter] = React.useState("all");
  const [viewportFilter, setViewportFilter] = React.useState("all");
  const [changedOnly, setChangedOnly] = React.useState(false);
  const [selectedId, setSelectedId] = React.useState("");
  const [sliderPos, setSliderPos] = React.useState(50);
  const [opacity, setOpacity] = React.useState(50);
  const [approveReason, setApproveReason] = React.useState("");
  const reqIdRef = React.useRef(0);

  const load = React.useCallback(
    async (headSha?: string) => {
      if (!enabled || !repo.trim() || !Number.isInteger(prNumber) || prNumber <= 0) return;
      const token = ++reqIdRef.current;
      setLoading(true);
      setError(null);
      try {
        const res = await getPullVisual(repo.trim(), prNumber, headSha || undefined);
        if (reqIdRef.current !== token) return;
        setData(res);
      } catch (e) {
        if (reqIdRef.current !== token) return;
        setData(null);
        setError(errText(e));
      } finally {
        if (reqIdRef.current === token) setLoading(false);
      }
    },
    [enabled, prNumber, repo],
  );

  React.useEffect(() => {
    // Clear prior PR visual state immediately on target change (stale-response safety)
    reqIdRef.current += 1;
    setData(null);
    setError(null);
    setSelectedHead("");
    setSelectedId("");
    setRouteFilter("all");
    setViewportFilter("all");
    if (enabled) void load();
  }, [enabled, load, prNumber, repo]);

  const report = data?.report ?? null;
  const routes = React.useMemo(
    () => Array.from(new Set((report?.checkpoints ?? []).map((c) => c.route))).sort(),
    [report],
  );
  const viewports = React.useMemo(
    () => Array.from(new Set((report?.checkpoints ?? []).map((c) => c.viewport))).sort(),
    [report],
  );
  const filtered = React.useMemo(() => {
    return (report?.checkpoints ?? []).filter((c) => {
      if (routeFilter !== "all" && c.route !== routeFilter) return false;
      if (viewportFilter !== "all" && c.viewport !== viewportFilter) return false;
      if (changedOnly && c.classification === "UNCHANGED") return false;
      return true;
    });
  }, [changedOnly, report, routeFilter, viewportFilter]);

  const active: DesktopVisualCheckpoint | null =
    filtered.find((c) => c.evidence_id === selectedId) ?? filtered[0] ?? null;

  const beforeSrc = active?.before_artifact && !active.before_artifact.expired
    ? artifactUrl(backendUrl, active.before_artifact.authenticated_path, active.before_artifact.public_url, active.before_artifact.private_repo)
    : null;
  const afterSrc = active?.after_artifact && !active.after_artifact.expired
    ? artifactUrl(backendUrl, active.after_artifact.authenticated_path, active.after_artifact.public_url, active.after_artifact.private_repo)
    : null;
  const diffSrc = active?.diff_artifact && !active.diff_artifact.expired
    ? artifactUrl(backendUrl, active.diff_artifact.authenticated_path, active.diff_artifact.public_url, active.diff_artifact.private_repo)
    : null;
  const heatSrc = active?.heatmap_artifact && !active.heatmap_artifact.expired
    ? artifactUrl(backendUrl, active.heatmap_artifact.authenticated_path, active.heatmap_artifact.public_url, active.heatmap_artifact.private_repo)
    : diffSrc;

  return (
    <Section
      title="Visual Changes & UI Verification"
      description="Dual-revision before/after visual evidence, functional Playwright outcomes, accessibility regression diff, and SHA-bound human approvals."
    >
      {!enabled ? (
        <Hint>Enter a repository and PR number above to inspect visual verification evidence.</Hint>
      ) : (
        <div className="grid gap-3" data-testid="desktop-visual-changes">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5">
              {report ? (
                <>
                  <Badge variant={report.status === "PASSED" || report.status === "PASSED_WITH_CHANGES" ? "success" : report.status === "FAILED" ? "danger" : "warning"}>
                    {report.status}
                  </Badge>
                  <Badge variant="outline">Policy: {report.policy_mode}</Badge>
                  <span className="text-muted-foreground font-mono text-xs">
                    {report.revision.base_sha.slice(0, 8)} → {report.revision.head_sha.slice(0, 8)}
                  </span>
                </>
              ) : (
                <span className="text-muted-foreground text-xs">{loading ? "Loading visual evidence…" : "No visual report loaded yet."}</span>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              {(data?.history?.length ?? 0) > 1 && (
                <select
                  aria-label="Historical PR head"
                  value={selectedHead || report?.revision.head_sha || ""}
                  onChange={(e) => {
                    setSelectedHead(e.target.value);
                    void load(e.target.value);
                  }}
                  className="border-input bg-background h-7 rounded-md border px-2 text-xs"
                >
                  {data!.history.map((h) => (
                    <option key={h.head_sha} value={h.head_sha}>
                      {h.head_sha.slice(0, 8)} · {h.status}
                    </option>
                  ))}
                </select>
              )}
              <AsyncButton
                size="xs"
                variant="outline"
                onClick={async () => {
                  try {
                    await triggerPullVisualVerify(repo.trim(), prNumber);
                    toastOk("Visual verification refreshed");
                    await load();
                  } catch (e) {
                    toastErr("Visual verification failed", errText(e));
                  }
                }}
              >
                <RefreshCw /> Re-verify UI
              </AsyncButton>
            </div>
          </div>

          {error && <InlineNotice variant="warning">{error}</InlineNotice>}

          {report && (
            <>
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <div className="flex flex-wrap gap-1" role="tablist" aria-label="Visual comparison mode">
                  {(["side-by-side", "slider", "diff", "heatmap", "overlay"] as CompareMode[]).map((m) => (
                    <Button key={m} size="xs" variant={mode === m ? "default" : "outline"} onClick={() => setMode(m)}>
                      {m}
                    </Button>
                  ))}
                </div>
                <select aria-label="Route filter" value={routeFilter} onChange={(e) => setRouteFilter(e.target.value)} className="border-input bg-background h-7 rounded-md border px-2 text-xs">
                  <option value="all">All routes</option>
                  {routes.map((r) => <option key={r} value={r}>{r}</option>)}
                </select>
                <select aria-label="Viewport filter" value={viewportFilter} onChange={(e) => setViewportFilter(e.target.value)} className="border-input bg-background h-7 rounded-md border px-2 text-xs">
                  <option value="all">All viewports</option>
                  {viewports.map((v) => <option key={v} value={v}>{v}</option>)}
                </select>
                <label className="inline-flex items-center gap-1.5">
                  <input type="checkbox" checked={changedOnly} onChange={(e) => setChangedOnly(e.target.checked)} />
                  Changed only
                </label>
              </div>

              {filtered.length > 0 && active && (
                <div className="grid gap-3">
                  <div className="flex flex-wrap gap-1.5">
                    {filtered.map((cp) => (
                      <button
                        key={cp.evidence_id}
                        type="button"
                        onClick={() => setSelectedId(cp.evidence_id)}
                        className={`rounded-md border px-2.5 py-1 text-left text-xs ${
                          cp.evidence_id === active.evidence_id ? "border-primary bg-primary/10" : "border-border"
                        }`}
                      >
                        <div className="font-mono font-medium">{cp.route} · {cp.checkpoint_id}</div>
                        <div className="text-muted-foreground text-[11px]">
                          {cp.viewport} · {cp.theme} · {cp.changed_percent.toFixed(2)}% · {cp.classification}
                        </div>
                      </button>
                    ))}
                  </div>

                  {mode === "side-by-side" && (
                    <div className="grid gap-3 md:grid-cols-2">
                      <div className="rounded-lg border p-2">
                        <div className="text-muted-foreground mb-1 text-[11px]">Before ({active.baseline_sha.slice(0, 8)})</div>
                        {beforeSrc ? <img src={beforeSrc} alt="Before" className="max-h-72 w-full object-contain" /> : <Hint>Baseline unavailable or expired.</Hint>}
                      </div>
                      <div className="rounded-lg border p-2">
                        <div className="text-muted-foreground mb-1 text-[11px]">After ({active.candidate_sha.slice(0, 8)})</div>
                        {afterSrc ? <img src={afterSrc} alt="After" className="max-h-72 w-full object-contain" /> : <Hint>Candidate unavailable or expired.</Hint>}
                      </div>
                    </div>
                  )}

                  {mode === "slider" && beforeSrc && afterSrc && (
                    <div className="grid gap-2">
                      <div className="relative overflow-hidden rounded-lg border">
                        <img src={afterSrc} alt="After" className="block max-h-80 w-full object-contain" />
                        <div className="pointer-events-none absolute inset-0 overflow-hidden" style={{ clipPath: `inset(0 ${100 - sliderPos}% 0 0)` }}>
                          <img src={beforeSrc} alt="Before" className="block max-h-80 w-full object-contain" />
                        </div>
                      </div>
                      <input type="range" min={0} max={100} value={sliderPos} onChange={(e) => setSliderPos(Number(e.target.value))} aria-label="Slider split" />
                    </div>
                  )}

                  {(mode === "diff" || mode === "heatmap") && (
                    <div className="rounded-lg border p-2">
                      <div className="text-muted-foreground mb-1 text-[11px]">{mode === "heatmap" ? "Heatmap" : "Pixel diff"} ({active.changed_percent.toFixed(2)}%)</div>
                      {(mode === "heatmap" ? heatSrc : diffSrc) ? (
                        <img src={(mode === "heatmap" ? heatSrc : diffSrc)!} alt={mode} className="max-h-80 w-full object-contain" />
                      ) : (
                        <Hint>Diff artifact unavailable.</Hint>
                      )}
                    </div>
                  )}

                  {mode === "overlay" && beforeSrc && afterSrc && (
                    <div className="grid gap-2">
                      <div className="relative overflow-hidden rounded-lg border">
                        <img src={beforeSrc} alt="Before" className="block max-h-80 w-full object-contain" />
                        <img src={afterSrc} alt="After overlay" className="pointer-events-none absolute inset-0 h-full w-full object-contain" style={{ opacity: opacity / 100 }} />
                      </div>
                      <input type="range" min={0} max={100} value={opacity} onChange={(e) => setOpacity(Number(e.target.value))} aria-label="Overlay opacity" />
                    </div>
                  )}
                </div>
              )}

              <div className="grid gap-2 text-xs md:grid-cols-3">
                <div className="rounded-lg border p-2.5">
                  <div className="flex items-center gap-1 font-medium"><CheckCircle2 className="size-3.5" /> Functional Tests</div>
                  <p className="text-muted-foreground mt-1">
                    {report.scenario_results.filter((s) => s.outcome === "PASSED").length}/{report.scenario_results.length} passed
                  </p>
                </div>
                <div className="rounded-lg border p-2.5">
                  <div className="flex items-center gap-1 font-medium"><AlertTriangle className="size-3.5" /> Accessibility</div>
                  <p className="text-muted-foreground mt-1">
                    {report.accessibility.new_violations.length} new · {report.accessibility.preexisting_violations.length} pre-existing
                  </p>
                </div>
                <div className="rounded-lg border p-2.5">
                  <div className="flex items-center gap-1 font-medium"><Eye className="size-3.5" /> AI Visual Analysis</div>
                  <p className="text-muted-foreground mt-1">
                    {report.ai_analysis.available ? report.ai_analysis.summary : (report.ai_analysis.fallback_reason || "Unavailable")}
                  </p>
                </div>
              </div>

              {report.status === "APPROVAL_REQUIRED" && (
                <div className="flex flex-wrap items-center gap-2 rounded-lg border p-3">
                  <Input
                    value={approveReason}
                    onChange={(e) => setApproveReason(e.target.value)}
                    placeholder="Reason for approving intentional visual changes"
                    className="min-w-60 flex-1"
                  />
                  <AsyncButton
                    size="xs"
                    onClick={async () => {
                      try {
                        await approvePullVisual(repo.trim(), prNumber, {
                          head_sha: report.revision.head_sha,
                          baseline_sha: report.revision.base_sha,
                          evidence_digest: report.evidence_digest,
                          reason: approveReason.trim(),
                        });
                        toastOk("Visual changes approved");
                        setApproveReason("");
                        await load(selectedHead || undefined);
                      } catch (e) {
                        toastErr("Approval failed", errText(e));
                      }
                    }}
                  >
                    <ShieldCheck /> Approve visual changes
                  </AsyncButton>
                </div>
              )}
            </>
          )}
        </div>
      )}
    </Section>
  );
}
