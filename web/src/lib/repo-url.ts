const SEGMENT = /^[A-Za-z0-9_.-]{1,100}$/;
const GITHUB_HOSTS = new Set(["github.com", "www.github.com"]);
const SCHEMELESS_GITHUB = /^(?:www\.)?github\.com\//i;
// scp-like syntax, e.g. git@github.com:owner/repo
const SCP_LIKE = /^[^/@\s]+@([^/:\s]+):(.+)$/;
// A dotted first segment with extra path segments reads as a scheme-less host.
const HOST_LIKE = /^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$/;

function validate(owner: string, repoRaw: string): string | null {
  const repo = repoRaw.endsWith(".git") ? repoRaw.slice(0, -".git".length) : repoRaw;
  if (!SEGMENT.test(owner) || !SEGMENT.test(repo)) return null;
  if (owner === "." || owner === ".." || repo === "." || repo === "..") return null;
  return `${owner}/${repo}`;
}

function fromSegments(segments: string[]): string | null {
  if (segments.length < 2) return null;
  return validate(segments[0], segments[1]);
}

function stripQueryHash(s: string): string {
  const end = s.search(/[?#]/);
  return end === -1 ? s : s.slice(0, end);
}

/**
 * Normalize a pasted repo reference to `owner/repo`, or null when it is not a
 * GitHub repo. Accepts plain `owner/name`, GitHub web URLs (any scheme or
 * scheme-less, with extra path/query segments), and git SSH/HTTPS clone URLs.
 * Validation mirrors `isValidRepo` in api.ts; case is preserved.
 */
export function parseRepoUrl(input: string): string | null {
  let s = input.trim();
  if (s.startsWith("<") && s.endsWith(">") && s.length >= 2) s = s.slice(1, -1).trim();
  if (!s) return null;

  // Explicit scheme: only http/https/ssh/git on a github.com host.
  if (s.includes("://")) {
    let url: URL;
    try {
      url = new URL(s);
    } catch {
      return null;
    }
    if (!["http:", "https:", "ssh:", "git:"].includes(url.protocol.toLowerCase())) return null;
    if (!GITHUB_HOSTS.has(url.hostname.toLowerCase())) return null;
    return fromSegments(url.pathname.split("/").filter(Boolean));
  }

  // scp-like SSH syntax: git@github.com:owner/repo(.git)
  const scp = SCP_LIKE.exec(s);
  if (scp) {
    if (!GITHUB_HOSTS.has(scp[1].toLowerCase())) return null;
    return fromSegments(stripQueryHash(scp[2]).split("/").filter(Boolean));
  }

  // Protocol-relative or scheme-less GitHub host.
  const hostForm = s.startsWith("//") ? s.slice(2) : s;
  if (SCHEMELESS_GITHUB.test(hostForm)) {
    const rest = hostForm.slice(hostForm.indexOf("/") + 1);
    return fromSegments(stripQueryHash(rest).split("/").filter(Boolean));
  }

  // Plain owner/name: exactly one slash (a trailing slash is tolerated).
  const plain = s.replace(/\/+$/, "");
  const parts = plain.split("/");
  if (parts.length === 3 && HOST_LIKE.test(parts[0])) return null; // scheme-less non-GitHub host
  if (parts.length !== 2) return null;
  return validate(parts[0], parts[1]);
}
