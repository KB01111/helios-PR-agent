import type { Agent, Api, AppRepo } from "./api";

export interface RepoOption {
  name: string;
  private: boolean;
  archived: boolean;
  defaultBranch: string | null;
  installed: boolean;
  enabled: boolean;
  manual?: boolean;
}

/** Default agent created the first time a repo is enabled with no agents yet. */
export const DEFAULT_AGENT: Partial<Agent> = {
  name: "Default reviewer",
  trigger: "on_commit",
  runtime_mode: "review_only",
  profile: "chill",
  merge_gate: "advisory",
  score_threshold: 85,
  memory_enabled: true,
  chat_enabled: true,
  autofix: "suggest",
  tools: ["security"],
  target_repos: [],
};

// Mirrors isValidRepo in api.ts (kept local so this stays a type-only import).
function isValidShaped(repo: string): boolean {
  const m = /^([A-Za-z0-9_.-]{1,100})\/([A-Za-z0-9_.-]{1,100})$/.exec(repo.trim());
  return !!m && ![".", ".."].includes(m[1]) && ![".", ".."].includes(m[2]);
}

/**
 * Union of every agent's target_repos (enabled) and the GitHub App installs
 * (installed, carrying private/archived/defaultBranch), matched
 * case-insensitively with AppRepo casing preferred. A valid `extra` not
 * already in the union is appended as a manual option. Sorted by lowercased name.
 */
export function buildRepoOptions(agents: Agent[], appRepos: AppRepo[] | null | undefined, extra?: string): RepoOption[] {
  const byLower = new Map<string, RepoOption>();
  for (const agent of agents) {
    for (const repo of agent.target_repos) {
      const key = repo.toLowerCase();
      if (!byLower.has(key)) {
        byLower.set(key, {
          name: repo,
          private: false,
          archived: false,
          defaultBranch: null,
          installed: false,
          enabled: true,
        });
      }
    }
  }
  for (const repo of appRepos ?? []) {
    const key = repo.full_name.toLowerCase();
    const existing = byLower.get(key);
    if (existing) {
      existing.name = repo.full_name;
      existing.private = repo.private;
      existing.archived = repo.archived;
      existing.defaultBranch = repo.default_branch;
      existing.installed = true;
    } else {
      byLower.set(key, {
        name: repo.full_name,
        private: repo.private,
        archived: repo.archived,
        defaultBranch: repo.default_branch,
        installed: true,
        enabled: false,
      });
    }
  }
  const manual = extra?.trim();
  if (manual && isValidShaped(manual) && !byLower.has(manual.toLowerCase())) {
    byLower.set(manual.toLowerCase(), {
      name: manual,
      private: false,
      archived: false,
      defaultBranch: null,
      installed: false,
      enabled: false,
      manual: true,
    });
  }
  return [...byLower.values()].sort((a, b) => {
    const al = a.name.toLowerCase();
    const bl = b.name.toLowerCase();
    return al < bl ? -1 : al > bl ? 1 : 0;
  });
}

/**
 * Enable repos on the named agent (or the first agent, creating a default
 * agent when there is none), exactly as the Repos page did inline.
 * Returns the updated agents array.
 */
export async function enableRepos(api: Api, agents: Agent[], repos: string[], agentId?: string): Promise<Agent[]> {
  let target = agents.find((a) => a.id === agentId) ?? (agentId ? undefined : agents[0]) ?? undefined;
  const created = !target;
  if (!target) target = await api.createAgent({ ...DEFAULT_AGENT, target_repos: [] });
  const updated = await api.updateAgent({
    ...target,
    target_repos: [...new Set([...target.target_repos, ...repos])],
  });
  return created ? [...agents, updated] : agents.map((a) => (a.id === target.id ? updated : a));
}
