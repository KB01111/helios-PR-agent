import { describe, expect, it } from "vitest";
import { parseRepoUrl } from "./repo-url";

describe("parseRepoUrl — accepted forms", () => {
  const accepted: [string, string][] = [
    ["owner/repo", "owner/repo"],
    ["  owner/repo  ", "owner/repo"],
    ["<owner/repo>", "owner/repo"],
    ["<https://github.com/owner/repo>", "owner/repo"],
    ["Owner/Repo.Name_1-2", "Owner/Repo.Name_1-2"],
    ["owner.name/repo", "owner.name/repo"],
    ["owner/repo.git", "owner/repo"],
    ["owner/repo/", "owner/repo"],
    ["https://github.com/owner/repo", "owner/repo"],
    ["http://github.com/owner/repo", "owner/repo"],
    ["https://www.github.com/owner/repo", "owner/repo"],
    ["www.github.com/owner/repo", "owner/repo"],
    ["github.com/owner/repo", "owner/repo"],
    ["GITHUB.COM/Owner/Repo", "Owner/Repo"],
    ["https://github.com/owner/repo/", "owner/repo"],
    ["https://github.com/owner/repo.git", "owner/repo"],
    ["https://github.com/owner/repo?tab=readme#readme", "owner/repo"],
    ["github.com/owner/repo?foo=bar#baz", "owner/repo"],
    ["https://github.com/owner/repo/tree/main", "owner/repo"],
    ["https://github.com/owner/repo/pull/3", "owner/repo"],
    ["https://github.com/owner/repo/issues", "owner/repo"],
    ["https://github.com/owner/repo/blob/main/README.md", "owner/repo"],
    ["git@github.com:owner/repo", "owner/repo"],
    ["git@github.com:owner/repo.git", "owner/repo"],
    ["ssh://git@github.com/owner/repo", "owner/repo"],
    ["ssh://git@github.com/owner/repo.git", "owner/repo"],
    ["git://github.com/owner/repo", "owner/repo"],
    ["git://github.com/owner/repo.git", "owner/repo"],
    ["https://github.com/owner/repo.git/tree/main", "owner/repo"],
  ];

  it.each(accepted)("parses %s", (input, expected) => {
    expect(parseRepoUrl(input)).toBe(expected);
  });
});

describe("parseRepoUrl — rejected forms", () => {
  const rejected: string[] = [
    "",
    "   ",
    "owner",
    "owner/",
    "/repo",
    "a/b/c",
    "github.com/owner",
    "https://github.com/owner",
    "https://github.com/",
    "https://github.com",
    "https://gitlab.com/owner/repo",
    "https://example.com/owner/repo",
    "gitlab.com/owner/repo",
    "example.com/owner/repo",
    "git@gitlab.com:owner/repo",
    "ssh://git@gitlab.com/owner/repo",
    "./repo",
    "../repo",
    "owner/.",
    "owner/..",
    "https://github.com/../repo",
    "https://github.com/owner/..",
    "owner/re po",
    "owner/repo/extra",
    "ftp://github.com/owner/repo",
    "owner/repo.git/extra",
  ];

  it.each(rejected)("rejects %j", (input) => {
    expect(parseRepoUrl(input)).toBeNull();
  });

  it("rejects segments over 100 chars (mirrors isValidRepo)", () => {
    expect(parseRepoUrl(`${"a".repeat(101)}/repo`)).toBeNull();
    expect(parseRepoUrl(`owner/${"r".repeat(101)}`)).toBeNull();
    expect(parseRepoUrl(`${"a".repeat(100)}/${"r".repeat(100)}`)).toBe(`${"a".repeat(100)}/${"r".repeat(100)}`);
  });

  it("rejects a repo that is only the .git suffix", () => {
    expect(parseRepoUrl("owner/.git")).toBeNull();
    expect(parseRepoUrl("https://github.com/owner/.git")).toBeNull();
  });
});
