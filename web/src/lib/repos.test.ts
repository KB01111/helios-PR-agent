import { describe, expect, it, vi } from "vitest";
import type { Agent, Api, AppRepo } from "./api";
import { DEFAULT_AGENT, buildRepoOptions, enableRepos } from "./repos";

const agent = (over: Partial<Agent>): Agent => ({
  id: "a1",
  name: "Agent 1",
  system_prompt: "",
  target_repos: [],
  trigger: "on_commit",
  trigger_label: null,
  runtime_mode: "review_only",
  profile: "chill",
  memory_enabled: true,
  merge_gate: "advisory",
  score_threshold: 85,
  path_instructions: [],
  tools: [],
  chat_enabled: true,
  autofix: "suggest",
  ...over,
});

const appRepo = (over: Partial<AppRepo>): AppRepo => ({
  full_name: "owner/repo",
  private: false,
  archived: false,
  default_branch: "main",
  html_url: "https://github.com/owner/repo",
  installation_id: 1,
  account: "owner",
  ...over,
});

const fakeApi = () => {
  const createAgent = vi.fn(async (a: Partial<Agent>) => agent({ ...a, id: "created-1" }));
  const updateAgent = vi.fn(async (a: Agent) => a);
  return { api: { createAgent, updateAgent } as unknown as Api, createAgent, updateAgent };
};

describe("DEFAULT_AGENT", () => {
  it("matches the defaults previously inlined in repos.tsx", () => {
    expect(DEFAULT_AGENT).toEqual({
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
    });
  });
});

describe("buildRepoOptions", () => {
  it("unions enabled repos from every agent and installed repos from the app", () => {
    const out = buildRepoOptions(
      [agent({ id: "a1", target_repos: ["one/repo"] }), agent({ id: "a2", target_repos: ["two/repo", "ONE/REPO"] })],
      [appRepo({ full_name: "three/repo", private: true, archived: true, default_branch: "dev" })],
    );
    expect(out).toEqual([
      { name: "one/repo", private: false, archived: false, defaultBranch: null, installed: false, enabled: true },
      { name: "three/repo", private: true, archived: true, defaultBranch: "dev", installed: true, enabled: false },
      { name: "two/repo", private: false, archived: false, defaultBranch: null, installed: false, enabled: true },
    ]);
  });

  it("matches case-insensitively and prefers AppRepo casing/metadata", () => {
    const out = buildRepoOptions(
      [agent({ target_repos: ["Owner/Repo"] })],
      [appRepo({ full_name: "owner/repo", private: true, default_branch: "main" })],
    );
    expect(out).toEqual([
      { name: "owner/repo", private: true, archived: false, defaultBranch: "main", installed: true, enabled: true },
    ]);
  });

  it("tolerates null/undefined appRepos", () => {
    expect(buildRepoOptions([], null)).toEqual([]);
    expect(buildRepoOptions([], undefined)).toEqual([]);
    expect(buildRepoOptions([agent({ target_repos: ["o/r"] })], null)).toHaveLength(1);
  });

  it("appends a valid manual extra not already in the union", () => {
    const out = buildRepoOptions([], [], "NewOwner/NewRepo");
    expect(out).toEqual([
      { name: "NewOwner/NewRepo", private: false, archived: false, defaultBranch: null, installed: false, enabled: false, manual: true },
    ]);
  });

  it("does not append an extra already present (case-insensitive) or invalid", () => {
    const agents = [agent({ target_repos: ["owner/repo"] })];
    expect(buildRepoOptions(agents, [], "OWNER/REPO")).toHaveLength(1);
    expect(buildRepoOptions([], [], "not-a-repo")).toEqual([]);
    expect(buildRepoOptions([], [], "a/b/c")).toEqual([]);
    expect(buildRepoOptions([], [], "../repo")).toEqual([]);
    expect(buildRepoOptions([], [], "")).toEqual([]);
    expect(buildRepoOptions([], [], "   ")).toEqual([]);
    expect(buildRepoOptions([], [], undefined)).toEqual([]);
  });

  it("sorts by lowercased name", () => {
    const out = buildRepoOptions(
      [agent({ target_repos: ["Zebra/repo", "apple/repo", "Mango/repo"] })],
      null,
    );
    expect(out.map((o) => o.name)).toEqual(["apple/repo", "Mango/repo", "Zebra/repo"]);
  });
});

describe("enableRepos", () => {
  it("adds repos to the first agent when no agentId is given", async () => {
    const { api, createAgent, updateAgent } = fakeApi();
    const a1 = agent({ id: "a1", target_repos: ["o/one"] });
    const a2 = agent({ id: "a2", target_repos: [] });
    const out = await enableRepos(api, [a1, a2], ["o/two"]);
    expect(createAgent).not.toHaveBeenCalled();
    expect(updateAgent).toHaveBeenCalledWith({ ...a1, target_repos: ["o/one", "o/two"] });
    expect(out).toHaveLength(2);
    expect(out[0]).toEqual({ ...a1, target_repos: ["o/one", "o/two"] });
    expect(out[1]).toBe(a2);
  });

  it("creates a Default agent when there are no agents, then enables on it", async () => {
    const { api, createAgent, updateAgent } = fakeApi();
    const out = await enableRepos(api, [], ["o/repo"]);
    expect(createAgent).toHaveBeenCalledWith({ ...DEFAULT_AGENT, target_repos: [] });
    const created = agent({ ...DEFAULT_AGENT, id: "created-1" });
    expect(updateAgent).toHaveBeenCalledWith({ ...created, target_repos: ["o/repo"] });
    expect(out).toEqual([{ ...created, target_repos: ["o/repo"] }]);
  });

  it("respects an explicit agentId", async () => {
    const { api, createAgent, updateAgent } = fakeApi();
    const a1 = agent({ id: "a1", target_repos: [] });
    const a2 = agent({ id: "a2", target_repos: ["o/keep"] });
    const out = await enableRepos(api, [a1, a2], ["o/new"], "a2");
    expect(createAgent).not.toHaveBeenCalled();
    expect(updateAgent).toHaveBeenCalledWith({ ...a2, target_repos: ["o/keep", "o/new"] });
    expect(out[0]).toBe(a1);
    expect(out[1]).toEqual({ ...a2, target_repos: ["o/keep", "o/new"] });
  });

  it("creates a new agent when an explicit agentId is not found", async () => {
    const { api, createAgent } = fakeApi();
    const out = await enableRepos(api, [agent({ id: "a1" })], ["o/repo"], "missing");
    expect(createAgent).toHaveBeenCalledWith({ ...DEFAULT_AGENT, target_repos: [] });
    expect(out).toHaveLength(2);
    expect(out[1].id).toBe("created-1");
  });

  it("dedupes repos preserving the existing order and casing", async () => {
    const { api, updateAgent } = fakeApi();
    const a1 = agent({ id: "a1", target_repos: ["O/One"] });
    await enableRepos(api, [a1], ["O/One", "o/two", "o/two"]);
    expect(updateAgent).toHaveBeenCalledWith({ ...a1, target_repos: ["O/One", "o/two"] });
  });
});
