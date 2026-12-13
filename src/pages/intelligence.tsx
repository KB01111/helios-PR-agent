import * as React from "react";
import { MessageSquareText, Search } from "lucide-react";
import { AsyncButton, ButtonRow, Field, FieldGrid, Hint, Page, Section } from "@/components/common";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { apiGet, apiMut } from "@/lib/api";
import { useApp } from "@/lib/store";
import { errText } from "@/lib/tauri";
import { toastErr } from "@/lib/toast";

/* Desktop parity for the web dashboard's Helios workflow card and Repo Wiki
 * "Ask" box. Both read the same backend endpoints the web app uses:
 *   GET  /repos/{owner}/{name}/pulls/{n}/workflow
 *   POST /repos/{owner}/{name}/wiki/ask
 * Honest states only: success styling is reserved for a literal MERGE_READY. */

interface WorkflowGate {
  status: string;
  blockers: { code: string; text: string }[];
  incomplete: string[];
}

interface WorkflowState {
  stage: string | null;
  head_sha: string | null;
  generation: number | null;
  risk_band: string | null;
  coverage_complete: boolean | null;
  coverage_gaps: string[];
  external_providers: { provider: string; state: string }[];
  unified_findings: { title: string; file: string; severity: string }[];
  gate: WorkflowGate | null;
  gate_mode?: string;
  gate_mode_source?: "repo" | "default" | string;
  collection?: { state: string; complete?: boolean; finding_count?: number; providers?: Record<string, string> } | null;
  events: { kind: string; summary?: string; at?: number | string }[];
}

interface WikiAnswer {
  answer: string;
  used_llm?: boolean;
  references: { label: string; detail: string; badge?: string }[];
}

const REPO_RE = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;

function repoPath(repo: string) {
  const [owner, name] = repo.split("/");
  return `/repos/${encodeURIComponent(owner)}/${encodeURIComponent(name)}`;
}

function gateTone(status: string | undefined): "success" | "danger" | "warning" {
  if (status === "MERGE_READY") return "success";
  if (status === "BLOCKED" || status === "STALE") return "danger";
  return "warning";
}

export function IntelligencePage({ active }: { active: boolean }) {
  const backend = useApp((s) => s.backendUrl);
  const session = useApp((s) => s.secrets.api);
  const fieldId = React.useId();
  const picked = useApp((s) => s.pickedRepos);
  const [repo, setRepo] = React.useState("");
  const [pr, setPr] = React.useState("");
  const [wf, setWf] = React.useState<WorkflowState | null>(null);
  const [wfMsg, setWfMsg] = React.useState("Enter a repository and PR number to load its workflow state.");
  const [question, setQuestion] = React.useState("");
  const [answer, setAnswer] = React.useState<WikiAnswer | null>(null);
  const [asking, setAsking] = React.useState(false);
  const wfReqRef = React.useRef(0);
  const askReqRef = React.useRef(0);
  const askingRef = React.useRef(false);

  React.useEffect(() => {
    setRepo((cur) => (!cur.trim() && picked.length ? picked[0] : cur));
  }, [picked]);

  React.useLayoutEffect(() => {
    wfReqRef.current += 1;
    setWf(null);
    setWfMsg("Enter a repository and PR number to load its workflow state.");
  }, [repo, pr, backend, session]);

  React.useLayoutEffect(() => {
    askReqRef.current += 1;
    setAnswer(null);
    askingRef.current = false;
    setAsking(false);
  }, [repo, backend, session]);

  React.useEffect(
    () => () => {
      wfReqRef.current += 1;
      askReqRef.current += 1;
    },
    [],
  );

  const repoOk = REPO_RE.test(repo.trim());
  const prNum = Number.parseInt(pr, 10);

  const loadWorkflow = async () => {
    if (!repoOk || !(prNum > 0)) {
      setWfMsg("Enter owner/name and a positive PR number.");
      return;
    }
    const reqId = ++wfReqRef.current;
    const targetRepo = repo.trim();
    const targetPr = prNum;
    setWfMsg("Loading…");
    try {
      const data = await apiGet<WorkflowState>(`${repoPath(targetRepo)}/pulls/${targetPr}/workflow`);
      if (reqId !== wfReqRef.current) return;
      setWf(data);
      setWfMsg("");
    } catch (e) {
      if (reqId !== wfReqRef.current) return;
      setWf(null);
      const text = errText(e, 200);
      setWfMsg(/404/.test(text) ? "No workflow state recorded for this PR yet." : `Could not load workflow: ${text}`);
    }
  };

  const ask = async () => {
    if (askingRef.current || !repoOk || !question.trim()) return;
    askingRef.current = true;
    setAsking(true);
    const reqId = ++askReqRef.current;
    const targetRepo = repo.trim();
    const trimmedQuestion = question.trim();
    try {
      const res = await apiMut<WikiAnswer>(
        "POST",
        `${repoPath(targetRepo)}/wiki/ask`,
        { question: trimmedQuestion },
        undefined,
        undefined,
        60000,
      );
      if (reqId !== askReqRef.current) return;
      setAnswer(res);
    } catch (e) {
      if (reqId !== askReqRef.current) return;
      setAnswer(null);
      toastErr("Wiki ask failed", errText(e, 200));
    } finally {
      if (reqId === askReqRef.current) {
        askingRef.current = false;
        setAsking(false);
      }
    }
  };

  return (
    <Page active={active}>
      <Section
        title="Workflow intelligence"
        description="Helios workflow state for one pull request: stage, coverage, external review collection, and the merge gate."
        action={
          wf?.gate_mode ? (
            <Badge variant="outline">
              gate: {wf.gate_mode}
              {wf.gate_mode === "enforce" && wf.gate_mode_source !== "repo" ? " (default)" : ""}
            </Badge>
          ) : undefined
        }
        footer={
          <ButtonRow className="w-full">
            <AsyncButton onClick={loadWorkflow} disabled={!repoOk || !(prNum > 0)}>
              <Search /> Load workflow
            </AsyncButton>
            {wfMsg ? <span className="text-muted-foreground text-xs">{wfMsg}</span> : null}
          </ButtonRow>
        }
      >
        <FieldGrid>
          <Field htmlFor={`${fieldId}-repo`} label="Repository" hint="owner/name">
            <Input id={`${fieldId}-repo`} value={repo} onChange={(e) => setRepo(e.target.value)} placeholder="owner/name" />
          </Field>
          <Field htmlFor={`${fieldId}-pr`} label="Pull request">
            <Input id={`${fieldId}-pr`} value={pr} onChange={(e) => setPr(e.target.value.replace(/[^0-9]/g, ""))} placeholder="123" inputMode="numeric" />
          </Field>
        </FieldGrid>

        {wf ? (
          <div className="grid gap-3 text-sm">
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant="outline">stage: {wf.stage ?? "unknown"}</Badge>
              {wf.risk_band ? <Badge variant="outline">risk: {wf.risk_band}</Badge> : null}
              <Badge variant="outline">
                coverage: {wf.coverage_complete === null ? "unknown" : wf.coverage_complete ? "complete" : "partial"}
              </Badge>
              {wf.gate ? (
                <Badge variant={gateTone(wf.gate.status)}>gate: {wf.gate.status}</Badge>
              ) : (
                <Badge variant="outline">gate: unavailable</Badge>
              )}
              {wf.collection ? <Badge variant="outline">collection: {wf.collection.state}</Badge> : null}
            </div>
            {wf.gate && wf.gate.blockers.length > 0 ? (
              <ul className="text-muted-foreground list-disc space-y-0.5 pl-5 text-xs">
                {wf.gate.blockers.slice(0, 8).map((b) => (
                  <li key={b.code + b.text}>
                    <code>{b.code}</code> — {b.text}
                  </li>
                ))}
              </ul>
            ) : null}
            {wf.external_providers.length > 0 ? (
              <Hint>
                External reviewers: {wf.external_providers.map((p) => `${p.provider} (${p.state.toLowerCase()})`).join(", ")}
              </Hint>
            ) : null}
            <Hint>
              {wf.unified_findings.length} unified finding(s) · {wf.events.length} ledger event(s)
              {wf.head_sha ? ` · head ${wf.head_sha.slice(0, 7)}` : ""}
            </Hint>
          </div>
        ) : null}
      </Section>

      <Section
        title="Ask Repo Wiki"
        description="Answers from the backend's indexed module map, overview, and active repo memories (LLM-written when a provider is configured; keyword matches otherwise). Full file contents are not searched."
        footer={
          <ButtonRow className="w-full">
            <AsyncButton onClick={ask} disabled={asking || !repoOk || !question.trim()}>
              <MessageSquareText /> Ask
            </AsyncButton>
          </ButtonRow>
        }
      >
        <Field htmlFor={`${fieldId}-question`} label="Question">
          <Input
            id={`${fieldId}-question`} value={question}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder="Where is merge readiness computed?"
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.repeat) {
                e.preventDefault();
                void ask();
              }
            }}
          />
        </Field>
        {answer ? (
          <div className="grid gap-2 text-sm">
            <p className="leading-relaxed whitespace-pre-wrap">{answer.answer}</p>
            {answer.references.length > 0 ? (
              <ul className="text-muted-foreground list-disc space-y-0.5 pl-5 text-xs">
                {answer.references.map((r) => (
                  <li key={r.label + r.detail}>
                    <strong>{r.label}</strong> — {r.detail}
                    {r.badge ? <Badge variant="outline" className="ml-1.5">{r.badge}</Badge> : null}
                  </li>
                ))}
              </ul>
            ) : null}
          </div>
        ) : null}
      </Section>
    </Page>
  );
}
