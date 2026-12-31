import * as React from "react";
import { AlertTriangle, RotateCcw } from "lucide-react";
import { Button } from "@/components/ui/button";

interface ErrorBoundaryProps {
  children: React.ReactNode;
  /** Short name of the region that failed, e.g. the page label. */
  label?: string;
  /** When false, a crashed page stays silent instead of covering the active one. */
  active?: boolean;
  /** Called after the boundary resets so the owner can refetch or reset state. */
  onReset?: () => void;
}

interface ErrorBoundaryState {
  error: Error | null;
}

/**
 * Keeps one broken view from blanking the whole window. Wrap each page (and the
 * app root) so a render error degrades to a retry card instead of a white screen.
 */
export class ErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, info: React.ErrorInfo) {
    console.error(`[ui] ${this.props.label ?? "view"} crashed`, error, info.componentStack);
  }

  private reset = () => {
    // React.lazy caches a rejected chunk import, so clearing state alone can
    // never recover it; a reload fetches the chunk again.
    const msg = this.state.error?.message ?? "";
    if (/Failed to fetch dynamically imported module|Importing a module script failed|error loading dynamically imported module|ChunkLoadError|Loading chunk/i.test(msg)) {
      window.location.reload();
      return;
    }
    this.setState({ error: null });
    this.props.onReset?.();
  };

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    if (this.props.active === false) return null;
    return (
      <div
        role="alert"
        className="border-destructive/40 bg-destructive/5 mx-auto grid max-w-2xl justify-items-start gap-3 rounded-lg border p-5"
      >
        <div className="text-destructive flex items-center gap-2 text-sm font-semibold">
          <AlertTriangle className="size-4" aria-hidden />
          {this.props.label ? `${this.props.label} failed to render` : "This view failed to render"}
        </div>
        <p className="text-muted-foreground text-sm leading-relaxed">
          The rest of the app is still usable. The error was logged to the developer console.
        </p>
        <pre className="bg-muted/40 text-muted-foreground w-full overflow-auto rounded-md border px-3 py-2 font-mono text-xs whitespace-pre-wrap">
          {error.message}
        </pre>
        <Button type="button" variant="outline" size="sm" onClick={this.reset}>
          <RotateCcw />
          Try again
        </Button>
      </div>
    );
  }
}
