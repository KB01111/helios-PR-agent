import {
  CaretDown,
  Check,
  CircleNotch,
  GitFork,
  GithubLogo,
  LinkSimple,
  Lock,
  MagnifyingGlass,
  Plus,
  WarningCircle,
} from "@phosphor-icons/react";
import { useEffect, useId, useMemo, useRef, useState, type FormEvent, type JSX, type KeyboardEvent as ReactKeyboardEvent, type ReactNode } from "react";
import { parseRepoUrl } from "@/lib/repo-url";
import type { RepoOption } from "@/lib/repos";
import { Badge, Button, Dialog, Field, Input, buttonClasses, cn } from "@/components/ui";

export interface RepoPickerProps {
  value: string;
  options: RepoOption[];
  loading?: boolean;
  disabled?: boolean;
  installUrl?: string | null;
  onSelect: (repo: string) => void;
  onAdd: (repo: string) => Promise<void>;
  onAddViaUrl: (initial?: string) => void;
}

/** Shared owner-dimmed / repo-semibold mono rendering (mirrors the Repositories page). */
export function RepoName({ name, className }: { name: string; className?: string }): JSX.Element {
  const slash = name.indexOf("/");
  if (slash <= 0) {
    return (
      <span className={cn("inline-block max-w-full truncate align-middle font-mono text-[13px] font-semibold text-foreground", className)}>
        {name}
      </span>
    );
  }
  return (
    <span className={cn("inline-block max-w-full truncate align-middle font-mono text-[13px]", className)}>
      <span className="text-muted-foreground">{name.slice(0, slash + 1)}</span>
      <span className="font-semibold text-foreground">{name.slice(slash + 1)}</span>
    </span>
  );
}

function errorMessage(err: unknown): string {
  return err instanceof Error ? err.message : "Something went wrong. Please try again.";
}

export function RepoPicker({ value, options, loading, disabled, installUrl, onSelect, onAdd, onAddViaUrl }: RepoPickerProps): JSX.Element {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [busyName, setBusyName] = useState<string | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const rowRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const uid = useId().replace(/:/g, "");
  const listId = `repo-picker-list-${uid}`;
  const rowId = (i: number) => `repo-picker-row-${uid}-${i}`;

  const filtered = useMemo(() => {
    const tokens = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (!tokens.length) return options;
    return options.filter((o) => {
      const haystack = o.name.toLowerCase();
      return tokens.every((t) => haystack.includes(t));
    });
  }, [options, query]);

  const { groups, flat } = useMemo(() => {
    const defs: Array<{ label: string; items: RepoOption[] }> = [
      { label: "Enabled", items: filtered.filter((o) => o.enabled) },
      { label: "Available to add", items: filtered.filter((o) => !o.enabled && o.installed && !o.archived) },
      { label: "Other", items: filtered.filter((o) => !o.enabled && (!o.installed || o.archived)) },
    ];
    let idx = 0;
    const grouped = defs
      .filter((d) => d.items.length > 0)
      .map((d) => ({
        label: d.label,
        entries: d.items.map((option) => ({ option, flatIndex: idx++ })),
      }));
    return { groups: grouped, flat: grouped.flatMap((g) => g.entries.map((e) => e.option)) };
  }, [filtered]);

  // Close on outside mousedown (but not while an enable is in flight).
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (busyName) return;
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [open, busyName]);

  // Keep the active index in range when the filtered list shrinks.
  useEffect(() => {
    if (flat.length && activeIndex >= flat.length) setActiveIndex(0);
  }, [flat.length, activeIndex]);

  // Keep the active row visible while navigating with the keyboard.
  useEffect(() => {
    if (open) rowRefs.current[activeIndex]?.scrollIntoView({ block: "nearest" });
  }, [activeIndex, open]);

  const closePanel = () => setOpen(false);

  const toggleOpen = () => {
    if (open) {
      closePanel();
      return;
    }
    setQuery("");
    const ordered = [
      ...options.filter((o) => o.enabled),
      ...options.filter((o) => !o.enabled && o.installed && !o.archived),
      ...options.filter((o) => !o.enabled && (!o.installed || o.archived)),
    ];
    const selectedIdx = ordered.findIndex((o) => o.name === value);
    setActiveIndex(selectedIdx >= 0 ? selectedIdx : 0);
    setError(null);
    setOpen(true);
  };

  const needsAdd = (o: RepoOption) => !o.enabled && o.installed && !o.archived && !o.manual;

  const activate = async (option: RepoOption) => {
    if (busyName) return;
    if (!needsAdd(option)) {
      onSelect(option.name);
      closePanel();
      triggerRef.current?.focus();
      return;
    }
    setBusyName(option.name);
    setError(null);
    try {
      await onAdd(option.name);
      onSelect(option.name);
      closePanel();
      triggerRef.current?.focus();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusyName(null);
    }
  };

  const onPanelKeyDown = (e: ReactKeyboardEvent<HTMLDivElement>) => {
    if (e.key === "Escape") {
      if (busyName) return;
      e.preventDefault();
      closePanel();
      triggerRef.current?.focus();
    } else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      const fromInput = e.target instanceof HTMLInputElement;
      const fromRow = rowRefs.current.some((row) => row === e.target);
      if ((!fromInput && !fromRow) || loading || busyName || !flat.length) return;
      e.preventDefault();
      const current = activeIndex < flat.length ? activeIndex : 0;
      const step = e.key === "ArrowDown" ? 1 : -1;
      const next = (current + step + flat.length) % flat.length;
      setActiveIndex(next);
      if (fromRow) rowRefs.current[next]?.focus();
    } else if (e.key === "Enter" && !loading && flat[activeIndex] && e.target instanceof HTMLInputElement) {
      // Enter on a focused row/footer button already fires its click; only the
      // search input needs the active-row shortcut (avoids double activation).
      e.preventDefault();
      void activate(flat[activeIndex]);
    }
  };

  const openViaUrl = (initial?: string) => {
    closePanel();
    triggerRef.current?.focus();
    onAddViaUrl(initial);
  };

  const parsedQuery = query.trim() ? parseRepoUrl(query) : null;

  return (
    <div ref={rootRef} className="relative">
      <button
        ref={triggerRef}
        type="button"
        aria-haspopup="listbox"
        aria-expanded={open}
        disabled={disabled}
        onClick={toggleOpen}
        className={buttonClasses("outline", "sm", "min-w-52 justify-between")}
      >
        <span className="flex min-w-0 items-center gap-2">
          <GitFork className="shrink-0 text-muted-foreground" aria-hidden />
          {value ? (
            <RepoName name={value} />
          ) : (
            <span className="truncate text-muted-foreground">Select a repository</span>
          )}
        </span>
        <CaretDown className={cn("shrink-0 transition-transform", open && "rotate-180")} aria-hidden />
      </button>

      {open && (
        <div
          className="surface-elevated-shadow absolute top-full left-0 z-50 mt-2 w-[min(24rem,92vw)] overflow-hidden rounded-xl border border-border bg-popover text-popover-foreground sm:right-0 sm:left-auto"
          onKeyDown={onPanelKeyDown}
        >
          <div className="border-b border-border/70 p-2">
            <div className="relative">
              <MagnifyingGlass className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" aria-hidden />
              <Input
                autoFocus
                role="combobox"
                aria-expanded={open}
                aria-controls={listId}
                aria-activedescendant={flat[activeIndex] ? rowId(activeIndex) : undefined}
                aria-autocomplete="list"
                aria-label="Search repositories"
                value={query}
                onChange={(e) => {
                  setQuery(e.target.value);
                  setActiveIndex(0);
                  setError(null);
                }}
                placeholder="Search your repositories…"
                className="pl-9"
              />
            </div>
          </div>

          {error && (
            <p role="alert" className="flex items-start gap-1.5 border-b border-destructive/20 bg-destructive/5 px-3 py-2 text-xs text-destructive">
              <WarningCircle className="mt-0.5 size-3.5 shrink-0" aria-hidden />
              <span>{error}</span>
            </p>
          )}

          <div id={listId} role="listbox" aria-label="Repositories" className="max-h-80 overflow-y-auto p-2">
            {loading ? (
              <div className="flex items-center gap-2 px-3 py-6 text-sm text-muted-foreground">
                <CircleNotch className="size-4 animate-spin" aria-hidden />
                <span>Loading repositories…</span>
              </div>
            ) : flat.length ? (
              <div className="grid gap-0.5">
                {groups.map((g) => (
                  <div key={g.label} role="group" aria-label={g.label}>
                    <div className="px-2.5 pt-2 pb-1 text-[11px] font-medium text-muted-foreground">{g.label}</div>
                    <div className="grid gap-0.5">
                      {g.entries.map(({ option, flatIndex }) => {
                        const active = flatIndex === activeIndex;
                        const selected = option.name === value;
                        const busyRow = busyName === option.name;
                        return (
                          <button
                            key={option.name}
                            ref={(el) => {
                              rowRefs.current[flatIndex] = el;
                            }}
                            id={rowId(flatIndex)}
                            type="button"
                            role="option"
                            aria-selected={selected}
                            disabled={!!busyName}
                            title={option.name}
                            onFocus={() => setActiveIndex(flatIndex)}
                            onMouseEnter={() => {
                              // A focused row owns native Enter/Space activation.
                              if (!rowRefs.current.some((row) => row && row === document.activeElement)) {
                                setActiveIndex(flatIndex);
                              }
                            }}
                            onClick={() => void activate(option)}
                            className={cn(
                              "flex w-full cursor-pointer items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-sm transition-colors disabled:cursor-wait disabled:opacity-60",
                              active ? "bg-accent text-accent-foreground" : "hover:bg-accent/50",
                              selected && "bg-primary/10",
                            )}
                          >
                            <span
                              className={cn(
                                "flex size-6 shrink-0 items-center justify-center rounded-md border transition-colors",
                                active || selected
                                  ? "border-primary/35 bg-primary/12 text-primary-ink"
                                  : "border-border/70 bg-surface-subtle text-muted-foreground",
                              )}
                            >
                              <GitFork className="size-3.5" aria-hidden />
                            </span>
                            <span className="flex min-w-0 flex-1 items-center gap-1.5">
                              <RepoName name={option.name} />
                              {option.private && (
                                <Lock className="size-3.5 shrink-0 text-muted-foreground" aria-label="Private" />
                              )}
                            </span>
                            {busyRow ? (
                              <CircleNotch className="size-3.5 shrink-0 animate-spin text-primary-ink" aria-label="Adding" />
                            ) : selected ? (
                              <Check className="size-4 shrink-0 text-primary-ink" aria-label="Selected" />
                            ) : option.enabled ? (
                              <>
                                <Check className="size-4 shrink-0 text-primary-ink" aria-hidden />
                                <span className="sr-only">enabled</span>
                              </>
                            ) : needsAdd(option) ? (
                              <span className="flex shrink-0 items-center gap-1 text-xs text-muted-foreground">
                                <Plus className="size-3.5" aria-hidden /> Add
                              </span>
                            ) : option.archived ? (
                              <Badge tone="neutral" className="shrink-0">
                                archived
                              </Badge>
                            ) : null}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                ))}
              </div>
            ) : query.trim() ? (
              <div className="grid gap-2 px-3 py-6 text-center">
                <p className="text-sm text-muted-foreground">No repositories match “{query}”.</p>
                {parsedQuery && (
                  <button
                    type="button"
                    onClick={() => openViaUrl(query)}
                    className="mx-auto inline-flex cursor-pointer items-center gap-1.5 text-sm font-medium text-primary-ink hover:underline"
                  >
                    <LinkSimple className="size-4" aria-hidden /> Add {parsedQuery} via URL
                  </button>
                )}
              </div>
            ) : (
              <p className="px-3 py-6 text-center text-sm text-muted-foreground">
                No repositories yet. Add one via URL or install the GitHub App.
              </p>
            )}
          </div>

          <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5 border-t border-border/70 bg-surface-subtle/60 px-3 py-2">
            <span className="text-xs text-muted-foreground">{options.length} repositories</span>
            <div className="flex flex-wrap items-center justify-end gap-1">
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => openViaUrl(query.trim() ? query : undefined)}
              >
                <LinkSimple /> Add via URL
              </Button>
              {installUrl && (
                <a
                  href={installUrl}
                  target="_blank"
                  rel="noreferrer"
                  onClick={closePanel}
                  className={buttonClasses("ghost", "sm")}
                >
                  <GithubLogo /> Install on GitHub
                </a>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export interface AddRepoUrlDialogProps {
  open: boolean;
  initialValue?: string;
  options: RepoOption[];
  installUrl?: string | null;
  targetAgentName?: string | null;
  onClose: () => void;
  onSubmit: (repo: string) => Promise<void>;
}

export function AddRepoUrlDialog({
  open,
  initialValue,
  options,
  installUrl,
  targetAgentName,
  onClose,
  onSubmit,
}: AddRepoUrlDialogProps): JSX.Element | null {
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) return;
    setValue(initialValue ?? "");
    setError(null);
    setBusy(false);
    inputRef.current?.focus();
  }, [open, initialValue]);

  if (!open) return null;

  const parsed = parseRepoUrl(value);
  const existing = parsed
    ? options.find((o) => o.name.toLowerCase() === parsed.toLowerCase())
    : undefined;

  const handleClose = () => {
    if (!busy) onClose();
  };

  let status: ReactNode = null;
  if (parsed && existing?.enabled) {
    status = (
      <p role="status" className="flex items-center gap-1.5 text-xs text-muted-foreground">
        <Check className="size-3.5 shrink-0 text-success" aria-hidden />
        <span>
          <span className="font-medium text-foreground">{existing.name}</span> is already enabled
        </span>
      </p>
    );
  } else if (parsed && existing && existing.archived && !existing.enabled) {
    status = (
      <p role="status" className="flex items-center gap-1.5 text-xs text-muted-foreground">
        <WarningCircle className="size-3.5 shrink-0 text-warning" aria-hidden />
        <span>
          <span className="font-medium text-foreground">{existing.name}</span> is archived — will open its memory
          without enabling it.
        </span>
      </p>
    );
  } else if (parsed && existing && existing.installed && !existing.archived && !existing.enabled) {
    status = (
      <p role="status" className="flex items-center gap-1.5 text-xs text-muted-foreground">
        <Check className="size-3.5 shrink-0 text-primary-ink" aria-hidden />
        <span>
          Installed via GitHub App — will be enabled on {targetAgentName ?? "your default agent"} and opened.
        </span>
      </p>
    );
  } else if (parsed) {
    status = (
      <p role="status" className="flex items-start gap-1.5 text-xs text-muted-foreground">
        <WarningCircle className="mt-0.5 size-3.5 shrink-0 text-warning" aria-hidden />
        <span>
          “{parsed}” isn&apos;t in your installed list yet. If it isn&apos;t enabled after adding, install the GitHub App on it.
          {installUrl && (
            <>
              {" "}
              <a
                href={installUrl}
                target="_blank"
                rel="noreferrer"
                className="font-medium whitespace-nowrap text-primary-ink hover:underline"
              >
                Install the GitHub App
              </a>
            </>
          )}
        </span>
      </p>
    );
  } else if (value.trim()) {
    status = (
      <p role="status" className="flex items-center gap-1.5 text-xs text-destructive">
        <WarningCircle className="size-3.5 shrink-0" aria-hidden />
        <span>Enter a github.com URL like https://github.com/owner/repo</span>
      </p>
    );
  }

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!parsed || busy) return;
    setBusy(true);
    setError(null);
    try {
      await onSubmit(parsed);
      setBusy(false);
      onClose();
    } catch (err) {
      setError(errorMessage(err));
      setBusy(false);
    }
  };

  return (
    <Dialog
      open={open}
      onClose={handleClose}
      title="Add a repository via URL"
      description="Paste a GitHub repository URL — we'll enable it for PR reviews and open its memory."
    >
      <form onSubmit={submit} className="grid gap-4">
        <Field label="Repository URL" hint="https://github.com/owner/repo, git@github.com:owner/repo.git, or owner/name all work.">
          <Input
            ref={inputRef}
            value={value}
            onChange={(e) => {
              setValue(e.target.value);
              setError(null);
            }}
            placeholder="https://github.com/owner/repo"
            aria-label="Repository URL"
            aria-invalid={value.trim() !== "" && !parsed ? true : undefined}
            className="font-mono"
          />
        </Field>

        {status}

        {error && (
          <p role="alert" className="flex items-start gap-1.5 text-xs text-destructive">
            <WarningCircle className="mt-0.5 size-3.5 shrink-0" aria-hidden />
            <span>{error}</span>
          </p>
        )}

        <div className="flex justify-end gap-2">
          <Button type="button" variant="outline" onClick={handleClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="submit" variant="primary" busy={busy} disabled={!parsed}>
            Add repository
          </Button>
        </div>
      </form>
    </Dialog>
  );
}
