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
import hashlib
import json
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
        # Tolerated aliases (callers historically use `status` / `cwd` / `sha`).
        status: ExecutionStatus | str | None = None,
        cwd: str | None = None,
        sha: str | None = None,
    ) -> None:
        self.provider = str(provider or "")
        self.workspace_id = str(workspace_id or "")
        self.code_sha_or_candidate_hash = str(
            code_sha_or_candidate_hash or sha or ""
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


def execution_gate_satisfied(result: Any) -> bool:
    """True only for a *real* successful execution.

    False for ``provider == "review_only"``, for ``UNAVAILABLE`` / ``TIMED_OUT``
    (and any other non-SUCCEEDED status), and for any non-zero/missing exit
    code (a ``bool`` exit code never passes). Evidence must also bind to a
    materialised revision: a missing/empty ``code_sha_or_candidate_hash``
    never passes. Accepts an ``ExecutionResult``, a plain dict, or any object
    with the same attributes.
    """
    if result is None:
        return False
    provider = str(_result_field(result, "provider", "") or "")
    if provider == "review_only":
        return False
    status = _result_field(result, "execution_status")
    if status is None:
        status = _result_field(result, "status")
    if status is None or _coerce_execution_status(status) is not ExecutionStatus.SUCCEEDED:
        return False
    exit_code = _result_field(result, "exit_code")
    if type(exit_code) is not int or exit_code != 0:  # rejects bool (False == 0)
        return False
    sha = _result_field(result, "code_sha_or_candidate_hash")
    if sha is None:
        sha = _result_field(result, "sha")
    if not str(sha or "").strip():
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


def _exe_basename(token: str) -> str:
    name = re.split(r"[/\\]", str(token).strip())[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _validate_argv(argv: list[str]) -> list[str]:
    if not argv or any(not isinstance(tok, str) or tok == "" for tok in argv):
        raise DisallowedCommandError("command must be a non-empty argv list of non-empty strings")
    exe = _exe_basename(argv[0])
    if exe in _DENY_EXECUTABLES:
        raise DisallowedCommandError(f"executable {exe!r} is denied by the local execution policy")
    if exe not in ALLOWED_EXECUTABLES:
        raise DisallowedCommandError(f"executable {exe!r} is not on the local allowlist")
    is_python_code = exe in ("python", "python3", "py") and len(argv) >= 3 and argv[1] == "-c"
    if exe == "git" and "-c" in argv[1:3]:
        # `git -c core.sshCommand=...` / `pager=...` is arbitrary code exec.
        raise DisallowedCommandError("`git -c` config overrides are rejected by the local execution policy")
    if is_python_code and re.search(
        r"environ|getenv|\.env\b|credential|secret|password|passwd|\btoken\b|open\s*\(|__import__",
        argv[2],
        re.IGNORECASE,
    ):
        # `python -c` is arbitrary code by construction; at minimum it must
        # not be usable to reach credentials/env/files outside the workspace
        # snippets it was handed. (Child env is also scrubbed in _exec_argv;
        # untrusted code still belongs in the cloud backend, not local.)
        raise DisallowedCommandError(
            "python -c snippets touching env/credentials/files are rejected; "
            "run a workspace script file instead"
        )
    for idx, tok in enumerate(argv):
        if "$(" in tok or "`" in tok:
            raise DisallowedCommandError("command substitution ($(...) / backticks) is rejected")
        if tok in _CHAIN_TOKENS:
            raise DisallowedCommandError(f"shell chaining/redirection token {tok!r} is rejected; pass one argv command")
        if not is_python_code and idx > 0 and any(ch in tok for ch in ";|&<>"):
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
        self._run_counter = 0

    # -- identity / paths ------------------------------------------------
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
    ) -> ExecutionResult:
        artifacts = list(self._artifacts)
        for ref in (stdout_ref, stderr_ref, *(extra_artifacts or [])):
            if ref and ref not in artifacts:
                artifacts.append(ref)
        usage = dict(resource_usage or {})
        usage.setdefault("duration_s", round(duration_s, 6))
        if self._snapshot_ref:
            usage.setdefault("snapshot_ref", self._snapshot_ref)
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
        )

    def _private_home(self) -> Path | None:
        """Per-workspace HOME as a *sibling* of the workspace (never inside it,
        so `git clone` into an empty workspace still works); removed on destroy."""
        if self._workspace_path is None:
            return None
        home = self._workspace_path.parent / f"{self._workspace_path.name}-home"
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
            posix_kwargs["preexec_fn"] = _posix_limits(timeout_s)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=child_env,
            stdout=asyncio.subprocess.PIPE if capture_bytes else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE if capture_bytes else asyncio.subprocess.DEVNULL,
            **posix_kwargs,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=max(0.001, float(timeout_s)))
            return proc.returncode, out or b"", err or b"", time.monotonic() - started, False
        except asyncio.CancelledError:
            try:
                _kill_tree(proc)
            except ProcessLookupError:  # pragma: no cover - already dead
                pass  # nosec B110 - process already gone, nothing to clean
            try:
                await asyncio.wait_for(asyncio.shield(proc.communicate()), timeout=5.0)
            except Exception:  # pragma: no cover - stuck child / second cancel
                pass  # nosec B110 - cancellation outcome already decided; reap is best-effort
            raise
        except asyncio.TimeoutError:
            try:
                _kill_tree(proc)
            except ProcessLookupError:  # pragma: no cover - already dead
                pass  # nosec B110 - process already gone, nothing to clean
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            except Exception:  # pragma: no cover - stuck child
                out, err = b"", b""
            return None, out or b"", err or b"", time.monotonic() - started, True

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

        try:
            exit_code, out, err, duration, timed_out = await self._exec_argv(
                exec_argv, cwd=workdir, timeout_s=timeout_s
            )
        except FileNotFoundError:
            # Executable vanished between allowlist check and exec: honest failure.
            duration = 0.0
            exit_code, out, err, timed_out = None, b"", b"", False
            status = ExecutionStatus.UNAVAILABLE
            stdout_path.write_bytes(out)
            stderr_path.write_bytes(err)
            refs = [str(stdout_path), str(stderr_path)]
            self._artifacts.extend(r for r in refs if r not in self._artifacts)
            return self._result(
                command=argv, working_directory=str(workdir), exit_code=exit_code,
                status=status, duration_s=duration, stdout_ref=str(stdout_path),
                stderr_ref=str(stderr_path),
            )

        stdout_path.write_bytes(out)
        stderr_path.write_bytes(err)
        refs = [str(stdout_path), str(stderr_path)]
        self._artifacts.extend(r for r in refs if r not in self._artifacts)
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
            resource_usage={
                "isolation": "bwrap" if local_sandbox_mode() == "bwrap" else "process",
                "stdout_sha256": hashlib.sha256(out).hexdigest(),
                "stderr_sha256": hashlib.sha256(err).hexdigest(),
                "stdout_bytes": len(out),
                "stderr_bytes": len(err),
                "timed_out": timed_out,
            },
        )

    async def read_file(self, path: str) -> str:
        """Read a workspace file as text; traversal outside the workspace raises."""
        resolved = self._resolve_inside(path, must_exist_file=True)
        return resolved.read_text(encoding="utf-8", errors="replace")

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
        """Remove the workspace (and any local snapshot copy). Idempotent."""
        removed = False
        if self._workspace_path is not None:
            await asyncio.to_thread(self._rmtree_writable, self._workspace_path)
            removed = not self._workspace_path.exists()
            home = self._workspace_path.parent / f"{self._workspace_path.name}-home"
            if home.exists():
                await asyncio.to_thread(self._rmtree_writable, home)
            if self._snapshot_path is not None:
                await asyncio.to_thread(self._rmtree_writable, self._snapshot_path)
        self._workspace_path = None
        self._workspace_id = ""
        self._artifacts = []
        self._snapshot_path = None
        self._snapshot_ref = ""
        self._checkout_root = None
        self._requested_ref = ""
        return removed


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
