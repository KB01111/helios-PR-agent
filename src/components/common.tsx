import * as React from "react";
import { AlertTriangle, Check, ClipboardCopy, Eye, EyeOff, Info, Loader2, type LucideIcon } from "lucide-react";
import { FieldContext, joinDescribedBy, useFieldAria } from "@/components/field-context";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardAction,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { toastErr, toastOk } from "@/lib/toast";
import { cn } from "@/lib/utils";

/** Label + control + optional hint/error, stacked. */
export function Field({
  label,
  hint,
  error,
  htmlFor,
  className,
  children,
}: {
  label: React.ReactNode;
  hint?: React.ReactNode;
  error?: React.ReactNode;
  htmlFor?: string;
  className?: string;
  children: React.ReactNode;
}) {
  const messageId = React.useId();
  const hasMessage = Boolean(error || hint);
  const invalid = Boolean(error);
  const child = React.isValidElement(children)
    ? React.cloneElement(children as React.ReactElement<Record<string, unknown>>, {
        "aria-describedby": hasMessage ? messageId : undefined,
        ...(error ? { "aria-invalid": true } : null),
      })
    : children;
  // The clone above only reaches a direct-child control; the provider lets
  // controls nested inside wrapper markup (e.g. SecretInput) pick it up too.
  const fieldAria = React.useMemo(
    () => ({ describedBy: hasMessage ? messageId : undefined, invalid }),
    [hasMessage, messageId, invalid],
  );
  return (
    <div className={cn("grid gap-1.5", className)}>
      <Label htmlFor={htmlFor} className="text-[13px]">
        {label}
      </Label>
      <FieldContext.Provider value={fieldAria}>{child}</FieldContext.Provider>
      {error ? (
        <p id={messageId} role="alert" className="text-destructive text-xs leading-relaxed">
          {error}
        </p>
      ) : hint ? (
        <p id={messageId} className="text-muted-foreground text-xs leading-relaxed">
          {hint}
        </p>
      ) : null}
    </div>
  );
}

export function FieldGrid({ children, className }: { children: React.ReactNode; className?: string }) {
  return <div className={cn("grid gap-4 sm:grid-cols-2", className)}>{children}</div>;
}

/** Monospace output well for command output and logs. */
export const Console = React.forwardRef<
  HTMLPreElement,
  React.ComponentProps<"pre"> & { tall?: boolean }
>(function Console({ className, tall, ...props }, ref) {
  return (
    <pre
      ref={ref}
      role="region"
      aria-label="Command output"
      aria-live="polite"
      tabIndex={0}
      className={cn(
        "bg-muted/40 text-muted-foreground border-border focus-visible:ring-ring max-w-full overflow-auto rounded-md border px-3 py-2.5 font-mono text-xs leading-relaxed break-words whitespace-pre-wrap focus-visible:ring-2 focus-visible:outline-none",
        tall ? "max-h-80" : "max-h-56",
        className,
      )}
      {...props}
    />
  );
});

export function Hint({ className, ...props }: React.ComponentProps<"p">) {
  return <p className={cn("text-muted-foreground text-[13px] leading-relaxed", className)} {...props} />;
}

/** Password input with a show/hide toggle. */
export function SecretInput({
  className,
  ...props
}: Omit<React.ComponentProps<"input">, "type">) {
  const [show, setShow] = React.useState(false);
  const fieldAria = useFieldAria();
  return (
    <div className="relative">
      <Input
        {...fieldAria}
        {...props}
        aria-describedby={joinDescribedBy(
          props["aria-describedby"],
          fieldAria["aria-describedby"],
        )}
        type={show ? "text" : "password"}
        autoComplete="off"
        spellCheck={false}
        className={cn("pr-9 font-mono", className)}
      />
      <Button
        type="button"
        variant="ghost"
        size="icon-xs"
        className="absolute top-1/2 right-1.5 -translate-y-1/2"
        onClick={() => setShow((s) => !s)}
        aria-label={show ? "Hide value" : "Show value"}
      >
        {show ? <EyeOff /> : <Eye />}
      </Button>
    </div>
  );
}

/** Button that shows a spinner while its async handler runs. */
export function AsyncButton({
  onClick,
  children,
  disabled,
  className,
  ...props
}: Omit<React.ComponentProps<typeof Button>, "onClick"> & {
  onClick: () => unknown | Promise<unknown>;
}) {
  const [busy, setBusy] = React.useState(false);
  const busyRef = React.useRef(false);
  const mounted = React.useRef(true);
  React.useEffect(() => () => void (mounted.current = false), []);
  return (
    <Button
      type="button"
      {...props}
      className={cn(className, busy && "opacity-70")}
      disabled={disabled}
      aria-disabled={busy || undefined}
      aria-busy={busy || undefined}
      onClick={async () => {
        // Keep focus on the button: `disabled` would drop it to <body>, so the
        // guard here plus aria-disabled replaces native disabling while busy.
        if (busyRef.current || disabled) return;
        busyRef.current = true;
        setBusy(true);
        try {
          await onClick();
        } catch (e) {
          toastErr("Action failed", e instanceof Error ? e.message : String(e));
        } finally {
          busyRef.current = false;
          if (mounted.current) setBusy(false);
        }
      }}
    >
      {busy ? <Loader2 className="animate-spin" aria-hidden /> : null}
      {children}
      <span className="sr-only" aria-live="polite">
        {busy ? "Working…" : ""}
      </span>
    </Button>
  );
}

/** A titled card with optional badge/action in the header. */
export function Section({
  title,
  description,
  action,
  children,
  footer,
  className,
}: {
  title: React.ReactNode;
  description?: React.ReactNode;
  action?: React.ReactNode;
  children?: React.ReactNode;
  footer?: React.ReactNode;
  className?: string;
}) {
  return (
    <Card className={cn("gap-4 py-5", className)}>
      <CardHeader className="gap-1 px-5">
        <CardTitle className="text-[15px]">{title}</CardTitle>
        {description ? <CardDescription className="leading-relaxed">{description}</CardDescription> : null}
        {action ? <CardAction>{action}</CardAction> : null}
      </CardHeader>
      {children ? <CardContent className="grid gap-4 px-5">{children}</CardContent> : null}
      {footer ? <CardFooter className="flex-wrap gap-2 px-5">{footer}</CardFooter> : null}
    </Card>
  );
}

export function ButtonRow({ className, ...props }: React.ComponentProps<"div">) {
  return <div className={cn("flex flex-wrap items-center gap-2", className)} {...props} />;
}

export function Page({
  active,
  className,
  children,
}: {
  active: boolean;
  className?: string;
  children: React.ReactNode;
}) {
  // Pages stay mounted so long-running flows (device sign-in, setup batches,
  // timers) keep running while the user looks at another tab.
  return (
    <div hidden={!active} className={cn("animate-page-in mx-auto grid w-full max-w-4xl gap-5", className)}>
      {children}
    </div>
  );
}

export function KV({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="bg-muted/40 rounded-md border px-3 py-2">
      <div className="text-muted-foreground text-[11px] tracking-wide uppercase">{label}</div>
      <div className="text-sm font-semibold tabular-nums">{value}</div>
    </div>
  );
}

export function StatusDot({ state }: { state: "ok" | "warn" | "err" | "idle" }) {
  const color =
    state === "ok" ? "bg-success" : state === "err" ? "bg-destructive" : state === "warn" ? "bg-warning" : "bg-muted-foreground/50";
  return <span className={cn("inline-block size-2.5 shrink-0 rounded-full", color)} aria-hidden />;
}

/** Dashed placeholder for "nothing here yet" with an optional call to action. */
export function EmptyState({
  icon: Icon,
  title,
  hint,
  action,
  className,
}: {
  icon?: LucideIcon;
  title: React.ReactNode;
  hint?: React.ReactNode;
  action?: React.ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn(
        "flex flex-col items-center justify-center gap-2 rounded-lg border border-dashed px-6 py-8 text-center",
        className,
      )}
    >
      {Icon ? <Icon className="text-muted-foreground size-5" aria-hidden /> : null}
      <div className="text-sm font-medium">{title}</div>
      {hint ? <p className="text-muted-foreground max-w-md text-xs leading-relaxed">{hint}</p> : null}
      {action ? <div className="mt-1">{action}</div> : null}
    </div>
  );
}

/** Skeleton rows announced as a polite status while a first fetch is pending. */
export function LoadingState({
  rows = 3,
  label = "Loading…",
  className,
}: {
  rows?: number;
  label?: string;
  className?: string;
}) {
  return (
    <div role="status" aria-live="polite" className={cn("grid gap-2", className)}>
      <span className="sr-only">{label}</span>
      {Array.from({ length: rows }, (_, i) => (
        <Skeleton key={i} className="h-8 w-full" />
      ))}
    </div>
  );
}

/** Inline message block; errors are announced immediately, other kinds politely. */
export function InlineNotice({
  variant = "info",
  title,
  children,
  action,
  className,
}: {
  variant?: "info" | "warning" | "error";
  title?: React.ReactNode;
  children?: React.ReactNode;
  action?: React.ReactNode;
  className?: string;
}) {
  const Icon = variant === "error" ? AlertTriangle : variant === "warning" ? AlertTriangle : Info;
  const tone =
    variant === "error"
      ? "border-destructive/40 bg-destructive/10 text-destructive"
      : variant === "warning"
        ? "border-warning/40 bg-warning/10 text-warning"
        : "border-border bg-muted/30 text-muted-foreground";
  return (
    <div
      role={variant === "error" ? "alert" : "status"}
      className={cn("flex flex-wrap items-start gap-2.5 rounded-md border px-3 py-2 text-xs leading-relaxed", tone, className)}
    >
      <Icon className="mt-0.5 size-3.5 shrink-0" aria-hidden />
      <div className="min-w-0 flex-1">
        {title ? <div className="font-medium">{title}</div> : null}
        {children ? <div className="opacity-90">{children}</div> : null}
      </div>
      {action ? <div className="shrink-0">{action}</div> : null}
    </div>
  );
}

/** Modal confirmation for destructive or irreversible actions. */
export function ConfirmDialog({
  open,
  onOpenChange,
  title,
  description,
  confirmLabel = "Confirm",
  cancelLabel = "Cancel",
  destructive = false,
  onConfirm,
  children,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: React.ReactNode;
  description?: React.ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  destructive?: boolean;
  onConfirm: () => unknown | Promise<unknown>;
  children?: React.ReactNode;
}) {
  const [busy, setBusy] = React.useState(false);
  const busyRef = React.useRef(false);
  const run = async () => {
    // `aria-disabled` does not block clicks, so guard synchronously against a
    // second click starting another destructive run while one is pending.
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    try {
      await onConfirm();
      onOpenChange(false);
    } catch (e) {
      toastErr("Action failed", e instanceof Error ? e.message : String(e));
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  };
  return (
    <Dialog open={open} onOpenChange={(v) => !busy && onOpenChange(v)}>
      <DialogContent showCloseButton={!busy}>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          {description ? <DialogDescription>{description}</DialogDescription> : null}
        </DialogHeader>
        {children}
        <DialogFooter>
          <Button type="button" variant="outline" onClick={() => onOpenChange(false)} disabled={busy}>
            {cancelLabel}
          </Button>
          <Button
            type="button"
            variant={destructive ? "destructive" : "default"}
            onClick={run}
            disabled={busy}
            aria-disabled={busy || undefined}
            aria-busy={busy || undefined}
            className={cn(busy && "opacity-70")}
          >
            {busy ? <Loader2 className="animate-spin" aria-hidden /> : null}
            {confirmLabel}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** Clipboard button with a transient "copied" state that clears on unmount. */
export function CopyButton({
  value,
  label = "Copy",
  copiedLabel = "Copied",
  toastTitle,
  className,
  size = "sm",
  variant = "outline",
}: {
  value: string;
  label?: string;
  copiedLabel?: string;
  toastTitle?: string;
  className?: string;
  size?: React.ComponentProps<typeof Button>["size"];
  variant?: React.ComponentProps<typeof Button>["variant"];
}) {
  const [copied, setCopied] = React.useState(false);
  const timer = React.useRef<number | null>(null);
  React.useEffect(
    () => () => {
      if (timer.current !== null) window.clearTimeout(timer.current);
    },
    [],
  );
  const onCopy = async () => {
    try {
      await navigator.clipboard.writeText(value);
    } catch {
      toastErr("Copy failed", "Select the text and copy it manually.");
      return;
    }
    setCopied(true);
    toastOk("Copied", toastTitle);
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setCopied(false), 1600);
  };
  return (
    <Button type="button" variant={variant} size={size} onClick={onCopy} className={className}>
      {copied ? <Check className="text-success" aria-hidden /> : <ClipboardCopy aria-hidden />}
      {copied ? copiedLabel : label}
    </Button>
  );
}
