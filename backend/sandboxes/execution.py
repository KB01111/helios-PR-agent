"""Provider-neutral execution-backend contract (plan section 10).

This module defines the small protocol every sandbox / local executor must
satisfy so callers can run code against a *real* workspace without caring
which provider backs it, plus the gate that decides whether a result may be
trusted as a real execution:

- ``LocalExecutionBackend`` really runs commands in a temp workspace on this
  machine (asyncio subprocess, argv form only, allowlisted executables).
- ``UnavailableExecutionBackend`` never runs anything; its ``run_command``
  returns an ``UNAVAILABLE`` result instead of raising/succeeding.
- ``execution_gate_satisfied`` is the trust boundary: a ``review_only``
  provider, a timed-out/unavailable run, or a non-zero exit can never pass,
  however plausible the attached output looks.

Local-backend honesty notes (what it is *not*):
- By default it is process isolation by workspace directory + argv
  allowlist, NOT an OS sandbox: child processes run as the same user and
  could in principle reach the network or absolute paths.
  ``supports_network=False`` means this backend provisions/guarantees no
  network (and does no remote clone), not that the OS blocks it.
- Hardening applied to every child: a scrubbed env with ``HOME``/
  ``USERPROFILE`` pointed at a private dir inside the workspace (so
  ``~/.npmrc``, ``~/.gitconfig``, ``~/.netrc`` credentials are not read),
  git system/global config disabled, and on POSIX ``RLIMIT_CPU``/
  ``RLIMIT_AS``/``RLIMIT_FSIZE`` limits plus a new session so a timeout
  kills the whole process group.
- Real OS isolation is opt-in: ``HELIOS_LOCAL_SANDBOX=bwrap`` (Linux with
  bubblewrap installed) runs each command in fresh namespaces with no
  network, a read-only root, and only the workspace writable. When the
  wrapper is requested but unavailable, commands are refused (UNAVAILABLE)
  rather than silently run unsandboxed. ``resource_usage["isolation"]``
  records which mode actually ran.
- ``pause_workspace`` is a documented no-op for local (there is no VM/box to
  freeze); the workspace directory simply stays on disk until destroyed.
- ``snapshot_workspace``/``restore_workspace`` are copy-based (a sibling temp
  copy + manifest hash), not volume snapshots.
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import importlib.util
import json
import math
import os
import platform
import re
import shutil
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

try:  # package layout (backend.sandboxes.execution / sandboxes.execution)
    from .safety import UnsafeSandboxInput, safe_git_ref, safe_repo
except ImportError:  # pragma: no cover - direct module load from repo root
    from backend.sandboxes.safety import UnsafeSandboxInput, safe_git_ref, safe_repo  # type: ignore[no-redef]

__all__ = [
    "ALLOWED_EXECUTABLES",
    "Capability",
    "DisallowedCommandError",
    "ExecutionBackend",
    "ExecutionCapabilities",
    "ExecutionResult",
    "ExecutionStatus",
    "FAILED",
    "LocalExecutionBackend",
    "PathTraversalError",
    "REJECTED",
    "SUCCEEDED",
    "TIMED_OUT",
    "UNAVAILABLE",
    "UnavailableExecutionBackend",
    "environment_fingerprint",
    "execution_gate_satisfied",
    "provider_health_check",
    "run_operator_smoke_test",
]


# ---------------------------------------------------------------------------
# Status + capabilities
# ---------------------------------------------------------------------------

class ExecutionStatus(str, Enum):
    """Outcome of one ``run_command`` / ``apply_patch`` execution."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    UNAVAILABLE = "unavailable"
    REJECTED = "rejected"


SUCCEEDED = ExecutionStatus.SUCCEEDED
FAILED = ExecutionStatus.FAILED
TIMED_OUT = ExecutionStatus.TIMED_OUT
UNAVAILABLE = ExecutionStatus.UNAVAILABLE
REJECTED = ExecutionStatus.REJECTED


class Capability(str, Enum):
    PERSISTENT_WORKSPACE = "persistent_workspace"
    NETWORK = "network"
    GPU = "gpu"
    SNAPSHOT = "snapshot"
    PAUSE = "pause"
    ARTIFACTS = "artifacts"


@dataclass(frozen=True)
class ExecutionCapabilities:
    """Capability flags a backend advertises; check these before assuming."""

    supports_persistent_workspace: bool = False
    supports_network: bool = False
    supports_gpu: bool = False
    supports_snapshot: bool = False
    supports_pause: bool = False
    supports_artifacts: bool = True

    def capability_flags(self) -> set[Capability]:
        flags: set[Capability] = set()
        if self.supports_persistent_workspace:
            flags.add(Capability.PERSISTENT_WORKSPACE)
        if self.supports_network:
            flags.add(Capability.NETWORK)
        if self.supports_gpu:
            flags.add(Capability.GPU)
        if self.supports_snapshot:
            flags.add(Capability.SNAPSHOT)
        if self.supports_pause:
            flags.add(Capability.PAUSE)
        if self.supports_artifacts:
            flags.add(Capability.ARTIFACTS)
        return flags

    def supports(self, capability: Capability | str) -> bool:
        if isinstance(capability, Capability):
            cap = capability
        else:
            # Unwrap Enum members / "Capability.X" spellings defensively.
            raw = capability.value if isinstance(capability, Enum) else str(capability)
            if raw.startswith("Capability."):
                raw = raw.split(".", 1)[1]
            try:
                cap = Capability(str(raw).strip().lower())
            except ValueError:
                try:
                    cap = Capability[str(raw).strip().upper()]
                except KeyError:
                    return False
        return cap in self.capability_flags()


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class DisallowedCommandError(ValueError):
    """Raised when ``run_command`` rejects a command under the local policy."""


class PathTraversalError(ValueError, PermissionError):
    """Raised when a workspace-relative path escapes the workspace."""


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------

def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _derive_outcome(provider: str, status: ExecutionStatus) -> str:
    if str(provider or "").strip().lower() == "review_only":
        return "review_only"
    if status is ExecutionStatus.SUCCEEDED:
        return "passed"
    if status is ExecutionStatus.TIMED_OUT:
        return "timed_out"
    if status is ExecutionStatus.UNAVAILABLE:
        return "unavailable"
    return "failed"


@dataclass(init=False)
class ExecutionResult:
    """One execution, attributable to a provider/workspace/code revision."""

    provider: str
    workspace_id: str
    code_sha_or_candidate_hash: str
    command: list[str]
    working_directory: str
    exit_code: int | None
    stdout_reference: str | None
    stderr_reference: str | None
    duration_s: float
    resource_usage: dict[str, Any]
    environment_fingerprint: str
    artifact_references: list[str]
    execution_status: ExecutionStatus
    started_at: str | None
    completed_at: str | None
    artifact_hashes: dict[str, str]
    cleaned_up: bool
    outcome: str

    def __init__(
        self,
        *,
        provider: str = "",
        workspace_id: str = "",
        code_sha_or_candidate_hash: str = "",
        command: list[str] | tuple[str, ...] | str | None = None,
        working_directory: str = "",
        exit_code: int | None = None,
        stdout_reference: str | None = None,
        stderr_reference: str | None = None,
        duration_s: float = 0.0,
        resource_usage: dict[str, Any] | None = None,
        environment_fingerprint: str = "",
        artifact_references: list[str] | None = None,
        execution_status: ExecutionStatus | str = ExecutionStatus.FAILED,
        started_at: str | None = None,
        completed_at: str | None = None,
        artifact_hashes: dict[str, str] | None = None,
        cleaned_up: bool = False,
        outcome: str = "",
        # Tolerated aliases (callers historically use `status` / `cwd` / `sha`).
        status: ExecutionStatus | str | None = None,
        cwd: str | None = None,
        sha: str | None = None,
        commit_sha: str | None = None,
    ) -> None:
        self.provider = str(provider or "")
        self.workspace_id = str(workspace_id or "")
        self.code_sha_or_candidate_hash = str(
            code_sha_or_candidate_hash or commit_sha or sha or ""
        )
        if command is None:
            self.command = []
        elif isinstance(command, str):
            self.command = [command]
        else:
            self.command = [str(part) for part in command]
        self.working_directory = str(working_directory or cwd or "")
        self.exit_code = exit_code
        self.stdout_reference = stdout_reference
        self.stderr_reference = stderr_reference
        self.duration_s = float(duration_s or 0.0)
        self.resource_usage = dict(resource_usage or {})
        self.environment_fingerprint = str(environment_fingerprint or "")
        self.artifact_references = [str(ref) for ref in (artifact_references or [])]
        raw_status = status if status is not None else execution_status
        self.execution_status = _coerce_execution_status(raw_status)
        self.started_at = str(started_at) if started_at is not None else None
        self.completed_at = str(completed_at) if completed_at is not None else None
        self.artifact_hashes = {str(k): str(v) for k, v in (artifact_hashes or {}).items()}
        self.cleaned_up = bool(cleaned_up)
        self.outcome = str(outcome or "")

    @property
    def status(self) -> ExecutionStatus:  # alias for `execution_status`
        return self.execution_status

    @property
    def succeeded(self) -> bool:
        return self.execution_status is ExecutionStatus.SUCCEEDED and self.exit_code == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "workspace_id": self.workspace_id,
            "code_sha_or_candidate_hash": self.code_sha_or_candidate_hash,
            "command": list(self.command),
            "working_directory": self.working_directory,
            "exit_code": self.exit_code,
            "stdout_reference": self.stdout_reference,
            "stderr_reference": self.stderr_reference,
            "duration_s": self.duration_s,
            "resource_usage": dict(self.resource_usage),
            "environment_fingerprint": self.environment_fingerprint,
            "artifact_references": list(self.artifact_references),
            "execution_status": self.execution_status.value,
            "status": self.execution_status.value,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "artifact_hashes": dict(self.artifact_hashes),
            "cleaned_up": self.cleaned_up,
            "outcome": self.outcome,
        }


def _coerce_execution_status(value: Any) -> ExecutionStatus:
    """Coerce an Enum/member-name/value string to ExecutionStatus (FAILED fallback).

    ``str(ExecutionStatus.SUCCEEDED)`` is ``"ExecutionStatus.SUCCEEDED"`` (not
    the value), so member objects must be unwrapped via ``.value`` first.
    """
    if isinstance(value, ExecutionStatus):
        return value
    text = str(getattr(value, "value", value) or "").strip().lower()
    if text.startswith("executionstatus."):
        text = text.split(".", 1)[1]
    try:
        return ExecutionStatus(text)
    except ValueError:
        try:
            return ExecutionStatus[text.upper()]
        except KeyError:
            return ExecutionStatus.FAILED


def _result_field(result: Any, name: str, default: Any = None) -> Any:
    if isinstance(result, Mapping):
        return result.get(name, default)
    return getattr(result, name, default)


def execution_gate_satisfied(
    result: Any,
    *,
    expected_sha: str | None = None,
    commit_sha: str | None = None,
) -> bool:
    """True only for a *real* successful execution.

    False for ``provider == "review_only"`` (or ``"unavailable"`` / empty),
    for ``UNAVAILABLE`` / ``TIMED_OUT`` (and any other non-SUCCEEDED status or
    non-passing ``outcome``), and for any non-zero/missing exit code (a
    ``bool`` exit code never passes). Evidence must also bind to a
    materialised revision: a missing/empty or mismatched
    ``code_sha_or_candidate_hash`` / ``commit_sha`` never passes. Accepts an
    ``ExecutionResult``, a plain dict, or any object with the same attributes.
    """
    if result is None:
        return False
    provider = str(_result_field(result, "provider", "") or "").strip().lower()
    if provider in ("", "review_only", "unavailable"):
        return False
    outcome = str(_result_field(result, "outcome", "") or "").strip().lower()
    if outcome in ("review_only", "unavailable", "timed_out", "failed", "rejected"):
        return False
    status = _result_field(result, "execution_status")
    if status is None:
        status = _result_field(result, "status")
    if status is None or _coerce_execution_status(status) is not ExecutionStatus.SUCCEEDED:
        return False
    exit_code = _result_field(result, "exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code != 0:  # rejects bool (False == 0)
        return False
    primary_sha = str(_result_field(result, "code_sha_or_candidate_hash", "") or "").strip()
    alt_commit_sha = str(_result_field(result, "commit_sha", "") or "").strip()
    alt_sha = str(_result_field(result, "sha", "") or "").strip()
    if primary_sha and alt_commit_sha and primary_sha.lower() != alt_commit_sha.lower():
        return False
    resolved_sha = primary_sha or alt_commit_sha or alt_sha
    if not resolved_sha:
        return False
    required_sha = str(expected_sha or commit_sha or "").strip()
    if required_sha and resolved_sha.lower() != required_sha.lower():
        return False
    return True


# ---------------------------------------------------------------------------
# Environment fingerprint (names only — never values/secrets)
# ---------------------------------------------------------------------------

def environment_fingerprint(env: Mapping[str, str] | None = None) -> str:
    """sha256 over python version/platform + sorted env *keys* (no values)."""
    source = os.environ if env is None else env
    lines = [
        f"python={platform.python_version()}",
        f"implementation={sys.implementation.name} {sys.implementation.version[0]}."
        f"{sys.implementation.version[1]}.{sys.implementation.version[2]}",
        f"platform={platform.platform()}",
        f"machine={platform.machine()}",
        "env_keys=" + ",".join(sorted(str(k) for k in source.keys())),
    ]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------

@runtime_checkable
class ExecutionBackend(Protocol):
    """Provider-neutral execution contract (plan section 10).

    Lifecycle methods a provider cannot honour must say so honestly
    (``pause_workspace`` returning ``False``, snapshot being copy-based,
    ``run_command`` returning ``UNAVAILABLE``) rather than pretending.
    """

    provider: str
    capabilities: ExecutionCapabilities

    async def create_workspace(self) -> str:
        """Provision a workspace; return its workspace id."""
        ...

    async def checkout_snapshot(self, sha_or_ref: str | None = None) -> str:
        """Materialise ``sha_or_ref`` in the workspace; return the revision id."""
        ...

    async def prepare_environment(self) -> str:
        """Prepare toolchain/env inside the workspace; return its fingerprint."""
        ...

    async def run_command(
        self,
        cmd: Sequence[str] | str,
        cwd: str | None = None,
        timeout_s: float = 60.0,
    ) -> ExecutionResult:
        """Run ``cmd`` (argv list preferred) in the workspace."""
        ...

    async def read_file(self, path: str) -> str:
        """Read a workspace-relative file as text."""
        ...

    async def apply_patch(self, patch_text: str) -> ExecutionResult:
        """Apply a unified diff to the checked-out tree."""
        ...

    async def collect_artifacts(self) -> list[str]:
        """Return references to artifacts captured so far."""
        ...

    async def snapshot_workspace(self) -> str:
        """Snapshot the workspace; return a snapshot reference/hash."""
        ...

    async def restore_workspace(self, snapshot_ref: str | None = None) -> str:
        """Restore a previous snapshot; return its reference/hash."""
        ...

    async def pause_workspace(self) -> bool:
        """Pause the workspace if supported; False when unsupported/no-op."""
        ...

    async def destroy_workspace(self) -> bool:
        """Destroy the workspace; True when something was removed."""
        ...


# ---------------------------------------------------------------------------
# Local backend command policy
# ---------------------------------------------------------------------------
#
# Policy (documented deliberately — the local backend is same-user, so this
# is defence in depth, not an OS guarantee):
# * argv list form only, executed via create_subprocess_exec (never a shell).
#   A string command is split with shlex only after a strict metachar check.
# * The executable (basename, .exe stripped) must be allowlisted. Shells
#   (sh/bash/cmd/powershell/...), `env`/`printenv`/`set`/`export`, `sudo`/`su`
#   and similar leading-danger binaries are denied outright.
# * Standalone chaining/redirection tokens (`;`, `|`, `&&`, `>`, ...) are
#   rejected in argv, as are `$()`/backtick command substitutions anywhere.
#   Inside a `python -c <code>` argument, `;`/`|` are inert data (no shell),
#   so they are allowed there; `$()`/backticks are still rejected.
# * File-reading binaries (`cat`, `type`, `head`, ...) are rejected when an
#   argument looks like a credential file (.env, secrets, *.pem, id_rsa...).

ALLOWED_EXECUTABLES = frozenset({
    "python", "python3", "py", "pytest",
    "git", "node", "npm", "npx", "pnpm", "yarn",
    "cargo", "rustc", "go", "make",
    "ls", "dir", "echo", "pwd", "true", "false",
    "cat", "type", "head", "tail",
})

_DENY_EXECUTABLES = frozenset({
    "sh", "bash", "zsh", "fish", "cmd", "powershell", "pwsh", "nu", "xonsh",
    "env", "printenv", "set", "export", "unset", "source", "eval", "exec",
    "sudo", "su", "runas", "doas", "curl", "wget", "ssh", "scp",
})

_CHAIN_TOKENS = frozenset({";", "|", "||", "&&", "&", ">", ">>", "<", "<<", "2>", "2>>"})
_READING_EXECUTABLES = frozenset({"cat", "type", "head", "tail", "less", "more", "get-content", "gc"})
_CREDENTIAL_ARG_RE = re.compile(
    r"(^|[/\\])\.env(\.|$)|credential|secret|password|passwd|\btoken\b|auth\.json"
    r"|id_rsa|id_ed25519|\.pem$|\.key$|\.p12$|git-credentials",
    re.IGNORECASE,
)
_STRING_METACHAR_RE = re.compile(r"[;|&`<>]|\|\||&&|\$\(|>>?")
_NODE_INLINE_EXEC_FLAGS = frozenset({
    "-e", "--eval", "-p", "--print", "--check", "-r", "--require", "--import", "--loader",
})
_NODE_INLINE_EXEC_PREFIXES = (
    "--eval=", "--print=", "--check=", "--require=", "--import=", "--loader=",
)
_PYTHON_CODE_DENY_RE = re.compile(
    r"environ|getenv|\.env\b|credential|secret|password|passwd|\btoken\b"
    r"|\bopen\s*\(|__import__|\bsubprocess\b|\bpathlib\b|\bsocket\b|\bctypes\b"
    r"|\burllib\b|\bhttp\b|\bshutil\b|\bimportlib\b"
    r"|\beval\s*\(|\bexec\s*\(|\bcompile\s*\("
    r"|\bfrom\s+(?:os|sys)\b"
    r"|\bos\.(?!getcwd\s*\(\s*\))"
    r"|\bsys\.(?!exit\s*\(\s*\d*\s*\))",
    re.IGNORECASE,
)


def _exe_basename(token: str) -> str:
    name = re.split(r"[/\\]", str(token).strip())[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _validate_argv(argv: list[str]) -> list[str]:
    if not argv or any(not isinstance(tok, str) or tok == "" for tok in argv):
        raise DisallowedCommandError("command must be a non-empty argv list of non-empty strings")
    if any("\x00" in tok for tok in argv):
        raise DisallowedCommandError("command arguments must not contain null bytes")
    exe = _exe_basename(argv[0])
    if exe in _DENY_EXECUTABLES:
        raise DisallowedCommandError(f"executable {exe!r} is denied by the local execution policy")
    if exe not in ALLOWED_EXECUTABLES:
        raise DisallowedCommandError(f"executable {exe!r} is not on the local allowlist")
    if exe == "node":
        for tok in argv[1:]:
            lower = tok.lower()
            if (
                lower in _NODE_INLINE_EXEC_FLAGS
                or lower.startswith(_NODE_INLINE_EXEC_PREFIXES)
                or (
                    tok.startswith("-")
                    and not tok.startswith("--")
                    and len(tok) > 1
                    and any(ch in tok[1:] for ch in ("e", "p", "r"))
                )
            ):
                raise DisallowedCommandError(
                    f"`node {tok}` inline evaluation/preload flags are rejected by the local execution policy"
                )
    if exe == "git":
        for tok in argv[1:]:
            lower = tok.lower()
            if (
                tok == "-c"
                or tok.startswith("-c=")
                or (tok.startswith("-c") and "=" in tok)
                or lower in ("--config-env", "--exec-path", "--upload-pack", "--receive-pack")
                or lower.startswith(("--config-env=", "--exec-path=", "--upload-pack=", "--receive-pack="))
            ):
                # `git -c core.sshCommand=...` / `--exec-path` / `--upload-pack` is arbitrary code exec.
                raise DisallowedCommandError("`git` config/exec-path/pack overrides are rejected by the local execution policy")
    python_code_indices: set[int] = set()
    if exe in ("python", "python3", "py"):
        for idx in range(1, len(argv)):
            tok = argv[idx]
            if tok == "--":
                break
            if tok == "-c":
                if idx + 1 >= len(argv):
                    raise DisallowedCommandError("`python -c` requires a snippet argument")
                python_code_indices.add(idx + 1)
                break
            if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
                raise DisallowedCommandError(
                    f"combined python short flag {tok!r} containing -c is rejected by the local execution policy"
                )
        for code_idx in python_code_indices:
            if _PYTHON_CODE_DENY_RE.search(argv[code_idx]):
                # `python -c` is arbitrary code by construction; at minimum it must
                # not be usable to reach credentials/env/files/subprocesses outside
                # benign workspace smoke snippets. (Child env is also scrubbed in
                # _exec_argv; untrusted code still belongs in the cloud backend.)
                raise DisallowedCommandError(
                    "python -c snippets touching env/credentials/files/subprocesses are rejected; "
                    "run a workspace script file instead"
                )
    for idx, tok in enumerate(argv):
        if "$(" in tok or "`" in tok:
            raise DisallowedCommandError("command substitution ($(...) / backticks) is rejected")
        if tok in _CHAIN_TOKENS:
            raise DisallowedCommandError(f"shell chaining/redirection token {tok!r} is rejected; pass one argv command")
        if idx not in python_code_indices and idx > 0 and any(ch in tok for ch in ";|&<>"):
            # Inert inside `python -c` code (no shell); dangerous-looking
            # elsewhere, so reject rather than guess at the caller's intent.
            if not (exe == "git" and tok.startswith(("HEAD~", "HEAD^"))):
                raise DisallowedCommandError(
                    f"argument {tok!r} contains a shell metacharacter; argv form needs no shell syntax"
                )
    if exe in _READING_EXECUTABLES:
        for tok in argv[1:]:
            if _CREDENTIAL_ARG_RE.search(tok):
                raise DisallowedCommandError(f"reading credential-like file {tok!r} is denied")
            if Path(tok).is_absolute() or tok.startswith(("..", "../", "..\\")):
                raise DisallowedCommandError(f"reading path {tok!r} outside paths is denied for {exe}")
    return argv


def _normalise_command(cmd: Sequence[str] | str) -> list[str]:
    if isinstance(cmd, str):
        if _STRING_METACHAR_RE.search(cmd) or "\n" in cmd:
            raise DisallowedCommandError(
                "string commands containing shell metacharacters are rejected; pass an argv list"
            )
        import shlex

        try:
            argv = shlex.split(cmd)
        except ValueError as exc:
            raise DisallowedCommandError(f"unparsable string command: {exc}") from exc
        return _validate_argv(argv)
    return _validate_argv([str(tok) for tok in cmd])


# ---------------------------------------------------------------------------
# Local backend
# ---------------------------------------------------------------------------

def local_sandbox_mode() -> str:
    """``HELIOS_LOCAL_SANDBOX``: ``none`` (default) or ``bwrap`` (Linux bubblewrap)."""
    value = os.environ.get("HELIOS_LOCAL_SANDBOX", "").strip().lower()
    return "bwrap" if value == "bwrap" else "none"


def _bwrap_argv(
    wrapper: str, workspace: Path, cwd: Path, argv: list[str], *, extra_rw: Path | None = None, source_ro: Path | None = None
) -> list[str]:
    """Fresh namespaces (incl. network), read-only root, writable workspace (+ private HOME) only."""
    ws = str(workspace)
    binds = ["--ro-bind", str(source_ro), str(source_ro)] if source_ro is not None else []
    binds += ["--bind", ws, ws]
    if extra_rw is not None:
        binds += ["--bind", str(extra_rw), str(extra_rw)]
    return [
        wrapper,
        "--unshare-all", "--die-with-parent", "--new-session",
        "--ro-bind", "/", "/",
        "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
        *binds,
        "--chdir", str(cwd),
        "--",
        *argv,
    ]


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


_DEFAULT_MAX_OUTPUT_BYTES = 4 * 1024 * 1024
_DEFAULT_MAX_READ_FILE_BYTES = 2 * 1024 * 1024


def _max_output_bytes() -> int:
    return max(1024, _int_env("HELIOS_LOCAL_MAX_OUTPUT_BYTES", _DEFAULT_MAX_OUTPUT_BYTES))


async def _read_bounded_stream(
    stream: asyncio.StreamReader | None, max_bytes: int
) -> tuple[bytes, bool]:
    """Read up to ``max_bytes`` from ``stream`` and drain any excess so the child
    cannot block on a full pipe or OOM the parent process."""
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    collected = 0
    truncated = False
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        remaining = max_bytes - collected
        if remaining > 0:
            if len(chunk) <= remaining:
                chunks.append(chunk)
                collected += len(chunk)
            else:
                chunks.append(chunk[:remaining])
                collected += remaining
                truncated = True
        else:
            truncated = True
    return b"".join(chunks), truncated


def _sanitize_timeout(timeout_s: float, *, default: float = 60.0, maximum: float = 600.0) -> float:
    try:
        val = float(timeout_s)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val) or val <= 0.0:
        return default
    return min(maximum, max(0.001, val))


def _posix_limits(timeout_s: float):  # pragma: no cover - exercised on POSIX only
    cpu_s = max(1, int(timeout_s) + 5)
    mem = _int_env("HELIOS_LOCAL_MAX_MEMORY_BYTES", 4 * 1024 ** 3)
    fsize = _int_env("HELIOS_LOCAL_MAX_FILE_BYTES", 1024 ** 3)

    def _apply() -> None:
        import resource

        for limit, value in (
            (resource.RLIMIT_CPU, cpu_s),
            (resource.RLIMIT_AS, mem),
            (resource.RLIMIT_FSIZE, fsize),
        ):
            try:
                _soft, hard = resource.getrlimit(limit)
                cap = value if hard == resource.RLIM_INFINITY else min(value, hard)
                resource.setrlimit(limit, (cap, hard))
            except (ValueError, OSError):
                pass  # nosec B110 - a limit the OS refuses is skipped, not fatal

    return _apply


def _kill_tree(proc: Any) -> None:
    """Kill the child and (on POSIX) its whole process group."""
    if os.name == "posix":
        import signal

        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass  # nosec B110 - fall back to killing the direct child
    proc.kill()


class LocalExecutionBackend:
    """Real isolated-ish execution in a temp workspace dir (system temp).

    "Isolated" = fresh temp workspace per backend, sandboxed relative paths,
    argv allowlist, captured artifacts. It is not an OS/container sandbox:
    children run as the current user (see module docstring).
    """

    provider = "local"
    capabilities = ExecutionCapabilities(
        supports_persistent_workspace=True,
        supports_network=False,
        supports_gpu=False,
        supports_snapshot=True,   # copy-based, see snapshot_workspace
        supports_pause=False,     # no-op, see pause_workspace
        supports_artifacts=True,
    )

    def __init__(
        self,
        *,
        provider: str = "local",
        base_dir: str | os.PathLike[str] | None = None,
    ) -> None:
        self.provider = str(provider or "local")
        self._base_dir = Path(base_dir) if base_dir else None
        self._workspace_path: Path | None = None
        self._workspace_id: str = ""
        self._code_sha_or_candidate_hash: str = ""
        self._requested_ref: str = ""
        self._checkout_root: Path | None = None
        self._artifacts: list[str] = []
        self._snapshot_path: Path | None = None
        self._snapshot_ref: str = ""
        self._home_path: Path | None = None
        self._run_counter = 0
        self._cleaned_up: bool = False

    # -- identity / paths ------------------------------------------------
    @property
    def cleaned_up(self) -> bool:
        return self._cleaned_up
    @property
    def provider_name(self) -> str:
        return self.provider

    @property
    def workspace_path(self) -> Path | None:
        return self._workspace_path

    # Aliases tolerated by older callers.
    @property
    def workspace_dir(self) -> Path | None:
        return self._workspace_path

    @property
    def workspace_id(self) -> str:
        return self._workspace_id

    @property
    def code_sha_or_candidate_hash(self) -> str:
        return self._code_sha_or_candidate_hash

    def environment_fingerprint(self, env: Mapping[str, str] | None = None) -> str:
        return environment_fingerprint(env)

    def supports(self, capability: Capability | str) -> bool:
        return self.capabilities.supports(capability)

    def _require_workspace(self) -> Path:
        if self._workspace_path is None:
            raise RuntimeError("no workspace; call create_workspace() first")
        return self._workspace_path

    def _resolve_inside(self, path: str | os.PathLike[str], *, must_exist_file: bool = False) -> Path:
        # Cross-platform traversal guard BEFORE Path resolution: on Linux a
        # backslash is a literal filename char, so "..\\secret.txt" would
        # otherwise resolve *inside* the workspace. Splitting on [/\\]+
        # catches ".." segments with either separator on every platform;
        # a windows-drive absolute path is rejected on every platform too.
        raw = str(path)
        if "\x00" in raw:
            raise PathTraversalError(f"path {raw!r} contains null byte")
        root = self._require_workspace().resolve()
        if re.match(r"^[A-Za-z]:[\\/]", raw):
            # Windows-drive absolute: on Windows fall through only when it
            # natively resolves inside this workspace (e.g. an explicit cwd
            # handed back by apply_patch); on any other platform reject.
            if os.name != "nt":
                raise PathTraversalError(f"path {raw!r} escapes the workspace")
            try:
                Path(raw).resolve().relative_to(root)
            except ValueError:
                raise PathTraversalError(f"path {raw!r} escapes the workspace") from None
        if ".." in re.split(r"[/\\]+", raw) or "..\\" in raw:
            raise PathTraversalError(f"path {raw!r} escapes the workspace")
        candidate = Path(path)
        resolved = (candidate if candidate.is_absolute() else root / candidate).resolve()
        try:
            resolved.relative_to(root)
        except ValueError:
            raise PathTraversalError(f"path {str(path)!r} escapes the workspace") from None
        if must_exist_file and not resolved.is_file():
            raise FileNotFoundError(f"no such workspace file: {path}")
        return resolved

    def _git_root(self) -> Path | None:
        root = self._require_workspace()
        if (root / ".git").exists():
            return root
        checkout = root / "checkout"
        if (checkout / ".git").exists():
            return checkout
        return None

    def _default_cwd(self) -> Path:
        """Materialised checkout root when known, else the workspace root."""
        workspace = self._require_workspace()
        if self._checkout_root is not None and self._checkout_root.is_dir():
            return self._checkout_root
        inferred = self._infer_checkout_root()
        return inferred if inferred is not None else workspace

    def _infer_checkout_root(self) -> Path | None:
        workspace = self._require_workspace()
        if (workspace / "checkout" / ".git").exists():
            return workspace / "checkout"
        if (workspace / ".git").exists():
            return workspace
        return None

    def _result(
        self,
        *,
        command: list[str],
        working_directory: str,
        exit_code: int | None,
        status: ExecutionStatus,
        duration_s: float,
        stdout_ref: str | None = None,
        stderr_ref: str | None = None,
        extra_artifacts: list[str] | None = None,
        resource_usage: dict[str, Any] | None = None,
        started_at: str | None = None,
        completed_at: str | None = None,
        artifact_hashes: dict[str, str] | None = None,
    ) -> ExecutionResult:
        artifacts = list(self._artifacts)
        for ref in (stdout_ref, stderr_ref, *(extra_artifacts or [])):
            if ref and ref not in artifacts:
                artifacts.append(ref)
        usage = dict(resource_usage or {})
        usage.setdefault("duration_s", round(duration_s, 6))
        if self._snapshot_ref:
            usage.setdefault("snapshot_ref", self._snapshot_ref)
        hashes = dict(artifact_hashes or {})
        if not hashes:
            if "stdout_sha256" in usage:
                hashes["stdout"] = str(usage["stdout_sha256"])
            if "stderr_sha256" in usage:
                hashes["stderr"] = str(usage["stderr_sha256"])
        return ExecutionResult(
            provider=self.provider,
            workspace_id=self._workspace_id,
            code_sha_or_candidate_hash=self._code_sha_or_candidate_hash,
            command=list(command),
            working_directory=working_directory,
            exit_code=exit_code,
            stdout_reference=stdout_ref,
            stderr_reference=stderr_ref,
            duration_s=round(duration_s, 6),
            resource_usage=usage,
            environment_fingerprint=environment_fingerprint(),
            artifact_references=artifacts,
            execution_status=status,
            started_at=started_at,
            completed_at=completed_at,
            artifact_hashes=hashes,
            cleaned_up=self._cleaned_up,
            outcome=_derive_outcome(self.provider, status),
        )

    def _private_home(self) -> Path | None:
        """Per-workspace HOME as a *sibling* of the workspace (never inside it,
        so `git clone` into an empty workspace still works); removed on destroy."""
        if self._workspace_path is None:
            return None
        home = self._workspace_path.parent / f"{self._workspace_path.name}-home"
        self._home_path = home
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(home, 0o700)
        return home

    def _child_env(self) -> dict[str, str]:
        """Scrubbed child env with a private HOME inside the workspace.

        Local children must never inherit backend secrets (GitHub/LLM/API
        tokens) from os.environ, nor read the service user's dotfile
        credentials (~/.npmrc, ~/.gitconfig, ~/.netrc, ~/.cargo/credentials).
        """
        _env_allow = ("PATH", "PATHEXT", "SystemRoot", "SYSTEMROOT", "TEMP", "TMP",
                      "TMPDIR", "LANG", "LC_ALL", "COMSPEC")
        child_env = {k: os.environ[k] for k in _env_allow if k in os.environ}
        home = self._private_home()
        if home is not None:
            child_env["HOME"] = str(home)
            child_env["USERPROFILE"] = str(home)
            child_env["XDG_CONFIG_HOME"] = str(home / ".config")
            child_env["npm_config_userconfig"] = str(home / ".npmrc")
            child_env["CARGO_HOME"] = str(home / ".cargo")
        # The user's global git config (credential helpers, url rewrites with
        # tokens) is never read. The admin-managed system config is kept:
        # Git for Windows relies on it for line-ending defaults.
        child_env["GIT_CONFIG_GLOBAL"] = os.devnull
        child_env["GIT_TERMINAL_PROMPT"] = "0"
        return child_env

    async def _exec_argv(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout_s: float,
        capture_bytes: bool = True,
        source_ro: Path | None = None,
    ) -> tuple[int | None, bytes, bytes, float, bool]:
        """Run argv; returns (exit_code, stdout, stderr, duration, timed_out)."""
        started = time.monotonic()
        effective_timeout = _sanitize_timeout(timeout_s)
        max_bytes = _max_output_bytes()
        child_env = self._child_env()
        mode = local_sandbox_mode()
        if mode == "bwrap":
            wrapper = shutil.which("bwrap")
            if wrapper is None or self._workspace_path is None:
                raise FileNotFoundError("HELIOS_LOCAL_SANDBOX=bwrap but bubblewrap is not installed")
            argv = _bwrap_argv(wrapper, self._workspace_path, cwd, argv, extra_rw=self._private_home(), source_ro=source_ro)
        posix_kwargs: dict[str, Any] = {}
        if os.name == "posix":
            posix_kwargs["start_new_session"] = True  # timeout kills the whole group
            posix_kwargs["preexec_fn"] = _posix_limits(effective_timeout)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=child_env,
            stdout=asyncio.subprocess.PIPE if capture_bytes else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE if capture_bytes else asyncio.subprocess.DEVNULL,
            **posix_kwargs,
        )

        async def _collect_and_wait() -> tuple[bytes, bytes]:
            if not capture_bytes:
                await proc.wait()
                return b"", b""
            (out_b, _out_trunc), (err_b, _err_trunc) = await asyncio.gather(
                _read_bounded_stream(proc.stdout, max_bytes),
                _read_bounded_stream(proc.stderr, max_bytes),
            )
            await proc.wait()
            return out_b, err_b

        try:
            out, err = await asyncio.wait_for(_collect_and_wait(), timeout=effective_timeout)
            return proc.returncode, out, err, time.monotonic() - started, False
        except asyncio.CancelledError:
            try:
                _kill_tree(proc)
            except ProcessLookupError:  # pragma: no cover - already dead
                pass  # nosec B110 - process already gone, nothing to clean
            try:
                await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=5.0)
            except Exception:  # pragma: no cover - stuck child / second cancel
                pass  # nosec B110 - cancellation outcome already decided; reap is best-effort
            raise
        except asyncio.TimeoutError:
            try:
                _kill_tree(proc)
            except ProcessLookupError:  # pragma: no cover - already dead
                pass  # nosec B110 - process already gone, nothing to clean
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except Exception:  # pragma: no cover - stuck child
                pass
            return None, b"", b"", time.monotonic() - started, True

    # -- lifecycle ---------------------------------------------------------
    async def create_workspace(self, *_args: Any, **_kwargs: Any) -> str:
        """Create a fresh temp workspace dir under the system temp root."""
        if self._workspace_path is not None and self._workspace_path.exists():
            return self._workspace_id
        if self._base_dir is not None:
            self._base_dir.mkdir(parents=True, exist_ok=True)
            workspace = Path(tempfile.mkdtemp(prefix="pr-agent-exec-", dir=str(self._base_dir)))
        else:
            workspace = Path(tempfile.mkdtemp(prefix="pr-agent-exec-"))
        self._workspace_path = workspace
        self._workspace_id = workspace.name
        self._artifacts = []
        self._code_sha_or_candidate_hash = ""
        self._requested_ref = ""
        self._checkout_root = None
        self._home_path = None
        self._cleaned_up = False
        return self._workspace_id

    async def checkout_snapshot(
        self,
        sha_or_ref: str | None = None,
        *,
        source: str | None = None,
        **_kwargs: Any,
    ) -> str:
        """Materialise a revision in the workspace.

        - A *local path* (or ``file://`` URL to one) is cloned with
          ``git clone --depth 1 -- <path> <dest>`` in argv form — never a shell,
          never a remote. ``http(s)://`` sources are rejected: this backend
          provisions no network.
        - Any other value must pass ``safety.safe_git_ref`` or
          ``safety.safe_repo``; no clone is attempted (writing a marker file
          recording the requested ref is all a local temp dir can honestly
          do). A marker checkout materialises nothing, so it does NOT set
          ``_code_sha_or_candidate_hash`` (left ``""``; the requested ref is
          kept in ``_requested_ref``) and therefore can never pass
          ``execution_gate_satisfied``.
        """
        workspace = self._require_workspace() if self._workspace_path else None
        if workspace is None:
            await self.create_workspace()
            workspace = self._require_workspace()

        raw = str(sha_or_ref or "")
        local_source = source or (raw if raw and Path(raw).expanduser().is_dir() else None)
        if local_source and str(local_source).startswith("file://"):
            local_source = str(Path(str(local_source)[len("file://"):]))
        if local_source and "://" in str(local_source):
            raise ValueError("LocalExecutionBackend does not clone remote URLs (no network provisioning)")

        if local_source and Path(str(local_source)).expanduser().is_dir():
            src = str(Path(str(local_source)).expanduser().resolve())
            dest = workspace if not any(workspace.iterdir()) else workspace / "checkout"
            git_exe = shutil.which("git") or "git"
            self._requested_ref = raw if raw and not Path(raw).expanduser().is_dir() else ""
            argv = [git_exe, "clone", "--depth", "1", "--", src, str(dest)]
            clone_code, _out, err, _dur, timed_out = await self._exec_argv(
                argv, cwd=workspace, timeout_s=120.0, source_ro=Path(src)
            )
            # Check the exit code BEFORE any HEAD read/record: a stale .git
            # left in dest by an earlier clone must never be trusted.
            if timed_out:
                raise RuntimeError("git clone of local source timed out")
            if clone_code != 0:
                detail = err.decode("utf-8", "replace").strip()[:300]
                raise RuntimeError(f"git clone of local source failed: {detail or 'not a git repository'}")
            if not (dest / ".git").exists():
                detail = err.decode("utf-8", "replace").strip()[:300]
                raise RuntimeError(f"git clone of local source failed: {detail or 'not a git repository'}")

            async def _head() -> tuple[int, str, bool]:
                c, o, _e, _d, t = await self._exec_argv(
                    [git_exe, "rev-parse", "HEAD"], cwd=dest, timeout_s=30.0
                )
                return c, o.decode("utf-8", "replace").strip(), t

            head_code, head, head_timed_out = await _head()
            if head_timed_out or head_code != 0 or not head:
                raise RuntimeError("git clone succeeded but HEAD could not be resolved")
            materialised = head
            _also = self._requested_ref
            if _also:
                try:
                    safe_git_ref(_also)
                except UnsafeSandboxInput:
                    safe_repo(_also)  # raises UnsafeSandboxInput if unsafe too
                # A cloned tree is already at its default branch; only move
                # to a different ref if git can actually check it out, and
                # record the ref only after that checkout succeeds (and
                # HEAD is re-verified). On any failure raise honestly and
                # leave _code_sha_or_candidate_hash untouched.
                code2, _o, _e, _d2, t2 = await self._exec_argv(
                    [git_exe, "rev-parse", "--verify", "--quiet", f"{_also}^{{commit}}"],
                    cwd=dest, timeout_s=30.0,
                )
                if t2 or code2 != 0:
                    raise RuntimeError(f"requested ref {_also!r} not present in local clone")
                co_code, _co, co_err, _cd, co_timed_out = await self._exec_argv(
                    [git_exe, "checkout", "--quiet", _also], cwd=dest, timeout_s=60.0
                )
                if co_timed_out or co_code != 0:
                    detail = co_err.decode("utf-8", "replace").strip()[:300]
                    raise RuntimeError(f"git checkout of {_also!r} failed: {detail or 'checkout failed'}")
                head_code, head, head_timed_out = await _head()
                if head_timed_out or head_code != 0 or not head:
                    raise RuntimeError(f"git checkout of {_also!r} succeeded but HEAD could not be resolved")
                materialised = head
            # Only now — clone + any checkout verified — attribute the SHA.
            self._code_sha_or_candidate_hash = materialised
            self._checkout_root = dest
            return self._code_sha_or_candidate_hash

        # Marker path: validate, never interpolate into a shell, never clone remote.
        ref = raw
        if ref:
            try:
                safe_git_ref(ref)
            except UnsafeSandboxInput:
                safe_repo(ref)  # raises UnsafeSandboxInput when neither form is safe
        else:
            ref = "empty"
        is_hex_sha = bool(re.fullmatch(r"[0-9a-fA-F]{7,64}", ref))
        revision = ref if is_hex_sha else hashlib.sha256(ref.encode("utf-8")).hexdigest()
        # Marker-only: nothing was materialised, so never attribute the
        # requested ref as the code sha. Keep it in a separate attr; the
        # marker file records it for diagnostics only.
        self._requested_ref = ref
        self._code_sha_or_candidate_hash = ""
        self._checkout_root = None
        marker = {
            "ref": ref,
            "revision": revision,
            "mode": "marker",
            "materialised": False,
            "note": "local backend records the requested ref; no remote clone performed",
        }
        (workspace / ".execution_checkout.json").write_text(
            json.dumps(marker, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return ""

    async def prepare_environment(self, *_args: Any, **_kwargs: Any) -> str:
        """Locally a no-op beyond ensuring the workspace/artifacts dir exist.

        Returns the environment fingerprint (names only, no values).
        """
        workspace = self._require_workspace()
        (workspace / ".artifacts").mkdir(parents=True, exist_ok=True)
        return environment_fingerprint()

    # -- execution ---------------------------------------------------------
    async def run_command(
        self,
        cmd: Sequence[str] | str,
        cwd: str | None = None,
        timeout_s: float = 60.0,
        **_kwargs: Any,
    ) -> ExecutionResult:
        """Run an allowlisted argv command; capture stdout/stderr to artifacts.

        Raises ``DisallowedCommandError`` for policy violations and
        ``PathTraversalError`` for an out-of-workspace ``cwd`` — a rejected
        command never produces a (successful-looking) result. Timeouts return
        a ``TIMED_OUT`` result; non-zero exits return ``FAILED``.
        """
        argv = _normalise_command(cmd)
        workspace = self._require_workspace()
        # Default cwd is the materialised checkout root (checkout/ subdir
        # when the clone landed there); an explicit cwd is honoured but
        # still validated inside the workspace.
        workdir = self._default_cwd() if cwd is None else self._resolve_inside(cwd)
        if not workdir.is_dir():
            raise FileNotFoundError(f"working directory does not exist: {cwd}")

        self._run_counter += 1
        run_dir = workspace / ".artifacts" / f"run-{self._run_counter:04d}-{uuid.uuid4().hex[:8]}"
        run_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = run_dir / "stdout.txt"
        stderr_path = run_dir / "stderr.txt"

        exec_argv = list(argv)
        if _exe_basename(exec_argv[0]) in ("python", "python3", "py"):
            exec_argv[0] = sys.executable
        elif _exe_basename(exec_argv[0]) == "pytest":
            found = shutil.which("pytest")
            if found:
                exec_argv[0] = found
            else:  # pragma: no cover - pytest present wherever tests run
                exec_argv = [sys.executable, "-m", "pytest", *exec_argv[1:]]
        else:
            found = shutil.which(exec_argv[0])
            if found:
                exec_argv[0] = found

        started_at = _utc_now_iso()
        try:
            exit_code, out, err, duration, timed_out = await self._exec_argv(
                exec_argv, cwd=workdir, timeout_s=timeout_s
            )
        except FileNotFoundError:
            # Executable vanished between allowlist check and exec: honest failure.
            completed_at = _utc_now_iso()
            duration = 0.0
            exit_code, out, err, timed_out = None, b"", b"", False
            status = ExecutionStatus.UNAVAILABLE
            stdout_path.write_bytes(out)
            stderr_path.write_bytes(err)
            refs = [str(stdout_path), str(stderr_path)]
            self._artifacts.extend(r for r in refs if r not in self._artifacts)
            out_hash = hashlib.sha256(out).hexdigest()
            err_hash = hashlib.sha256(err).hexdigest()
            return self._result(
                command=argv, working_directory=str(workdir), exit_code=exit_code,
                status=status, duration_s=duration, stdout_ref=str(stdout_path),
                stderr_ref=str(stderr_path),
                started_at=started_at, completed_at=completed_at,
                artifact_hashes={"stdout": out_hash, "stderr": err_hash},
            )

        completed_at = _utc_now_iso()
        stdout_path.write_bytes(out)
        stderr_path.write_bytes(err)
        refs = [str(stdout_path), str(stderr_path)]
        self._artifacts.extend(r for r in refs if r not in self._artifacts)
        out_hash = hashlib.sha256(out).hexdigest()
        err_hash = hashlib.sha256(err).hexdigest()
        if timed_out:
            status = ExecutionStatus.TIMED_OUT
        elif exit_code == 0:
            status = ExecutionStatus.SUCCEEDED
        else:
            status = ExecutionStatus.FAILED
        return self._result(
            command=argv, working_directory=str(workdir), exit_code=exit_code,
            status=status, duration_s=duration, stdout_ref=str(stdout_path),
            stderr_ref=str(stderr_path),
            started_at=started_at,
            completed_at=completed_at,
            artifact_hashes={"stdout": out_hash, "stderr": err_hash},
            resource_usage={
                "isolation": "bwrap" if local_sandbox_mode() == "bwrap" else "process",
                "stdout_sha256": out_hash,
                "stderr_sha256": err_hash,
                "stdout_bytes": len(out),
                "stderr_bytes": len(err),
                "timed_out": timed_out,
            },
        )

    async def run(
        self,
        cmd: Sequence[str] | str,
        cwd: str | None = None,
        timeout_s: float = 60.0,
        **kwargs: Any,
    ) -> ExecutionResult:
        """Alias for ``run_command``."""
        return await self.run_command(cmd, cwd=cwd, timeout_s=timeout_s, **kwargs)

    async def read_file(self, path: str) -> str:
        """Read a workspace file as text (bounded); traversal outside the workspace raises."""
        resolved = self._resolve_inside(path, must_exist_file=True)
        with resolved.open("r", encoding="utf-8", errors="replace") as fh:
            return fh.read(_DEFAULT_MAX_READ_FILE_BYTES)

    async def apply_patch(self, patch_text: str) -> ExecutionResult:
        """Apply a unified diff via ``git apply`` — only in a real git tree.

        Raises ``RuntimeError`` honestly when the workspace is not a git
        checkout (e.g. marker-only checkout), instead of pretending to patch.
        """
        if not str(patch_text or "").strip():
            raise ValueError("patch_text must be non-empty")
        git_root = self._git_root()
        if git_root is None:
            raise RuntimeError("apply_patch requires a git checkout; workspace is not a git repository")
        patch_hash = hashlib.sha256(patch_text.encode("utf-8")).hexdigest()[:16]
        patch_path = git_root / ".artifacts" / f"patch-{patch_hash}.diff"
        patch_path.parent.mkdir(parents=True, exist_ok=True)
        patch_path.write_text(patch_text, encoding="utf-8")
        git_exe = shutil.which("git") or "git"
        return await self.run_command(
            [git_exe, "apply", "--", str(patch_path)], cwd=str(git_root), timeout_s=60.0
        )

    async def collect_artifacts(self) -> list[str]:
        workspace = self._workspace_path
        if workspace is None or not workspace.exists():
            return []
        collected: list[str] = []
        artifacts_dir = workspace / ".artifacts"
        if artifacts_dir.is_dir():
            collected = [
                str(p) for p in sorted(artifacts_dir.rglob("*")) if p.is_file()
            ]
        for ref in collected:
            if ref not in self._artifacts:
                self._artifacts.append(ref)
        return list(self._artifacts)

    # -- snapshot / pause / destroy (local honesty) ------------------------
    _SNAPSHOT_META_NAME = ".helios-meta.json"

    @staticmethod
    def _rmtree_writable(path: Path) -> None:
        """rmtree that first makes read-only git objects writable (Windows)."""
        if not path.exists():
            return
        for candidate in [path, *path.rglob("*")]:
            try:
                candidate.chmod(0o700)
            except OSError:  # pragma: no cover - best effort
                pass
        shutil.rmtree(path, ignore_errors=True)

    def _manifest_hash(self, root: Path) -> str:
        digest = hashlib.sha256()
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            if path.parent == root and path.name == self._SNAPSHOT_META_NAME:
                continue  # snapshot-internal sidecar, not workspace content
            rel = path.relative_to(root).as_posix()
            digest.update(rel.encode("utf-8"))
            digest.update(b"\0")
            try:
                digest.update(path.read_bytes())
            except OSError:  # pragma: no cover - vanished mid-hash
                continue
            digest.update(b"\0")
        return digest.hexdigest()

    async def snapshot_workspace(self, *_args: Any, **_kwargs: Any) -> str:
        """Copy-based snapshot: sibling temp copy + manifest hash reference.

        The copy is taken first and the returned/stored hash is over the
        *copy* (not the still-mutable live workspace). The current code sha
        rides along in a ``.helios-meta.json`` sidecar in the snapshot copy
        root so restore can re-bind the revision even from another backend
        instance; a superseded snapshot dir is removed once the new one
        is safely in place.
        """
        workspace = self._require_workspace()
        snapshot_dir = Path(tempfile.mkdtemp(prefix=f"{workspace.name}-snapshot-"))
        await asyncio.to_thread(shutil.copytree, workspace, snapshot_dir, dirs_exist_ok=True)
        meta = {"code_sha_or_candidate_hash": self._code_sha_or_candidate_hash}
        (snapshot_dir / self._SNAPSHOT_META_NAME).write_text(
            json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        manifest = await asyncio.to_thread(self._manifest_hash, snapshot_dir)
        previous = self._snapshot_path
        self._snapshot_path = snapshot_dir
        self._snapshot_ref = manifest
        if previous is not None and previous != snapshot_dir and previous.exists():
            await asyncio.to_thread(self._rmtree_writable, previous)
        return manifest

    async def restore_workspace(self, snapshot_ref: str | None = None, *_args: Any, **_kwargs: Any) -> str:
        """Restore the copy taken by ``snapshot_workspace`` (no-op-ish honesty:
        this copies files back; it does not roll back processes/env)."""
        workspace = self._require_workspace()
        if self._snapshot_path is None or not self._snapshot_path.exists():
            raise RuntimeError("no local snapshot to restore; call snapshot_workspace() first")
        if snapshot_ref and str(snapshot_ref) != self._snapshot_ref:
            raise RuntimeError("unknown snapshot_ref for this local workspace")

        snapshot_path = self._snapshot_path

        def _restore() -> None:
            for child in list(workspace.iterdir()):
                if child.is_dir() and not child.is_symlink():
                    self._rmtree_writable(child)
                else:
                    try:
                        child.chmod(0o700)
                    except OSError:  # pragma: no cover - best effort
                        pass
                    child.unlink(missing_ok=True)
            shutil.copytree(snapshot_path, workspace, dirs_exist_ok=True)
            # The sidecar is snapshot-internal; don't leave it in the tree.
            (workspace / self._SNAPSHOT_META_NAME).unlink(missing_ok=True)

        await asyncio.to_thread(_restore)
        # Only after a successful copy: re-bind the revision recorded in the
        # snapshot sidecar ("" when the snapshot predates the sidecar).
        restored_sha = ""
        meta_path = snapshot_path / self._SNAPSHOT_META_NAME
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                restored_sha = str(meta.get("code_sha_or_candidate_hash") or "")
            except (OSError, ValueError):
                restored_sha = ""
        self._code_sha_or_candidate_hash = restored_sha
        self._checkout_root = self._infer_checkout_root()
        return self._snapshot_ref

    async def pause_workspace(self, *_args: Any, **_kwargs: Any) -> bool:
        """No-op for local: there is no VM/box process to freeze.

        The workspace directory remains on disk until ``destroy_workspace``.
        Returns False so callers never mistake this for a real pause.
        """
        return False

    async def destroy_workspace(self, *_args: Any, **_kwargs: Any) -> bool:
        """Remove the workspace (and any local snapshot/home copies). Idempotent.

        Always attempts cleanup of every owned path (workspace, sibling HOME,
        snapshot) even on exception, timeout, or task cancellation. Retains
        references to any paths that still exist so a subsequent retry can
        remove them, and reports success only when all owned paths are absent.
        """
        workspace = self._workspace_path
        snapshot = self._snapshot_path
        home = self._home_path or (
            workspace.parent / f"{workspace.name}-home"
            if workspace is not None
            else None
        )
        had_owned = any(p is not None for p in (workspace, home, snapshot))
        all_absent = True
        try:
            for target in (workspace, home, snapshot):
                if target is not None and target.exists():
                    await asyncio.to_thread(self._rmtree_writable, target)
        except BaseException:
            # Best-effort synchronous cleanup so cancellation/timeout never leaks temp dirs.
            for target in (workspace, home, snapshot):
                if target is not None and target.exists():
                    self._rmtree_writable(target)
            raise
        finally:
            ws_remains = workspace is not None and workspace.exists()
            home_remains = home is not None and home.exists()
            snap_remains = snapshot is not None and snapshot.exists()
            if not ws_remains:
                self._workspace_path = None
                self._workspace_id = ""
                self._artifacts = []
                self._checkout_root = None
                self._requested_ref = ""
            self._home_path = home if home_remains else None
            if not snap_remains:
                self._snapshot_path = None
                self._snapshot_ref = ""
            all_absent = not (ws_remains or home_remains or snap_remains)
            self._cleaned_up = bool(all_absent)
        return bool(had_owned and all_absent)

    async def destroy(self, *args: Any, **kwargs: Any) -> bool:
        """Alias for ``destroy_workspace``."""
        return await self.destroy_workspace(*args, **kwargs)


# ---------------------------------------------------------------------------
# Unavailable stub
# ---------------------------------------------------------------------------

class UnavailableExecutionBackend:
    """Stub for a provider that cannot execute right now.

    ``run_command``/``apply_patch`` return an ``UNAVAILABLE`` result — they
    never raise a fake success and never claim CPU was spent.
    """

    capabilities = ExecutionCapabilities(
        supports_persistent_workspace=False,
        supports_network=False,
        supports_gpu=False,
        supports_snapshot=False,
        supports_pause=False,
        supports_artifacts=False,
    )

    def __init__(self, *, provider: str = "unavailable", reason: str = "execution backend unavailable") -> None:
        self.provider = str(provider or "unavailable")
        self.provider_name = self.provider
        self.reason = str(reason or "execution backend unavailable")
        self.workspace_id = "unavailable"
        self.code_sha_or_candidate_hash = ""

    def environment_fingerprint(self, env: Mapping[str, str] | None = None) -> str:
        return environment_fingerprint(env)

    def supports(self, capability: Capability | str) -> bool:
        return self.capabilities.supports(capability)

    def _unavailable_result(
        self, cmd: Sequence[str] | str | None, cwd: str | None, started: float
    ) -> ExecutionResult:
        now_iso = _utc_now_iso()
        if cmd is None:
            command: list[str] = []
        elif isinstance(cmd, str):
            command = [cmd]
        else:
            command = [str(part) for part in cmd]
        return ExecutionResult(
            provider=self.provider,
            workspace_id=self.workspace_id,
            code_sha_or_candidate_hash=self.code_sha_or_candidate_hash,
            command=command,
            working_directory=str(cwd or ""),
            exit_code=None,
            duration_s=round(time.monotonic() - started, 6),
            resource_usage={"reason": self.reason},
            environment_fingerprint=environment_fingerprint(),
            artifact_references=[],
            execution_status=ExecutionStatus.UNAVAILABLE,
            started_at=now_iso,
            completed_at=now_iso,
            artifact_hashes={},
            cleaned_up=True,
            outcome=_derive_outcome(self.provider, ExecutionStatus.UNAVAILABLE),
        )

    async def create_workspace(self, *_args: Any, **_kwargs: Any) -> str:
        return self.workspace_id

    async def checkout_snapshot(self, sha_or_ref: str | None = None, **_kwargs: Any) -> str:
        self.code_sha_or_candidate_hash = str(sha_or_ref or "")
        return self.code_sha_or_candidate_hash

    async def prepare_environment(self, *_args: Any, **_kwargs: Any) -> str:
        return environment_fingerprint()

    async def run_command(
        self,
        cmd: Sequence[str] | str,
        cwd: str | None = None,
        timeout_s: float = 60.0,
        **_kwargs: Any,
    ) -> ExecutionResult:
        """Always UNAVAILABLE (never raises, never succeeds)."""
        return self._unavailable_result(cmd, cwd, time.monotonic())

    async def read_file(self, path: str) -> str:
        raise RuntimeError(f"{self.reason}: cannot read files without a workspace")

    async def apply_patch(self, patch_text: str) -> ExecutionResult:
        return self._unavailable_result(["git", "apply"], None, time.monotonic())

    async def collect_artifacts(self) -> list[str]:
        return []

    async def snapshot_workspace(self, *_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError(f"{self.reason}: no snapshot available")

    async def restore_workspace(self, snapshot_ref: str | None = None, *_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError(f"{self.reason}: no snapshot to restore")

    async def pause_workspace(self, *_args: Any, **_kwargs: Any) -> bool:
        return False

    async def destroy_workspace(self, *_args: Any, **_kwargs: Any) -> bool:
        return False


# ---------------------------------------------------------------------------
# Provider health check & operator smoke test (Section 9)
# ---------------------------------------------------------------------------

def _module_available(name: str) -> bool:
    if name in sys.modules:
        return sys.modules[name] is not None
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _codesandbox_sdk_installed(helper_path: str) -> bool:
    """True when @codesandbox/sdk is installed or a custom helper override is set."""
    if (os.environ.get("HELIOS_CODESANDBOX_HELPER") or "").strip():
        return bool(helper_path and Path(helper_path).is_file())
    here = Path(__file__).resolve()
    candidates = [
        here.parents[1] / "node_modules" / "@codesandbox" / "sdk",
        here.parents[2] / "node_modules" / "@codesandbox" / "sdk",
    ]
    return any(p.exists() for p in candidates)


def provider_health_check() -> dict[str, Any]:
    """Report honest availability & remaining operator actions for all providers.

    Inspects credentials, binaries, and installed SDKs without making network
    calls or fabricating healthy status when prerequisites are missing.
    Never includes secret values in its output.
    """
    providers: dict[str, dict[str, Any]] = {}

    # 1. local (process isolation, or bwrap when HELIOS_LOCAL_SANDBOX=bwrap)
    python_ok = bool(sys.executable and os.path.exists(sys.executable))
    temp_ok = os.path.isdir(tempfile.gettempdir())
    bwrap_bin = shutil.which("bwrap")
    bwrap_required = local_sandbox_mode() == "bwrap"
    bwrap_missing_when_required = bool(bwrap_required and not bwrap_bin)
    local_available = bool(python_ok and temp_ok and not bwrap_missing_when_required)
    local_actions: list[str] = []
    if not (python_ok and temp_ok):
        local_actions.append("Ensure Python runtime and a writable system temp directory are available.")
    if bwrap_missing_when_required:
        local_actions.append(
            "HELIOS_LOCAL_SANDBOX=bwrap requires the bubblewrap (bwrap) binary; install bwrap or unset HELIOS_LOCAL_SANDBOX."
        )
    elif local_available and not bwrap_required:
        local_actions.append(
            "Local backend provides workspace/argv process isolation only; set HELIOS_LOCAL_SANDBOX=bwrap on Linux or configure a cloud sandbox provider for OS-level isolation."
        )
    local_isolation = (
        "bwrap"
        if (bwrap_required and bwrap_bin)
        else ("unavailable" if bwrap_missing_when_required else "process")
    )
    providers["local"] = {
        "available": local_available,
        "configured": local_available,
        "status": "available" if local_available else "unavailable",
        "isolation": local_isolation,
        "details": {
            "python_available": python_ok,
            "temp_dir_available": temp_ok,
            "git_available": bool(shutil.which("git")),
            "bwrap_required": bwrap_required,
            "bwrap_binary_found": bool(bwrap_bin),
        },
        "operator_actions": local_actions,
    }

    # 2. local_bwrap (Linux bubblewrap OS isolation)
    is_linux = platform.system().lower() == "linux"
    bwrap_enabled = bwrap_required
    bwrap_available = bool(is_linux and bwrap_bin)
    bwrap_actions: list[str] = []
    if not is_linux:
        bwrap_actions.append("bubblewrap (bwrap) requires Linux; use a cloud sandbox provider on non-Linux hosts.")
    elif not bwrap_bin:
        bwrap_actions.append("Install bubblewrap (bwrap) and set HELIOS_LOCAL_SANDBOX=bwrap.")
    elif not bwrap_enabled:
        bwrap_actions.append("Set HELIOS_LOCAL_SANDBOX=bwrap to enforce bubblewrap namespace isolation.")
    providers["local_bwrap"] = {
        "available": bwrap_available,
        "configured": bool(bwrap_available and bwrap_enabled),
        "status": "available" if bwrap_available else "unavailable",
        "isolation": "bwrap" if bwrap_available else "unavailable",
        "details": {
            "is_linux": is_linux,
            "bwrap_binary_found": bool(bwrap_bin),
            "enabled_via_env": bwrap_enabled,
        },
        "operator_actions": bwrap_actions,
    }

    # 3. vercel_sandbox
    vercel_token_present = bool(
        (os.environ.get("VERCEL_TOKEN") or os.environ.get("VERCEL_API_TOKEN") or "").strip()
    )
    httpx_installed = _module_available("httpx")
    vercel_available = bool(vercel_token_present and httpx_installed)
    vercel_actions: list[str] = []
    if not vercel_token_present:
        vercel_actions.append(
            "Set VERCEL_TOKEN (or VERCEL_API_TOKEN) and optionally VERCEL_TEAM_ID / VERCEL_PROJECT_ID."
        )
    if not httpx_installed:
        vercel_actions.append("Install httpx (pip install httpx).")
    providers["vercel_sandbox"] = {
        "available": vercel_available,
        "configured": vercel_token_present,
        "status": "available" if vercel_available else "unavailable",
        "isolation": "cloud_vm",
        "details": {
            "token_present": vercel_token_present,
            "team_id_set": bool((os.environ.get("VERCEL_TEAM_ID") or "").strip()),
            "project_id_set": bool((os.environ.get("VERCEL_PROJECT_ID") or "").strip()),
            "httpx_installed": httpx_installed,
        },
        "operator_actions": vercel_actions,
    }

    # 4. upstash_box
    box_key_present = bool((os.environ.get("UPSTASH_BOX_API_KEY") or "").strip())
    box_sdk_installed = _module_available("upstash_box")
    box_available = bool(box_key_present and box_sdk_installed)
    box_actions: list[str] = []
    if not box_key_present:
        box_actions.append("Set UPSTASH_BOX_API_KEY.")
    if not box_sdk_installed:
        box_actions.append("Install the upstash-box Python SDK (pip install upstash-box).")
    providers["upstash_box"] = {
        "available": box_available,
        "configured": box_key_present,
        "status": "available" if box_available else "unavailable",
        "isolation": "cloud_vm",
        "details": {
            "api_key_present": box_key_present,
            "sdk_installed": box_sdk_installed,
        },
        "operator_actions": box_actions,
    }

    # 5. codesandbox
    csb_token_present = bool(
        (
            os.environ.get("CODESANDBOX_API_TOKEN")
            or os.environ.get("CODESANDBOX_TOKEN")
            or os.environ.get("CSB_API_KEY")
            or ""
        ).strip()
    )
    node_bin = (os.environ.get("HELIOS_NODE_BIN") or "").strip() or (shutil.which("node") or "")
    helper_override = (os.environ.get("HELIOS_CODESANDBOX_HELPER") or "").strip()
    helper_path = helper_override or str(Path(__file__).resolve().parent / "codesandbox_exec.mjs")
    helper_present = bool(helper_path and Path(helper_path).is_file())
    csb_sdk_present = _codesandbox_sdk_installed(helper_path)
    csb_exec_enabled = (os.environ.get("HELIOS_CODESANDBOX_EXEC") or "").strip() == "1"
    csb_available = bool(
        csb_token_present and node_bin and helper_present and csb_sdk_present and csb_exec_enabled
    )
    csb_actions: list[str] = []
    if not csb_token_present:
        csb_actions.append("Set CODESANDBOX_API_TOKEN (or CSB_API_KEY).")
    if not node_bin:
        csb_actions.append("Install Node.js (or set HELIOS_NODE_BIN).")
    if not helper_present:
        csb_actions.append("Ensure backend/sandboxes/codesandbox_exec.mjs exists (or set HELIOS_CODESANDBOX_HELPER).")
    if not csb_sdk_present:
        csb_actions.append("Install @codesandbox/sdk via npm ci in backend/.")
    if not csb_exec_enabled:
        csb_actions.append("Set HELIOS_CODESANDBOX_EXEC=1 to enable live CodeSandbox cloud execution.")
    providers["codesandbox"] = {
        "available": csb_available,
        "configured": csb_token_present,
        "status": "available" if csb_available else "unavailable",
        "isolation": "cloud_vm",
        "details": {
            "token_present": csb_token_present,
            "node_found": bool(node_bin),
            "helper_present": helper_present,
            "sdk_installed": csb_sdk_present,
            "exec_enabled": csb_exec_enabled,
        },
        "operator_actions": csb_actions,
    }

    # 6. github_actions
    gh_token_present = bool(
        (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    )
    gh_actions: list[str] = []
    if not gh_token_present:
        gh_actions.append(
            "Set GITHUB_TOKEN (or GH_TOKEN) with repo/actions permissions to inspect or dispatch GitHub Actions verification."
        )
    providers["github_actions"] = {
        "available": gh_token_present,
        "configured": gh_token_present,
        "status": "available" if gh_token_present else "unavailable",
        "isolation": "ci_runner",
        "details": {
            "token_present": gh_token_present,
            "running_in_actions": bool(os.environ.get("GITHUB_ACTIONS")),
        },
        "operator_actions": gh_actions,
    }

    available_providers = [name for name, info in providers.items() if info["available"]]
    cloud_available = [
        name for name in ("vercel_sandbox", "upstash_box", "codesandbox")
        if providers[name]["available"]
    ]
    all_actions: list[str] = []
    for name, info in providers.items():
        for action in info["operator_actions"]:
            entry = f"{name}: {action}"
            if entry not in all_actions:
                all_actions.append(entry)

    return {
        "checked_at": _utc_now_iso(),
        "providers": providers,
        "available_providers": available_providers,
        "cloud_providers_available": cloud_available,
        "operator_actions": all_actions,
    }


async def run_operator_smoke_test(
    provider: str = "auto",
    *,
    repo_path: str | None = None,
    command: list[str] | None = None,
    timeout_s: float = 30.0,
    commit_sha: str | None = None,
) -> dict[str, Any]:
    """Run an honest operator smoke test against a real execution provider.

    - ``"local"`` (or ``"auto"`` when no cloud sandbox credentials are
      configured): creates a fresh isolated workspace via
      ``LocalExecutionBackend``, optionally clones ``repo_path``, executes an
      allowlisted command, verifies exit code, stdout, artifact hashes,
      ``execution_gate_satisfied`` (when a commit SHA is materialised), and
      guarantees workspace teardown (``cleaned_up=True``).
    - Cloud providers (``vercel_sandbox``, ``upstash_box``, ``codesandbox``,
      ``github_actions``) without credentials/prerequisites return
      ``{"ok": False, "provider": ..., "status": "unavailable", "operator_action": ...}``
      cleanly instead of fabricating success.
    - ``"review_only"`` is always rejected as non-executable.
    """
    requested = str(provider or "auto").strip().lower()
    health = provider_health_check()
    providers_info = health["providers"]

    if requested == "review_only":
        return {
            "ok": False,
            "provider": "review_only",
            "status": "rejected",
            "operator_action": "review_only cannot run verification commands; select local or a configured cloud sandbox provider.",
            "cleaned_up": True,
            "execution_gate_satisfied": False,
        }

    _live_smoke_cloud_providers = ("codesandbox",)
    if requested == "auto":
        cloud_ready = [
            name
            for name in health["cloud_providers_available"]
            if name in _live_smoke_cloud_providers
        ]
        selected = cloud_ready[0] if cloud_ready else "local"
    else:
        selected = requested

    if selected not in providers_info:
        return {
            "ok": False,
            "provider": selected,
            "status": "unavailable",
            "operator_action": f"Unknown provider {selected!r}; choose from {', '.join(sorted(providers_info))}.",
            "cleaned_up": True,
            "execution_gate_satisfied": False,
        }

    if selected == "local" and not providers_info["local"]["available"]:
        info = providers_info["local"]
        action = "; ".join(info["operator_actions"]) or "Local execution backend is unavailable."
        return {
            "ok": False,
            "provider": "local",
            "status": "unavailable",
            "operator_action": action,
            "operator_actions": list(info["operator_actions"]),
            "cleaned_up": True,
            "execution_gate_satisfied": False,
        }

    if selected in ("vercel_sandbox", "upstash_box", "codesandbox", "github_actions", "local_bwrap"):
        info = providers_info[selected]
        if not info["available"] or (selected == "local_bwrap" and not info.get("configured")):
            action = "; ".join(info["operator_actions"]) or f"Configure {selected} credentials and runtime."
            return {
                "ok": False,
                "provider": selected,
                "status": "unavailable",
                "operator_action": action,
                "operator_actions": list(info["operator_actions"]),
                "cleaned_up": True,
                "execution_gate_satisfied": False,
            }
        if selected == "codesandbox":
            # Real CodeSandbox cloud smoke test via CodeSandboxCloudBackend.
            try:
                from .providers_codesandbox_cloud import CodeSandboxCloudBackend
            except ImportError:  # pragma: no cover
                from backend.sandboxes.providers_codesandbox_cloud import CodeSandboxCloudBackend  # type: ignore[no-redef]
            cmd = list(command) if command else ["echo", "helios-smoke-ok"]
            backend = CodeSandboxCloudBackend()
            cleaned_up = False
            cleanup_status = "unconfirmed"
            result: ExecutionResult | None = None
            stdout_text = ""
            ws_id = ""
            created_vm_id = ""
            create_failed_reason = ""
            csb_error_message = ""
            try:
                ws_id = await backend.create_workspace()
                created_vm_id = str(ws_id or backend.workspace_id or "")
                if not ws_id:
                    create_failed_reason = backend.unavailable_reason or "unavailable"
                else:
                    result = await backend.run_command(cmd, timeout_s=timeout_s)
                    if result.stdout_reference and Path(result.stdout_reference).is_file():
                        stdout_text = Path(result.stdout_reference).read_text(encoding="utf-8", errors="replace")
            except Exception as exc:  # noqa: BLE001 - report honestly after teardown
                csb_error_message = f"{type(exc).__name__}: {exc}"
            finally:
                had_vm = bool(created_vm_id or backend.workspace_id)
                destroyed = False
                if had_vm:
                    try:
                        destroyed = await backend.destroy_workspace()
                    except Exception:
                        destroyed = False
                if not had_vm:
                    cleaned_up = True
                    cleanup_status = "no_vm_created"
                elif destroyed or not backend.workspace_id:
                    cleaned_up = True
                    cleanup_status = "deleted"
                else:
                    cleaned_up = False
                    cleanup_status = "unconfirmed"
            if create_failed_reason:
                retained_id = str(backend.workspace_id or created_vm_id or "")
                action = f"CodeSandbox workspace creation failed ({create_failed_reason})."
                if not cleaned_up and retained_id:
                    action += f" Cleanup unconfirmed for VM {retained_id}; delete manually."
                payload_csb_unavail: dict[str, Any] = {
                    "ok": False,
                    "provider": "codesandbox",
                    "status": "unavailable",
                    "operator_action": action,
                    "cleaned_up": bool(cleaned_up),
                    "cleanup_status": cleanup_status,
                    "execution_gate_satisfied": False,
                }
                if retained_id:
                    payload_csb_unavail["workspace_id"] = retained_id
                return payload_csb_unavail
            if result is None or csb_error_message:
                if result is not None:
                    result.cleaned_up = bool(cleaned_up)
                err_payload: dict[str, Any] = {
                    "ok": False,
                    "provider": "codesandbox",
                    "status": "failed",
                    "workspace_id": (result.workspace_id if result is not None else created_vm_id),
                    "command": (list(result.command) if result is not None else cmd),
                    "exit_code": (result.exit_code if result is not None else None),
                    "stdout": stdout_text,
                    "artifact_hashes": (dict(result.artifact_hashes) if result is not None else {}),
                    "cleaned_up": bool(cleaned_up),
                    "cleanup_status": cleanup_status,
                    "execution_gate_satisfied": False,
                    "error": csb_error_message,
                    "operator_action": csb_error_message or "CodeSandbox smoke test did not produce an execution result.",
                }
                if result is not None:
                    err_payload["result"] = result.to_dict()
                return err_payload
            result.cleaned_up = bool(cleaned_up)
            gate_ok = execution_gate_satisfied(result, expected_sha=commit_sha)
            ok = result.execution_status is ExecutionStatus.SUCCEEDED and result.exit_code == 0 and bool(cleaned_up)
            if ok:
                csb_status = "passed"
                csb_action = ""
            elif result.execution_status is not ExecutionStatus.SUCCEEDED or result.exit_code != 0:
                csb_status = (
                    result.execution_status.value
                    if result.execution_status is not ExecutionStatus.SUCCEEDED
                    else "failed"
                )
                csb_action = "Inspect CodeSandbox smoke test output."
            elif not cleaned_up:
                csb_status = "cleanup_failed"
                csb_action = "CodeSandbox smoke command succeeded, but VM cleanup was not confirmed."
            else:
                csb_status = "failed"
                csb_action = "Inspect CodeSandbox smoke test output."
            return {
                "ok": ok,
                "provider": "codesandbox",
                "status": csb_status,
                "workspace_id": result.workspace_id,
                "command": list(result.command),
                "exit_code": result.exit_code,
                "stdout": stdout_text,
                "artifact_hashes": dict(result.artifact_hashes),
                "cleaned_up": bool(cleaned_up),
                "cleanup_status": cleanup_status,
                "execution_gate_satisfied": gate_ok,
                "result": result.to_dict(),
                "operator_action": csb_action,
            }
        if selected != "local_bwrap":
            return {
                "ok": False,
                "provider": selected,
                "status": "unavailable",
                "operator_action": (
                    f"{selected} credentials detected, but no live smoke endpoint was probed; "
                    "run an explicit PR verification job against a target repository."
                ),
                "cleaned_up": True,
                "execution_gate_satisfied": False,
            }

    # Local execution smoke test (process or bwrap when enabled)
    cmd = list(command) if command else ["python", "-c", "print('helios-smoke-ok')"]
    backend = LocalExecutionBackend()
    workspace_id = ""
    materialised_sha = ""
    result = None
    stdout_text = ""
    stderr_text = ""
    cleaned_up = False
    error_message = ""
    error_status = "failed"

    try:
        workspace_id = await backend.create_workspace()
        await backend.prepare_environment()
        if repo_path:
            materialised_sha = await backend.checkout_snapshot(
                sha_or_ref=commit_sha, source=str(repo_path)
            )
        elif commit_sha:
            # Marker-only checkout without a local repo source does not materialise code.
            await backend.checkout_snapshot(commit_sha)
        result = await backend.run_command(cmd, timeout_s=timeout_s)
        if result.stdout_reference and Path(result.stdout_reference).is_file():
            stdout_text = Path(result.stdout_reference).read_text(encoding="utf-8", errors="replace")
        if result.stderr_reference and Path(result.stderr_reference).is_file():
            stderr_text = Path(result.stderr_reference).read_text(encoding="utf-8", errors="replace")
    except DisallowedCommandError as exc:
        error_message = str(exc)
        error_status = "rejected"
    except Exception as exc:  # noqa: BLE001 - report honestly after teardown
        error_message = f"{type(exc).__name__}: {exc}"
        error_status = "failed"
    finally:
        try:
            cleaned_up = await backend.destroy_workspace()
        except Exception:  # pragma: no cover - defensive
            cleaned_up = bool(backend.cleaned_up)

    if result is None or error_message:
        if result is not None:
            result.cleaned_up = bool(cleaned_up)
        err_payload: dict[str, Any] = {
            "ok": False,
            "smoke_verified": False,
            "provider": selected,
            "status": error_status,
            "workspace_id": workspace_id,
            "commit_sha": materialised_sha,
            "command": list(result.command) if result is not None else cmd,
            "exit_code": result.exit_code if result is not None else None,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "artifact_hashes": dict(result.artifact_hashes) if result is not None else {},
            "cleaned_up": bool(cleaned_up),
            "execution_gate_satisfied": False,
            "error": error_message,
            "operator_action": error_message or "Inspect local smoke test failure.",
        }
        if result is not None:
            err_payload["started_at"] = result.started_at
            err_payload["completed_at"] = result.completed_at
            err_payload["duration_s"] = result.duration_s
            err_payload["result"] = result.to_dict()
        return err_payload

    result.cleaned_up = bool(cleaned_up)
    expected = commit_sha or (materialised_sha if materialised_sha else None)
    gate_ok = execution_gate_satisfied(result, expected_sha=expected)
    has_artifact_hash = bool(result.artifact_hashes.get("stdout"))
    base_ok = (
        result.execution_status is ExecutionStatus.SUCCEEDED
        and result.exit_code == 0
        and has_artifact_hash
        and bool(cleaned_up)
    )
    smoke_verified = base_ok
    ok = (base_ok and gate_ok) if repo_path else base_ok
    gate_note = (
        "synthetic smoke probe without checked-out repository commit cannot satisfy commit-bound merge gate"
        if (commit_sha and not repo_path and not gate_ok)
        else ""
    )

    if ok:
        top_status = "passed"
        operator_action = ""
    elif result.execution_status is not ExecutionStatus.SUCCEEDED or result.exit_code != 0:
        top_status = (
            result.outcome
            if (result.outcome and result.outcome != "passed")
            else (
                result.execution_status.value
                if result.execution_status is not ExecutionStatus.SUCCEEDED
                else "failed"
            )
        )
        operator_action = "Inspect local sandbox smoke test output and exit code."
    elif not cleaned_up:
        top_status = "cleanup_failed"
        operator_action = "Local smoke command succeeded, but workspace cleanup failed."
    elif not has_artifact_hash:
        top_status = "artifact_missing"
        operator_action = "Local smoke command succeeded, but stdout artifact hash is missing."
    elif repo_path and not gate_ok:
        top_status = "gate_failed"
        operator_action = "Local smoke command succeeded, but commit-bound execution gate was not satisfied."
    else:
        top_status = "failed"
        operator_action = "Inspect local sandbox smoke test output and exit code."

    payload: dict[str, Any] = {
        "ok": ok,
        "smoke_verified": smoke_verified,
        "provider": selected,
        "status": top_status,
        "workspace_id": workspace_id,
        "commit_sha": materialised_sha,
        "command": list(result.command),
        "exit_code": result.exit_code,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "artifact_hashes": dict(result.artifact_hashes),
        "started_at": result.started_at,
        "completed_at": result.completed_at,
        "duration_s": result.duration_s,
        "cleaned_up": bool(cleaned_up),
        "execution_gate_satisfied": gate_ok,
        "result": result.to_dict(),
        "operator_action": operator_action,
    }
    if gate_note:
        payload["gate_note"] = gate_note
    return payload
