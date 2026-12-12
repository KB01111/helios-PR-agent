import { ArrowSquareOut, CircleNotch, GitBranch, GitPullRequest, Sparkle } from "@phosphor-icons/react";
import { useEffect, useRef, useState } from "react";
import { Badge, Button, CodeChip, Dialog, Field, Input, Select, Switch, cn, relTime, useAction, useToast } from "@/components/ui";
import { isValidRepo, useApi, type RepoPull } from "@/lib/api";
import { trackReviewRun } from "@/lib/review-tracker";

export function ReviewPrDialog({
  open,
  onClose,
  repos,
  defaultRepo,
  onDone,
  onSettled,
}: {
  open: boolean;
  onClose: () => void;
  repos: string[];
  defaultRepo?: string;
  onDone?: (repo: string, prNumber: number) => void;
  /** Called once the queued review has finished (or failed), so the page can show its results. */
  onSettled?: (repo: string, prNumber: number) => void;
}) {
  const api = useApi();
  const toast = useToast();
  const { busy, run } = useAction();
  const repoOptions = defaultRepo && !repos.includes(defaultRepo) ? [defaultRepo, ...repos] : repos;
  const [repo, setRepo] = useState(defaultRepo || repos[0] || "__custom__");
  const [customRepo, setCustomRepo] = useState("");
  const [prNumber, setPrNumber] = useState("");
  const [forceFull, setForceFull] = useState(false);
  const [pulls, setPulls] = useState<RepoPull[]>([]);
  const [loadingPulls, setLoadingPulls] = useState(false);
  const [pullsError, setPullsError] = useState<string | null>(null);

  const effectiveRepo = (repo === "__custom__" ? customRepo : repo).trim();

  const prevReposLen = useRef(repos.length);

  useEffect(() => {
    if (!open) return;
    setRepo(defaultRepo || repos[0] || "__custom__");
    setPrNumber("");
    prevReposLen.current = repos.length;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, defaultRepo]);

  useEffect(() => {
    const wasEmpty = prevReposLen.current === 0;
    prevReposLen.current = repos.length;
    if (!open || defaultRepo || !wasEmpty || !repos.length) return;
    setRepo((current) => (!current || (current === "__custom__" && !customRepo) ? repos[0] : current));
  }, [open, defaultRepo, repos, customRepo]);

  useEffect(() => {
    if (!open || !isValidRepo(effectiveRepo)) {
      setPulls([]);
      setPullsError(null);
      return;
    }
    let cancelled = false;
    setLoadingPulls(true);
    setPullsError(null);
    api
      .repoPulls(effectiveRepo, "open")
      .then((res) => {
        if (cancelled) return;
        setPulls(res.items);
        if (res.items.length && !prNumber) setPrNumber(String(res.items[0].number));
      })
      .catch((err: Error) => {
        if (!cancelled) {
          setPulls([]);
          setPullsError(err.message);
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingPulls(false);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, effectiveRepo]);

  const num = Number(prNumber);
  const canRun = isValidRepo(effectiveRepo) && Number.isInteger(num) && num > 0;

  const submit = async () => {
    if (!canRun) return;
    const out = await run(
      "review-pr",
      () => api.review(effectiveRepo, num, forceFull),
      `Review started for ${effectiveRepo}#${num}. You will be notified when it finishes.`,
    );
    if (out) {
      if (out.run_id) {
        const repoName = effectiveRepo;
        trackReviewRun(api, out.run_id, `${repoName}#${num}`, toast, onSettled ? () => onSettled(repoName, num) : undefined, forceFull);
      }
      onDone?.(effectiveRepo, num);
      onClose();
    }
  };

  return (
    <Dialog
      open={open}
      onClose={onClose}
      title="Run PR review"
      description="Pick any open pull request to run a structured walkthrough, inline review, and merge-readiness check right now."
      wide
    >
      <div className="grid gap-4">
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Repository">
            <Select
              value={repo}
              onChange={(e) => {
                setRepo(e.target.value);
                setPrNumber("");
              }}
            >
              {repoOptions.map((r) => (
                <option key={r} value={r}>
                  {r}
                </option>
              ))}
              <option value="__custom__">Other repository (type owner/name)…</option>
            </Select>
          </Field>
          {repo === "__custom__" ? (
            <Field label="Custom repository" hint="owner/name">
              <Input
                value={customRepo}
                onChange={(e) => setCustomRepo(e.target.value)}
                placeholder="octocat/hello-world"
                className="font-mono"
                aria-invalid={!!customRepo && !isValidRepo(customRepo)}
              />
            </Field>
          ) : (
            <Field label="Pull request #" hint="Select below or enter any PR number">
              <Input
                value={prNumber}
                onChange={(e) => setPrNumber(e.target.value.replace(/\D+/g, ""))}
                inputMode="numeric"
                placeholder="42"
                className="font-mono"
              />
            </Field>
          )}
        </div>

        {repo === "__custom__" && (
          <Field label="Pull request #">
            <Input
              value={prNumber}
              onChange={(e) => setPrNumber(e.target.value.replace(/\D+/g, ""))}
              inputMode="numeric"
              placeholder="42"
              className="font-mono"
            />
          </Field>
        )}

        {isValidRepo(effectiveRepo) && (
          <div className="overflow-hidden rounded-xl border border-border bg-surface-subtle/60">
            <div className="flex items-center justify-between border-b border-border/80 px-3.5 py-2.5 text-xs">
              <span className="font-medium text-muted-foreground">
                Open pull requests in <span className="font-mono text-foreground">{effectiveRepo}</span>
              </span>
              {loadingPulls ? (
                <span className="inline-flex items-center gap-1.5 text-muted-foreground">
                  <CircleNotch className="size-3 animate-spin text-primary-ink" /> Loading…
                </span>
              ) : (
                <span className="font-mono text-[11px] text-muted-foreground">{pulls.length} open</span>
              )}
            </div>
            {pullsError ? (
              <p className="px-3.5 py-3 text-xs text-muted-foreground">
                Could not fetch open PRs ({pullsError}). You can still enter a PR number above.
              </p>
            ) : !loadingPulls && !pulls.length ? (
              <p className="px-3.5 py-4 text-center text-xs text-muted-foreground">No open pull requests found on GitHub for this repo.</p>
            ) : (
              <ul className="max-h-56 divide-y divide-border/70 overflow-y-auto">
                {pulls.map((p) => {
                  const active = String(p.number) === prNumber;
                  return (
                    <li key={p.number}>
                      <button
                        type="button"
                        onClick={() => setPrNumber(String(p.number))}
                        className={cn(
                          "flex w-full cursor-pointer items-center gap-3 px-3.5 py-2.5 text-left text-sm transition-colors",
                          active ? "bg-primary/10 text-foreground" : "hover:bg-accent/60",
                        )}
                      >
                        <GitPullRequest className={cn("size-4 shrink-0", active ? "text-primary-ink" : "text-muted-foreground")} />
                        <span className="min-w-0 flex-1">
                          <span className="flex items-center gap-2">
                            <span className="font-mono text-xs font-semibold text-primary-ink">#{p.number}</span>
                            <span className="truncate font-medium">{p.title}</span>
                          </span>
                          <span className="mt-1 flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                            <span>{p.author}</span>
                            <CodeChip icon={<GitBranch />} className="py-0 text-[11px]">
                              {p.head_ref} → {p.base_ref}
                            </CodeChip>
                            <span>{relTime(p.updated_at)}</span>
                          </span>
                        </span>
                        {p.draft && <Badge tone="neutral">draft</Badge>}
                        {p.url && (
                          <a
                            href={p.url}
                            target="_blank"
                            rel="noreferrer"
                            onClick={(e) => e.stopPropagation()}
                            className="rounded-md p-1 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
                            aria-label={`Open PR #${p.number} on GitHub`}
                          >
                            <ArrowSquareOut className="size-3.5" />
                          </a>
                        )}
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        )}

        <label className="flex cursor-pointer items-center justify-between gap-3 rounded-xl border border-border/80 bg-surface-subtle/50 px-4 py-3 text-sm">
          <div>
            <p className="font-medium text-foreground">Force full review</p>
            <p className="text-xs text-muted-foreground">Review the entire PR diff instead of only commits since the last review.</p>
          </div>
          <Switch checked={forceFull} onChange={setForceFull} label="Force full review" />
        </label>

        <div className="flex items-center justify-end gap-2 border-t border-border/80 pt-3">
          <Button variant="outline" onClick={onClose} disabled={busy === "review-pr"}>
            Cancel
          </Button>
          <Button disabled={!canRun} busy={busy === "review-pr"} onClick={submit}>
            <Sparkle /> Run review
          </Button>
        </div>
      </div>
    </Dialog>
  );
}
