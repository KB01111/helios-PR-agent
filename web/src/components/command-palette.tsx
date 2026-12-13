import {
  BookOpen,
  Brain,
  Gear,
  GitFork,
  GitPullRequest,
  MagnifyingGlass,
  Monitor,
  Moon,
  PlayCircle,
  Robot,
  Sparkle,
  SquaresFour,
  Sun,
  Users,
} from "@phosphor-icons/react";
import { useEffect, useMemo, useRef, useState } from "react";
import { FeaturePreviewBadge, cn } from "@/components/ui";
import { useApi, type InboxPR } from "@/lib/api";
import { navigate } from "@/lib/router";
import type { ThemeMode } from "@/lib/theme";

interface CommandItem {
  id: string;
  label: string;
  hint?: string;
  group: string;
  icon: typeof Robot;
  badge?: string;
  action: () => void;
}

export function CommandPalette({
  open,
  onClose,
  repos,
  onOpenReviewPr,
  theme,
  setTheme,
}: {
  open: boolean;
  onClose: () => void;
  repos: string[];
  onOpenReviewPr: () => void;
  theme: ThemeMode;
  setTheme: (t: ThemeMode) => void;
}) {
  const [query, setQuery] = useState("");
  const [idx, setIdx] = useState(0);
  const [pulls, setPulls] = useState<InboxPR[]>([]);
  const [pullsError, setPullsError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const api = useApi();

  useEffect(() => {
    if (open) {
      setQuery("");
      setIdx(0);
      setTimeout(() => inputRef.current?.focus(), 0);
    }
  }, [open]);

  // Real PR search: one open-PR fetch when the palette opens (the inbox
  // endpoint is already tenant-scoped), filtered locally as the user types.
  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setPullsError(null);
    api
      .inbox(undefined, "open")
      .then((res) => {
        if (!cancelled) setPulls(res.items ?? []);
      })
      .catch((err: Error) => {
        if (!cancelled) setPullsError(err.message);
      });
    return () => {
      cancelled = true;
    };
  }, [open, api]);

  const items = useMemo<CommandItem[]>(() => {
    const go = (path: string) => () => {
      navigate(path);
      onClose();
    };
    const base: CommandItem[] = [
      {
        id: "act-review",
        label: "Review a pull request…",
        hint: "Structured review + merge readiness",
        group: "Quick actions",
        icon: Sparkle,
        action: () => (onClose(), onOpenReviewPr()),
      },
      { id: "nav-overview", label: "Overview", hint: "Health, analytics & quota", group: "Review", icon: SquaresFour, action: go("/") },
      { id: "nav-inbox", label: "PR Inbox", hint: "Merge readiness & findings triage", group: "Review", icon: GitPullRequest, action: go("/inbox") },
      { id: "nav-runs", label: "Review Runs", hint: "Execution logs & approvals", group: "Review", icon: PlayCircle, action: go("/runs") },
      {
        id: "nav-wiki",
        label: "Repo Wiki",
        hint: "AI-maintained codebase docs",
        group: "Intelligence",
        icon: BookOpen,
        badge: "New",
        action: go("/wiki"),
      },
      {
        id: "nav-memory",
        label: "Memory",
        hint: "Rules, learnings, patterns & repo profile",
        group: "Intelligence",
        icon: Brain,
        action: go("/memory"),
      },
      { id: "nav-repos", label: "Repositories", hint: "Enable repos & edit .pragent.yaml", group: "Platform", icon: GitFork, action: go("/repos") },
      { id: "nav-agents", label: "Agents", hint: "Profiles, triggers & merge gates", group: "Platform", icon: Robot, action: go("/agents") },
      { id: "nav-team", label: "Team & access", hint: "Members, roles & audit log", group: "Platform", icon: Users, action: go("/team") },
      { id: "nav-settings", label: "Settings", hint: "AI model, secrets & GitHub App", group: "Platform", icon: Gear, action: go("/settings") },
      {
        id: "theme-light",
        label: "Theme: Light",
        hint: theme === "light" ? "Active" : undefined,
        group: "Appearance",
        icon: Sun,
        action: () => (setTheme("light"), onClose()),
      },
      {
        id: "theme-dark",
        label: "Theme: Dark",
        hint: theme === "dark" ? "Active" : undefined,
        group: "Appearance",
        icon: Moon,
        action: () => (setTheme("dark"), onClose()),
      },
      {
        id: "theme-system",
        label: "Theme: System",
        hint: theme === "system" ? "Active" : undefined,
        group: "Appearance",
        icon: Monitor,
        action: () => (setTheme("system"), onClose()),
      },
    ];
    for (const r of repos.slice(0, 15)) {
      base.push({
        id: `repo-inbox-${r}`,
        label: r,
        hint: "PR Inbox",
        group: "Repositories",
        icon: GitPullRequest,
        action: go(`/inbox?repo=${encodeURIComponent(r)}`),
      });
      base.push({
        id: `repo-wiki-${r}`,
        label: r,
        hint: "Repo Wiki",
        group: "Repositories",
        icon: BookOpen,
        action: go(`/wiki?repo=${encodeURIComponent(r)}`),
      });
      base.push({
        id: `repo-mem-${r}`,
        label: r,
        hint: "Memory",
        group: "Repositories",
        icon: Brain,
        action: go(`/memory?repo=${encodeURIComponent(r)}`),
      });
    }
    // Include all fetched open PRs so older PRs remain searchable; display limits apply after filtering.
    for (const pr of pulls) {
      base.push({
        id: `pr-${pr.repo}-${pr.pr_number}`,
        label: pr.title || `PR #${pr.pr_number}`,
        hint: `${pr.repo}#${pr.pr_number}${pr.author ? ` · ${pr.author}` : ""}`,
        group: "Pull requests",
        icon: GitPullRequest,
        action: go(`/pulls/${pr.repo.split("/").map(encodeURIComponent).join("/")}/${pr.pr_number}`),
      });
    }
    return base;
  }, [repos, pulls, onClose, onOpenReviewPr, theme, setTheme]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return items.slice(0, 15);
    return items
      .filter((it) => it.label.toLowerCase().includes(q) || (it.hint ?? "").toLowerCase().includes(q) || it.group.toLowerCase().includes(q))
      .slice(0, 18);
  }, [items, query]);

  const grouped = useMemo(() => {
    const groups: { name: string; entries: { item: CommandItem; flatIndex: number }[] }[] = [];
    const byName = new Map<string, { name: string; entries: { item: CommandItem; flatIndex: number }[] }>();
    filtered.forEach((item, flatIndex) => {
      let g = byName.get(item.group);
      if (!g) {
        g = { name: item.group, entries: [] };
        byName.set(item.group, g);
        groups.push(g);
      }
      g.entries.push({ item, flatIndex });
    });
    return groups;
  }, [filtered]);

  useEffect(() => {
    setIdx(0);
  }, [query]);

  if (!open) return null;

  return (
    <div
      className="animate-fade-in fixed inset-0 z-50 flex items-start justify-center bg-black/60 p-4 pt-[11vh] backdrop-blur-[2px]"
      onMouseDown={(e) => e.target === e.currentTarget && onClose()}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Quick command palette"
        className="animate-dialog-in surface-elevated-shadow w-full max-w-xl overflow-hidden rounded-xl border border-border bg-popover text-popover-foreground"
      >
        <div className="flex items-center gap-2.5 border-b border-border/80 px-4 py-3">
          <MagnifyingGlass className="size-4 shrink-0 text-primary-ink" />
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") onClose();
              else if (e.key === "ArrowDown") {
                e.preventDefault();
                setIdx((i) => (filtered.length ? (i + 1) % filtered.length : 0));
              } else if (e.key === "ArrowUp") {
                e.preventDefault();
                setIdx((i) => (filtered.length ? (i - 1 + filtered.length) % filtered.length : 0));
              } else if (e.key === "Enter" && filtered[idx]) {
                e.preventDefault();
                filtered[idx].action();
              }
            }}
            placeholder="Search pull requests, pages, or repositories…"
            className="h-7 flex-1 bg-transparent text-sm text-foreground outline-none placeholder:text-muted-foreground"
          />
          <kbd>Esc</kbd>
        </div>

        <div className="max-h-96 overflow-y-auto p-2">
          {!filtered.length ? (
            <p className="px-3 py-8 text-center text-sm text-muted-foreground">
              No matching commands for “{query}”.
              {pullsError ? ` Pull request search is unavailable (${pullsError}).` : ""}
            </p>
          ) : (
            <div className="grid gap-2">
              {grouped.map((g) => (
                <div key={g.name}>
                  <div className="px-2.5 pt-1 pb-1 text-[11px] font-medium text-muted-foreground/80">{g.name}</div>
                  <div className="grid gap-0.5">
                    {g.entries.map(({ item: it, flatIndex }) => {
                      const Icon = it.icon;
                      const active = flatIndex === idx;
                      return (
                        <button
                          key={it.id}
                          type="button"
                          onMouseEnter={() => setIdx(flatIndex)}
                          onClick={it.action}
                          className={cn(
                            "flex w-full cursor-pointer items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-sm transition-colors",
                            active ? "bg-accent text-accent-foreground" : "text-foreground/85 hover:bg-accent/50",
                          )}
                        >
                          <span
                            className={cn(
                              "flex size-6 shrink-0 items-center justify-center rounded-md border transition-colors",
                              active
                                ? "border-primary/35 bg-primary/12 text-primary-ink"
                                : "border-border/70 bg-surface-subtle text-muted-foreground",
                            )}
                          >
                            <Icon className="size-3.5" />
                          </span>
                          <span className={cn("min-w-0 flex-1 truncate font-medium", g.name === "Repositories" && "font-mono text-xs")}>
                            {it.label}
                          </span>
                          {it.badge && <FeaturePreviewBadge label={it.badge} />}
                          {it.hint && <span className="max-w-52 truncate text-xs text-muted-foreground">{it.hint}</span>}
                        </button>
                      );
                    })}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="flex items-center justify-between gap-3 border-t border-border/80 bg-surface-subtle/60 px-4 py-2 text-[11px] text-muted-foreground">
          <div className="flex items-center gap-3">
            <span className="inline-flex items-center gap-1">
              <kbd>↑</kbd>
              <kbd>↓</kbd> navigate
            </span>
            <span className="inline-flex items-center gap-1">
              <kbd>↵</kbd> open
            </span>
          </div>
          <span className="font-mono text-[11px]">{filtered.length} results</span>
        </div>
      </div>
    </div>
  );
}
