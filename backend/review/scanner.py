"""Deterministic static & security diff scanner (zero external dependencies).

Scans added lines in a `ParsedDiff` for high-precision security vulnerabilities,
hardcoded secrets, and debug leftovers, returning structured `dm.Finding` items
with `source="tool"` and exact GitHub diff line anchors.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Sequence

try:  # cwd=backend / PYTHONPATH=backend
    import datamodel as dm
    from sandboxes.providers_review import _glob_matches
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import datamodel as dm  # type: ignore[no-redef]
    from backend.sandboxes.providers_review import _glob_matches  # type: ignore[no-redef]

from .config import PathFilters
from .diff import DiffFile, ParsedDiff, _is_noisy_file

_TEST_OR_DOC_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs|fixtures?|mocks?|examples?|docs?)/"
    r"|\.(test|spec)\.[a-z0-9]+$"
    r"|(^|/)test_[^/]+\.py$"
    r"|\.(md|mdx|rst|txt)$",
    re.IGNORECASE,
)

_COMMENT_LINE_RE = re.compile(r"^\s*(#|//|/\*|\*|--|<!--)")

_PLACEHOLDER_SECRET_RE = re.compile(
    r"(example|placeholder|dummy|sample|fake|test[-_]?key|changeme|replace[-_]?me|insert[-_]?|todo|your[-_]?|xxxx|0000|redacted|<[a-z0-9_-]+>)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ScanRule:
    rule_id: str
    severity: dm.Severity
    category: dm.Category
    title: str
    body: str
    pattern: re.Pattern[str]
    confidence: float = 0.95
    skip_tests: bool = False
    skip_comments: bool = True
    file_exts: tuple[str, ...] = ()
    suggestion: Callable[[str], str | None] | None = None


def _suggest_yaml_safe_load(line: str) -> str | None:
    if "yaml.load(" in line and "Loader=" not in line:
        return line.replace("yaml.load(", "yaml.safe_load(", 1)
    return None


def _suggest_remove_tls_disable(line: str) -> str | None:
    if "verify=False" in line:
        return line.replace("verify=False", "verify=True", 1)
    return None


def _suggest_http_to_https_not_needed(_line: str) -> str | None:
    return None


SCAN_RULES: tuple[ScanRule, ...] = (
    # --- Hardcoded secrets & private keys ---
    ScanRule(
        rule_id="secret-private-key",
        severity="critical",
        category="security",
        title="Private key material committed in source",
        body=(
            "A PEM private key header was added in this diff. Private keys must never be "
            "committed to source control; load them from a secret manager or environment variable "
            "and rotate this key immediately if it is real."
        ),
        pattern=re.compile(r"-----BEGIN\s+(?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"),
        confidence=0.98,
        skip_tests=True,
        skip_comments=False,
    ),
    ScanRule(
        rule_id="secret-aws-key",
        severity="critical",
        category="security",
        title="Possible hardcoded AWS access key ID",
        body=(
            "An AWS access key pattern (`AKIA...` / `ASIA...`) appears in the added code. "
            "Move credentials to environment variables or IAM roles and rotate the key if valid."
        ),
        pattern=re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        confidence=0.96,
        skip_tests=True,
        skip_comments=False,
    ),
    ScanRule(
        rule_id="secret-github-token",
        severity="critical",
        category="security",
        title="Possible hardcoded GitHub token",
        body=(
            "A GitHub personal access or OAuth token prefix (`ghp_`, `gho_`, `github_pat_`) "
            "was detected. Store tokens in secrets/env vars and revoke this token if real."
        ),
        pattern=re.compile(r"\b(?:ghp_[A-Za-z0-9]{30,}|gho_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b"),
        confidence=0.98,
        skip_tests=True,
        skip_comments=False,
    ),
    ScanRule(
        rule_id="secret-api-token-prefix",
        severity="critical",
        category="security",
        title="Possible hardcoded API secret token",
        body=(
            "A live API key prefix (OpenRouter, OpenAI, Anthropic, Slack, or Stripe) was added. "
            "Inject secrets at runtime via environment variables instead of hardcoding them."
        ),
        pattern=re.compile(
            r"\b(?:sk-or-v1-[A-Za-z0-9]{20,}|sk-ant-[A-Za-z0-9_-]{20,}|sk-proj-[A-Za-z0-9_-]{20,}|"
            r"xox[baprs]-[A-Za-z0-9-]{16,}|sk_live_[A-Za-z0-9]{20,})\b"
        ),
        confidence=0.97,
        skip_tests=True,
        skip_comments=False,
    ),
    ScanRule(
        rule_id="secret-hardcoded-assignment",
        severity="critical",
        category="security",
        title="Hardcoded secret or password literal",
        body=(
            "A credential-like variable (`api_key`, `secret`, `password`, `token`) appears to be "
            "assigned a literal string. Read secrets from environment variables or a vault instead."
        ),
        pattern=re.compile(
            r"""\b(?:api_?key|secret_?key|auth_?token|access_?token|db_?password|client_?secret)\s*[:=]\s*["'][A-Za-z0-9_\-+/=]{16,}["']""",
            re.IGNORECASE,
        ),
        confidence=0.90,
        skip_tests=True,
        skip_comments=True,
    ),
    # --- High-risk security anti-patterns ---
    ScanRule(
        rule_id="sec-pipe-to-shell",
        severity="critical",
        category="security",
        title="Remote script piped directly to shell",
        body=(
            "Piping `curl` or `wget` directly into `sh`/`bash` executes unverified remote code. "
            "Pin a versioned artifact and verify its checksum before execution."
        ),
        pattern=re.compile(r"\b(?:curl|wget)\b[^|\n]{0,200}\|\s*(?:sudo\s+)?(?:ba)?sh\b", re.IGNORECASE),
        confidence=0.95,
        skip_tests=True,
        skip_comments=True,
    ),
    ScanRule(
        rule_id="sec-subprocess-shell-true",
        severity="major",
        category="security",
        title="Subprocess invoked with shell=True",
        body=(
            "Using `shell=True` with dynamic command strings opens command-injection risks. "
            "Prefer passing an argument list (`['cmd', arg]`) with `shell=False`."
        ),
        pattern=re.compile(r"\bsubprocess\.(?:run|Popen|call|check_call|check_output)\s*\([^#\n]*\bshell\s*=\s*True\b"),
        confidence=0.90,
        skip_tests=True,
        skip_comments=True,
        file_exts=(".py",),
    ),
    ScanRule(
        rule_id="sec-unsafe-yaml-load",
        severity="major",
        category="security",
        title="Unsafe yaml.load() without SafeLoader",
        body=(
            "`yaml.load()` without `Loader=yaml.SafeLoader` can execute arbitrary Python objects "
            "on untrusted YAML input. Use `yaml.safe_load()` instead."
        ),
        pattern=re.compile(r"\byaml\.load\s*\((?![^)\n]*Loader\s*=\s*(?:yaml\.)?SafeLoader)"),
        confidence=0.93,
        skip_tests=True,
        skip_comments=True,
        file_exts=(".py",),
        suggestion=_suggest_yaml_safe_load,
    ),
    ScanRule(
        rule_id="sec-tls-verify-disabled",
        severity="major",
        category="security",
        title="TLS certificate verification disabled",
        body=(
            "Disabling TLS verification (`verify=False` or `NODE_TLS_REJECT_UNAUTHORIZED=0`) "
            "exposes traffic to man-in-the-middle attacks. Keep certificate verification enabled."
        ),
        pattern=re.compile(r"\bverify\s*=\s*False\b|NODE_TLS_REJECT_UNAUTHORIZED\s*=\s*['\"]?0['\"]?"),
        confidence=0.92,
        skip_tests=True,
        skip_comments=True,
        suggestion=_suggest_remove_tls_disable,
    ),
    ScanRule(
        rule_id="sec-sql-interpolation",
        severity="critical",
        category="security",
        title="Potential SQL injection via string formatting",
        body=(
            "Interpolating variables directly into a SQL query string inside `.execute(...)` risks "
            "SQL injection. Use parameterized query placeholders instead."
        ),
        pattern=re.compile(
            r"""\.execute\s*\(\s*(?:f["'][^"']*(?:SELECT|INSERT|UPDATE|DELETE)\b|["'][^"']*(?:SELECT|INSERT|UPDATE|DELETE)\b[^"']*["']\s*(?:%|\+|\.format\())""",
            re.IGNORECASE,
        ),
        confidence=0.92,
        skip_tests=True,
        skip_comments=True,
        file_exts=(".py", ".js", ".ts", ".tsx"),
    ),
    ScanRule(
        rule_id="sec-dangerously-set-html",
        severity="major",
        category="security",
        title="Unescaped HTML injection via dangerouslySetInnerHTML",
        body=(
            "`dangerouslySetInnerHTML` can introduce XSS if the HTML string is not strictly "
            "sanitized (e.g. with DOMPurify). Verify the input is trusted or sanitized."
        ),
        pattern=re.compile(r"\bdangerouslySetInnerHTML\b"),
        confidence=0.85,
        skip_tests=True,
        skip_comments=True,
        file_exts=(".js", ".jsx", ".ts", ".tsx"),
    ),
    ScanRule(
        rule_id="sec-eval-exec",
        severity="major",
        category="security",
        title="Dynamic code execution via eval()/exec()",
        body=(
            "Calling `eval()` or `exec()` on dynamic strings is a high-risk code injection sink. "
            "Replace with `json.loads()`, `ast.literal_eval()`, or explicit dispatch."
        ),
        pattern=re.compile(r"(?<!\bdef\s)(?<!\bfunction\s)(?<![.\w])(?:eval|exec)\s*\([^)'\"\n]*[A-Za-z_]\w*"),
        confidence=0.82,
        skip_tests=True,
        skip_comments=True,
        file_exts=(".py", ".js", ".jsx", ".ts", ".tsx"),
    ),
    # --- Debug leftovers ---
    ScanRule(
        rule_id="debug-breakpoint",
        severity="minor",
        category="bug",
        title="Debug breakpoint left in code",
        body=(
            "A debugger statement (`breakpoint()`, `pdb.set_trace()`, or `debugger;`) was added. "
            "Remove it before merging so production or CI runs do not stall."
        ),
        pattern=re.compile(r"\b(?:breakpoint\s*\(\s*\)|pdb\.set_trace\s*\(\s*\)|ipdb\.set_trace\s*\(\s*\))|^\s*debugger\s*;?\s*$"),
        confidence=0.96,
        skip_tests=False,
        skip_comments=True,
        file_exts=(".py", ".js", ".jsx", ".ts", ".tsx"),
    ),
)


def _file_allowed(path: str, path_filters: PathFilters | dict | None) -> bool:
    if not path_filters:
        return True
    if isinstance(path_filters, PathFilters):
        include = path_filters.include
        exclude = path_filters.exclude
    elif isinstance(path_filters, dict):
        include = list(path_filters.get("include") or [])
        exclude = list(path_filters.get("exclude") or [])
    else:
        return True
    if include and not any(_glob_matches(path, pat) for pat in include):
        return False
    if exclude and any(_glob_matches(path, pat) for pat in exclude):
        return False
    return True


def _matches_ext(path: str, exts: tuple[str, ...]) -> bool:
    if not exts:
        return True
    low = path.lower()
    return any(low.endswith(ext) for ext in exts)


def scan_diff_file(
    df: DiffFile,
    *,
    rules: Sequence[ScanRule] = SCAN_RULES,
    max_per_file: int = 10,
) -> list[dm.Finding]:
    """Scan added lines of a single `DiffFile` and emit deterministic `Finding`s."""
    if df.is_binary or df.status == "deleted" or _is_noisy_file(df):
        return []

    is_test_or_doc = bool(_TEST_OR_DOC_PATH_RE.search(df.path))
    findings: list[dm.Finding] = []
    seen_rule_lines: set[tuple[str, int]] = set()

    for hunk in df.hunks:
        for dl in hunk.lines:
            if dl.kind != "add" or dl.new_line is None:
                continue
            line_text = dl.content
            if not line_text.strip():
                continue
            is_comment = bool(_COMMENT_LINE_RE.match(line_text))

            for rule in rules:
                if rule.skip_tests and is_test_or_doc:
                    continue
                if rule.skip_comments and is_comment:
                    continue
                if not _matches_ext(df.path, rule.file_exts):
                    continue
                if not rule.pattern.search(line_text):
                    continue
                # Skip obvious placeholder/test values on secret rules
                if rule.rule_id.startswith("secret-") and _PLACEHOLDER_SECRET_RE.search(line_text):
                    continue
                key = (rule.rule_id, dl.new_line)
                if key in seen_rule_lines:
                    continue
                seen_rule_lines.add(key)

                suggestion_patch: str | None = None
                if rule.suggestion is not None:
                    suggestion_patch = rule.suggestion(line_text)

                findings.append(
                    dm.Finding(
                        file=df.path[:500],
                        start_line=dl.new_line,
                        end_line=dl.new_line,
                        side="RIGHT",
                        severity=rule.severity,
                        category=rule.category,
                        title=rule.title,
                        body=f"{rule.body}\n\n_Detected deterministically by built-in rule `{rule.rule_id}`._",
                        suggestion_patch=suggestion_patch,
                        confidence=rule.confidence,
                        source="tool",
                        state="open",
                        learning_ids=[],
                    )
                )
                if len(findings) >= max_per_file:
                    return findings
    return findings


def scan_parsed_diff(
    parsed_diff: ParsedDiff,
    *,
    path_filters: PathFilters | dict | None = None,
    max_findings: int = 25,
) -> list[dm.Finding]:
    """Scan all eligible files in `parsed_diff` for high-precision static/security findings."""
    results: list[dm.Finding] = []
    for df in parsed_diff.files:
        if not _file_allowed(df.path, path_filters):
            continue
        file_hits = scan_diff_file(df)
        for hit in file_hits:
            results.append(hit)
            if len(results) >= max_findings:
                return results
    return results
