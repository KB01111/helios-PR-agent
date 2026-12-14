/**
 * Helios Visual Changes Dashboard Panel (Section 13).
 *
 * Interactive visual verification gallery integrated into the PR Intelligence
 * and PR Detail experience:
 * - Side-by-side, Draggable Slider (mouse/touch/keyboard), Pixel Diff,
 *   Heatmap, and Overlay (adjustable opacity) comparison modes
 * - Fullscreen inspection modal with Zoom (50%-400%) and Pan (drag + keyboard)
 * - Route, Viewport, Theme, Scenario, and Changed-only filters
 * - Functional UI test outcomes, Accessibility diff (new vs pre-existing),
 *   Browser runtime errors, AI visual analysis, exact SHA provenance,
 *   historical PR head switcher, manual re-verify, and SHA/digest-bound approval
 * - Explicit loading, empty, incomplete, expired, failed, stale, and
 *   permission-denied states
 * - Stale-response guard so switching PRs never flashes a prior PR's artifacts
 */
import {
  ArrowsClockwise,
  ArrowsOut,
  Bug,
  CheckCircle,
  Eye,
  Funnel,
  GitBranch,
  Image as ImageIcon,
  LockSimple,
  MagnifyingGlassMinus,
  MagnifyingGlassPlus,
  ShieldCheck,
  Sliders,
  Sparkle,
  Warning,
  X,
} from "@phosphor-icons/react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiError,
  useApi,
  type Api,
  type PullVisualResponse,
  type VisualArtifactRef,
  type VisualCheckpointEvidence,
  type VisualHistoryEntry,
  type VisualVerificationReport,
} from "@/lib/api";
import { createStaleResponseGuard } from "@/lib/pr-intelligence-model";
import {
  COMPARE_MODES,
  FILTER_ALL,
  classificationTone,
  filterVisualCheckpoints,
  formatPixelDelta,
  formatPixelPercent,
  humanizeLabel,
  visualStatusTone,
  type CompareMode,
} from "@/lib/visual-changes-model";
import {
  Badge,
  Button,
  Card,
  CodeChip,
  Dialog,
  Empty,
  Input,
  Select,
  Skeleton,
  StatusPill,
  Switch,
  cn,
  relTime,
} from "./ui";

export { COMPARE_MODES, classificationTone, filterVisualCheckpoints, humanizeLabel, visualStatusTone, type CompareMode };

/** Securely resolve an artifact image (uses authenticated fetch -> Blob URL for private repos). */
function useArtifactImage(ref: VisualArtifactRef | null | undefined, api: Api) {
  const [state, setState] = useState<{
    url: string | null;
    loading: boolean;
    expired: boolean;
    forbidden: boolean;
    error: string | null;
  }>({
    url: null,
    loading: false,
    expired: Boolean(ref?.expired),
    forbidden: false,
    error: null,
  });

  useEffect(() => {
    if (!ref) {
      setState({ url: null, loading: false, expired: false, forbidden: false, error: null });
      return;
    }
    if (ref.expired) {
      setState({ url: null, loading: false, expired: true, forbidden: false, error: "Image binary expired (metadata preserved)." });
      return;
    }
    if (!ref.private_repo && ref.public_url) {
      setState({ url: ref.public_url, loading: false, expired: false, forbidden: false, error: null });
      return;
    }
    if (!ref.authenticated_path) {
      setState({ url: null, loading: false, expired: false, forbidden: false, error: "Artifact path unavailable." });
      return;
    }

    const ctrl = new AbortController();
    let createdBlobUrl: string | null = null;
    setState({ url: null, loading: true, expired: false, forbidden: false, error: null });

    void api
      .fetchVisualArtifact(ref.authenticated_path, ctrl.signal)
      .then((res) => {
        if (ctrl.signal.aborted) {
          if (res.blobUrl) URL.revokeObjectURL(res.blobUrl);
          return;
        }
        if (res.blobUrl) {
          createdBlobUrl = res.blobUrl;
          setState({ url: res.blobUrl, loading: false, expired: false, forbidden: false, error: null });
        } else {
          setState({
            url: null,
            loading: false,
            expired: Boolean(res.expired),
            forbidden: Boolean(res.forbidden),
            error: res.error ?? "Could not load visual artifact.",
          });
        }
      })
      .catch(() => {
        if (!ctrl.signal.aborted) {
          setState({ url: null, loading: false, expired: false, forbidden: false, error: "Failed to load artifact." });
        }
      });

    return () => {
      ctrl.abort();
      if (createdBlobUrl) URL.revokeObjectURL(createdBlobUrl);
    };
  }, [api, ref?.artifact_id, ref?.authenticated_path, ref?.expired, ref?.private_repo, ref?.public_url]);

  return state;
}

function ArtifactFrame({
  label,
  artifact,
  api,
  onInspect,
  emptyLabel = "Not captured",
}: {
  label: string;
  artifact: VisualArtifactRef | null | undefined;
  api: Api;
  onInspect?: (url: string, title: string) => void;
  emptyLabel?: string;
}) {
  const img = useArtifactImage(artifact, api);
  return (
    <figure className="flex flex-col overflow-hidden rounded-lg border border-border/80 bg-surface-subtle/50">
      <figcaption className="flex items-center justify-between gap-2 border-b border-border/70 bg-card/70 px-3 py-1.5 text-[11px] font-medium text-muted-foreground">
        <span>{label}</span>
        <div className="flex items-center gap-1.5">
          {artifact?.width && artifact?.height && (
            <span className="font-mono text-[10px]">
              {artifact.width}×{artifact.height}
            </span>
          )}
          {img.url && onInspect && (
            <button
              type="button"
              onClick={() => onInspect(img.url!, label)}
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] text-foreground hover:bg-muted focus-visible:outline-2 focus-visible:outline-primary"
              aria-label={`Inspect ${label} fullscreen`}
            >
              <ArrowsOut className="size-3" /> Fullscreen
            </button>
          )}
        </div>
      </figcaption>
      <div className="relative flex min-h-44 items-center justify-center bg-background/60 p-2">
        {img.loading ? (
          <Skeleton className="h-44 w-full" />
        ) : img.expired ? (
          <div className="grid justify-items-center gap-1 p-4 text-center text-xs text-warning" data-testid="artifact-expired">
            <Warning className="size-5" />
            <span className="font-medium">Image expired</span>
            <span className="text-[11px] text-muted-foreground">
              Metadata &amp; hash ({artifact?.content_hash.slice(0, 10)}) preserved
            </span>
          </div>
        ) : img.forbidden ? (
          <div className="grid justify-items-center gap-1 p-4 text-center text-xs text-destructive" data-testid="artifact-forbidden">
            <LockSimple className="size-5" />
            <span className="font-medium">Access denied</span>
          </div>
        ) : img.url ? (
          <img
            src={img.url}
            alt={label}
            className="max-h-[420px] w-full rounded object-contain"
          />
        ) : (
          <div className="grid justify-items-center gap-1 p-4 text-center text-xs text-muted-foreground">
            <ImageIcon className="size-5 opacity-60" />
            <span>{img.error || emptyLabel}</span>
          </div>
        )}
      </div>
    </figure>
  );
}

/** Interactive Before/After comparison viewer with Slider, Side-by-side, Diff, Heatmap, Overlay & Fullscreen Zoom/Pan. */
function CheckpointComparator({
  checkpoint,
  mode,
  api,
}: {
  checkpoint: VisualCheckpointEvidence;
  mode: CompareMode;
  api: Api;
}) {
  const before = useArtifactImage(checkpoint.before_artifact, api);
  const after = useArtifactImage(checkpoint.after_artifact, api);

  const [sliderPos, setSliderPos] = useState(50);
  const [overlayOpacity, setOverlayOpacity] = useState(50);
  const [fullscreen, setFullscreen] = useState<{ url: string; title: string } | null>(null);
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const dragStartRef = useRef<{ x: number; y: number; panX: number; panY: number } | null>(null);
  const sliderContainerRef = useRef<HTMLDivElement | null>(null);

  const openInspect = (url: string, title: string) => {
    setZoom(1);
    setPan({ x: 0, y: 0 });
    setFullscreen({ url, title });
  };

  const updateSliderFromClientX = (clientX: number) => {
    const el = sliderContainerRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0) return;
    const pct = Math.max(0, Math.min(100, ((clientX - rect.left) / rect.width) * 100));
    setSliderPos(Math.round(pct));
  };

  return (
    <div className="grid gap-3" data-testid={`checkpoint-viewer-${checkpoint.checkpoint_id}`}>
      {mode === "side-by-side" && (
        <div className="grid gap-3 md:grid-cols-2">
          <ArtifactFrame
            label={`Before (${checkpoint.baseline_sha.slice(0, 8) || "baseline"})`}
            artifact={checkpoint.before_artifact}
            api={api}
            onInspect={openInspect}
            emptyLabel={
              checkpoint.classification === "NEWLY_INTRODUCED_UI"
                ? "New UI surface — no baseline counterpart"
                : "Baseline unavailable"
            }
          />
          <ArtifactFrame
            label={`After (${checkpoint.candidate_sha.slice(0, 8) || "head"})`}
            artifact={checkpoint.after_artifact}
            api={api}
            onInspect={openInspect}
            emptyLabel={
              checkpoint.classification === "REMOVED_UI"
                ? "UI surface removed in candidate"
                : "Candidate unavailable"
            }
          />
        </div>
      )}

      {mode === "slider" && (
        <div className="grid gap-2">
          {before.url && after.url ? (
            <>
              <div
                ref={sliderContainerRef}
                className="relative mx-auto w-full max-w-4xl select-none overflow-hidden rounded-lg border border-border bg-background touch-none"
                data-testid="visual-slider-stage"
                onPointerDown={(e) => {
                  (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
                  updateSliderFromClientX(e.clientX);
                }}
                onPointerMove={(e) => {
                  if (e.buttons === 1) updateSliderFromClientX(e.clientX);
                }}
              >
                <img src={after.url} alt="After candidate screenshot" className="block max-h-[480px] w-full object-contain" />
                <div
                  className="pointer-events-none absolute inset-0 overflow-hidden"
                  style={{ clipPath: `inset(0 ${100 - sliderPos}% 0 0)` }}
                >
                  <img src={before.url} alt="Before baseline screenshot" className="block max-h-[480px] w-full object-contain" />
                </div>
                <div
                  className="pointer-events-none absolute inset-y-0 w-0.5 bg-primary shadow-[0_0_0_1px_rgba(0,0,0,0.4)]"
                  style={{ left: `${sliderPos}%` }}
                >
                  <div className="absolute top-1/2 -left-3.5 flex size-7 -translate-y-1/2 items-center justify-center rounded-full border border-primary bg-card text-[10px] font-bold text-primary shadow">
                    ↔
                  </div>
                </div>
                <span className="pointer-events-none absolute top-2 left-2 rounded bg-background/85 px-2 py-0.5 text-[10px] font-medium text-foreground">
                  Before
                </span>
                <span className="pointer-events-none absolute top-2 right-2 rounded bg-background/85 px-2 py-0.5 text-[10px] font-medium text-foreground">
                  After
                </span>
              </div>
              <div className="flex items-center gap-3 px-1 text-xs">
                <label htmlFor={`slider-${checkpoint.evidence_id}`} className="text-muted-foreground">
                  Split position
                </label>
                <input
                  id={`slider-${checkpoint.evidence_id}`}
                  type="range"
                  min={0}
                  max={100}
                  value={sliderPos}
                  onChange={(e) => setSliderPos(Number(e.target.value))}
                  aria-label="Before and after comparison slider"
                  className="flex-1 accent-primary"
                />
                <span className="w-10 text-right font-mono tabular-nums">{sliderPos}%</span>
                <Button size="xs" variant="outline" onClick={() => openInspect(after.url!, "After (Fullscreen)")}>
                  <ArrowsOut /> Fullscreen
                </Button>
              </div>
            </>
          ) : (
            <div className="rounded-lg border border-border/80 bg-surface-subtle/50 p-4 text-xs text-muted-foreground">
              Slider comparison requires both baseline and candidate screenshots. Showing available views below.
              <div className="mt-3 grid gap-3 md:grid-cols-2">
                <ArtifactFrame label="Before" artifact={checkpoint.before_artifact} api={api} onInspect={openInspect} />
                <ArtifactFrame label="After" artifact={checkpoint.after_artifact} api={api} onInspect={openInspect} />
              </div>
            </div>
          )}
        </div>
      )}

      {mode === "diff" && (
        <div className="grid gap-3 md:grid-cols-2">
          <ArtifactFrame
            label={`Pixel diff (${formatPixelDelta(checkpoint)})`}
            artifact={checkpoint.diff_artifact}
            api={api}
            onInspect={openInspect}
            emptyLabel="Diff image unavailable for this checkpoint"
          />
          <ArtifactFrame
            label="After (Candidate)"
            artifact={checkpoint.after_artifact}
            api={api}
            onInspect={openInspect}
          />
        </div>
      )}

      {mode === "heatmap" && (
        <div className="grid gap-3 md:grid-cols-2">
          <ArtifactFrame
            label={checkpoint.heatmap_artifact ? "Perceptual diff heatmap" : "Pixel diff (heatmap unavailable)"}
            artifact={checkpoint.heatmap_artifact ?? checkpoint.diff_artifact}
            api={api}
            onInspect={openInspect}
            emptyLabel="Heatmap unavailable for this checkpoint"
          />
          <ArtifactFrame
            label="After (Candidate)"
            artifact={checkpoint.after_artifact}
            api={api}
            onInspect={openInspect}
          />
        </div>
      )}

      {mode === "overlay" && (
        <div className="grid gap-2">
          {before.url && after.url ? (
            <>
              <div className="relative mx-auto w-full max-w-4xl overflow-hidden rounded-lg border border-border bg-background" data-testid="visual-overlay-stage">
                <img src={before.url} alt="Before baseline base layer" className="block max-h-[480px] w-full object-contain" />
                <img
                  src={after.url}
                  alt="After candidate overlay layer"
                  className="pointer-events-none absolute inset-0 h-full w-full object-contain"
                  style={{ opacity: overlayOpacity / 100 }}
                />
              </div>
              <div className="flex items-center gap-3 px-1 text-xs">
                <label htmlFor={`opacity-${checkpoint.evidence_id}`} className="text-muted-foreground">
                  Candidate overlay opacity
                </label>
                <input
                  id={`opacity-${checkpoint.evidence_id}`}
                  type="range"
                  min={0}
                  max={100}
                  value={overlayOpacity}
                  onChange={(e) => setOverlayOpacity(Number(e.target.value))}
                  aria-label="Candidate overlay opacity"
                  className="flex-1 accent-primary"
                />
                <span className="w-10 text-right font-mono tabular-nums">{overlayOpacity}%</span>
              </div>
            </>
          ) : (
            <p className="rounded-lg border border-border/80 bg-surface-subtle/50 p-4 text-xs text-muted-foreground">
              Overlay mode requires both baseline and candidate screenshots.
            </p>
          )}
        </div>
      )}

      {/* Fullscreen Zoom & Pan Inspection Dialog */}
      <Dialog
        open={Boolean(fullscreen)}
        onClose={() => setFullscreen(null)}
        title={fullscreen?.title || "Visual inspection"}
        wide
      >
        {fullscreen && (
          <div className="grid gap-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <Button size="xs" variant="outline" onClick={() => setZoom((z) => Math.max(0.5, Number((z - 0.25).toFixed(2))))} aria-label="Zoom out">
                  <MagnifyingGlassMinus /> Zoom out
                </Button>
                <span className="min-w-12 text-center font-mono text-xs tabular-nums">{Math.round(zoom * 100)}%</span>
                <Button size="xs" variant="outline" onClick={() => setZoom((z) => Math.min(4, Number((z + 0.25).toFixed(2))))} aria-label="Zoom in">
                  <MagnifyingGlassPlus /> Zoom in
                </Button>
                <Button size="xs" variant="ghost" onClick={() => { setZoom(1); setPan({ x: 0, y: 0 }); }}>
                  Reset
                </Button>
              </div>
              <span className="text-[11px] text-muted-foreground">
                Drag image or use arrow keys to pan · +/- to zoom · 0 to reset
              </span>
            </div>
            <div
              tabIndex={0}
              role="region"
              aria-label="Zoomable screenshot canvas. Use arrow keys to pan, plus and minus to zoom, 0 to reset."
              className="relative h-[68vh] cursor-grab overflow-hidden rounded-lg border border-border bg-background focus:outline-none focus:ring-2 focus:ring-primary active:cursor-grabbing"
              data-testid="visual-fullscreen-canvas"
              onKeyDown={(e) => {
                const step = e.shiftKey ? 100 : 40;
                if (e.key === "ArrowLeft") {
                  e.preventDefault();
                  setPan((p) => ({ ...p, x: p.x + step }));
                } else if (e.key === "ArrowRight") {
                  e.preventDefault();
                  setPan((p) => ({ ...p, x: p.x - step }));
                } else if (e.key === "ArrowUp") {
                  e.preventDefault();
                  setPan((p) => ({ ...p, y: p.y + step }));
                } else if (e.key === "ArrowDown") {
                  e.preventDefault();
                  setPan((p) => ({ ...p, y: p.y - step }));
                } else if (e.key === "+" || e.key === "=") {
                  e.preventDefault();
                  setZoom((z) => Math.min(4, Number((z + 0.25).toFixed(2))));
                } else if (e.key === "-") {
                  e.preventDefault();
                  setZoom((z) => Math.max(0.5, Number((z - 0.25).toFixed(2))));
                } else if (e.key === "0") {
                  e.preventDefault();
                  setZoom(1);
                  setPan({ x: 0, y: 0 });
                }
              }}
              onPointerDown={(e) => {
                dragStartRef.current = { x: e.clientX, y: e.clientY, panX: pan.x, panY: pan.y };
              }}
              onPointerMove={(e) => {
                if (!dragStartRef.current || e.buttons !== 1) return;
                setPan({
                  x: dragStartRef.current.panX + (e.clientX - dragStartRef.current.x),
                  y: dragStartRef.current.panY + (e.clientY - dragStartRef.current.y),
                });
              }}
              onPointerUp={() => {
                dragStartRef.current = null;
              }}
            >
              <img
                src={fullscreen.url}
                alt={fullscreen.title}
                draggable={false}
                className="h-full w-full object-contain transition-transform duration-75"
                style={{ transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})` }}
              />
            </div>
          </div>
        )}
      </Dialog>
    </div>
  );
}

export interface VisualChangesPanelProps {
  repo: string;
  prNumber: number;
  liveHeadSha?: string | null;
  headFreshnessUnknown?: boolean;
  onActionComplete?: () => void | Promise<void>;
  apiOverride?: Api;
  initialData?: PullVisualResponse | null;
}

export function VisualChangesPanel({
  repo,
  prNumber,
  liveHeadSha,
  headFreshnessUnknown = false,
  onActionComplete,
  apiOverride,
  initialData,
}: VisualChangesPanelProps) {
  const hookApi = useApi();
  const api = apiOverride ?? hookApi;

  const guardRef = useRef<ReturnType<typeof createStaleResponseGuard> | null>(null);
  if (!guardRef.current) guardRef.current = createStaleResponseGuard();

  const [data, setData] = useState<PullVisualResponse | null>(initialData ?? null);
  const [loading, setLoading] = useState(!initialData);
  const [errorStatus, setErrorStatus] = useState<number | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [selectedHead, setSelectedHead] = useState<string>("");

  // Interactive filters & viewer controls
  const [compareMode, setCompareMode] = useState<CompareMode>("side-by-side");
  const [routeFilter, setRouteFilter] = useState<string>(FILTER_ALL);
  const [viewportFilter, setViewportFilter] = useState<string>(FILTER_ALL);
  const [themeFilter, setThemeFilter] = useState<string>(FILTER_ALL);
  const [scenarioFilter, setScenarioFilter] = useState<string>(FILTER_ALL);
  const [changedOnly, setChangedOnly] = useState<boolean>(false);
  const [selectedCheckpointId, setSelectedCheckpointId] = useState<string>("");

  // Operator actions
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<{ tone: "info" | "danger"; text: string } | null>(null);
  const [approveOpen, setApproveOpen] = useState(false);
  const [approveReason, setApproveReason] = useState("");
  const [approveError, setApproveError] = useState<string | null>(null);

  const prKey = `${repo}#${prNumber}`;

  const loadVisual = useCallback(
    async (headSha?: string) => {
      const guard = guardRef.current!;
      const { token, signal } = guard.begin(`${prKey}:${headSha || "latest"}`);
      setLoading(true);
      setErrorStatus(null);
      setErrorMsg(null);
      try {
        const res = await api.pullVisual(repo, prNumber, { headSha: headSha || undefined, signal });
        if (!guard.isCurrent(token)) return;
        setData(res);
        setLoading(false);
      } catch (err) {
        if (!guard.isCurrent(token)) return;
        if (err instanceof ApiError) {
          setErrorStatus(err.status);
          setErrorMsg(err.message);
        } else {
          setErrorMsg(err instanceof Error ? err.message : "Could not load visual verification evidence.");
        }
        setData(null);
        setLoading(false);
      }
    },
    [api, prKey, prNumber, repo],
  );

  useEffect(() => {
    if (initialData && initialData.repo === repo && initialData.pr_number === prNumber) {
      setData(initialData);
      setLoading(false);
      return;
    }
    // Immediately clear prior PR artifacts when switching PRs (prevents cross-PR flicker/leak)
    setData(null);
    setSelectedHead("");
    setSelectedCheckpointId("");
    setRouteFilter(FILTER_ALL);
    setViewportFilter(FILTER_ALL);
    setThemeFilter(FILTER_ALL);
    setScenarioFilter(FILTER_ALL);
    setApproveOpen(false);
    setApproveError(null);
    void loadVisual();
    return () => {
      guardRef.current?.invalidate();
    };
  }, [initialData, loadVisual, prNumber, repo]);

  const report: VisualVerificationReport | null = data?.report ?? null;
  const history: VisualHistoryEntry[] = data?.history ?? [];

  const headUnknown = Boolean(headFreshnessUnknown || liveHeadSha === null);
  const matchesLiveHead = Boolean(
    !headUnknown &&
      (!liveHeadSha ||
        !report ||
        !report.revision.head_sha ||
        report.revision.head_sha.toLowerCase() === liveHeadSha.toLowerCase()),
  );

  const isStaleHead = Boolean(report && liveHeadSha && !headUnknown && !matchesLiveHead && !selectedHead);

  const routes = useMemo(
    () => Array.from(new Set((report?.checkpoints ?? []).map((c) => c.route))).sort(),
    [report],
  );
  const viewports = useMemo(
    () => Array.from(new Set((report?.checkpoints ?? []).map((c) => c.viewport))).sort(),
    [report],
  );
  const themes = useMemo(
    () => Array.from(new Set((report?.checkpoints ?? []).map((c) => c.theme))).sort(),
    [report],
  );
  const scenarios = useMemo(
    () => Array.from(new Set((report?.checkpoints ?? []).map((c) => c.scenario_id))).sort(),
    [report],
  );

  const filteredCheckpoints = useMemo(
    () =>
      filterVisualCheckpoints(report?.checkpoints ?? [], {
        route: routeFilter,
        viewport: viewportFilter,
        theme: themeFilter,
        scenario: scenarioFilter,
        changedOnly,
      }),
    [changedOnly, report, routeFilter, scenarioFilter, themeFilter, viewportFilter],
  );

  const activeCheckpoint = useMemo(() => {
    if (!filteredCheckpoints.length) return null;
    return filteredCheckpoints.find((c) => c.evidence_id === selectedCheckpointId) ?? filteredCheckpoints[0];
  }, [filteredCheckpoints, selectedCheckpointId]);

  const triggerVerify = async () => {
    setBusyAction("verify");
    setActionMsg(null);
    try {
      const res = await api.triggerVisualVerify(repo, prNumber);
      setSelectedHead("");
      setActionMsg({ tone: "info", text: `Visual verification updated (${res.report.status}).` });
      await loadVisual();
      await onActionComplete?.();
    } catch (err) {
      setActionMsg({ tone: "danger", text: err instanceof Error ? err.message : "Failed to trigger visual verification." });
    } finally {
      setBusyAction(null);
    }
  };

  const submitApproval = async () => {
    if (!report || !matchesLiveHead) return;
    if (approveReason.length > 500) {
      setApproveError("Approval reason must be 500 characters or fewer.");
      return;
    }
    const effectiveBaseline =
      report.revision.comparison_strategy === "merge_base" && report.revision.merge_base_sha
        ? report.revision.merge_base_sha
        : report.revision.base_sha;
    setBusyAction("approve");
    setApproveError(null);
    setActionMsg(null);
    try {
      await api.approveVisual(repo, prNumber, {
        head_sha: report.revision.head_sha,
        baseline_sha: effectiveBaseline,
        evidence_digest: report.evidence_digest,
        reason: approveReason.trim(),
      });
      setApproveOpen(false);
      setApproveReason("");
      setApproveError(null);
      setActionMsg({ tone: "info", text: "Visual changes approved for this commit and evidence digest." });
      await loadVisual(selectedHead || undefined);
      await onActionComplete?.();
    } catch (err) {
      setApproveError(err instanceof Error ? err.message : "Approval failed. Reload evidence and retry.");
    } finally {
      setBusyAction(null);
    }
  };

  return (
    <Card className="p-5" id="visual" data-testid="visual-changes-panel">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="grid gap-1">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="flex items-center gap-2 text-sm font-semibold tracking-tight text-foreground">
              <Eye className="size-4 text-primary-ink" /> Visual Changes &amp; UI Verification
            </h2>
            {report && (
              <span data-testid="visual-status-pill">
                <StatusPill tone={visualStatusTone(report.status)}>
                  {humanizeLabel(report.status)}
                </StatusPill>
              </span>
            )}
            {report && <Badge tone="neutral">Policy: {report.policy_mode}</Badge>}
            {isStaleHead && <StatusPill tone="warning">Stale (newer PR head)</StatusPill>}
            {report && headUnknown && !selectedHead && (
              <span data-testid="visual-head-unknown">
                <StatusPill tone="warning">Head freshness unknown</StatusPill>
              </span>
            )}
          </div>
          {report && (
            <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
              <GitBranch className="size-3.5" aria-hidden="true" />
              <span>Baseline</span>
              <CodeChip>{report.revision.base_sha.slice(0, 10)}</CodeChip>
              <span>→ Candidate</span>
              <CodeChip tone="info">{report.revision.head_sha.slice(0, 10)}</CodeChip>
              <Badge>{report.revision.comparison_strategy}</Badge>
              {report.evidence_digest && (
                <span className="font-mono text-[11px]">digest {report.evidence_digest.slice(0, 10)}</span>
              )}
              {report.updated_at && <span className="font-mono text-[11px]">{relTime(report.updated_at)}</span>}
            </div>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {history.length > 1 && (
            <Select
              aria-label="Select historical PR head evidence"
              value={selectedHead || report?.revision.head_sha || ""}
              onChange={(e) => {
                const next = e.target.value;
                setSelectedHead(next);
                void loadVisual(next);
              }}
              className="h-8 text-xs"
            >
              {history.map((h) => (
                <option key={h.head_sha} value={h.head_sha}>
                  {h.head_sha.slice(0, 8)} · {humanizeLabel(h.status)}
                </option>
              ))}
            </Select>
          )}
          <Button size="xs" variant="outline" busy={busyAction === "verify"} onClick={() => void triggerVerify()}>
            <ArrowsClockwise /> Re-verify UI
          </Button>
          {report && report.status === "APPROVAL_REQUIRED" && matchesLiveHead && (
            <Button
              size="xs"
              variant="primary"
              onClick={() => {
                setApproveError(null);
                setApproveOpen(true);
              }}
            >
              <ShieldCheck /> Approve visual changes
            </Button>
          )}
        </div>
      </div>

      {actionMsg && (
        <div
          className={cn(
            "mt-3 flex items-center justify-between rounded-lg border px-3 py-2 text-xs",
            actionMsg.tone === "danger"
              ? "border-destructive/40 bg-destructive/10 text-destructive"
              : "border-info/40 bg-info/10 text-info",
          )}
        >
          <span>{actionMsg.text}</span>
          <button type="button" onClick={() => setActionMsg(null)} aria-label="Dismiss notice">
            <X className="size-3.5" />
          </button>
        </div>
      )}

      {/* Loading State */}
      {loading && (
        <div className="mt-4 grid gap-3" data-testid="visual-loading">
          <Skeleton className="h-10 w-full" />
          <div className="grid gap-3 md:grid-cols-2">
            <Skeleton className="h-56 w-full" />
            <Skeleton className="h-56 w-full" />
          </div>
        </div>
      )}

      {/* Permission Denied State (403) */}
      {!loading && errorStatus === 403 && (
        <div className="mt-4 flex items-start gap-3 rounded-lg border border-destructive/40 bg-destructive/10 p-4 text-xs" data-testid="visual-permission-denied">
          <LockSimple className="mt-0.5 size-4 shrink-0 text-destructive" />
          <div>
            <p className="font-semibold text-foreground">Permission denied</p>
            <p className="mt-0.5 text-muted-foreground">
              {errorMsg || "You do not have tenant authorization to view visual verification artifacts for this repository."}
            </p>
          </div>
        </div>
      )}

      {/* Generic Fetch Error State */}
      {!loading && errorMsg && errorStatus !== 403 && (
        <div className="mt-4 flex items-center justify-between gap-3 rounded-lg border border-destructive/40 bg-destructive/10 p-4 text-xs" data-testid="visual-error">
          <span>{errorMsg}</span>
          <Button size="xs" variant="outline" onClick={() => void loadVisual(selectedHead || undefined)}>
            Retry
          </Button>
        </div>
      )}

      {/* Empty / Not Run State */}
      {!loading && !errorMsg && !report && (
        <div className="mt-4" data-testid="visual-empty">
          <Empty
            title="No visual verification evidence yet"
            icon={<Eye className="size-5" />}
            action={
              <Button size="sm" variant="outline" busy={busyAction === "verify"} onClick={() => void triggerVerify()}>
                <ArrowsClockwise /> Run visual verification
              </Button>
            }
          >
            UI-impacting pull requests automatically capture before/after screenshots, pixel diffs, functional Playwright tests, and axe-core accessibility audits.
          </Empty>
        </div>
      )}

      {/* Main Evidence Body */}
      {!loading && report && (
        <div className="mt-4 grid gap-5">
          {/* Stale / Incomplete / Non-applicable Banners */}
          {report.status === "NOT_APPLICABLE" && (
            <div className="rounded-lg border border-border bg-surface-subtle/60 px-3.5 py-2.5 text-xs text-muted-foreground" data-testid="visual-not-applicable">
              {report.policy_mode === "off"
                ? "Visual verification is disabled for this repository (policy mode: off)."
                : "Confidently classified as a non-UI pull request — browser execution was skipped to save time and compute."}
            </div>
          )}

          {(report.status === "INCOMPLETE" || report.coverage.missing_reasons.length > 0) && (
            <div className="rounded-lg border border-warning/40 bg-warning/10 p-3 text-xs" data-testid="visual-incomplete-banner">
              <p className="font-semibold text-foreground">
                Coverage: {report.coverage.required_completed}/{report.coverage.required_planned} mandatory views completed
                {report.coverage.baseline_cache_hits > 0 ? ` · ${report.coverage.baseline_cache_hits} cached baseline hit(s)` : ""}
              </p>
              {report.coverage.missing_reasons.length > 0 && (
                <ul className="mt-1.5 list-disc space-y-0.5 pl-4 text-muted-foreground">
                  {report.coverage.missing_reasons.map((r, i) => (
                    <li key={i}>{r}</li>
                  ))}
                </ul>
              )}
            </div>
          )}

          {/* Runtime surface coverage badges */}
          {Object.keys(report.coverage.surface_coverage || {}).length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 text-xs">
              <span className="text-muted-foreground">Surfaces:</span>
              {Object.entries(report.coverage.surface_coverage).map(([surface, st]) => (
                <Badge key={surface} tone={st === "verified" ? "success" : "neutral"}>
                  {surface}: {st}
                </Badge>
              ))}
            </div>
          )}

          {/* Filters + Comparison Mode Toolbar */}
          {report.checkpoints.length > 0 && (
            <div className="grid gap-3 rounded-lg border border-border/80 bg-surface-subtle/50 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1" role="tablist" aria-label="Comparison mode">
                  {COMPARE_MODES.map((m) => (
                    <button
                      key={m.value}
                      type="button"
                      role="tab"
                      aria-selected={compareMode === m.value}
                      onClick={() => setCompareMode(m.value)}
                      className={cn(
                        "rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
                        compareMode === m.value
                          ? "bg-primary text-primary-foreground"
                          : "bg-card text-muted-foreground hover:text-foreground",
                      )}
                    >
                      {m.label}
                    </button>
                  ))}
                </div>
                <div className="flex items-center gap-2 text-xs">
                  <Switch label="Changed only" checked={changedOnly} onChange={setChangedOnly} />
                  <span className="text-muted-foreground">Changed only</span>
                </div>
              </div>

              <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
                <Select aria-label="Filter by route" value={routeFilter} onChange={(e) => setRouteFilter(e.target.value)} className="h-8 text-xs">
                  <option value={FILTER_ALL}>All routes ({routes.length})</option>
                  {routes.map((r) => (
                    <option key={r} value={r}>{r}</option>
                  ))}
                </Select>
                <Select aria-label="Filter by viewport" value={viewportFilter} onChange={(e) => setViewportFilter(e.target.value)} className="h-8 text-xs">
                  <option value={FILTER_ALL}>All viewports ({viewports.length})</option>
                  {viewports.map((v) => (
                    <option key={v} value={v}>{v}</option>
                  ))}
                </Select>
                <Select aria-label="Filter by theme" value={themeFilter} onChange={(e) => setThemeFilter(e.target.value)} className="h-8 text-xs">
                  <option value={FILTER_ALL}>All themes ({themes.length})</option>
                  {themes.map((t) => (
                    <option key={t} value={t}>{t}</option>
                  ))}
                </Select>
                <Select aria-label="Filter by scenario" value={scenarioFilter} onChange={(e) => setScenarioFilter(e.target.value)} className="h-8 text-xs">
                  <option value={FILTER_ALL}>All scenarios ({scenarios.length})</option>
                  {scenarios.map((s) => (
                    <option key={s} value={s}>{s}</option>
                  ))}
                </Select>
              </div>
            </div>
          )}

          {/* Checkpoint Selector Strip + Active Comparator */}
          {filteredCheckpoints.length > 0 && activeCheckpoint ? (
            <div className="grid gap-4">
              <div className="flex gap-2 overflow-x-auto pb-1" role="listbox" aria-label="Visual checkpoints">
                {filteredCheckpoints.map((cp) => {
                  const selected = cp.evidence_id === activeCheckpoint.evidence_id;
                  return (
                    <button
                      key={cp.evidence_id}
                      type="button"
                      role="option"
                      aria-selected={selected}
                      onClick={() => setSelectedCheckpointId(cp.evidence_id)}
                      className={cn(
                        "flex shrink-0 flex-col items-start gap-1 rounded-lg border px-3 py-2 text-left text-xs transition-colors",
                        selected
                          ? "border-primary bg-primary/10 text-foreground"
                          : "border-border/80 bg-card text-muted-foreground hover:text-foreground",
                      )}
                    >
                      <span className="font-mono font-medium text-foreground">{cp.route} · {cp.checkpoint_id}</span>
                      <div className="flex items-center gap-1.5">
                        <Badge tone={classificationTone(cp.classification)}>
                          {humanizeLabel(cp.classification)}
                        </Badge>
                        <span className="font-mono text-[10px]">
                          {cp.viewport} · {cp.theme} · {formatPixelPercent(cp.changed_percent)}
                        </span>
                      </div>
                    </button>
                  );
                })}
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge tone={classificationTone(activeCheckpoint.classification)}>
                    {humanizeLabel(activeCheckpoint.classification)}
                  </Badge>
                  <span className="font-mono">
                    {activeCheckpoint.changed_percent != null && activeCheckpoint.changed_pixels != null
                      ? `${activeCheckpoint.changed_percent.toFixed(2)}% (${activeCheckpoint.changed_pixels.toLocaleString()} / ${activeCheckpoint.total_pixels.toLocaleString()} px)`
                      : "Pixel delta unavailable (incomparable dimensions)"}
                  </span>
                  <span className="text-muted-foreground">
                    {activeCheckpoint.viewport} ({activeCheckpoint.width}×{activeCheckpoint.height}) · {activeCheckpoint.theme} · {activeCheckpoint.browser}
                  </span>
                  {activeCheckpoint.baseline_cache_hit && <Badge tone="info">Cached baseline</Badge>}
                </div>
                {activeCheckpoint.masks_applied.length > 0 && (
                  <span className="inline-flex items-center gap-1 text-[11px] text-muted-foreground">
                    <Sliders className="size-3" /> {activeCheckpoint.masks_applied.length} reviewed mask(s) applied
                  </span>
                )}
              </div>

              <CheckpointComparator checkpoint={activeCheckpoint} mode={compareMode} api={api} />
            </div>
          ) : report.checkpoints.length > 0 ? (
            <div className="flex items-center justify-between rounded-lg border border-border/80 bg-surface-subtle/50 p-4 text-xs text-muted-foreground">
              <span className="inline-flex items-center gap-1.5">
                <Funnel className="size-3.5" /> No checkpoints match the active filters.
              </span>
              <Button
                size="xs"
                variant="outline"
                onClick={() => {
                  setRouteFilter(FILTER_ALL);
                  setViewportFilter(FILTER_ALL);
                  setThemeFilter(FILTER_ALL);
                  setScenarioFilter(FILTER_ALL);
                  setChangedOnly(false);
                }}
              >
                Clear filters
              </Button>
            </div>
          ) : null}

          {/* Bottom 3-column deterministic & AI evidence summary */}
          <div className="grid gap-4 lg:grid-cols-3">
            {/* Functional UI Tests */}
            <section className="rounded-lg border border-border/80 bg-surface-subtle/40 p-3.5" aria-label="Functional UI tests">
              <h3 className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
                <CheckCircle className="size-3.5 text-primary-ink" /> Functional UI tests ({report.scenario_results.length})
              </h3>
              {report.scenario_results.length ? (
                <ul className="mt-2 grid gap-1.5 text-xs">
                  {report.scenario_results.map((s) => (
                    <li key={`${s.scenario_id}-${s.viewport}-${s.theme}-${s.browser}`} className="rounded border border-border/60 bg-card px-2.5 py-1.5">
                      <div className="flex items-center justify-between gap-2">
                        <span className="truncate font-mono text-[11px] text-foreground">{s.scenario_id}</span>
                        <Badge tone={s.outcome === "PASSED" ? "success" : s.outcome === "LIKELY_FLAKY" ? "warning" : "danger"}>
                          {s.outcome}
                        </Badge>
                      </div>
                      <p className="mt-0.5 text-[11px] text-muted-foreground">
                        {s.viewport} · {s.theme} · {s.browser}
                        {s.failure_reason ? ` — ${s.failure_reason}` : ""}
                      </p>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="mt-2 text-xs text-muted-foreground">No scenarios recorded.</p>
              )}
            </section>

            {/* Accessibility & Browser Errors */}
            <section className="rounded-lg border border-border/80 bg-surface-subtle/40 p-3.5" aria-label="Accessibility and runtime errors">
              <h3 className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
                <Bug className="size-3.5 text-warning" /> Accessibility &amp; Browser errors
              </h3>
              <div className="mt-2 grid gap-2 text-xs">
                <div className="flex flex-wrap gap-1.5">
                  <Badge
                    tone={
                      report.accessibility.blocking_new_violations > 0
                        ? "danger"
                        : report.accessibility.scan_complete
                          ? "success"
                          : "warning"
                    }
                  >
                    {report.accessibility.scan_complete
                      ? `${report.accessibility.new_violations.length} new a11y`
                      : report.accessibility.blocking_new_violations > 0
                        ? `${report.accessibility.blocking_new_violations} blocking a11y (scan incomplete)`
                        : "A11y scan incomplete"}
                  </Badge>
                  <Badge tone="neutral">{report.accessibility.preexisting_violations.length} pre-existing</Badge>
                  <Badge tone={report.browser_errors.some((e) => !e.intentional) ? "danger" : "neutral"}>
                    {report.browser_errors.filter((e) => !e.intentional).length} runtime error(s)
                  </Badge>
                </div>
                {report.accessibility.new_violations.slice(0, 4).map((v) => (
                  <div key={v.fingerprint} className="rounded border border-destructive/30 bg-destructive/5 px-2.5 py-1.5 text-[11px]">
                    <span className="font-semibold text-destructive">[{v.impact}] {v.rule_id}</span> — {v.help}
                  </div>
                ))}
                {report.browser_errors.filter((e) => !e.intentional).slice(0, 3).map((err, i) => (
                  <div key={i} className="rounded border border-warning/30 bg-warning/5 px-2.5 py-1.5 font-mono text-[11px] text-foreground">
                    [{err.kind}] {err.message}
                  </div>
                ))}
                <p className="text-[10px] leading-relaxed text-muted-foreground">
                  {report.accessibility.wcag_disclaimer}
                </p>
              </div>
            </section>

            {/* AI Visual Analysis */}
            <section className="rounded-lg border border-border/80 bg-surface-subtle/40 p-3.5" aria-label="AI visual analysis">
              <h3 className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
                <Sparkle className="size-3.5 text-primary-ink" /> AI Visual Analysis
              </h3>
              {report.ai_analysis.available ? (
                <div className="mt-2 grid gap-2 text-xs">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Badge tone={report.ai_analysis.verdict === "pass" ? "success" : report.ai_analysis.verdict === "fail" ? "danger" : "warning"}>
                      {report.ai_analysis.verdict}
                    </Badge>
                    <span className="font-mono text-[11px] text-muted-foreground">
                      score {report.ai_analysis.score}/100 · {report.ai_analysis.images_analyzed} image(s)
                    </span>
                  </div>
                  <p className="leading-relaxed text-foreground/90">{report.ai_analysis.summary}</p>
                  {report.ai_analysis.intent_assessment && (
                    <p className="text-[11px] text-muted-foreground">
                      <span className="font-medium text-foreground">Intent:</span> {report.ai_analysis.intent_assessment}
                    </p>
                  )}
                  {report.ai_analysis.advisory_observations.length > 0 && (
                    <ul className="list-disc space-y-1 pl-4 text-[11px] text-muted-foreground">
                      {report.ai_analysis.advisory_observations.slice(0, 3).map((o, idx) => (
                        <li key={idx}>[{o.severity}] {o.message}</li>
                      ))}
                    </ul>
                  )}
                </div>
              ) : (
                <p className="mt-2 text-xs text-muted-foreground">
                  {report.ai_analysis.fallback_reason || "AI visual analysis was not run; deterministic visual evidence is displayed above."}
                </p>
              )}
            </section>
          </div>
        </div>
      )}

      {/* Human Visual Approval Dialog */}
      <Dialog
        open={approveOpen}
        onClose={() => {
          setApproveOpen(false);
          setApproveError(null);
        }}
        title="Approve intentional visual changes"
      >
        {report && (
          <div className="grid gap-3 text-xs">
            <p className="text-muted-foreground">
              Approval is cryptographically bound to baseline <CodeChip>{report.revision.base_sha.slice(0, 10)}</CodeChip>,
              head <CodeChip>{report.revision.head_sha.slice(0, 10)}</CodeChip>, and evidence digest{" "}
              <CodeChip>{report.evidence_digest.slice(0, 12)}</CodeChip>. Any new commit invalidates this approval automatically.
            </p>
            <div className="grid gap-1">
              <Input
                aria-label="Approval reason"
                maxLength={500}
                placeholder="e.g., Intentional typography & header redesign reviewed across desktop and mobile"
                value={approveReason}
                onChange={(e) => {
                  setApproveReason(e.target.value);
                  if (approveError) setApproveError(null);
                }}
              />
              <div className="flex items-center justify-between gap-2 text-[11px]">
                {approveError ? (
                  <span role="alert" className="text-destructive">
                    {approveError}
                  </span>
                ) : (
                  <span className="text-muted-foreground">Optional context recorded in the audit log.</span>
                )}
                <span className="font-mono text-muted-foreground tabular-nums">{approveReason.length}/500</span>
              </div>
            </div>
            <div className="flex justify-end gap-2">
              <Button
                size="sm"
                variant="ghost"
                onClick={() => {
                  setApproveOpen(false);
                  setApproveError(null);
                }}
              >
                Cancel
              </Button>
              <Button
                size="sm"
                variant="primary"
                disabled={!matchesLiveHead || approveReason.length > 500}
                busy={busyAction === "approve"}
                onClick={() => void submitApproval()}
              >
                <ShieldCheck /> Confirm approval
              </Button>
            </div>
          </div>
        )}
      </Dialog>
    </Card>
  );
}
