/**
 * Desktop Visual Changes panel (Section 13 parity with web VisualChangesPanel).
 *
 * Uses the shared backend visual verification contract, supports side-by-side,
 * draggable slider, diff, heatmap, overlay, and fullscreen zoom/pan inspection,
 * route/viewport/changed-only filters, historical head switcher, re-verify, and
 * SHA-bound human approvals with authenticated blob-URL artifact loading and
 * strict stale-response invalidation across PR/backend/token changes.
 */
import * as React from "react";
import { CheckCircle2, Eye, Maximize2, RefreshCw, ShieldCheck, AlertTriangle, X, ZoomIn, ZoomOut } from "lucide-react";
import { AsyncButton, Hint, InlineNotice, Section } from "@/components/common";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  approvePullVisual,
  fetchVisualArtifactObjectUrl,
  getPullVisual,
  triggerPullVisualVerify,
  type DesktopPullVisualResponse,
  type DesktopVisualArtifactRef,
  type DesktopVisualCheckpoint,
} from "@/lib/api";
import { useApp } from "@/lib/store";
import { toastErr, toastOk } from "@/lib/toast";
import { errText } from "@/lib/tauri";

type CompareMode = "side-by-side" | "slider" | "diff" | "heatmap" | "overlay";
const FILTER_ALL = "";

function formatDeltaPct(v: number | null | undefined): string {
  return v == null ? "N/A" : `${v.toFixed(2)}%`;
}

function useDesktopArtifactUrl(
  artifact: DesktopVisualArtifactRef | null | undefined,
  scopeKey: string,
): { url: string | null; loading: boolean; error: string | null } {
  const [state, setState] = React.useState<{ url: string | null; loading: boolean; error: string | null }>({
    url: null,
    loading: false,
    error: null,
  });

  React.useEffect(() => {
    if (!artifact || artifact.expired) {
      setState({ url: null, loading: false, error: artifact?.expired ? "Artifact expired (metadata preserved)." : null });
      return;
    }
    if (!artifact.private_repo && artifact.public_url) {
      setState({ url: artifact.public_url, loading: false, error: null });
      return;
    }
    if (!artifact.authenticated_path) {
      setState({ url: null, loading: false, error: "Artifact unavailable." });
      return;
    }

    let cancelled = false;
    let objectUrl: string | null = null;
    const ctrl = new AbortController();
    setState({ url: null, loading: true, error: null });

    fetchVisualArtifactObjectUrl(artifact.authenticated_path, { signal: ctrl.signal })
      .then((u) => {
        if (cancelled) {
          URL.revokeObjectURL(u);
          return;
        }
        objectUrl = u;
        setState({ url: u, loading: false, error: null });
      })
      .catch((err) => {
        if (cancelled) return;
        setState({ url: null, loading: false, error: errText(err) });
      });

    return () => {
      cancelled = true;
      ctrl.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [artifact?.artifact_id, artifact?.authenticated_path, artifact?.expired, artifact?.private_repo, artifact?.public_url, scopeKey]);

  return state;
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
  const apiToken = useApp((s) => s.secrets.api);
  const scopeKey = `${backendUrl}|${apiToken ? "auth" : "anon"}|${apiToken.slice(-6)}`;

  const [data, setData] = React.useState<DesktopPullVisualResponse | null>(null);
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const [selectedHead, setSelectedHead] = React.useState("");
  const [mode, setMode] = React.useState<CompareMode>("side-by-side");
  const [routeFilter, setRouteFilter] = React.useState(FILTER_ALL);
  const [viewportFilter, setViewportFilter] = React.useState(FILTER_ALL);
  const [changedOnly, setChangedOnly] = React.useState(false);
  const [selectedId, setSelectedId] = React.useState("");
  const [sliderPos, setSliderPos] = React.useState(50);
  const [opacity, setOpacity] = React.useState(50);
  const [approveReason, setApproveReason] = React.useState("");
  const [inspectTarget, setInspectTarget] = React.useState<{ title: string; url: string } | null>(null);
  const [zoom, setZoom] = React.useState(1);
  const [pan, setPan] = React.useState({ x: 0, y: 0 });
  const dragRef = React.useRef<{ x: number; y: number; panX: number; panY: number } | null>(null);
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
    [apiToken, backendUrl, enabled, prNumber, repo],
  );

  React.useEffect(() => {
    // Clear prior PR/backend/session visual state immediately on scope change (stale-response safety)
    reqIdRef.current += 1;
    setData(null);
    setError(null);
    setSelectedHead("");
    setSelectedId("");
    setRouteFilter(FILTER_ALL);
    setViewportFilter(FILTER_ALL);
    setInspectTarget(null);
    if (enabled) void load();
  }, [apiToken, backendUrl, enabled, load, prNumber, repo]);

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
      if (routeFilter !== FILTER_ALL && c.route !== routeFilter) return false;
      if (viewportFilter !== FILTER_ALL && c.viewport !== viewportFilter) return false;
      if (changedOnly && c.classification === "UNCHANGED") return false;
      return true;
    });
  }, [changedOnly, report, routeFilter, viewportFilter]);

  const active: DesktopVisualCheckpoint | null =
    filtered.find((c) => c.evidence_id === selectedId) ?? filtered[0] ?? null;

  const beforeImg = useDesktopArtifactUrl(active?.before_artifact, scopeKey);
  const afterImg = useDesktopArtifactUrl(active?.after_artifact, scopeKey);
  const diffImg = useDesktopArtifactUrl(active?.diff_artifact, scopeKey);
  const hasDedicatedHeatmap = Boolean(active?.heatmap_artifact && !active.heatmap_artifact.expired);
  const heatImg = useDesktopArtifactUrl(active?.heatmap_artifact ?? active?.diff_artifact, scopeKey);

  const openInspect = (title: string, url: string | null) => {
    if (!url) return;
    setZoom(1);
    setPan({ x: 0, y: 0 });
    setInspectTarget({ title, url });
  };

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
                  const targetGen = reqIdRef.current;
                  try {
                    await triggerPullVisualVerify(repo.trim(), prNumber);
                    if (reqIdRef.current !== targetGen) return;
                    setSelectedHead("");
                    toastOk("Visual verification refreshed");
                    await load();
                  } catch (e) {
                    if (reqIdRef.current !== targetGen) return;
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
                  <option value={FILTER_ALL}>All routes</option>
                  {routes.map((r) => <option key={r} value={r}>{r}</option>)}
                </select>
                <select aria-label="Viewport filter" value={viewportFilter} onChange={(e) => setViewportFilter(e.target.value)} className="border-input bg-background h-7 rounded-md border px-2 text-xs">
                  <option value={FILTER_ALL}>All viewports</option>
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
                          {cp.viewport} · {cp.theme} · {formatDeltaPct(cp.changed_percent)} · {cp.classification}
                        </div>
                      </button>
                    ))}
                  </div>

                  {mode === "side-by-side" && (
                    <div className="grid gap-3 md:grid-cols-2">
                      <div className="rounded-lg border p-2">
                        <div className="mb-1 flex items-center justify-between text-[11px] text-muted-foreground">
                          <span>Before ({active.baseline_sha.slice(0, 8)})</span>
                          {beforeImg.url && (
                            <Button size="xs" variant="ghost" aria-label="Inspect Before fullscreen" onClick={() => openInspect(`Before (${active.route})`, beforeImg.url)}>
                              <Maximize2 className="size-3" /> Inspect
                            </Button>
                          )}
                        </div>
                        {beforeImg.url ? (
                          <img src={beforeImg.url} alt="Before" className="max-h-72 w-full object-contain" />
                        ) : (
                          <Hint>{beforeImg.loading ? "Loading baseline screenshot…" : (beforeImg.error || "Baseline unavailable or expired.")}</Hint>
                        )}
                      </div>
                      <div className="rounded-lg border p-2">
                        <div className="mb-1 flex items-center justify-between text-[11px] text-muted-foreground">
                          <span>After ({active.candidate_sha.slice(0, 8)})</span>
                          {afterImg.url && (
                            <Button size="xs" variant="ghost" aria-label="Inspect After fullscreen" onClick={() => openInspect(`After (${active.route})`, afterImg.url)}>
                              <Maximize2 className="size-3" /> Inspect
                            </Button>
                          )}
                        </div>
                        {afterImg.url ? (
                          <img src={afterImg.url} alt="After" className="max-h-72 w-full object-contain" />
                        ) : (
                          <Hint>{afterImg.loading ? "Loading candidate screenshot…" : (afterImg.error || "Candidate unavailable or expired.")}</Hint>
                        )}
                      </div>
                    </div>
                  )}

                  {mode === "slider" && (
                    beforeImg.url && afterImg.url ? (
                      <div className="grid gap-2">
                        <div className="relative overflow-hidden rounded-lg border">
                          <img src={afterImg.url} alt="After" className="block max-h-80 w-full object-contain" />
                          <div className="pointer-events-none absolute inset-0 overflow-hidden" style={{ clipPath: `inset(0 ${100 - sliderPos}% 0 0)` }}>
                            <img src={beforeImg.url} alt="Before" className="block max-h-80 w-full object-contain" />
                          </div>
                        </div>
                        <input type="range" min={0} max={100} value={sliderPos} onChange={(e) => setSliderPos(Number(e.target.value))} aria-label="Slider split" />
                      </div>
                    ) : (
                      <Hint>{beforeImg.error || afterImg.error || "Slider requires both baseline and candidate screenshots."}</Hint>
                    )
                  )}

                  {(mode === "diff" || mode === "heatmap") && (
                    <div className="rounded-lg border p-2">
                      <div className="mb-1 flex items-center justify-between text-[11px] text-muted-foreground">
                        <span>
                          {mode === "heatmap"
                            ? hasDedicatedHeatmap
                              ? "Perceptual diff heatmap"
                              : "Pixel diff (heatmap unavailable)"
                            : "Pixel diff"}{" "}
                          ({formatDeltaPct(active.changed_percent)})
                        </span>
                        {(mode === "heatmap" ? heatImg.url : diffImg.url) && (
                          <Button
                            size="xs"
                            variant="ghost"
                            aria-label={`Inspect ${mode} fullscreen`}
                            onClick={() => openInspect(`${mode === "heatmap" ? "Heatmap" : "Pixel diff"} (${active.route})`, mode === "heatmap" ? heatImg.url : diffImg.url)}
                          >
                            <Maximize2 className="size-3" /> Inspect
                          </Button>
                        )}
                      </div>
                      {(mode === "heatmap" ? heatImg.url : diffImg.url) ? (
                        <img src={(mode === "heatmap" ? heatImg.url : diffImg.url)!} alt={mode} className="max-h-80 w-full object-contain" />
                      ) : (
                        <Hint>
                          {(mode === "heatmap" ? heatImg.error : diffImg.error) || "Diff artifact unavailable."}
                        </Hint>
                      )}
                    </div>
                  )}

                  {mode === "overlay" && (
                    beforeImg.url && afterImg.url ? (
                      <div className="grid gap-2">
                        <div className="relative overflow-hidden rounded-lg border">
                          <img src={beforeImg.url} alt="Before" className="block max-h-80 w-full object-contain" />
                          <img src={afterImg.url} alt="After overlay" className="pointer-events-none absolute inset-0 h-full w-full object-contain" style={{ opacity: opacity / 100 }} />
                        </div>
                        <input type="range" min={0} max={100} value={opacity} onChange={(e) => setOpacity(Number(e.target.value))} aria-label="Overlay opacity" />
                      </div>
                    ) : (
                      <Hint>{beforeImg.error || afterImg.error || "Overlay requires both baseline and candidate screenshots."}</Hint>
                    )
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
                    {report.accessibility.scan_complete
                      ? `${report.accessibility.new_violations.length} new · ${report.accessibility.preexisting_violations.length} pre-existing`
                      : "Scan incomplete"}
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
                    maxLength={500}
                    value={approveReason}
                    onChange={(e) => setApproveReason(e.target.value)}
                    placeholder="Reason for approving intentional visual changes"
                    className="min-w-60 flex-1"
                  />
                  <AsyncButton
                    size="xs"
                    onClick={async () => {
                      const targetGen = reqIdRef.current;
                      const effectiveBaseline =
                        report.revision.comparison_strategy === "merge_base" && report.revision.merge_base_sha
                          ? report.revision.merge_base_sha
                          : report.revision.base_sha;
                      try {
                        await approvePullVisual(repo.trim(), prNumber, {
                          head_sha: report.revision.head_sha,
                          baseline_sha: effectiveBaseline,
                          evidence_digest: report.evidence_digest,
                          reason: approveReason.trim(),
                        });
                        if (reqIdRef.current !== targetGen) return;
                        toastOk("Visual changes approved");
                        setApproveReason("");
                        await load(selectedHead || undefined);
                      } catch (e) {
                        if (reqIdRef.current !== targetGen) return;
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

          {inspectTarget && (
            <div
              role="dialog"
              aria-modal="true"
              aria-label={inspectTarget.title}
              className="bg-background/95 fixed inset-0 z-50 flex flex-col gap-3 p-4 backdrop-blur-sm"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-sm font-medium">{inspectTarget.title}</span>
                <div className="flex items-center gap-1.5">
                  <Button size="xs" variant="outline" aria-label="Zoom out" onClick={() => setZoom((z) => Math.max(0.5, Number((z - 0.25).toFixed(2))))}>
                    <ZoomOut className="size-3.5" />
                  </Button>
                  <span className="min-w-12 text-center font-mono text-xs">{Math.round(zoom * 100)}%</span>
                  <Button size="xs" variant="outline" aria-label="Zoom in" onClick={() => setZoom((z) => Math.min(4, Number((z + 0.25).toFixed(2))))}>
                    <ZoomIn className="size-3.5" />
                  </Button>
                  <Button size="xs" variant="ghost" onClick={() => { setZoom(1); setPan({ x: 0, y: 0 }); }}>
                    Reset
                  </Button>
                  <Button size="xs" variant="outline" aria-label="Close fullscreen inspection" onClick={() => setInspectTarget(null)}>
                    <X className="size-3.5" /> Close
                  </Button>
                </div>
              </div>
              <div
                tabIndex={0}
                role="region"
                aria-label="Zoomable screenshot canvas. Drag or use arrow keys to pan."
                className="relative flex-1 cursor-grab overflow-hidden rounded-lg border bg-card focus:outline-none focus:ring-2 focus:ring-primary active:cursor-grabbing"
                onKeyDown={(e) => {
                  const step = e.shiftKey ? 100 : 40;
                  if (e.key === "Escape") setInspectTarget(null);
                  else if (e.key === "ArrowLeft") { e.preventDefault(); setPan((p) => ({ ...p, x: p.x + step })); }
                  else if (e.key === "ArrowRight") { e.preventDefault(); setPan((p) => ({ ...p, x: p.x - step })); }
                  else if (e.key === "ArrowUp") { e.preventDefault(); setPan((p) => ({ ...p, y: p.y + step })); }
                  else if (e.key === "ArrowDown") { e.preventDefault(); setPan((p) => ({ ...p, y: p.y - step })); }
                  else if (e.key === "+" || e.key === "=") { e.preventDefault(); setZoom((z) => Math.min(4, Number((z + 0.25).toFixed(2)))); }
                  else if (e.key === "-") { e.preventDefault(); setZoom((z) => Math.max(0.5, Number((z - 0.25).toFixed(2)))); }
                  else if (e.key === "0") { e.preventDefault(); setZoom(1); setPan({ x: 0, y: 0 }); }
                }}
                onPointerDown={(e) => {
                  dragRef.current = { x: e.clientX, y: e.clientY, panX: pan.x, panY: pan.y };
                }}
                onPointerMove={(e) => {
                  if (!dragRef.current || e.buttons !== 1) return;
                  setPan({
                    x: dragRef.current.panX + (e.clientX - dragRef.current.x),
                    y: dragRef.current.panY + (e.clientY - dragRef.current.y),
                  });
                }}
                onPointerUp={() => { dragRef.current = null; }}
              >
                <img
                  src={inspectTarget.url}
                  alt={inspectTarget.title}
                  draggable={false}
                  className="h-full w-full object-contain transition-transform duration-75"
                  style={{ transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})` }}
                />
              </div>
            </div>
          )}
        </div>
      )}
    </Section>
  );
}
