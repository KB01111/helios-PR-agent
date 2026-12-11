// Design system UI primitives styled with Tailwind v4 semantic tokens.
import { clsx, type ClassValue } from "clsx";
import { Check, CheckCircle, CircleNotch, Copy, Sparkle, WarningCircle, X } from "@phosphor-icons/react";
import { createContext, useCallback, useContext, useEffect, useRef, useState, type ComponentProps, type ReactNode } from "react";
import { twMerge } from "tailwind-merge";

export const cn = (...c: ClassValue[]) => twMerge(clsx(c));

export type BtnVariant = "primary" | "secondary" | "outline" | "ghost" | "destructive" | "subtle";
const BTN: Record<BtnVariant, string> = {
  primary:
    "bg-primary text-primary-foreground shadow-[inset_0_1px_0_0_rgba(255,255,255,0.22),0_1px_2px_0_rgba(0,0,0,0.16)] hover:bg-primary/92 active:scale-[0.99]",
  secondary: "bg-secondary text-secondary-foreground border border-border/60 hover:bg-secondary/80",
  outline: "border border-border bg-card text-foreground shadow-2xs hover:bg-accent hover:text-accent-foreground hover:border-border/90",
  ghost: "text-foreground/85 hover:bg-accent hover:text-accent-foreground",
  subtle: "bg-primary/10 text-primary-ink border border-primary/20 hover:bg-primary/16",
  destructive:
    "bg-destructive text-white shadow-[inset_0_1px_0_0_rgba(255,255,255,0.18),0_1px_2px_0_rgba(0,0,0,0.18)] hover:bg-destructive/92 active:scale-[0.99]",
};

/** Button styling shared by <Button> and button-styled anchors (single interactive element). */
export function buttonClasses(variant: BtnVariant = "primary", size: "xs" | "sm" | "md" | "lg" = "md", className?: string): string {
  return cn(
    "inline-flex cursor-pointer items-center justify-center gap-1.5 rounded-lg font-medium whitespace-nowrap transition-all focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:ring-offset-1 focus-visible:ring-offset-background disabled:pointer-events-none disabled:opacity-50 [&_svg]:shrink-0",
    size === "xs"
      ? "h-7 px-2 text-xs [&_svg]:size-3.5"
      : size === "sm"
        ? "h-8 px-2.5 text-xs [&_svg]:size-3.5"
        : size === "lg"
          ? "h-10 px-4 text-sm [&_svg]:size-4"
          : "h-9 px-3.5 text-sm [&_svg]:size-4",
    BTN[variant],
    className,
  );
}

export function Button({
  variant = "primary",
  size = "md",
  busy,
  className,
  children,
  disabled,
  ...p
}: ComponentProps<"button"> & { variant?: BtnVariant; size?: "xs" | "sm" | "md" | "lg"; busy?: boolean }) {
  return (
    <button {...p} disabled={disabled || busy} className={buttonClasses(variant, size, className)}>
      {busy && <CircleNotch className="animate-spin" />}
      {children}
    </button>
  );
}

export function Card({ className, ...p }: ComponentProps<"div">) {
  return <div {...p} className={cn("surface-panel rounded-xl border border-border bg-card text-card-foreground", className)} />;
}

export function CardHeader({
  title,
  description,
  icon,
  badge,
  actions,
  className,
}: {
  title: ReactNode;
  description?: ReactNode;
  icon?: ReactNode;
  badge?: ReactNode;
  actions?: ReactNode;
  className?: string;
}) {
  return (
    <div className={cn("flex flex-wrap items-start justify-between gap-3 border-b border-border/80 px-5 py-4", className)}>
      <div className="flex min-w-0 items-start gap-2.5">
        {icon && (
          <div className="mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-lg border border-border/80 bg-surface-subtle text-muted-foreground [&_svg]:size-4">
            {icon}
          </div>
        )}
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-[15px] font-semibold tracking-tight text-foreground">{title}</h2>
            {badge}
          </div>
          {description && <p className="mt-0.5 text-xs leading-relaxed text-muted-foreground">{description}</p>}
        </div>
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
  );
}

export function SectionCard({
  title,
  description,
  icon,
  badge,
  actions,
  padded = true,
  children,
  className,
  bodyClassName,
}: {
  title: ReactNode;
  description?: ReactNode;
  icon?: ReactNode;
  badge?: ReactNode;
  actions?: ReactNode;
  padded?: boolean;
  children: ReactNode;
  className?: string;
  bodyClassName?: string;
}) {
  return (
    <Card className={cn("overflow-hidden", className)}>
      <CardHeader title={title} description={description} icon={icon} badge={badge} actions={actions} />
      <div className={cn(padded && "p-5", bodyClassName)}>{children}</div>
    </Card>
  );
}

export function Input({ className, ...p }: ComponentProps<"input">) {
  return (
    <input
      {...p}
      className={cn(
        "h-9 w-full min-w-0 rounded-lg border border-input bg-surface-subtle/80 px-3 text-sm text-foreground shadow-2xs transition-colors outline-none placeholder:text-muted-foreground/75 focus-visible:border-ring focus-visible:bg-card focus-visible:ring-2 focus-visible:ring-ring/25 aria-[invalid=true]:border-destructive",
        className,
      )}
    />
  );
}

export function Textarea({ className, ...p }: ComponentProps<"textarea">) {
  return (
    <textarea
      {...p}
      className={cn(
        "min-h-20 w-full rounded-lg border border-input bg-surface-subtle/80 px-3 py-2 text-sm text-foreground shadow-2xs transition-colors outline-none placeholder:text-muted-foreground/75 focus-visible:border-ring focus-visible:bg-card focus-visible:ring-2 focus-visible:ring-ring/25",
        className,
      )}
    />
  );
}

export function Select({ className, ...p }: ComponentProps<"select">) {
  return (
    <select
      {...p}
      className={cn(
        "h-9 rounded-lg border border-input bg-card px-2.5 text-sm text-foreground shadow-2xs transition-colors outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/25",
        className,
      )}
    />
  );
}

export function Field({ label, hint, children, className }: { label: string; hint?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <label className={cn("grid gap-1.5 text-sm", className)}>
      <span className="text-xs font-medium text-foreground/90">{label}</span>
      {children}
      {hint && <span className="text-xs leading-relaxed text-muted-foreground">{hint}</span>}
    </label>
  );
}

export function Switch({
  checked,
  onChange,
  label,
  disabled,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  label: string;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className={cn(
        "relative inline-flex h-5 w-9 shrink-0 cursor-pointer items-center rounded-full border transition-colors focus-visible:ring-2 focus-visible:ring-ring/60 disabled:pointer-events-none disabled:opacity-50",
        checked ? "border-primary/80 bg-primary" : "border-border bg-muted",
      )}
    >
      <span
        className={cn(
          "inline-block size-3.5 rounded-full bg-white shadow-xs transition-transform",
          checked ? "translate-x-4.5" : "translate-x-0.5",
        )}
      />
    </button>
  );
}

export type Tone = "neutral" | "success" | "warning" | "danger" | "info" | "accent";
const TONE: Record<Tone, string> = {
  neutral: "bg-muted/90 text-muted-foreground ring-1 ring-inset ring-border/80",
  success: "bg-success/12 text-success ring-1 ring-inset ring-success/25",
  warning: "bg-warning/12 text-warning ring-1 ring-inset ring-warning/25",
  danger: "bg-destructive/12 text-destructive ring-1 ring-inset ring-destructive/25",
  info: "bg-info/12 text-info ring-1 ring-inset ring-info/25",
  accent: "bg-primary/12 text-primary-ink ring-1 ring-inset ring-primary/25",
};

const DOT_TONE: Record<Tone, string> = {
  neutral: "bg-muted-foreground",
  success: "bg-success",
  warning: "bg-warning",
  danger: "bg-destructive",
  info: "bg-info",
  accent: "bg-primary",
};

export function Badge({ tone = "neutral", dot, className, children, ...p }: ComponentProps<"span"> & { tone?: Tone; dot?: boolean }) {
  return (
    <span
      {...p}
      className={cn(
        "inline-flex items-center gap-1.5 rounded-md px-2 py-0.5 text-xs font-medium whitespace-nowrap",
        TONE[tone],
        className,
      )}
    >
      {dot && <span className={cn("size-1.5 shrink-0 rounded-full", DOT_TONE[tone])} />}
      {children}
    </span>
  );
}

export function StatusPill({
  tone = "neutral",
  pulse = false,
  icon,
  className,
  children,
}: {
  tone?: Tone;
  pulse?: boolean;
  icon?: ReactNode;
  className?: string;
  children: ReactNode;
}) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-medium whitespace-nowrap",
        TONE[tone],
        className,
      )}
    >
      {icon ? (
        <span className="[&_svg]:size-3">{icon}</span>
      ) : (
        <span className="relative flex size-1.5 shrink-0">
          {pulse && <span className={cn("absolute inline-flex size-full animate-ping rounded-full opacity-65", DOT_TONE[tone])} />}
          <span className={cn("relative inline-flex size-1.5 rounded-full", DOT_TONE[tone])} />
        </span>
      )}
      {children}
    </span>
  );
}

export function FeaturePreviewBadge({
  label = "Preview",
  tone = "accent",
  className,
}: {
  label?: string;
  tone?: "accent" | "info";
  className?: string;
}) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium whitespace-nowrap ring-1 ring-inset",
        tone === "accent"
          ? "bg-primary/12 text-primary-ink ring-primary/30"
          : "bg-info/12 text-info ring-info/30",
        className,
      )}
    >
      <Sparkle className="size-2.5 shrink-0" />
      {label}
    </span>
  );
}

export function KpiCard({
  label,
  value,
  hint,
  delta,
  icon,
  tone = "neutral",
  onClick,
  className,
}: {
  label: string;
  value: ReactNode;
  hint?: ReactNode;
  delta?: { label: string; tone?: Tone };
  icon?: ReactNode;
  tone?: Tone;
  onClick?: () => void;
  className?: string;
}) {
  const iconTone: Record<Tone, string> = {
    neutral: "bg-surface-subtle text-muted-foreground border-border/80",
    success: "bg-success/10 text-success border-success/20",
    warning: "bg-warning/10 text-warning border-warning/20",
    danger: "bg-destructive/10 text-destructive border-destructive/20",
    info: "bg-info/10 text-info border-info/20",
    accent: "bg-primary/10 text-primary-ink border-primary/20",
  };

  const inner = (
    <>
      <div className="flex items-start justify-between gap-2">
        <span className="text-xs font-medium text-muted-foreground">{label}</span>
        {icon && (
          <span className={cn("flex size-7 shrink-0 items-center justify-center rounded-lg border [&_svg]:size-3.5", iconTone[tone])}>
            {icon}
          </span>
        )}
      </div>
      <div className="mt-2 flex items-baseline justify-between gap-2">
        <div className="font-mono text-2xl font-semibold tracking-tight tabular-nums text-foreground">{value}</div>
        {delta && <Badge tone={delta.tone ?? "neutral"}>{delta.label}</Badge>}
      </div>
      {hint && <p className="mt-1.5 text-xs text-muted-foreground">{hint}</p>}
    </>
  );

  if (onClick) {
    return (
      <button
        type="button"
        onClick={onClick}
        className={cn(
          "surface-panel group w-full cursor-pointer rounded-xl border border-border bg-card p-4 text-left transition-colors hover:border-primary/40 hover:bg-surface-elevated focus-visible:ring-2 focus-visible:ring-ring/60",
          className,
        )}
      >
        {inner}
      </button>
    );
  }

  return <Card className={cn("p-4", className)}>{inner}</Card>;
}

export const StatCard = KpiCard;

export function FilterBar({ children, actions, className }: { children: ReactNode; actions?: ReactNode; className?: string }) {
  return (
    <div
      className={cn(
        "flex flex-wrap items-center justify-between gap-2.5 rounded-xl border border-border/80 bg-surface-subtle/60 px-3 py-2.5",
        className,
      )}
    >
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">{children}</div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
  );
}

export function CodeChip({
  children,
  icon,
  copyText,
  tone = "neutral",
  className,
  title,
}: {
  children: ReactNode;
  icon?: ReactNode;
  copyText?: string;
  tone?: "neutral" | "accent" | "info";
  className?: string;
  title?: string;
}) {
  const [copied, setCopied] = useState(false);
  const toast = useToast();
  const toneCls =
    tone === "accent"
      ? "border-primary/25 bg-primary/8 text-primary-ink"
      : tone === "info"
        ? "border-info/25 bg-info/8 text-info"
        : "border-border/80 bg-surface-subtle text-foreground/90";

  if (copyText !== undefined) {
    const onCopy = async () => {
      try {
        await navigator.clipboard.writeText(copyText);
        setCopied(true);
        toast("Copied to clipboard");
        setTimeout(() => setCopied(false), 1500);
      } catch {
        toast("Could not copy to clipboard", "error");
      }
    };
    return (
      <button
        type="button"
        onClick={onCopy}
        title={title ?? `Copy ${copyText}`}
        className={cn(
          "inline-flex max-w-full cursor-pointer items-center gap-1.5 rounded-md border px-2 py-0.5 font-mono text-xs transition-colors hover:border-ring/50",
          toneCls,
          className,
        )}
      >
        {icon && <span className="shrink-0 opacity-75 [&_svg]:size-3">{icon}</span>}
        <span className="truncate">{children}</span>
        {copied ? <Check className="size-3 shrink-0 text-success" /> : <Copy className="size-3 shrink-0 opacity-55" />}
      </button>
    );
  }

  return (
    <span
      title={title}
      className={cn(
        "inline-flex max-w-full items-center gap-1.5 rounded-md border px-2 py-0.5 font-mono text-xs",
        toneCls,
        className,
      )}
    >
      {icon && <span className="shrink-0 opacity-75 [&_svg]:size-3">{icon}</span>}
      <span className="truncate">{children}</span>
    </span>
  );
}

export function KeyValueList({
  items,
  className,
}: {
  items: { label: ReactNode; value: ReactNode; mono?: boolean }[];
  className?: string;
}) {
  return (
    <dl className={cn("divide-y divide-border/70 text-sm", className)}>
      {items.map((item, i) => (
        <div key={i} className="flex flex-wrap items-center justify-between gap-2 py-2.5 first:pt-0 last:pb-0">
          <dt className="text-xs text-muted-foreground">{item.label}</dt>
          <dd className={cn("text-right text-xs font-medium text-foreground", item.mono && "font-mono")}>{item.value}</dd>
        </div>
      ))}
    </dl>
  );
}

export function ScoreRing({ score, size = 44, stroke = 4 }: { score: number; size?: number; stroke?: number }) {
  const clamped = Math.max(0, Math.min(100, Math.round(score)));
  const r = (size - stroke) / 2;
  const circ = 2 * Math.PI * r;
  const offset = circ * (1 - clamped / 100);
  const color =
    clamped >= 85
      ? "stroke-success text-success"
      : clamped >= 70
        ? "stroke-info text-info"
        : clamped >= 50
          ? "stroke-warning text-warning"
          : "stroke-destructive text-destructive";
  return (
    <div
      className="relative inline-flex shrink-0 items-center justify-center"
      style={{ width: size, height: size }}
      aria-label={`Score ${clamped} of 100`}
    >
      <svg width={size} height={size} className="-rotate-90">
        <circle cx={size / 2} cy={size / 2} r={r} fill="none" strokeWidth={stroke} className="stroke-muted" />
        <circle
          cx={size / 2}
          cy={size / 2}
          r={r}
          fill="none"
          strokeWidth={stroke}
          strokeLinecap="round"
          strokeDasharray={circ}
          strokeDashoffset={offset}
          className={cn("transition-[stroke-dashoffset] duration-300", color)}
        />
      </svg>
      <span className={cn("absolute font-mono text-xs font-semibold tabular-nums", size >= 52 && "text-sm", color.split(" ")[1])}>
        {clamped}
      </span>
    </div>
  );
}

export function ProgressBar({ value, max = 100, tone = "info", className }: { value: number; max?: number; tone?: Tone; className?: string }) {
  const pct = max > 0 ? Math.max(0, Math.min(100, (value / max) * 100)) : 0;
  const fill =
    tone === "success"
      ? "bg-success"
      : tone === "warning"
        ? "bg-warning"
        : tone === "danger"
          ? "bg-destructive"
          : tone === "neutral"
            ? "bg-muted-foreground/50"
            : tone === "accent"
              ? "bg-primary"
              : "bg-info";
  return (
    <div className={cn("h-1.5 w-full overflow-hidden rounded-full bg-muted", className)}>
      <div className={cn("h-full rounded-full transition-all duration-300", fill)} style={{ width: `${pct}%` }} />
    </div>
  );
}

export function Tabs<T extends string>({
  value,
  onChange,
  items,
  className,
}: {
  value: T;
  onChange: (v: T) => void;
  items: { value: T; label: string; count?: number; icon?: ReactNode }[];
  className?: string;
}) {
  return (
    <div role="tablist" className={cn("inline-flex flex-wrap items-center gap-1 rounded-lg border border-border/80 bg-surface-subtle p-1", className)}>
      {items.map((it) => {
        const active = it.value === value;
        return (
          <button
            key={it.value}
            type="button"
            role="tab"
            aria-selected={active}
            onClick={() => onChange(it.value)}
            className={cn(
              "inline-flex cursor-pointer items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-all [&_svg]:size-3.5",
              active
                ? "bg-card text-foreground shadow-2xs ring-1 ring-border/70"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            {it.icon}
            {it.label}
            {it.count !== undefined && (
              <span
                className={cn(
                  "rounded-full px-1.5 py-0.2 font-mono text-[11px] tabular-nums",
                  active ? "bg-surface-subtle text-foreground" : "bg-background/60 text-muted-foreground",
                )}
              >
                {it.count}
              </span>
            )}
          </button>
        );
      })}
    </div>
  );
}

export function SegmentedControl<T extends string>({
  value,
  onChange,
  items,
  size = "sm",
  fullWidth = false,
  className,
}: {
  value: T;
  onChange: (v: T) => void;
  items: { value: T; label: string; count?: number; icon?: ReactNode }[];
  size?: "sm" | "md";
  fullWidth?: boolean;
  className?: string;
}) {
  return (
    <div
      role="tablist"
      className={cn(
        "inline-flex items-center gap-1 rounded-lg border border-border/80 bg-surface-subtle p-1",
        fullWidth && "flex w-full",
        className,
      )}
    >
      {items.map((it) => {
        const active = it.value === value;
        return (
          <button
            key={it.value}
            type="button"
            role="tab"
            aria-selected={active}
            onClick={() => onChange(it.value)}
            className={cn(
              "inline-flex cursor-pointer items-center justify-center gap-1.5 rounded-md font-medium transition-all [&_svg]:size-3.5",
              fullWidth && "flex-1",
              size === "md" ? "px-3 py-1.5 text-sm" : "px-2.5 py-1 text-xs",
              active
                ? "bg-card text-foreground shadow-2xs ring-1 ring-border/70"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            {it.icon}
            <span>{it.label}</span>
            {it.count !== undefined && (
              <span className="rounded-full bg-surface-subtle px-1.5 font-mono text-[11px] tabular-nums text-muted-foreground">
                {it.count}
              </span>
            )}
          </button>
        );
      })}
    </div>
  );
}

export function Skeleton({ className }: { className?: string }) {
  return <div className={cn("animate-pulse rounded-lg bg-muted/75", className)} />;
}

export function PageSkeleton({ cards = 4 }: { cards?: number }) {
  return (
    <div className="grid gap-6">
      <div className="flex items-center justify-between gap-4">
        <div className="grid gap-2">
          <Skeleton className="h-7 w-44" />
          <Skeleton className="h-4 w-80 max-w-full" />
        </div>
        <Skeleton className="h-9 w-28" />
      </div>
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        {Array.from({ length: cards }).map((_, i) => (
          <Skeleton key={i} className="h-24 rounded-xl" />
        ))}
      </div>
      <Skeleton className="h-64 rounded-xl" />
    </div>
  );
}

export function CopyButton({
  text,
  label = "Copy",
  size = "sm",
  variant = "outline",
}: {
  text: string;
  label?: string;
  size?: "xs" | "sm" | "md";
  variant?: BtnVariant;
}) {
  const [copied, setCopied] = useState(false);
  const toast = useToast();
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      toast("Copied to clipboard");
      setTimeout(() => setCopied(false), 1800);
    } catch {
      toast("Could not copy to clipboard", "error");
    }
  };
  return (
    <Button type="button" size={size} variant={variant} onClick={copy}>
      {copied ? <Check className="text-success" /> : <Copy />} {copied ? "Copied" : label}
    </Button>
  );
}

export function Spinner({ label = "Loading…" }: { label?: string }) {
  return (
    <div className="flex items-center gap-2.5 p-6 text-sm text-muted-foreground">
      <CircleNotch className="size-4 animate-spin text-primary-ink" />
      <span>{label}</span>
    </div>
  );
}

export function ErrorBox({ error, onRetry }: { error: string; onRetry?: () => void }) {
  return (
    <div className="my-2 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
      <span className="flex min-w-0 items-center gap-2 break-words">
        <WarningCircle className="size-4 shrink-0" />
        <span>{error}</span>
      </span>
      {onRetry && (
        <Button size="sm" variant="outline" onClick={onRetry}>
          Retry
        </Button>
      )}
    </div>
  );
}

export function Empty({ title, icon, action, children }: { title: string; icon?: ReactNode; action?: ReactNode; children?: ReactNode }) {
  return (
    <div className="flex flex-col items-center px-6 py-12 text-center">
      {icon && (
        <div className="mb-3.5 flex size-11 items-center justify-center rounded-xl border border-border bg-surface-subtle text-muted-foreground [&_svg]:size-5">
          {icon}
        </div>
      )}
      <p className="text-sm font-semibold tracking-tight text-foreground">{title}</p>
      {children && <div className="mx-auto mt-1.5 max-w-md text-sm leading-relaxed text-muted-foreground">{children}</div>}
      {action && <div className="mt-4 flex flex-wrap justify-center gap-2">{action}</div>}
    </div>
  );
}

export function Dialog({
  open,
  onClose,
  title,
  description,
  children,
  wide,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  description?: ReactNode;
  children: ReactNode;
  wide?: boolean;
}) {
  const panelRef = useRef<HTMLDivElement>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  useEffect(() => {
    if (!open) return;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const panel = panelRef.current;
    const focusable = () =>
      panel
        ? Array.from(
            panel.querySelectorAll<HTMLElement>(
              'a[href], button:not([disabled]), textarea:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])',
            ),
          )
        : [];
    (focusable()[0] ?? panel)?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        onCloseRef.current();
        return;
      }
      if (e.key !== "Tab" || !panel) return;
      const items = focusable();
      if (!items.length) {
        e.preventDefault();
        panel.focus();
        return;
      }
      if (!panel.contains(document.activeElement)) {
        e.preventDefault();
        items[0].focus();
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      previous?.focus();
    };
  }, [open]);
  if (!open) return null;
  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/60 p-4 backdrop-blur-[3px] sm:p-10"
      onMouseDown={(e) => e.target === e.currentTarget && onClose()}
    >
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-label={title}
        tabIndex={-1}
        className={cn(
          "animate-dialog-in surface-elevated-shadow w-full rounded-xl border border-border bg-popover text-popover-foreground outline-none",
          wide ? "max-w-3xl" : "max-w-lg",
        )}
      >
        <div className="flex items-start justify-between gap-3 border-b border-border/80 px-5 py-4">
          <div className="min-w-0">
            <h2 className="truncate text-base font-semibold tracking-tight">{title}</h2>
            {description && <p className="mt-0.5 text-xs leading-relaxed text-muted-foreground">{description}</p>}
          </div>
          <Button variant="ghost" size="xs" aria-label="Close" onClick={onClose}>
            <X />
          </Button>
        </div>
        <div className="p-5">{children}</div>
      </div>
    </div>
  );
}

export function ConfirmDialog({
  open,
  onClose,
  onConfirm,
  title,
  description,
  confirmLabel = "Confirm",
  destructive = false,
  busy = false,
}: {
  open: boolean;
  onClose: () => void;
  onConfirm: () => void | Promise<void>;
  title: string;
  description: ReactNode;
  confirmLabel?: string;
  destructive?: boolean;
  busy?: boolean;
}) {
  return (
    <Dialog open={open} onClose={onClose} title={title}>
      <p className="text-sm leading-relaxed text-muted-foreground">{description}</p>
      <div className="mt-5 flex justify-end gap-2">
        <Button type="button" variant="outline" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Button type="button" variant={destructive ? "destructive" : "primary"} busy={busy} onClick={() => void onConfirm()}>
          {confirmLabel}
        </Button>
      </div>
    </Dialog>
  );
}

/* ------------------------------------------------------------- toasts */

type ToastAction = { label: string; run: () => void };
type Toast = { id: number; text: string; tone: "success" | "error"; action?: ToastAction };
const ToastCtx = createContext<(text: string, tone?: Toast["tone"], action?: ToastAction) => void>(() => {});

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<Toast[]>([]);
  const dismiss = useCallback((id: number) => setItems((xs) => xs.filter((x) => x.id !== id)), []);
  const push = useCallback(
    (text: string, tone: Toast["tone"] = "success", action?: ToastAction) => {
      const id = Date.now() + Math.random();
      setItems((xs) => [...xs.slice(-4), { id, text, tone, action }]);
      if (!action) setTimeout(() => dismiss(id), tone === "error" ? 7000 : 3500);
    },
    [dismiss],
  );
  return (
    <ToastCtx.Provider value={push}>
      {children}
      <div aria-live="polite" className="fixed right-4 bottom-4 z-[60] grid w-[min(24rem,calc(100vw-2rem))] gap-2">
        {items.map((t) => (
          <div
            key={t.id}
            className={cn(
              "animate-toast-in surface-elevated-shadow flex items-start gap-2.5 rounded-xl border bg-popover px-4 py-3 text-sm text-popover-foreground",
              t.tone === "error" ? "border-destructive/40 text-destructive" : "border-border",
            )}
          >
            {t.tone === "error" ? (
              <WarningCircle className="mt-0.5 size-4 shrink-0 text-destructive" />
            ) : (
              <CheckCircle className="mt-0.5 size-4 shrink-0 text-success" />
            )}
            <span className="min-w-0 flex-1 break-words">{t.text}</span>
            {t.action && (
              <button
                type="button"
                className="shrink-0 cursor-pointer font-medium underline"
                onClick={() => {
                  dismiss(t.id);
                  t.action?.run();
                }}
              >
                {t.action.label}
              </button>
            )}
            <button
              type="button"
              onClick={() => dismiss(t.id)}
              aria-label="Dismiss notification"
              className="cursor-pointer text-muted-foreground transition-colors hover:text-foreground"
            >
              <X className="size-3.5" />
            </button>
          </div>
        ))}
      </div>
    </ToastCtx.Provider>
  );
}

export const useToast = () => useContext(ToastCtx);

/** Run an async action with busy state and a toast on success / failure. */
export function useAction() {
  const toast = useToast();
  const [busy, setBusy] = useState<string | null>(null);
  const run = useCallback(
    async <T,>(key: string, fn: () => Promise<T>, ok?: string): Promise<T | undefined> => {
      setBusy(key);
      try {
        const out = await fn();
        if (ok) toast(ok);
        return out;
      } catch (e) {
        toast((e as Error).message, "error");
        return undefined;
      } finally {
        setBusy(null);
      }
    },
    [toast],
  );
  return { busy, run };
}

export function relTime(iso?: string | null): string {
  if (!iso) return "—";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return iso;
  const s = Math.round((Date.now() - t) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}
