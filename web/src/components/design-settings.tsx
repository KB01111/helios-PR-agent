import { Badge, Field, Input, Select, Switch, Textarea } from "@/components/ui";
import type { DesignSettings } from "@/lib/api";

export const DEFAULT_DESIGN_SETTINGS: DesignSettings = {
  enabled: true,
  screenshots: true,
  sandbox: "none",
  preview_url: "http://localhost:5173",
  routes: ["/"],
  themes: "both",
  viewports: ["desktop", "mobile"],
  max_screenshots: 4,
  project_dir: "",
  ready_selector: "",
  install_command: "",
  dev_command: "",
  ui_globs: [],
  focus: "",
  analyze_images: false,
};

const VIEWPORTS = [
  { value: "desktop", label: "Desktop", size: "1440 × 900" },
  { value: "mobile", label: "Mobile", size: "390 × 844" },
  { value: "tablet", label: "Tablet", size: "834 × 1112" },
] as const;

export function normalizeMaxScreenshots(value: number | undefined): number {
  return typeof value === "number" && Number.isFinite(value)
    ? Math.max(1, Math.min(12, Math.round(value)))
    : DEFAULT_DESIGN_SETTINGS.max_screenshots;
}

export function DesignSettingsFields({
  value,
  onChange,
}: {
  value: DesignSettings;
  onChange: (value: DesignSettings) => void;
}) {
  const set = <K extends keyof DesignSettings,>(key: K, next: DesignSettings[K]) =>
    onChange({ ...value, [key]: next });
  const capture = value.screenshots && value.sandbox !== "none";
  const routes = new Set(value.routes.map((route) => route.trim()).filter(Boolean));
  const viewCount = Math.max(1, routes.size) * value.viewports.length * (value.themes === "both" ? 2 : 1);
  return (
    <section className="grid gap-4 rounded-lg border border-border/80 bg-surface-subtle/50 p-4" aria-labelledby="visual-settings">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 id="visual-settings" className="text-sm font-semibold">Visual review</h3>
        <Badge tone={capture ? "accent" : "neutral"}>
          {capture ? `${Math.min(viewCount, normalizeMaxScreenshots(value.max_screenshots))} of ${viewCount} views planned` : "Diff only"}
        </Badge>
      </div>
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-medium">Run on the selected trigger</span>
        <Switch label="Enable design add-on" checked={value.enabled} onChange={(next) => set("enabled", next)} />
      </div>
      <Field
        label="Screenshot sandbox"
        hint={value.sandbox === "vercel"
          ? "Configure Vercel credentials on the connected backend."
          : value.sandbox === "box"
            ? "Configure UPSTASH_BOX_API_KEY on the connected backend."
            : "Select a sandbox to render the PR and attach screenshots."}
      >
        <Select value={capture ? value.sandbox : "none"} onChange={(e) => {
          const sandbox = e.target.value as DesignSettings["sandbox"];
          onChange({ ...value, sandbox, screenshots: sandbox !== "none" });
        }}>
          <option value="none">Diff only</option>
          <option value="vercel">Vercel Sandbox</option>
          <option value="box">Upstash Box</option>
          {value.sandbox === "auto" && <option value="auto">Use saved execution runtime</option>}
        </Select>
      </Field>
      {capture && (
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Preview URL" hint="Use the local origin inside the sandbox.">
            <Input required type="url" maxLength={500} value={value.preview_url} onChange={(e) => set("preview_url", e.target.value)} />
          </Field>
          <Field label="App directory" hint="Optional path from the repository root.">
            <Input placeholder="apps/web" maxLength={200} value={value.project_dir} onChange={(e) => set("project_dir", e.target.value)} />
          </Field>
          <Field label="Preview routes" hint="One per line. Capture starts with the first route.">
            <Textarea value={value.routes.join("\n")} rows={3} onChange={(e) => set("routes", e.target.value.split("\n"))} />
          </Field>
          <div className="grid content-start gap-3">
            <Field label="Theme preference">
              <Select value={value.themes} onChange={(e) => set("themes", e.target.value as DesignSettings["themes"])}>
                <option value="both">Light and dark</option>
                <option value="light">Light</option>
                <option value="dark">Dark</option>
              </Select>
            </Field>
            <Field label="Screenshot limit">
              <Input type="number" min={1} max={12} value={Number.isFinite(value.max_screenshots) ? value.max_screenshots : ""} onChange={(e) => set("max_screenshots", e.target.valueAsNumber)} />
            </Field>
          </div>
          <fieldset className="flex flex-wrap gap-2 sm:col-span-2">
            <legend className="mb-1.5 text-xs font-medium">Viewports</legend>
            {VIEWPORTS.map(({ value: viewport, label, size }) => {
              const checked = value.viewports.includes(viewport);
              return (
                <label key={viewport} className="flex items-center gap-2 rounded-md border border-border bg-card px-3 py-2 text-xs">
                  <input
                    type="checkbox"
                    className="accent-primary"
                    checked={checked}
                    disabled={checked && value.viewports.length === 1}
                    onChange={(e) => set("viewports", e.target.checked
                      ? [...value.viewports, viewport] : value.viewports.filter((item) => item !== viewport))}
                  />
                  <span>{label} <span className="text-muted-foreground">{size}</span></span>
                </label>
              );
            })}
          </fieldset>
          <Field label="Install command">
            <Input placeholder="Auto-detect package manager" maxLength={300} value={value.install_command} onChange={(e) => set("install_command", e.target.value)} />
          </Field>
          <Field label="Preview command">
            <Input placeholder="npm run dev -- --host localhost" maxLength={300} value={value.dev_command} onChange={(e) => set("dev_command", e.target.value)} />
          </Field>
          <Field label="Ready selector" hint="Wait until this element is visible before capture." className="sm:col-span-2">
            <Input placeholder="[data-preview-ready]" maxLength={300} value={value.ready_selector} onChange={(e) => set("ready_selector", e.target.value)} />
          </Field>
          <div className="flex items-center justify-between gap-3 rounded-md border border-border bg-card p-3 sm:col-span-2">
            <div className="grid gap-1">
              <span className="text-xs font-medium">Analyze screenshots with the review model</span>
              <span className="text-xs text-muted-foreground">Send up to four PNGs to the configured model provider.</span>
            </div>
            <Switch label="Analyze screenshots" checked={value.analyze_images} onChange={(next) => set("analyze_images", next)} />
          </div>
        </div>
      )}
      <Field label="Design guidance" hint="Share the design rules and UI details you want reviewed.">
        <Textarea rows={2} maxLength={1000} value={value.focus} placeholder="Use the app’s semantic color tokens in both themes." onChange={(e) => set("focus", e.target.value)} />
      </Field>
      <Field label="Additional UI paths" hint="Optional globs, one per line.">
        <Textarea rows={2} value={value.ui_globs.join("\n")} placeholder="packages/tokens/**" onChange={(e) => set("ui_globs", e.target.value.split("\n"))} />
      </Field>
    </section>
  );
}
