/**
 * Operator UI for configuring per-repository Visual Verification policy (Section 18).
 */
import { Eye, FloppyDisk } from "@phosphor-icons/react";
import { useState } from "react";
import { isValidRepo, useApi, type VisualVerificationConfig } from "@/lib/api";
import { Badge, Button, Field, Input, SectionCard, Select, Switch, useAction } from "./ui";

const DEFAULT_CFG: VisualVerificationConfig = {
  enabled: true,
  mode: "advisory",
  comparison_strategy: "target_branch",
  routes: ["/"],
  viewports: ["desktop", "mobile"],
  themes: "both",
  browsers: ["chromium"],
  max_screenshots: 12,
  diff_threshold: 0.1,
  human_approval_required: false,
  accessibility: {
    enabled: true,
    fail_on_new_impacts: ["critical", "serious"],
    block_existing: false,
    ignore_rules: [],
  },
  vision: {
    enabled: true,
    allow_private_images: false,
    max_images: 4,
  },
};

export function VisualVerificationPolicyCard() {
  const api = useApi();
  const { busy, run } = useAction();
  const [repo, setRepo] = useState("");
  const [cfg, setCfg] = useState<VisualVerificationConfig | null>(null);

  const loadRepo = async () => {
    const trimmed = repo.trim();
    if (!isValidRepo(trimmed)) return;
    const res = await run("vis-load", () => api.visualConfig(trimmed));
    if (res?.config) setCfg({ ...DEFAULT_CFG, ...res.config });
  };

  const saveRepo = async () => {
    const trimmed = repo.trim();
    if (!cfg || !isValidRepo(trimmed)) return;
    const res = await run("vis-save", () => api.saveVisualConfig(trimmed, cfg), "Visual verification policy saved");
    if (res?.config) setCfg(res.config);
  };

  return (
    <SectionCard
      icon={<Eye />}
      title="Visual verification policy"
      description="Configure automatic UI verification mode (off, advisory, enforce), browser matrix, accessibility rules, and vision privacy per repository. Base-branch .pragent.yaml remains the trusted policy source."
      badge={cfg ? <Badge tone={cfg.mode === "enforce" ? "accent" : "neutral"}>{cfg.mode}</Badge> : undefined}
    >
      <div className="grid gap-4" data-testid="visual-policy-settings">
        <div className="flex flex-wrap items-end gap-2">
          <Field label="Repository (owner/name)" className="min-w-60 flex-1">
            <Input
              placeholder="KB01111/helios-PR-agent"
              value={repo}
              onChange={(e) => setRepo(e.target.value)}
            />
          </Field>
          <Button size="sm" variant="outline" disabled={!isValidRepo(repo)} busy={busy === "vis-load"} onClick={() => void loadRepo()}>
            Load policy
          </Button>
        </div>

        {cfg && (
          <div className="grid gap-4 rounded-lg border border-border/80 bg-surface-subtle/50 p-4 sm:grid-cols-2">
            <Field label="Enforcement mode" hint="Advisory never blocks merges; enforce fails closed on regressions or incomplete coverage.">
              <Select
                aria-label="Visual enforcement mode"
                value={cfg.mode}
                onChange={(e) => {
                  const mode = e.target.value as VisualVerificationConfig["mode"];
                  setCfg({ ...cfg, mode, enabled: mode !== "off" });
                }}
              >
                <option value="off">Off</option>
                <option value="advisory">Advisory (default)</option>
                <option value="enforce">Enforce (fail-closed gate)</option>
              </Select>
            </Field>
            <Field label="Comparison strategy">
              <Select
                aria-label="Comparison strategy"
                value={cfg.comparison_strategy}
                onChange={(e) =>
                  setCfg({ ...cfg, comparison_strategy: e.target.value as VisualVerificationConfig["comparison_strategy"] })
                }
              >
                <option value="target_branch">Target branch (default)</option>
                <option value="merge_base">Merge base (PR attribution)</option>
                <option value="merge_candidate">Merge candidate</option>
              </Select>
            </Field>
            <Field label="Themes">
              <Select
                aria-label="Visual themes"
                value={cfg.themes}
                onChange={(e) => setCfg({ ...cfg, themes: e.target.value as VisualVerificationConfig["themes"] })}
              >
                <option value="both">Light and dark</option>
                <option value="light">Light only</option>
                <option value="dark">Dark only</option>
              </Select>
            </Field>
            <Field label="Max screenshots per run">
              <Input
                type="number"
                min={1}
                max={48}
                value={cfg.max_screenshots}
                onChange={(e) => setCfg({ ...cfg, max_screenshots: Math.max(1, Math.min(48, Number(e.target.value) || 12)) })}
              />
            </Field>
            <div className="flex items-center justify-between gap-2 rounded-md border border-border bg-card p-3">
              <div className="grid gap-0.5 text-xs">
                <span className="font-medium">Require human visual approval</span>
                <span className="text-muted-foreground">Bind approval to baseline SHA, head SHA, and digest.</span>
              </div>
              <Switch
                label="Require human visual approval"
                checked={Boolean(cfg.human_approval_required)}
                onChange={(checked) => setCfg({ ...cfg, human_approval_required: checked })}
              />
            </div>
            <div className="flex items-center justify-between gap-2 rounded-md border border-border bg-card p-3">
              <div className="grid gap-0.5 text-xs">
                <span className="font-medium">Allow private images in AI vision</span>
                <span className="text-muted-foreground">Off by default to keep private screenshots local.</span>
              </div>
              <Switch
                label="Allow private images in AI vision"
                checked={Boolean(cfg.vision?.allow_private_images)}
                onChange={(checked) =>
                  setCfg({
                    ...cfg,
                    vision: {
                      enabled: cfg.vision?.enabled ?? true,
                      max_images: cfg.vision?.max_images ?? 4,
                      allow_private_images: checked,
                    },
                  })
                }
              />
            </div>
            <div className="flex justify-end sm:col-span-2">
              <Button size="sm" variant="primary" busy={busy === "vis-save"} onClick={() => void saveRepo()}>
                <FloppyDisk /> Save visual policy
              </Button>
            </div>
          </div>
        )}
      </div>
    </SectionCard>
  );
}
