import * as React from "react";
import {
  ClipboardCopy,
  Download,
  FileCode2,
  Plus,
  RefreshCw,
  Save,
  Trash2,
  X,
} from "lucide-react";
import { AsyncButton, ButtonRow, Console, Field, FieldGrid, Hint, Page, Section } from "@/components/common";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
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
import { ScrollArea } from "@/components/ui/scroll-area";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Separator } from "@/components/ui/separator";
import { Slider } from "@/components/ui/slider";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { apiGet, apiMut, backendUrl } from "@/lib/api";
import { refreshAgents } from "@/lib/actions";
import {
  copyToClipboard,
  getRepoConfig,
  isValidRepo,
  mergePragentYaml,
  validatePathInstructions,
  type PragentYamlInput,
} from "@/lib/cloud-agent";
import {
  useApp,
  type AgentKind,
  type AutofixMode,
  type DesignSandbox,
  type DesignSettings,
  type ImpeccableSandbox,
  type ImpeccableSettings,
  type DesignTheme,
  type DesignViewport,
  type MergeGateMode,
  type PathInstruction,
  type ReviewProfile,
} from "@/lib/store";
import { errText, githubCommitRepoFile, githubReadRepoFile, jsonObj, tauriInvoke } from "@/lib/tauri";
import { toastErr, toastOk } from "@/lib/toast";

const NEW = "__new__";

const TRIGGERS = [
  { value: "on_commit", label: "on_commit — every push / PR sync" },
  { value: "on_label", label: "on_label — only on matching label" },
  { value: "manual", label: "manual — API dispatch only" },
];
const MODES = [
  { value: "review_only", label: "review_only — no sandbox" },
  { value: "interactive", label: "interactive — Upstash Box" },
  { value: "ephemeral", label: "ephemeral — Vercel Sandbox" },
];
const PROFILES: { value: ReviewProfile; label: string }[] = [
  { value: "chill", label: "chill — high confidence (≥0.70), max 2 nits" },
  { value: "assertive", label: "assertive — thorough (≥0.50), max 6 nits" },
];
const MERGE_GATES: { value: MergeGateMode; label: string }[] = [
  { value: "off", label: "off — compute internally only" },
  { value: "advisory", label: "advisory — neutral Check Run + sticky checklist" },
  { value: "required", label: "required — fail Check Run below threshold" },
];
const AUTOFIX_MODES: { value: AutofixMode; label: string }[] = [
  { value: "suggest", label: "suggest — committable suggestion blocks" },
  { value: "off", label: "off — comments only" },
  { value: "stacked", label: "stacked — fix PR (sandbox)" },
  { value: "push", label: "push — push fix commit (same-repo PRs)" },
];
const AGENT_KINDS: { value: AgentKind; label: string; hint: string }[] = [
  {
    value: "code",
    label: "Code reviewer — review engine, findings & merge readiness",
    hint: "The normal PR agent: structured findings, inline comments, merge readiness and optional autofix.",
  },
  {
    value: "design",
    label: "Design add-on — UI, theme & visual QA",
    hint: "Posts its own sticky design review and non-blocking check. Never inline code comments and never affects merge readiness.",
  },
  {
    value: "impeccable",
    label: "Impeccable add-on — UI anti-pattern scan",
    hint: "Runs the Impeccable detector (impeccable.style) on the UI files a PR changes. No model or API key. Posts a sticky comment and non-blocking check.",
  },
];
const IMPECCABLE_SANDBOXES: { value: ImpeccableSandbox; label: string }[] = [
  { value: "auto", label: "auto — follow execution mode (review_only runs npx locally)" },
  { value: "vercel", label: "vercel — Vercel Sandbox (ephemeral)" },
  { value: "box", label: "Upstash Box (ephemeral)" },
  { value: "local", label: "local — npx on the backend host" },
  { value: "none", label: "none — pause scanning" },
];
const DEFAULT_IMPECCABLE: ImpeccableSettings = {
  enabled: true,
  ui_globs: [],
  sandbox: "auto",
  scope: [],
  design_system: true,
  max_files: 60,
  max_listed: 15,
  ignore_rules: [],
  project_dir: "",
};

function readList(raw: any): string[] {
  return Array.isArray(raw) ? raw.map((x: any) => String(x)).filter(Boolean) : [];
}

function readImpeccable(raw: any): ImpeccableSettings {
  const d = raw && typeof raw === "object" ? raw : {};
  const num = (v: any, lo: number, hi: number, dflt: number) =>
    typeof v === "number" && Number.isFinite(v) ? Math.max(lo, Math.min(hi, Math.round(v))) : dflt;
  const sandbox: ImpeccableSandbox =
    d.sandbox === "vercel" || d.sandbox === "box" || d.sandbox === "local" || d.sandbox === "none"
      ? d.sandbox
      : "auto";
  return {
    enabled: typeof d.enabled === "boolean" ? d.enabled : true,
    ui_globs: readList(d.ui_globs),
    sandbox,
    scope: readList(d.scope),
    design_system: typeof d.design_system === "boolean" ? d.design_system : true,
    max_files: num(d.max_files, 1, 200, 60),
    max_listed: num(d.max_listed, 1, 50, 15),
    ignore_rules: readList(d.ignore_rules),
    project_dir: typeof d.project_dir === "string" ? d.project_dir : "",
  };
}
const DESIGN_SANDBOXES: { value: DesignSandbox; label: string }[] = [
  { value: "auto", label: "auto — follow execution mode" },
  { value: "vercel", label: "vercel — Vercel Sandbox (ephemeral)" },
  { value: "box", label: "Upstash Box (ephemeral)" },
  { value: "none", label: "none — text-only (no screenshots)" },
];
const DESIGN_THEMES: { value: DesignTheme; label: string }[] = [
  { value: "both", label: "both — light + dark" },
  { value: "light", label: "light only" },
  { value: "dark", label: "dark only" },
];
const DESIGN_VIEWPORTS: { value: DesignViewport; label: string }[] = [
  { value: "desktop", label: "Desktop (1440×900)" },
  { value: "mobile", label: "Mobile (390×844)" },
  { value: "tablet", label: "Tablet (834×1112)" },
];
const DEFAULT_DESIGN: DesignSettings = {
  enabled: true,
  ui_globs: [],
  screenshots: true,
  sandbox: "auto",
  preview_url: "http://localhost:5173",
  routes: ["/"],
  themes: "both",
  viewports: ["desktop"],
  install_command: "",
  dev_command: "",
  max_screenshots: 4,
  project_dir: "",
  ready_selector: "",
  analyze_images: false,
  focus: "",
};

function readDesign(raw: any): DesignSettings {
  const d = raw && typeof raw === "object" ? raw : {};
  const sandbox: DesignSandbox =
    d.sandbox === "vercel" || d.sandbox === "box" || d.sandbox === "none" ? d.sandbox : "auto";
  const themes: DesignTheme = d.themes === "light" || d.themes === "dark" ? d.themes : "both";
  const viewports: DesignViewport[] = Array.isArray(d.viewports)
    ? (d.viewports.filter((v: any) => v === "desktop" || v === "mobile" || v === "tablet") as DesignViewport[])
    : [];
  return {
    enabled: d.enabled !== false,
    ui_globs: Array.isArray(d.ui_globs) ? d.ui_globs.map((g: any) => String(g)).filter(Boolean) : [],
    screenshots: d.screenshots !== false,
    sandbox,
    preview_url: typeof d.preview_url === "string" && d.preview_url ? d.preview_url : DEFAULT_DESIGN.preview_url,
    routes:
      Array.isArray(d.routes) && d.routes.length
        ? d.routes.map((r: any) => String(r)).filter(Boolean)
        : ["/"],
    themes,
    viewports: viewports.length ? viewports : ["desktop"],
    install_command: typeof d.install_command === "string" ? d.install_command : "",
    dev_command: typeof d.dev_command === "string" ? d.dev_command : "",
    max_screenshots:
      typeof d.max_screenshots === "number" && Number.isFinite(d.max_screenshots)
        ? Math.max(1, Math.min(12, Math.round(d.max_screenshots)))
        : DEFAULT_DESIGN.max_screenshots,
    focus: typeof d.focus === "string" ? d.focus : "",
    project_dir: typeof d.project_dir === "string" ? d.project_dir : "",
    ready_selector: typeof d.ready_selector === "string" ? d.ready_selector : "",
    analyze_images: d.analyze_images === true,
  };
}

interface Form {
  name: string;
  prompt: string;
  trigger: string;
  label: string;
  mode: string;
  kind: AgentKind;
  profile: ReviewProfile;
  memoryEnabled: boolean;
  mergeGate: MergeGateMode;
  scoreThreshold: number;
  chatEnabled: boolean;
  autofix: AutofixMode;
  pathInstructions: PathInstruction[];
  design: DesignSettings;
  impeccable: ImpeccableSettings;
}

const EMPTY: Form = {
  name: "",
  prompt: "",
  trigger: "on_commit",
  label: "",
  mode: "review_only",
  kind: "code",
  profile: "chill",
  memoryEnabled: true,
  mergeGate: "advisory",
  scoreThreshold: 85,
  chatEnabled: true,
  autofix: "suggest",
  pathInstructions: [],
  design: DEFAULT_DESIGN,
  impeccable: DEFAULT_IMPECCABLE,
};

export function AgentsPage({ active }: { active: boolean }) {
  const agents = useApp((s) => s.agents);
  const picked = useApp((s) => s.pickedRepos);
  const setPicked = useApp((s) => s.setPickedRepos);
  const remote = useApp((s) => s.remoteRepos);
  const setRemote = useApp((s) => s.setRemoteRepos);
  const github = useApp((s) => s.secrets.github);

  const [selectedId, setSelectedId] = React.useState(NEW);
  const [form, setForm] = React.useState<Form>(EMPTY);
  const [repoAdd, setRepoAdd] = React.useState("");
  const [msg, setMsg] = React.useState("Agents not loaded.");
  const [confirmDelete, setConfirmDelete] = React.useState(false);

  // .pragent.yaml Preview & Commit dialog
  const [yamlOpen, setYamlOpen] = React.useState(false);
  const [yamlRepo, setYamlRepo] = React.useState("");
  const [existingRepoYaml, setExistingRepoYaml] = React.useState<string | null>(null);
  const [existingRepoYamlFor, setExistingRepoYamlFor] = React.useState<string>("");
  const [existingSource, setExistingSource] = React.useState<string>("");
  const [yamlLoading, setYamlLoading] = React.useState(false);
  const yamlSeqRef = React.useRef(0);

  // Selecting/saving/deleting is serialized: the selected id only changes together with its form.
  const [busy, setBusy] = React.useState(false);
  const patch = (p: Partial<Form>) => setForm((f) => ({ ...f, ...p }));
  const patchDesign = (p: Partial<DesignSettings>) =>
    setForm((f) => ({ ...f, design: { ...f.design, ...p } }));
  const patchImpeccable = (p: Partial<ImpeccableSettings>) =>
    setForm((f) => ({ ...f, impeccable: { ...f.impeccable, ...p } }));
  const setAgentKind = (kind: AgentKind) => {
    if (kind === "design") {
      // Design agents need a sandbox to screenshot; default to an ephemeral one.
      patch({
        kind,
        mode: form.mode === "review_only" ? "ephemeral" : form.mode,
        trigger: form.trigger === "manual" ? "on_commit" : form.trigger,
        design: { ...form.design, screenshots: true },
      });
    } else if (kind === "impeccable") {
      patch({ kind, trigger: form.trigger === "manual" ? "on_commit" : form.trigger });
    } else {
      patch({ kind });
    }
  };

  const allRepos = React.useMemo(() => Array.from(new Set([...picked, ...remote])).sort(), [picked, remote]);

  const fillForm = (a: any) => {
    const rawInstructions = Array.isArray(a.path_instructions)
      ? a.path_instructions
          .filter((x: any) => x && typeof x === "object")
          .map((x: any) => ({ path: String(x.path || ""), instructions: String(x.instructions || "") }))
      : [];
    setForm({
      name: a.name || "",
      prompt: a.system_prompt || "",
      trigger:
        (a.agent_kind === "design" || a.agent_kind === "impeccable") && a.trigger === "manual"
          ? "on_commit"
          : a.trigger || "on_commit",
      label: a.trigger_label || "",
      mode: a.runtime_mode || "review_only",
      kind: a.agent_kind === "design" || a.agent_kind === "impeccable" ? a.agent_kind : "code",
      profile: a.profile === "assertive" ? "assertive" : "chill",
      memoryEnabled: typeof a.memory_enabled === "boolean" ? a.memory_enabled : true,
      mergeGate: a.merge_gate === "off" || a.merge_gate === "required" ? a.merge_gate : "advisory",
      scoreThreshold:
        typeof a.score_threshold === "number" && Number.isFinite(a.score_threshold)
          ? Math.max(0, Math.min(100, Math.round(a.score_threshold)))
          : 85,
      chatEnabled: typeof a.chat_enabled === "boolean" ? a.chat_enabled : true,
      autofix:
        a.autofix === "off" || a.autofix === "stacked" || a.autofix === "push" ? a.autofix : "suggest",
      pathInstructions: rawInstructions,
      design: readDesign(a.design),
      impeccable: readImpeccable(a.impeccable),
    });
    const targets: string[] = Array.isArray(a.target_repos) ? a.target_repos : [];
    loadedRepos.current = targets;
    setPicked(targets);
  };

  const refresh = async (preferred?: string) => {
    setMsg("Loading agents…");
    setBusy(true); // serialized with selection and save
    try {
      const list = await refreshAgents();
      if (list === null) {
        setMsg(`Refresh failed (is backend up at ${backendUrl()}?)`);
        return;
      }
      setMsg(`Loaded ${list.length} agent(s).`);
      const keep = preferred !== undefined ? preferred : selectedId;
      if (keep && list.some((a) => a.id === keep)) {
        setSelectedId(keep);
      } else if (selectedId !== NEW || preferred !== undefined) {
        // The open agent no longer exists: clear the form together with the selection.
        selectSeq.current++;
        setSelectedId(NEW);
        fillForm({});
      }
    } finally {
      setBusy(false);
    }
  };

  // `agents` can also change from other flows (repo setup syncs an agent); count shows live.
  const selectSeq = React.useRef(0);
  const loadedRepos = React.useRef<string[]>([]);
  const onSelect = async (id: string) => {
    const seq = ++selectSeq.current; // only the newest selection may fill the form
    if (id === NEW) {
      setSelectedId(NEW);
      fillForm({});
      return;
    }
    setBusy(true);
    try {
      const a = (await apiGet("/agents/" + encodeURIComponent(id))) || {};
      if (seq === selectSeq.current) {
        fillForm(a);
        setSelectedId(id); // commit the id together with its loaded form
      }
    } catch (e) {
      if (seq === selectSeq.current) toastErr("Agent", errText(e, 200));
    } finally {
      if (seq === selectSeq.current) setBusy(false);
    }
  };

  // Repo setup can add targets to the agent that is open here; merge them in so a
  // later save does not silently drop them.
  React.useEffect(() => {
    const cur = agents.find((a) => a.id === selectedId);
    const targets = cur && Array.isArray(cur.target_repos) ? cur.target_repos : null;
    if (!targets) return;
    const added = targets.filter((r) => !loadedRepos.current.includes(r));
    loadedRepos.current = targets;
    if (added.length) setPicked(Array.from(new Set([...useApp.getState().pickedRepos, ...added])));
  }, [agents, selectedId, setPicked]);

  const save = async () => {
    const cleanedRules = form.pathInstructions
      .map((r) => ({ path: r.path.trim(), instructions: r.instructions.trim() }))
      .filter((r) => r.path && r.instructions);
    const design: DesignSettings = {
      ...form.design,
      ui_globs: form.design.ui_globs.map((g) => g.trim()).filter(Boolean),
      routes: form.design.routes.map((r) => r.trim()).filter(Boolean),
      preview_url: form.design.preview_url.trim() || DEFAULT_DESIGN.preview_url,
      install_command: form.design.install_command.trim(),
      dev_command: form.design.dev_command.trim(),
      project_dir: form.design.project_dir.trim(),
      ready_selector: form.design.ready_selector.trim(),
      focus: form.design.focus.trim(),
    };
    const impeccable: ImpeccableSettings = {
      ...form.impeccable,
      ui_globs: form.impeccable.ui_globs.map((g) => g.trim()).filter(Boolean),
      scope: form.impeccable.scope.map((x) => x.trim().toLowerCase()).filter(Boolean),
      ignore_rules: form.impeccable.ignore_rules.map((x) => x.trim()).filter(Boolean),
      project_dir: form.impeccable.project_dir.trim(),
    };
    const body = {
      name: form.name.trim(),
      system_prompt: form.prompt.trim(),
      target_repos: picked,
      trigger: form.trigger,
      trigger_label: form.trigger === "on_label" ? form.label.trim() || null : null,
      runtime_mode: form.mode,
      agent_kind: form.kind,
      design,
      impeccable,
      schema_version: 2,
      profile: form.profile,
      memory_enabled: form.memoryEnabled,
      merge_gate: form.mergeGate,
      score_threshold: form.scoreThreshold,
      chat_enabled: form.chatEnabled,
      autofix: form.autofix,
      path_instructions: cleanedRules,
    };
    if (!body.name) return toastErr("Agent", "Enter an agent name first.");
    if (body.trigger === "on_label" && !body.trigger_label) {
      return toastErr("Agent", "Enter the label name for an on_label agent.");
    }
    setMsg("Saving…");
    setBusy(true);
    try {
      const saved =
        selectedId !== NEW
          ? await apiMut("PUT", "/agents/" + encodeURIComponent(selectedId), body)
          : await apiMut("POST", "/agents", body);
      const savedId = saved && saved.id;
      setMsg("Saved agent " + (savedId || body.name));
      toastOk("Agent saved", savedId || body.name);
      await refresh(savedId || undefined);
    } catch (e) {
      setMsg("Save failed: " + errText(e, 300));
      toastErr("Agent save failed", errText(e, 220));
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    setConfirmDelete(false);
    if (selectedId === NEW) return toastErr("Agent", "Select an existing agent to delete.");
    setMsg("Deleting…");
    setBusy(true);
    try {
      await apiMut("DELETE", "/agents/" + encodeURIComponent(selectedId));
      setMsg("Deleted.");
      toastOk("Agent deleted", selectedId.slice(0, 12));
      fillForm({});
      await refresh(NEW);
    } catch (e) {
      setMsg("Delete failed: " + errText(e, 300));
      toastErr("Delete failed", errText(e, 200));
    } finally {
      setBusy(false);
    }
  };

  const addRepo = () => {
    const v = repoAdd.trim();
    if (!isValidRepo(v)) return toastErr("Repos", "Use valid owner/repo format.");
    if (!picked.includes(v)) setPicked([...picked, v]);
    setRepoAdd("");
  };

  const loadMyRepos = async () => {
    if (!github) {
      setRemote([]);
      return toastErr("GitHub", "Connect GitHub first (Settings).");
    }
    setMsg("Loading repos…");
    try {
      const raw = await tauriInvoke("github_list_repos", { token: github });
      const arr = Array.isArray(raw) ? raw : jsonObj(raw) || [];
      const names = (Array.isArray(arr) ? arr : [])
        .map((r: any) => r.full_name || r.fullName || "")
        .filter(Boolean) as string[];
      setRemote(names);
      setMsg(`Loaded ${names.length} repo(s). Tick to target.`);
      toastOk("Repos loaded", `${names.length} repositories.`);
    } catch (e) {
      setMsg("Repo load failed: " + errText(e, 300));
      toastErr("Repo load failed", errText(e, 200));
    }
  };

  const toggleRepo = (name: string, on: boolean) =>
    setPicked(on ? Array.from(new Set([...picked, name])) : picked.filter((n) => n !== name));

  const addPathRule = () => {
    patch({ pathInstructions: [...form.pathInstructions, { path: "", instructions: "" }] });
  };
  const updatePathRule = (idx: number, next: Partial<PathInstruction>) => {
    patch({
      pathInstructions: form.pathInstructions.map((item, i) => (i === idx ? { ...item, ...next } : item)),
    });
  };
  const removePathRule = (idx: number) => {
    patch({ pathInstructions: form.pathInstructions.filter((_, i) => i !== idx) });
  };

  const yamlInput = React.useMemo<PragentYamlInput>(
    () => ({
      profile: form.profile,
      merge_gate: form.mergeGate,
      score_threshold: form.scoreThreshold,
      memory_enabled: form.memoryEnabled,
      chat_enabled: form.chatEnabled,
      path_instructions: form.pathInstructions,
    }),
    [form.profile, form.mergeGate, form.scoreThreshold, form.memoryEnabled, form.chatEnabled, form.pathInstructions],
  );

  const matchedExistingYaml =
    existingRepoYaml !== null &&
    existingRepoYamlFor === yamlRepo.trim() &&
    existingSource.startsWith("Read directly")
      ? existingRepoYaml
      : null;

  const pathInstructionsError = React.useMemo(
    () => validatePathInstructions(form.pathInstructions),
    [form.pathInstructions],
  );

  const yamlPreviewState = React.useMemo(() => {
    if (pathInstructionsError) {
      return { yaml: "", error: pathInstructionsError };
    }
    try {
      return { yaml: mergePragentYaml(matchedExistingYaml, yamlInput), error: null as string | null };
    } catch (e) {
      return { yaml: "", error: errText(e, 260) };
    }
  }, [pathInstructionsError, matchedExistingYaml, yamlInput]);
  const yamlPreview = yamlPreviewState.yaml;
  const yamlPreviewError = yamlPreviewState.error;

  const loadExistingRepoYaml = React.useCallback(
    async (targetRepo: string, showToastOnError = false) => {
      const repo = targetRepo.trim();
      const mine = ++yamlSeqRef.current;
      if (!isValidRepo(repo) || !github) {
        setExistingRepoYaml(null);
        setExistingRepoYamlFor("");
        setExistingSource("");
        setYamlLoading(false);
        return;
      }
      setYamlLoading(true);
      try {
        const content = await githubReadRepoFile(github, repo, ".pragent.yaml");
        if (mine !== yamlSeqRef.current) return;
        setExistingRepoYaml(content);
        setExistingRepoYamlFor(repo);
        setExistingSource(
          content !== null
            ? "Read directly from default branch (.pragent.yaml) — unmanaged sections preserved on commit"
            : "No existing .pragent.yaml on default branch — will create a new file",
        );
      } catch (e) {
        if (mine !== yamlSeqRef.current) return;
        setExistingRepoYaml(null);
        setExistingRepoYamlFor("");
        setExistingSource("");
        if (showToastOnError) toastErr("Could not read repo config", errText(e, 220));
      } finally {
        if (mine === yamlSeqRef.current) setYamlLoading(false);
      }
    },
    [github],
  );

  const openYamlDialog = () => {
    const target = yamlRepo || picked[0] || allRepos[0] || "";
    setYamlRepo(target);
    setExistingRepoYaml(null);
    setExistingRepoYamlFor("");
    setExistingSource("");
    setYamlOpen(true);
    if (isValidRepo(target) && github) {
      void loadExistingRepoYaml(target, false);
    }
  };

  React.useEffect(() => {
    if (!yamlOpen) return;
    const clean = yamlRepo.trim();
    if (!isValidRepo(clean) || !github) {
      yamlSeqRef.current++;
      setExistingRepoYaml(null);
      setExistingRepoYamlFor("");
      setExistingSource("");
      setYamlLoading(false);
      return;
    }
    const timer = setTimeout(() => void loadExistingRepoYaml(clean, false), 250);
    return () => clearTimeout(timer);
  }, [yamlOpen, yamlRepo, github, loadExistingRepoYaml]);

  const inspectExistingYaml = async () => {
    const repo = yamlRepo.trim();
    if (!isValidRepo(repo)) return toastErr("Repository", "Enter a valid owner/repo first.");
    const mine = ++yamlSeqRef.current;
    setYamlLoading(true);
    try {
      if (github) {
        const content = await githubReadRepoFile(github, repo, ".pragent.yaml");
        if (mine !== yamlSeqRef.current) return;
        if (content !== null) {
          setExistingRepoYaml(content);
          setExistingRepoYamlFor(repo);
          setExistingSource("Read directly from default branch (.pragent.yaml) — unmanaged sections preserved on commit");
          return;
        }
      }
      const res = await getRepoConfig(repo);
      if (mine !== yamlSeqRef.current) return;
      setExistingRepoYaml(JSON.stringify(res.config, null, 2));
      setExistingRepoYamlFor(repo);
      setExistingSource(`Backend effective config (source: ${res.source})`);
    } catch (e) {
      if (mine === yamlSeqRef.current) toastErr("Could not read repo config", errText(e, 220));
    } finally {
      if (mine === yamlSeqRef.current) setYamlLoading(false);
    }
  };

  const commitYaml = async () => {
    const repo = yamlRepo.trim();
    if (!isValidRepo(repo)) return toastErr("Repository", "Enter a valid owner/repo first.");
    if (!github) return toastErr("GitHub token required", "Connect GitHub first to commit .pragent.yaml.");
    const ruleErr = validatePathInstructions(form.pathInstructions);
    if (ruleErr) return toastErr("Invalid path instructions", ruleErr);
    try {
      // Always merge against the latest remote .pragent.yaml so path_filters,
      // pre_merge_checks, labels, tools, weights, and custom sections are preserved.
      const latestRemote = await githubReadRepoFile(github, repo, ".pragent.yaml");
      const merged = mergePragentYaml(latestRemote, yamlInput);
      const res = await githubCommitRepoFile(
        github,
        repo,
        ".pragent.yaml",
        merged,
        "chore: configure PR Agent (.pragent.yaml)",
        { expectedBaseContent: latestRemote },
      );
      toastOk(
        res.changed ? "Committed .pragent.yaml" : ".pragent.yaml already up to date",
        `${repo} (${res.sha.slice(0, 8)})`,
      );
      setYamlOpen(false);
    } catch (e) {
      toastErr("Commit failed", errText(e, 260));
    }
  };

  return (
    <Page active={active}>
      <Section
        title="Agent configuration"
        description="Create a code reviewer (review profile, merge gate, repo memory, path rules) or a design add-on that reviews frontend UI, theme and screenshots."
        action={<Badge variant="outline">{agents.length} agent(s)</Badge>}
        footer={
          <ButtonRow className="w-full">
            <AsyncButton onClick={save} disabled={busy}>
              <Save /> {selectedId === NEW ? "Create agent" : "Save agent"}
            </AsyncButton>
            <Button type="button" variant="outline" onClick={openYamlDialog}>
              <FileCode2 /> .pragent.yaml Preview &amp; Commit
            </Button>
            <AsyncButton variant="outline" onClick={() => refresh()} disabled={busy}>
              <RefreshCw /> Refresh
            </AsyncButton>
            <Button
              type="button"
              variant="destructive"
              disabled={selectedId === NEW || busy}
              onClick={() => setConfirmDelete(true)}
            >
              <Trash2 /> Delete selected
            </Button>
            <span className="text-muted-foreground text-xs">{msg}</span>
          </ButtonRow>
        }
      >
        <FieldGrid>
          <Field label="Existing agents" htmlFor="agent-select">
            <Select value={selectedId} onValueChange={onSelect} disabled={busy}>
              <SelectTrigger id="agent-select" className="w-full">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={NEW}>— new agent —</SelectItem>
                {agents.map((a) => (
                  <SelectItem key={a.id} value={a.id}>
                    {(a.name || a.id) +
                      (a.id ? ` (${a.id.slice(0, 8)})` : "") +
                      (a.agent_kind === "design" ? " · 🎨 design" : a.agent_kind === "impeccable" ? " · ✨ impeccable" : "")}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </Field>
          <Field label="Agent name" htmlFor="agent-name">
            <Input
              id="agent-name"
              value={form.name}
              placeholder="reviewer-main"
              onChange={(e) => patch({ name: e.target.value })}
              autoComplete="off"
            />
          </Field>
        </FieldGrid>

        <Field
          label="Agent type"
          htmlFor="agent-kind"
          hint={AGENT_KINDS.find((k) => k.value === form.kind)?.hint}
        >
          <Select value={form.kind} onValueChange={(v) => setAgentKind(v as AgentKind)}>
            <SelectTrigger id="agent-kind" className="w-full">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {AGENT_KINDS.map((k) => (
                <SelectItem key={k.value} value={k.value}>
                  {k.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </Field>

        <FieldGrid>
          <Field label="Trigger mode" htmlFor="agent-trigger">
            <Select value={form.trigger} onValueChange={(v) => patch({ trigger: v })}>
              <SelectTrigger id="agent-trigger" className="w-full">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {TRIGGERS.filter((t) => form.kind === "code" || t.value !== "manual").map((t) => (
                  <SelectItem key={t.value} value={t.value}>
                    {t.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </Field>
          <Field label="Execution mode" htmlFor="agent-mode">
            <Select value={form.mode} onValueChange={(v) => patch({ mode: v })}>
              <SelectTrigger id="agent-mode" className="w-full">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {MODES.map((t) => (
                  <SelectItem key={t.value} value={t.value}>
                    {t.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </Field>
        </FieldGrid>

        {form.kind === "design" ? (
          <div className="grid gap-4">
            <div className="border-primary/25 bg-primary/5 rounded-lg border p-3.5 text-xs">
              <div className="mb-1 font-semibold">🎨 Design add-on to the code reviewer</div>
              This agent reviews only frontend UI, theme and design. It posts its own sticky PR comment and a non-blocking
              Check Run, never inline code comments, and does not change merge readiness. When a sandbox is available it
              captures Light/Dark screenshots and embeds them in the comment. Pair it with your normal code-review agent
              on the same repositories.
            </div>

            <Field label="Enable design reviews" htmlFor="design-enabled" hint="Paused agents do not review pull requests.">
              <Switch id="design-enabled" checked={form.design.enabled} onCheckedChange={(enabled) => patchDesign({ enabled })} />
            </Field>

            <FieldGrid>
              <Field
                label="Screenshot capture"
                hint="Needs a sandbox. Without one the design review still posts, as text only."
              >
                <div className="bg-muted/25 flex items-center justify-between gap-3 rounded-lg border px-3.5 py-2.5">
                  <div className="grid gap-0.5">
                    <Label htmlFor="design-screenshots" className="cursor-pointer text-xs font-medium">
                      Capture UI screenshots
                    </Label>
                    <span className="text-muted-foreground text-[11px]">
                      Run the PR commit in a fresh sandbox and attach the captured views.
                    </span>
                  </div>
                  <Switch
                    id="design-screenshots"
                    checked={form.design.screenshots}
                    onCheckedChange={(v) => patchDesign({ screenshots: v })}
                  />
                </div>
              </Field>
              <Field label="Screenshot sandbox" htmlFor="design-sandbox">
                <Select
                  value={form.design.sandbox}
                  onValueChange={(v) => patchDesign({ sandbox: v as DesignSandbox })}
                >
                  <SelectTrigger id="design-sandbox" className="w-full">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {DESIGN_SANDBOXES.map((s) => (
                      <SelectItem key={s.value} value={s.value}>
                        {s.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </Field>
            </FieldGrid>

            {form.design.screenshots && form.mode === "review_only" && form.design.sandbox === "auto" ? (
              <div className="border-warning/40 bg-warning/10 text-warning rounded-md border px-3 py-2 text-[11px]">
                Execution mode is <b>review_only</b> and sandbox is <b>auto</b>, so screenshots will be skipped. Pick an
                ephemeral/interactive mode or set the screenshot sandbox explicitly.
              </div>
            ) : null}

            <FieldGrid>
              <Field label="Preview base URL" htmlFor="design-preview-url" hint="Loopback URL inside the sandbox. Configure the path below.">
                <Input
                  id="design-preview-url"
                  value={form.design.preview_url}
                  placeholder="http://localhost:5173"
                  className="font-mono text-xs"
                  onChange={(e) => patchDesign({ preview_url: e.target.value })}
                  autoComplete="off"
                />
              </Field>
              <Field
                label="Preview routes"
                htmlFor="design-routes"
                hint="Comma separated, e.g. /, /settings, /pricing. Each route is screenshotted."
              >
                <Input
                  id="design-routes"
                  value={form.design.routes.join(",")}
                  placeholder="/, /settings"
                  className="font-mono text-xs"
                  onChange={(e) =>
                    patchDesign({ routes: e.target.value.split(",") })
                  }
                  autoComplete="off"
                />
              </Field>
            </FieldGrid>

            <FieldGrid>
              <Field label="Theme coverage" htmlFor="design-themes">
                <Select value={form.design.themes} onValueChange={(v) => patchDesign({ themes: v as DesignTheme })}>
                  <SelectTrigger id="design-themes" className="w-full">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {DESIGN_THEMES.map((t) => (
                      <SelectItem key={t.value} value={t.value}>
                        {t.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </Field>
              <Field
                label={
                  <span className="flex items-center justify-between">
                    <span>Max screenshots</span>
                    <Badge variant="outline" className="font-mono tabular-nums">
                      {form.design.max_screenshots}
                    </Badge>
                  </span>
                }
                hint="Capture priority follows the route order. The first route gets its selected viewports and themes first."
              >
                <div className="pt-2">
                  <Slider
                    aria-label="Max screenshots"
                    min={1}
                    max={12}
                    step={1}
                    value={[form.design.max_screenshots]}
                    onValueChange={([v]) => patchDesign({ max_screenshots: v })}
                  />
                </div>
              </Field>
            </FieldGrid>

            <Field label="Viewports" hint="Capture each selected viewport at its standard size.">
              <div className="flex flex-wrap gap-x-6 gap-y-2">
                {DESIGN_VIEWPORTS.map((v) => (
                  <Label key={v.value} className="flex cursor-pointer items-center gap-2 text-xs font-normal">
                    <Checkbox
                      checked={form.design.viewports.includes(v.value)}
                      disabled={form.design.viewports.length === 1 && form.design.viewports.includes(v.value)}
                      onCheckedChange={(on) =>
                        patchDesign({
                          viewports: on
                            ? Array.from(new Set([...form.design.viewports, v.value]))
                            : form.design.viewports.filter((x) => x !== v.value),
                        })
                      }
                    />
                    {v.label}
                  </Label>
                ))}
              </div>
            </Field>

            <FieldGrid>
              <Field label="Project directory" htmlFor="design-project-dir" hint="Leave blank to run from the repository root.">
                <Input
                  id="design-project-dir"
                  value={form.design.project_dir}
                  placeholder="apps/web"
                  onChange={(e) => patchDesign({ project_dir: e.target.value })}
                />
              </Field>
              <Field label="Ready selector" htmlFor="design-ready-selector" hint="Wait for this element on each route before capturing.">
                <Input
                  id="design-ready-selector"
                  value={form.design.ready_selector}
                  placeholder='[data-preview-ready]'
                  onChange={(e) => patchDesign({ ready_selector: e.target.value })}
                />
              </Field>
            </FieldGrid>

            <FieldGrid>
              <Field label="Install command (optional)" htmlFor="design-install">
                <Input
                  id="design-install"
                  value={form.design.install_command}
                  placeholder="pnpm install --frozen-lockfile"
                  className="font-mono text-xs"
                  onChange={(e) => patchDesign({ install_command: e.target.value })}
                  autoComplete="off"
                />
              </Field>
              <Field label="Dev / preview command (optional)" htmlFor="design-dev">
                <Input
                  id="design-dev"
                  value={form.design.dev_command}
                  placeholder="npm run dev -- --host localhost"
                  className="font-mono text-xs"
                  onChange={(e) => patchDesign({ dev_command: e.target.value })}
                  autoComplete="off"
                />
              </Field>
            </FieldGrid>

            <div className="flex items-start justify-between gap-4 rounded-md border p-3">
              <div className="grid gap-1">
                <Label htmlFor="design-analyze-images">Analyze screenshots with the review model</Label>
                <p className="text-muted-foreground text-xs">
                  Send up to four captured images to your model provider. A model with image input is required.
                </p>
              </div>
              <Switch
                id="design-analyze-images"
                checked={form.design.analyze_images}
                disabled={!form.design.screenshots || form.design.sandbox === "none"}
                onCheckedChange={(value) => patchDesign({ analyze_images: value })}
              />
            </div>

            <Field
              label="Design focus (optional)"
              htmlFor="design-focus"
              hint="Repo-specific visual guidance injected into every design review."
            >
              <Textarea
                id="design-focus"
                rows={3}
                value={form.design.focus}
                placeholder="e.g. Keep new surfaces on the 8px spacing scale; verify dark-mode contrast; prefer existing shadcn tokens."
                onChange={(e) => patchDesign({ focus: e.target.value })}
              />
            </Field>

            <Field
              label="UI file globs (optional)"
              htmlFor="design-globs"
              hint="One glob per line. Common UI suffixes (.tsx, .css, .vue, …) are always included."
            >
              <Textarea
                id="design-globs"
                value={form.design.ui_globs.join("\n")}
                placeholder={"src/components/**\nsrc/styles/**"}
                className="font-mono text-xs"
                onChange={(e) =>
                  patchDesign({ ui_globs: e.target.value.split(/\r?\n/) })
                }
                autoComplete="off"
              />
            </Field>
          </div>
        ) : null}

        {form.kind === "impeccable" ? (
          <div className="grid gap-4">
            <div className="border-primary/25 bg-primary/5 rounded-lg border p-3.5 text-xs">
              <div className="mb-1 font-semibold">✨ Impeccable UI scan</div>
              Runs the deterministic <code>impeccable detect</code> scanner (impeccable.style) on the UI files a PR
              changes — no model or API key. Findings on lines the PR touched are listed first; pre-existing ones are
              collapsed. It posts a sticky comment and a non-blocking Check Run and never affects merge readiness.
            </div>

            <Field label="Enable Impeccable scans" htmlFor="impeccable-enabled" hint="Paused agents do not scan pull requests.">
              <Switch
                id="impeccable-enabled"
                checked={form.impeccable.enabled}
                onCheckedChange={(enabled) => patchImpeccable({ enabled })}
              />
            </Field>

            <FieldGrid>
              <Field label="Scan runtime" htmlFor="impeccable-sandbox" hint="Sandboxes isolate the npx download; local needs Node on the backend host.">
                <Select
                  value={form.impeccable.sandbox}
                  onValueChange={(v) => patchImpeccable({ sandbox: v as ImpeccableSandbox })}
                >
                  <SelectTrigger id="impeccable-sandbox" className="w-full">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {IMPECCABLE_SANDBOXES.map((s) => (
                      <SelectItem key={s.value} value={s.value}>
                        {s.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </Field>
              <Field label="Project directory" htmlFor="impeccable-project-dir" hint="Leave blank to scan from the repository root.">
                <Input
                  id="impeccable-project-dir"
                  value={form.impeccable.project_dir}
                  placeholder="apps/web"
                  onChange={(e) => patchImpeccable({ project_dir: e.target.value })}
                />
              </Field>
            </FieldGrid>

            <FieldGrid>
              <Field label="Check against DESIGN.md" htmlFor="impeccable-design-system" hint="Compares fonts, colors and radii with the repo's DESIGN.md when present.">
                <Switch
                  id="impeccable-design-system"
                  checked={form.impeccable.design_system}
                  onCheckedChange={(design_system) => patchImpeccable({ design_system })}
                />
              </Field>
              <Field label="Scope (optional)" htmlFor="impeccable-scope" hint="Comma-separated design domains, e.g. type, layout. Blank = all.">
                <Input
                  id="impeccable-scope"
                  value={form.impeccable.scope.join(", ")}
                  placeholder="type, layout"
                  onChange={(e) => patchImpeccable({ scope: e.target.value.split(",") })}
                />
              </Field>
            </FieldGrid>

            <Field label="Ignored rules (optional)" htmlFor="impeccable-ignore" hint="One rule id per line, e.g. overused-font.">
              <Textarea
                id="impeccable-ignore"
                value={form.impeccable.ignore_rules.join("\n")}
                placeholder={"overused-font"}
                className="font-mono text-xs"
                onChange={(e) => patchImpeccable({ ignore_rules: e.target.value.split(/\r?\n/) })}
                autoComplete="off"
              />
            </Field>

            <Field
              label="UI file globs (optional)"
              htmlFor="impeccable-globs"
              hint="One glob per line. Common UI suffixes (.tsx, .css, .vue, …) are always included."
            >
              <Textarea
                id="impeccable-globs"
                value={form.impeccable.ui_globs.join("\n")}
                placeholder={"src/components/**\nsrc/styles/**"}
                className="font-mono text-xs"
                onChange={(e) => patchImpeccable({ ui_globs: e.target.value.split(/\r?\n/) })}
                autoComplete="off"
              />
            </Field>
          </div>
        ) : null}

        {form.trigger === "on_label" ? (
          <Field label="Trigger label (for on_label)" htmlFor="agent-label">
            <Input
              id="agent-label"
              value={form.label}
              placeholder="review-me"
              onChange={(e) => patch({ label: e.target.value })}
              autoComplete="off"
            />
          </Field>
        ) : null}

        <Separator />

        {/* Agent v2 controls (code reviewer only) */}
        {form.kind === "code" ? (
        <div className="grid gap-4">
          <div className="flex items-center justify-between">
            <div>
              <div className="text-sm font-semibold">Review Engine, Memory &amp; Merge Readiness (v2)</div>
              <div className="text-muted-foreground text-xs">
                Applied automatically on every webhook and manual review. Can be overridden per repo with{" "}
                <code>.pragent.yaml</code>.
              </div>
            </div>
            <Badge variant="secondary">schema v2</Badge>
          </div>

          <FieldGrid>
            <Field label="Review profile" htmlFor="agent-profile">
              <Select value={form.profile} onValueChange={(v) => patch({ profile: v as ReviewProfile })}>
                <SelectTrigger id="agent-profile" className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {PROFILES.map((p) => (
                    <SelectItem key={p.value} value={p.value}>
                      {p.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </Field>
            <Field label="Autofix / Suggestions" htmlFor="agent-autofix">
              <Select value={form.autofix} onValueChange={(v) => patch({ autofix: v as AutofixMode })}>
                <SelectTrigger id="agent-autofix" className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {AUTOFIX_MODES.map((m) => (
                    <SelectItem key={m.value} value={m.value}>
                      {m.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </Field>
          </FieldGrid>

          <FieldGrid>
            <Field label="Merge readiness gate" htmlFor="agent-merge-gate">
              <Select value={form.mergeGate} onValueChange={(v) => patch({ mergeGate: v as MergeGateMode })}>
                <SelectTrigger id="agent-merge-gate" className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {MERGE_GATES.map((g) => (
                    <SelectItem key={g.value} value={g.value}>
                      {g.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </Field>
            <Field
              label={
                <span className="flex items-center justify-between">
                  <span>Merge score threshold</span>
                  <Badge variant="outline" className="font-mono tabular-nums">
                    {form.scoreThreshold} / 100
                  </Badge>
                </span>
              }
              hint="Required Check Runs fail when score is below this threshold or when hard blockers remain."
            >
              <div className="pt-2">
                <Slider
                  aria-label="Merge score threshold"
                  min={0}
                  max={100}
                  step={5}
                  value={[form.scoreThreshold]}
                  onValueChange={([v]) => patch({ scoreThreshold: v })}
                />
              </div>
            </Field>
          </FieldGrid>

          <div className="grid gap-3 sm:grid-cols-2">
            <div className="bg-muted/25 flex items-center justify-between gap-3 rounded-lg border px-3.5 py-2.5">
              <div className="grid gap-0.5">
                <Label htmlFor="agent-memory-enabled" className="cursor-pointer text-xs font-medium">
                  Repo memory enabled
                </Label>
                <span className="text-muted-foreground text-[11px]">
                  Inject scoped learnings and suppress dismissed false positives.
                </span>
              </div>
              <Switch
                id="agent-memory-enabled"
                checked={form.memoryEnabled}
                onCheckedChange={(v) => patch({ memoryEnabled: v })}
              />
            </div>

            <div className="bg-muted/25 flex items-center justify-between gap-3 rounded-lg border px-3.5 py-2.5">
              <div className="grid gap-0.5">
                <Label htmlFor="agent-chat-enabled" className="cursor-pointer text-xs font-medium">
                  @pr-agent PR chat enabled
                </Label>
                <span className="text-muted-foreground text-[11px]">
                  Handle @pr-agent ask, remember, dismiss, review, and readiness replies.
                </span>
              </div>
              <Switch
                id="agent-chat-enabled"
                checked={form.chatEnabled}
                onCheckedChange={(v) => patch({ chatEnabled: v })}
              />
            </div>
          </div>

          {/* Dynamic path_instructions */}
          <Field
            label={
              <span className="flex items-center justify-between">
                <span>Path-scoped instructions ({form.pathInstructions.length})</span>
                <Button type="button" variant="outline" size="xs" onClick={addPathRule}>
                  <Plus /> Add path rule
                </Button>
              </span>
            }
            hint="Optional CodeRabbit-style rules injected only when a PR touches matching file globs."
          >
            {form.pathInstructions.length === 0 ? (
              <div className="bg-muted/20 rounded-md border border-dashed px-3 py-3 text-xs text-muted-foreground">
                No path rules yet. Click <b>Add path rule</b> to add targeted guidance (e.g.{" "}
                <code>backend/auth/**</code> or <code>src/**/*.tsx</code>).
              </div>
            ) : (
              <div className="grid gap-2.5">
                {form.pathInstructions.map((rule, idx) => (
                  <div key={idx} className="bg-muted/20 grid gap-2 rounded-lg border p-3">
                    <div className="flex items-center gap-2">
                      <Input
                        value={rule.path}
                        onChange={(e) => updatePathRule(idx, { path: e.target.value })}
                        placeholder="src/**/*.ts"
                        className="flex-1 font-mono text-xs"
                        aria-label={`Path glob ${idx + 1}`}
                      />
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        onClick={() => removePathRule(idx)}
                        aria-label="Remove path rule"
                      >
                        <X />
                      </Button>
                    </div>
                    <Textarea
                      rows={2}
                      aria-label="Path rule instructions"
                      value={rule.instructions}
                      onChange={(e) => updatePathRule(idx, { instructions: e.target.value })}
                      placeholder="Review guidance applied only to files matching this glob…"
                      className="text-xs"
                    />
                  </div>
                ))}
              </div>
            )}
          </Field>
        </div>
        ) : null}

        <Separator />

        <Field label="Target repos" hint="Leave empty to match every repository.">
          <div className="rounded-md border">
            <ScrollArea className="max-h-48">
              <div className="grid gap-0.5 p-2">
                {allRepos.length ? (
                  allRepos.map((name) => (
                    <Label
                      key={name}
                      className="hover:bg-muted/60 flex cursor-pointer items-center gap-2.5 rounded px-2 py-1.5 font-mono text-xs font-normal"
                    >
                      <Checkbox checked={picked.includes(name)} onCheckedChange={(v) => toggleRepo(name, v === true)} />
                      {name}
                    </Label>
                  ))
                ) : (
                  <Hint className="px-2 py-3">
                    No repos yet — connect GitHub in Settings to load your repos, or add owner/repo below.
                  </Hint>
                )}
              </div>
            </ScrollArea>
          </div>
          <div className="flex flex-wrap gap-2">
            <Input
              value={repoAdd}
              onChange={(e) => setRepoAdd(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && addRepo()}
              placeholder="owner/repo"
              className="min-w-40 flex-1"
              autoComplete="off"
              aria-label="Add repository"
            />
            <Button type="button" variant="outline" onClick={addRepo}>
              <Plus /> Add repo
            </Button>
            <AsyncButton variant="ghost" onClick={loadMyRepos}>
              <Download /> Load my repos
            </AsyncButton>
          </div>
        </Field>

        <Field label="System prompt" htmlFor="agent-prompt">
          <Textarea
            id="agent-prompt"
            rows={4}
            value={form.prompt}
            placeholder="You are a senior reviewer…"
            onChange={(e) => patch({ prompt: e.target.value })}
          />
        </Field>
      </Section>

      {/* Delete confirmation */}
      <Dialog open={confirmDelete} onOpenChange={setConfirmDelete}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Delete this agent?</DialogTitle>
            <DialogDescription>
              {form.name || selectedId} will be removed from the backend. PRs it targeted fall back to other agents or the
              default flow.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirmDelete(false)}>
              Cancel
            </Button>
            <Button variant="destructive" onClick={remove}>
              Delete
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* .pragent.yaml Preview & Commit Dialog */}
      <Dialog open={yamlOpen} onOpenChange={setYamlOpen}>
        <DialogContent className="sm:max-w-2xl">
          <DialogHeader>
            <DialogTitle>.pragent.yaml Preview &amp; Commit</DialogTitle>
            <DialogDescription>
              Generated from your current Agent v2 form. Committing to a repository base branch shares these review rules
              with your team.
            </DialogDescription>
          </DialogHeader>
          <div className="grid gap-3">
            <Field label="Target repository" htmlFor="agent-yaml-repo">
              <div className="flex gap-2">
                <Input
                  id="agent-yaml-repo"
                  value={yamlRepo}
                  onChange={(e) => setYamlRepo(e.target.value)}
                  placeholder="owner/repo"
                  list="agent-known-repos"
                  className="flex-1 font-mono text-xs"
                />
                <datalist id="agent-known-repos">
                  {allRepos.map((r) => (
                    <option key={r} value={r} />
                  ))}
                </datalist>
                <AsyncButton variant="outline" size="sm" onClick={inspectExistingYaml}>
                  Check existing
                </AsyncButton>
              </div>
            </Field>
            <div className="grid gap-1.5">
              <div className="text-xs font-medium">
                Preview to commit (.pragent.yaml){yamlLoading ? " — loading existing file…" : ""}
              </div>
              {yamlPreviewError ? (
                <div role="alert" className="border-destructive/40 bg-destructive/10 text-destructive rounded-md border px-3 py-2 text-xs">
                  {yamlPreviewError}
                </div>
              ) : (
                <Console tall>{yamlPreview}</Console>
              )}
            </div>
            {existingRepoYaml !== null ? (
              <div className="grid gap-1.5">
                <div className="text-muted-foreground text-xs">{existingSource}</div>
                <Console>{existingRepoYaml}</Console>
              </div>
            ) : null}
          </div>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={Boolean(yamlPreviewError)}
              onClick={async () => {
                if (yamlPreviewError) return;
                if (await copyToClipboard(yamlPreview)) toastOk("Copied", ".pragent.yaml");
              }}
            >
              <ClipboardCopy /> Copy YAML
            </Button>
            <AsyncButton onClick={commitYaml} disabled={Boolean(yamlPreviewError)}>
              <FileCode2 /> Commit .pragent.yaml
            </AsyncButton>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Page>
  );
}
