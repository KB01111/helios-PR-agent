"""Real CodeSandbox cloud execution backend (ExecutionBackend protocol).

Spawns the Node helper ``codesandbox_exec.mjs`` (``@codesandbox/sdk``) as a
subprocess and speaks newline-delimited JSON to it. The API token is passed
to the helper only via the ``CSB_API_KEY`` environment variable — never in
argv, logs, or results.

Honesty contract (mirrors ``execution.py``):
- Missing token / node / helper -> ``create_workspace()`` returns ``""``,
  records ``_unavailable_reason``, and ``run_command`` returns ``UNAVAILABLE``.
- Helper-reported errors (e.g. a frozen workspace failing VM start) are
  surfaced as ``UNAVAILABLE``/``FAILED`` results — never as fake success.
- Exit codes come from the helper's exit-marker parse; a missing marker or
  a helper error reply is ``FAILED`` with ``exit_code=None``.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import os
import re
import shlex
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

try:  # package layout (backend.sandboxes.* / sandboxes.*)
    from .execution import (
        ExecutionCapabilities,
        ExecutionResult,
        ExecutionStatus,
        PathTraversalError,
        environment_fingerprint,
    )
    from .providers_codesandbox import codesandbox_token
    from .safety import safe_git_ref, safe_repo
except ImportError:  # pragma: no cover - direct module load from repo root
    from backend.sandboxes.execution import (  # type: ignore[no-redef]
        ExecutionCapabilities,
        ExecutionResult,
        ExecutionStatus,
        PathTraversalError,
        environment_fingerprint,
    )
    from backend.sandboxes.providers_codesandbox import codesandbox_token  # type: ignore[no-redef]
    from backend.sandboxes.safety import safe_git_ref, safe_repo  # type: ignore[no-redef]

log = logging.getLogger(__name__)

__all__ = ["CodeSandboxCloudBackend", "is_configured"]


def _default_helper_path() -> str:
    override = (os.environ.get("HELIOS_CODESANDBOX_HELPER") or "").strip()
    if override:
        return override
    return str(Path(__file__).resolve().parent / "codesandbox_exec.mjs")


def _resolve_node_bin() -> str:
    override = (os.environ.get("HELIOS_NODE_BIN") or "").strip()
    if override:
        return override
    return shutil.which("node") or ""


def _availability_reason(token: str, node_bin: str, helper_path: str) -> str:
    """Return "" when runnable, else a short reason class (never a value)."""
    if not token:
        return "missing_token"
    if not node_bin:
        return "node_not_found"
    if not helper_path or not Path(helper_path).is_file():
        return "helper_missing"
    return ""


def is_configured() -> bool:
    """True when token + node + helper are all present (spawns nothing)."""
    return not _availability_reason(codesandbox_token(), _resolve_node_bin(), _default_helper_path())


class _HelperTimeout(Exception):
    """Internal: helper did not reply within the allotted timeout."""


class _HelperLimitExceeded(RuntimeError):
    """Internal: helper reply exceeded the stream limit (helper terminated)."""


_HELPER_STREAM_LIMIT = 16 * 1024 * 1024


class CodeSandboxCloudBackend:
    """ExecutionBackend backed by a real CodeSandbox VM via the SDK helper."""

    provider = "codesandbox"
    capabilities = ExecutionCapabilities(
        supports_persistent_workspace=True,
        supports_network=True,
        supports_gpu=False,
        supports_snapshot=True,
        supports_pause=True,
        supports_artifacts=True,
    )

    def __init__(
        self,
        *,
        repo: str | None = None,
        token: str | None = None,
        helper_path: str | None = None,
        node_bin: str | None = None,
        title: str | None = None,
        tags: Any = None,
        git_access_token: str | None = None,
        create_timeout_s: float = 120.0,
        run_timeout_s: float = 120.0,
        checkout_timeout_s: float | None = None,
    ) -> None:
        self.provider = "codesandbox"
        self._repo = str(repo or "")
        self._token_override = str(token or "")
        self._helper_path_override = str(helper_path or "")
        self._node_bin_override = str(node_bin or "")
        self._title = title
        self._tags = tags
        self._git_access_token = str(git_access_token or "")
        self.create_timeout_s = float(create_timeout_s)
        self.run_timeout_s = float(run_timeout_s)
        self.checkout_timeout_s = float(checkout_timeout_s if checkout_timeout_s is not None else run_timeout_s)

        self._unavailable_reason = ""
        self._workspace_id = ""
        self._remote_workspace_path = ""
        self._code_sha_or_candidate_hash = ""
        self._connected = False
        self._paused = False
        self._artifacts: list[str] = []
        self._snapshot_ref = ""
        self._local_dir: Path | None = None
        self._run_counter = 0
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task | None = None
        self._lock: asyncio.Lock | None = None

    # -- identity / config -------------------------------------------------
    @property
    def provider_name(self) -> str:
        return self.provider

    @property
    def workspace_id(self) -> str:
        return self._workspace_id

    @property
    def workspace_path(self) -> str | None:
        return self._remote_workspace_path or None

    @property
    def code_sha_or_candidate_hash(self) -> str:
        return self._code_sha_or_candidate_hash

    @property
    def unavailable_reason(self) -> str:
        return self._unavailable_reason

    def environment_fingerprint(self, env: Mapping[str, str] | None = None) -> str:
        return environment_fingerprint(env)

    def supports(self, capability: Any) -> bool:
        return self.capabilities.supports(capability)

    def is_configured(self) -> bool:
        return not self._availability_reason()

    def _token(self) -> str:
        return self._token_override.strip() if self._token_override else codesandbox_token()

    def _helper_path(self) -> str:
        return self._helper_path_override.strip() or _default_helper_path()

    def _node_bin(self) -> str:
        return self._node_bin_override.strip() or _resolve_node_bin()

    def _availability_reason(self) -> str:
        return _availability_reason(self._token(), self._node_bin(), self._helper_path())

    def _scrub(self, text: Any, limit: int | None = 500) -> str:
        out = str(text or "")
        for secret in (self._token(), self._git_access_token):
            if secret:
                out = out.replace(secret, "[redacted]")
        out = re.sub(r"Bearer\s+\S+", "Bearer [redacted]", out, flags=re.IGNORECASE)
        out = re.sub(r"x-access-token:[^@\s]+@", "x-access-token:[redacted]@", out, flags=re.IGNORECASE)
        return out[:limit] if limit is not None else out

    # -- helper subprocess ---------------------------------------------------
    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def _drain_stderr(self, stream: asyncio.StreamReader | None) -> None:
        if stream is None:
            return
        try:
            async for raw in stream:
                text = raw.decode("utf-8", "replace").strip()
                if text:
                    log.debug("codesandbox helper: %s", self._scrub(text))
        except Exception as exc:  # pragma: no cover - pipe torn down
            log.debug("codesandbox stderr drain ended: %s", exc)

    async def _spawn(self) -> asyncio.subprocess.Process:
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        reason = self._availability_reason()
        if reason:
            self._unavailable_reason = reason
            raise RuntimeError(f"codesandbox cloud unavailable: {reason}")
        # Minimal child env: the helper/SDK must never see backend secrets
        # (GitHub/LLM tokens etc.) that happen to live in os.environ.
        _env_allow = ("PATH", "PATHEXT", "SystemRoot", "SYSTEMROOT", "TEMP", "TMP",
                      "TMPDIR", "HOME", "USERPROFILE", "COMSPEC", "LANG", "LC_ALL")
        env = {k: os.environ[k] for k in _env_allow if k in os.environ}
        # Explicit operator opt-in: vars prefixed HELIOS_CODESANDBOX_ENV_ are
        # forwarded to the helper (e.g. HELIOS_CODESANDBOX_ENV_NODE_EXTRA_CA_CERTS,
        # proxy settings for the SDK). Nothing else leaks through.
        # General rule: HELIOS_CODESANDBOX_ENV_NODE_* maps to NODE_* in the
        # child (e.g. ..._NODE_EXTRA_CA_CERTS -> NODE_EXTRA_CA_CERTS, which
        # Node itself reads); any other prefixed var is forwarded as-is.
        for _k, _v in os.environ.items():
            if not _k.startswith("HELIOS_CODESANDBOX_ENV_"):
                continue
            _stripped = _k[len("HELIOS_CODESANDBOX_ENV_"):]
            if _stripped.startswith("NODE_"):
                env[_stripped] = _v
            else:
                env[_k] = _v
        env["CSB_API_KEY"] = self._token()
        self._proc = await asyncio.create_subprocess_exec(
            self._node_bin(),
            self._helper_path(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            limit=_HELPER_STREAM_LIMIT,
        )
        self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc.stderr))
        return self._proc

    async def _terminate_helper(self) -> None:
        proc = self._proc
        self._proc = None
        self._connected = False
        if proc is None:
            return
        try:
            if proc.returncode is None:
                if proc.stdin is not None:
                    try:
                        proc.stdin.close()
                    except Exception as exc:
                        log.debug("codesandbox helper stdin close failed: %s", exc)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except ProcessLookupError:  # pragma: no cover - already dead
                        pass  # nosec B110 - process already gone, nothing to clean
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except Exception as exc:  # pragma: no cover
                        log.debug("codesandbox helper wait after kill failed: %s", exc)
        finally:
            if self._stderr_task is not None:
                self._stderr_task.cancel()
                self._stderr_task = None

    async def _call(self, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        """One JSON-lines RPC. Raises _HelperTimeout / RuntimeError honestly."""
        async with self._get_lock():
            try:
                proc = await self._spawn()
                if proc.stdin is None or proc.stdout is None:
                    raise RuntimeError("codesandbox helper pipes unavailable")
                proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
                await proc.stdin.drain()
                try:
                    line = await asyncio.wait_for(
                        proc.stdout.readline(), timeout=max(0.001, float(timeout_s))
                    )
                except asyncio.TimeoutError as exc:
                    # Reply stream is now desynchronised; kill the helper. The
                    # workspace id is kept so a later call can resume it.
                    self._connected = False
                    await self._terminate_helper()
                    raise _HelperTimeout("codesandbox helper timed out") from exc
                except asyncio.LimitOverrunError as exc:
                    # Reply exceeded the stream limit; the stream is desynced,
                    # so terminate the helper. Callers map this to FAILED
                    # (run_command) / "" (create_workspace), never success.
                    self._connected = False
                    await self._terminate_helper()
                    raise _HelperLimitExceeded(
                        "codesandbox helper reply exceeded stream limit"
                    ) from exc
            except asyncio.CancelledError:
                # A stale reply must never be read by the next call: kill the
                # helper and clear proc, then propagate the cancellation.
                self._connected = False
                try:
                    await self._terminate_helper()
                except asyncio.CancelledError:
                    self._proc = None
                raise
            if not line:
                self._connected = False
                self._proc = None
                raise RuntimeError("codesandbox helper exited unexpectedly")
            try:
                parsed = json.loads(line.decode("utf-8", "replace"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise RuntimeError("codesandbox helper sent an invalid response") from exc
            if not isinstance(parsed, dict):
                raise RuntimeError("codesandbox helper sent an invalid response")
            return parsed

    async def _ensure_connected(self) -> bool:
        if self._connected and self._proc is not None and self._proc.returncode is None:
            return True
        if not self._workspace_id:
            return False
        reason = self._availability_reason()
        if reason:
            self._unavailable_reason = reason
            return False
        try:
            reply = await self._call(
                {"action": "resume", "id": self._workspace_id}, timeout_s=self.create_timeout_s
            )
        except Exception as exc:  # noqa: BLE001 - honest unavailable surface
            self._unavailable_reason = self._scrub(f"{type(exc).__name__}: {exc}")
            return False
        if not reply.get("ok"):
            self._unavailable_reason = self._scrub(reply.get("error") or "resume_failed")
            return False
        if reply.get("id"):
            self._workspace_id = str(reply["id"])
        if reply.get("workspacePath"):
            self._remote_workspace_path = str(reply["workspacePath"])
        self._connected = True
        self._paused = False
        self._unavailable_reason = ""
        return True

    # -- artifacts / results ---------------------------------------------------
    def _ensure_local_dir(self) -> Path:
        if self._local_dir is None:
            self._local_dir = Path(tempfile.mkdtemp(prefix="pr-agent-codesandbox-"))
        self._local_dir.mkdir(parents=True, exist_ok=True)
        return self._local_dir

    def _write_artifacts(self, output: str, stderr_text: str = "") -> tuple[str, str]:
        run_dir = self._ensure_local_dir() / f"run-{self._run_counter:04d}-{uuid.uuid4().hex[:8]}"
        run_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = run_dir / "stdout.txt"
        stderr_path = run_dir / "stderr.txt"
        stdout_path.write_text(self._scrub(output, limit=None) if output else "", encoding="utf-8")
        stderr_path.write_text(
            self._scrub(stderr_text, limit=None) if stderr_text else "", encoding="utf-8"
        )
        for ref in (str(stdout_path), str(stderr_path)):
            if ref not in self._artifacts:
                self._artifacts.append(ref)
        return str(stdout_path), str(stderr_path)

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
        resource_usage: dict[str, Any] | None = None,
    ) -> ExecutionResult:
        artifacts = list(self._artifacts)
        for ref in (stdout_ref, stderr_ref):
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

    def _unavailable_result(
        self,
        command: list[str],
        cwd: str | None,
        started: float,
        reason: str,
    ) -> ExecutionResult:
        return self._result(
            command=list(command),
            working_directory=str(cwd or self._remote_workspace_path or ""),
            exit_code=None,
            status=ExecutionStatus.UNAVAILABLE,
            duration_s=time.monotonic() - started,
            resource_usage={"reason": self._scrub(reason)},
        )

    def _map_reply(
        self,
        reply: dict[str, Any],
        *,
        command: list[str],
        cwd: str | None,
        started: float,
    ) -> ExecutionResult:
        """Map a helper run/apply reply to an ExecutionResult (honestly)."""
        duration = time.monotonic() - started
        raw_output = reply.get("output")
        output = str(raw_output) if raw_output is not None else ""
        if not reply.get("ok"):
            error = self._scrub(reply.get("error") or "helper_error")
            if not output:
                output = error
            self._run_counter += 1
            stdout_ref, stderr_ref = self._write_artifacts(output)
            exit_raw = reply.get("exit_code")
            exit_code = int(exit_raw) if (isinstance(exit_raw, int) and not isinstance(exit_raw, bool)) else None
            return self._result(
                command=command,
                working_directory=str(cwd or self._remote_workspace_path or ""),
                exit_code=exit_code,
                status=ExecutionStatus.FAILED,
                duration_s=duration,
                stdout_ref=stdout_ref,
                stderr_ref=stderr_ref,
                resource_usage={
                    "error": error,
                    "stdout_sha256": hashlib.sha256(output.encode("utf-8")).hexdigest(),
                    "stdout_bytes": len(output.encode("utf-8")),
                },
            )
        exit_raw = reply.get("exit_code")
        if isinstance(exit_raw, bool) or not isinstance(exit_raw, int):
            self._run_counter += 1
            stdout_ref, stderr_ref = self._write_artifacts(output)
            return self._result(
                command=command,
                working_directory=str(cwd or self._remote_workspace_path or ""),
                exit_code=None,
                status=ExecutionStatus.FAILED,
                duration_s=duration,
                stdout_ref=stdout_ref,
                stderr_ref=stderr_ref,
                resource_usage={"error": "exit_code_missing"},
            )
        self._run_counter += 1
        stdout_ref, stderr_ref = self._write_artifacts(output)
        status = ExecutionStatus.SUCCEEDED if exit_raw == 0 else ExecutionStatus.FAILED
        encoded = output.encode("utf-8")
        return self._result(
            command=command,
            working_directory=str(cwd or self._remote_workspace_path or ""),
            exit_code=exit_raw,
            status=status,
            duration_s=duration,
            stdout_ref=stdout_ref,
            stderr_ref=stderr_ref,
            resource_usage={
                "stdout_sha256": hashlib.sha256(encoded).hexdigest(),
                "stderr_sha256": hashlib.sha256(b"").hexdigest(),
                "stdout_bytes": len(encoded),
                "stderr_bytes": 0,
            },
        )

    # -- lifecycle ---------------------------------------------------------
    async def create_workspace(
        self,
        *_args: Any,
        repo: str | None = None,
        title: str | None = None,
        tags: Any = None,
        git_access_token: str | None = None,
        **_kwargs: Any,
    ) -> str:
        """Provision a CodeSandbox VM; return its id, or "" when unavailable."""
        if repo:
            self._repo = str(repo)
        if self._workspace_id and (self._connected or self._paused):
            return self._workspace_id
        reason = self._availability_reason()
        if reason:
            self._unavailable_reason = reason
            return ""
        payload: dict[str, Any] = {"action": "create"}
        chosen_title = title if title is not None else self._title
        if chosen_title:
            payload["title"] = str(chosen_title)
        chosen_tags = tags if tags is not None else self._tags
        if chosen_tags:
            payload["tags"] = chosen_tags
        chosen_token = git_access_token if git_access_token is not None else (self._git_access_token or None)
        if chosen_token:
            payload["gitAccessToken"] = str(chosen_token)
        try:
            reply = await self._call(payload, timeout_s=self.create_timeout_s)
        except _HelperTimeout:
            self._unavailable_reason = "create_timeout"
            return ""
        except Exception as exc:  # noqa: BLE001 - recorded as unavailable, never raised as success
            self._unavailable_reason = self._scrub(f"{type(exc).__name__}: {exc}")
            return ""
        if not reply.get("ok") or not reply.get("id"):
            # Connect may fail/time out after the sandbox exists; the helper
            # returns its id (e.g. on connect_timeout) so we can retain it
            # for destroy/retry instead of leaking an orphaned VM.
            if reply.get("id"):
                self._workspace_id = str(reply["id"])
                self._remote_workspace_path = str(
                    reply.get("workspacePath") or self._remote_workspace_path or ""
                )
                self._connected = False
                self._paused = False
            self._unavailable_reason = self._scrub(reply.get("error") or "create_failed")
            return ""
        self._workspace_id = str(reply["id"])
        self._remote_workspace_path = str(reply.get("workspacePath") or "")
        self._connected = True
        self._paused = False
        self._unavailable_reason = ""
        self._artifacts = []
        self._code_sha_or_candidate_hash = ""
        self._ensure_local_dir()
        return self._workspace_id

    async def checkout_snapshot(
        self,
        sha_or_ref: str | None = None,
        *,
        repo: str | None = None,
        dest: str | None = None,
        **_kwargs: Any,
    ) -> str:
        """Clone ``repo`` at ``sha_or_ref`` inside the VM; returns the ref.

        Raises ``UnsafeSandboxInput`` for unsafe repo/ref input and
        ``RuntimeError`` when the clone/checkout fails (mirrors Local).
        """
        # Validate before any RPC so bad input never reaches a shell.
        ref = safe_git_ref(sha_or_ref or "")
        repo_value = str(repo or self._repo or "")
        if not repo_value:
            raise RuntimeError("codesandbox cloud: no repo configured for checkout")
        safe = safe_repo(repo_value)
        if not self._workspace_id:
            self._unavailable_reason = self._unavailable_reason or "no_workspace"
            raise RuntimeError("no workspace; call create_workspace() first")
        if not await self._ensure_connected():
            raise RuntimeError(
                f"codesandbox cloud workspace unavailable: {self._scrub(self._unavailable_reason)}"
            )
        url = f"https://github.com/{safe}.git"
        payload: dict[str, Any] = {"action": "checkout", "repo_url": url, "ref": ref}
        if dest:
            payload["dest"] = str(dest)
        try:
            reply = await self._call(payload, timeout_s=self.checkout_timeout_s)
        except _HelperTimeout as exc:
            raise RuntimeError("git clone/checkout timed out") from exc
        exit_raw = reply.get("exit_code")
        if not reply.get("ok") or isinstance(exit_raw, bool) or exit_raw != 0:
            detail = self._scrub(reply.get("error") or reply.get("output") or "checkout_failed")
            raise RuntimeError(f"git clone/checkout failed: {detail[:300]}")
        self._repo = safe
        self._code_sha_or_candidate_hash = ref
        return ref

    async def prepare_environment(self, *_args: Any, **_kwargs: Any) -> str:
        """No toolchain prep beyond ensuring the local artifact dir exists."""
        if self._workspace_id:
            self._ensure_local_dir()
        return environment_fingerprint()

    # -- execution ---------------------------------------------------------
    async def run_command(
        self,
        cmd: Sequence[str] | str,
        cwd: str | None = None,
        timeout_s: float = 60.0,
        **_kwargs: Any,
    ) -> ExecutionResult:
        """Run ``cmd`` in the VM (argv lists are shell-quoted for the VM shell)."""
        started = time.monotonic()
        if isinstance(cmd, str):
            command_list = [cmd]
            shell_command = cmd
        else:
            command_list = [str(part) for part in cmd]
            shell_command = shlex.join(command_list)
        if not command_list or not shell_command:
            return self._unavailable_result(command_list, cwd, started, "empty_command")
        if not self._workspace_id:
            reason = self._unavailable_reason or self._availability_reason() or "no_workspace"
            self._unavailable_reason = reason
            return self._unavailable_result(command_list, cwd, started, reason)
        if not await self._ensure_connected():
            return self._unavailable_result(
                command_list, cwd, started, self._unavailable_reason or "workspace_unavailable"
            )
        payload: dict[str, Any] = {"action": "run", "command": shell_command}
        if cwd:
            payload["cwd"] = str(cwd)
        try:
            clean_timeout = float(timeout_s)
            if not math.isfinite(clean_timeout) or clean_timeout <= 0.0:
                clean_timeout = self.run_timeout_s
        except (TypeError, ValueError):
            clean_timeout = self.run_timeout_s
        rpc_timeout = min(600.0, max(0.001, clean_timeout)) + 2.0
        try:
            reply = await self._call(payload, timeout_s=rpc_timeout)
        except _HelperTimeout:
            self._run_counter += 1
            stdout_ref, stderr_ref = self._write_artifacts("")
            return self._result(
                command=command_list,
                working_directory=str(cwd or self._remote_workspace_path or ""),
                exit_code=None,
                status=ExecutionStatus.TIMED_OUT,
                duration_s=time.monotonic() - started,
                stdout_ref=stdout_ref,
                stderr_ref=stderr_ref,
                resource_usage={"timed_out": True, "timeout_s": float(timeout_s)},
            )
        except Exception as exc:  # noqa: BLE001 - helper failure is FAILED, never success
            self._run_counter += 1
            error = self._scrub(f"{type(exc).__name__}: {exc}")
            stdout_ref, stderr_ref = self._write_artifacts(error)
            return self._result(
                command=command_list,
                working_directory=str(cwd or self._remote_workspace_path or ""),
                exit_code=None,
                status=ExecutionStatus.FAILED,
                duration_s=time.monotonic() - started,
                stdout_ref=stdout_ref,
                stderr_ref=stderr_ref,
                resource_usage={"error": error},
            )
        return self._map_reply(reply, command=command_list, cwd=cwd, started=started)

    async def read_file(self, path: str) -> str:
        """Read a workspace-relative file as text via base64 in the VM."""
        raw = str(path or "")
        parts = [p for p in raw.replace("\\", "/").split("/") if p not in ("", ".")]
        if (
            not raw
            or "\x00" in raw
            or raw.startswith(("/", "\\"))
            or re.match(r"^[A-Za-z]:", raw)
            or ".." in parts
        ):
            raise PathTraversalError(f"path {raw!r} escapes the workspace")
        if not self._workspace_id:
            reason = self._unavailable_reason or "no_workspace"
            raise RuntimeError(f"{reason}: cannot read files without a workspace")
        if not await self._ensure_connected():
            raise RuntimeError(
                f"{self._scrub(self._unavailable_reason or 'workspace_unavailable')}: cannot read files"
            )
        try:
            reply = await self._call(
                {"action": "read_file", "path": raw}, timeout_s=self.run_timeout_s
            )
        except _HelperTimeout as exc:
            raise RuntimeError("read_file timed out") from exc
        if not reply.get("ok"):
            detail = self._scrub(reply.get("error") or "read_file_failed")
            raise RuntimeError(f"read_file failed: {detail}")
        return str(reply.get("content") or "")

    async def apply_patch(self, patch_text: str, cwd: str | None = None, **_kwargs: Any) -> ExecutionResult:
        """Apply a unified diff in the VM via ``git apply -`` (base64 transport)."""
        started = time.monotonic()
        command_list = ["git", "apply", "-"]
        if not str(patch_text or "").strip():
            raise ValueError("patch_text must be non-empty")
        if not self._workspace_id:
            reason = self._unavailable_reason or self._availability_reason() or "no_workspace"
            self._unavailable_reason = reason
            return self._unavailable_result(command_list, cwd, started, reason)
        if not await self._ensure_connected():
            return self._unavailable_result(
                command_list, cwd, started, self._unavailable_reason or "workspace_unavailable"
            )
        payload: dict[str, Any] = {
            "action": "apply_patch",
            "patch_b64": base64.b64encode(str(patch_text).encode("utf-8")).decode("ascii"),
        }
        if cwd:
            payload["cwd"] = str(cwd)
        try:
            reply = await self._call(payload, timeout_s=self.run_timeout_s + 2.0)
        except _HelperTimeout:
            self._run_counter += 1
            stdout_ref, stderr_ref = self._write_artifacts("")
            return self._result(
                command=command_list,
                working_directory=str(cwd or self._remote_workspace_path or ""),
                exit_code=None,
                status=ExecutionStatus.TIMED_OUT,
                duration_s=time.monotonic() - started,
                stdout_ref=stdout_ref,
                stderr_ref=stderr_ref,
                resource_usage={"timed_out": True},
            )
        except Exception as exc:  # noqa: BLE001
            self._run_counter += 1
            error = self._scrub(f"{type(exc).__name__}: {exc}")
            stdout_ref, stderr_ref = self._write_artifacts(error)
            return self._result(
                command=command_list,
                working_directory=str(cwd or self._remote_workspace_path or ""),
                exit_code=None,
                status=ExecutionStatus.FAILED,
                duration_s=time.monotonic() - started,
                stdout_ref=stdout_ref,
                stderr_ref=stderr_ref,
                resource_usage={"error": error},
            )
        return self._map_reply(reply, command=command_list, cwd=cwd, started=started)

    async def collect_artifacts(self) -> list[str]:
        """Local artifact refs captured so far plus the remote workspace ref."""
        collected = list(self._artifacts)
        if self._workspace_id:
            remote_ref = (
                f"{self._remote_workspace_path}#{self._workspace_id}"
                if self._remote_workspace_path
                else self._workspace_id
            )
            if remote_ref not in collected:
                collected.append(remote_ref)
        return collected

    # -- snapshot / pause / destroy ---------------------------------------
    async def snapshot_workspace(self, *_args: Any, **_kwargs: Any) -> str:
        """Snapshot ref is the workspace id (resume reattaches to the VM)."""
        if not self._workspace_id:
            reason = self._unavailable_reason or "no_workspace"
            raise RuntimeError(f"{reason}: no snapshot available")
        self._snapshot_ref = self._workspace_id
        return self._workspace_id

    async def restore_workspace(self, snapshot_ref: str | None = None, *_args: Any, **_kwargs: Any) -> str:
        """Resume the VM for ``snapshot_ref`` (or the current workspace id)."""
        target = ""
        if snapshot_ref:
            text = str(snapshot_ref)
            target = text.split("#", 1)[1] if "#" in text else text
        target = target or self._snapshot_ref or self._workspace_id
        if not target:
            raise RuntimeError("codesandbox cloud: no snapshot to restore")
        if self._connected and target == self._workspace_id:
            self._snapshot_ref = target
            return target
        reason = self._availability_reason()
        if reason:
            self._unavailable_reason = reason
            raise RuntimeError(f"codesandbox cloud unavailable: {reason}: no snapshot to restore")
        try:
            reply = await self._call(
                {"action": "resume", "id": target}, timeout_s=self.create_timeout_s
            )
        except _HelperTimeout as exc:
            raise RuntimeError("codesandbox cloud resume timed out") from exc
        if not reply.get("ok"):
            detail = self._scrub(reply.get("error") or "resume_failed")
            raise RuntimeError(f"codesandbox cloud resume failed: {detail}")
        previous_id = self._workspace_id
        self._workspace_id = str(reply.get("id") or target)
        if self._workspace_id != previous_id:
            # A different workspace has no checkout attribution or artifacts
            # from the previous one until checkout is called again.
            self._code_sha_or_candidate_hash = ""
            self._artifacts = []
        if reply.get("workspacePath"):
            self._remote_workspace_path = str(reply["workspacePath"])
        self._connected = True
        self._paused = False
        self._snapshot_ref = self._workspace_id
        self._unavailable_reason = ""
        return self._workspace_id

    async def pause_workspace(self, *_args: Any, **_kwargs: Any) -> bool:
        """Keep-active off + disconnect; the sandbox id is kept for resume."""
        if not self._workspace_id or not self._connected:
            return False
        if self._proc is None or self._proc.returncode is not None:
            return False
        try:
            reply = await self._call({"action": "pause"}, timeout_s=self.run_timeout_s)
        except Exception:  # noqa: BLE001 - pause honestly reports False
            return False
        if not reply.get("ok"):
            return False
        self._connected = False
        self._paused = True
        await self._terminate_helper()
        return True

    @staticmethod
    def _is_not_found_error(text: Any) -> bool:
        lowered = str(text or "").lower()
        return "not found" in lowered or "404" in lowered or "gone" in lowered

    async def destroy_workspace(self, *_args: Any, **_kwargs: Any) -> bool:
        """Delete the remote sandbox (by id when no client is connected).

        The workspace id is retained when the remote delete is not
        confirmed (``ok: false`` / helper failure) so a later destroy can
        retry by id; it is cleared only on ``ok: true`` or a not-found /
        gone error (the sandbox is already gone).
        """
        had_id = bool(self._workspace_id)
        had_proc = self._proc is not None and self._proc.returncode is None
        deleted = False
        clear = False
        try:
            if had_proc:
                try:
                    reply = await self._call(
                        {"action": "destroy", "id": self._workspace_id},
                        timeout_s=self.create_timeout_s,
                    )
                    if reply.get("ok"):
                        deleted = True
                        clear = True
                    else:
                        clear = self._is_not_found_error(reply.get("error"))
                except Exception as exc:  # noqa: BLE001 - reported via False below
                    deleted = False
                    clear = self._is_not_found_error(f"{type(exc).__name__}: {exc}")
            elif had_id and not self._availability_reason():
                # Helper is dead/absent but we still have the id: spawn a
                # fresh helper and delete by id.
                try:
                    reply = await self._call(
                        {"action": "destroy", "id": self._workspace_id},
                        timeout_s=self.create_timeout_s,
                    )
                    if reply.get("ok"):
                        deleted = True
                        clear = True
                    else:
                        clear = self._is_not_found_error(reply.get("error"))
                except Exception as exc:  # noqa: BLE001
                    deleted = False
                    clear = self._is_not_found_error(f"{type(exc).__name__}: {exc}")
        finally:
            await self._terminate_helper()
            if clear or not had_id:
                if self._local_dir is not None:
                    shutil.rmtree(self._local_dir, ignore_errors=True)
                self._local_dir = None
                self._workspace_id = ""
                self._remote_workspace_path = ""
                self._code_sha_or_candidate_hash = ""
                self._artifacts = []
                self._snapshot_ref = ""
                self._connected = False
                self._paused = False
            else:
                # Deletion unconfirmed: retain the id (and its snapshot ref)
                # so destroy can be retried by id.
                self._connected = False
                self._paused = False
                if self._workspace_id:
                    self._snapshot_ref = self._workspace_id
        return bool(deleted and had_id)
