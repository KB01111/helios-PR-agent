"""Run `impeccable detect` over a PR's UI files: in a sandbox, or locally via npx.

The detector is a static scanner (no model, no API key). It reads files and
prints a JSON array; it never executes the PR's code. Sandboxes are still
preferred for hosted backends because `npx` downloads and runs a third-party
package. Local execution exists for the desktop daemon and development hosts.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tarfile
from io import BytesIO
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any

try:
    from datamodel import IMPECCABLE_PACKAGE, ImpeccableSettings
    from sandboxes.safety import shell_quote
except ImportError:  # pragma: no cover - repo-root layout
    from backend.datamodel import IMPECCABLE_PACKAGE, ImpeccableSettings  # type: ignore[no-redef]
    from backend.sandboxes.safety import shell_quote  # type: ignore[no-redef]

SCAN_SECONDS = 240
SANDBOX_SECONDS = 280
MAX_FINDINGS_BYTES = 2 * 1024 * 1024
MAX_LOCAL_MEMBERS = 6000
MAX_LOCAL_BYTES = 48 * 1024 * 1024
# Files whose content steers the detector (design-system checks, ignores).
_CONTEXT_NAMES = {"DESIGN.md", "PRODUCT.md", ".impeccable/config.json", ".impeccable/design.json"}
_UI_SUFFIXES = (".tsx", ".jsx", ".vue", ".svelte", ".astro", ".css", ".scss", ".sass", ".less", ".html", ".htm")
_SAFE_PATH = re.compile(r"^[A-Za-z0-9_@.+~/\[\]() -]{1,300}$")

_STAGE_FAILURES = {
    22: "The source archive could not be extracted.",
    26: "The Impeccable detector could not scan one or more files.",
    27: "The Impeccable detector did not produce readable output.",
}


class ScanUnavailable(RuntimeError):
    """A safe, user-facing explanation of why the scan could not run."""


def safe_scan_path(path: str) -> bool:
    value = str(path or "")
    return bool(
        _SAFE_PATH.fullmatch(value)
        and not value.startswith(("/", "-", "."))
        and ".." not in PurePosixPath(value).parts
        and "\\" not in value
    )


def detect_args(settings: ImpeccableSettings, paths: list[str]) -> list[str]:
    args = ["detect", "--json", "--no-advisory"]
    if not settings.design_system:
        args.append("--no-design-system")
    if settings.scope:
        args += ["--scope", ",".join(settings.scope)]
    return args + ["./" + p for p in paths]


def _safe_project_dir(project_dir: str | None) -> str:
    raw = str(project_dir or "").strip()
    if not raw or raw == ".":
        return ""
    if raw.startswith(("/", "\\")) or "\\" in raw or re.search(r"[\x00-\x1f\x7f]", raw):
        raise ScanUnavailable("Project directory must be a safe relative path.")
    parts = raw.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ScanUnavailable("Project directory must not contain path traversal segments.")
    return "/".join(parts)


def build_scan_script(settings: ImpeccableSettings, directory: str, paths: list[str]) -> str:
    """Shell script for a Linux sandbox. Exit 0 always means "read detect.code"."""
    rel_dir = _safe_project_dir(settings.project_dir)
    project = "work/" + rel_dir if rel_dir else "work"
    cmd = " ".join(shell_quote(a) for a in ["npx", "-y", IMPECCABLE_PACKAGE, *detect_args(settings, paths)])
    return "\n".join([
        "set -u",
        "export CI=1 NO_COLOR=1 npm_config_update_notifier=false",
        f"cd {shell_quote(directory)}",
        'root="$PWD"',
        "mkdir work && tar -xzf source.tar.gz --strip-components=1 -C work || exit 22",
        f"cd {shell_quote(project)} || exit 22",
        f'{cmd} >"$root/findings.json" 2>"$root/detect.err"',
        'echo "$?" >"$root/detect.code"',
        "exit 0",
    ])


def scan_paths(files: list[dict[str, Any]], settings: ImpeccableSettings) -> list[str]:
    """Scannable, repo-relative (or project-relative) paths for the changed UI files."""
    prefix = settings.project_dir.rstrip("/") + "/" if settings.project_dir else ""
    out: list[str] = []
    for item in files:
        if str(item.get("status") or "") == "removed":
            continue
        name = str(item.get("filename") or "").strip()
        if prefix:
            if not name.startswith(prefix):
                continue
            name = name[len(prefix):]
        if (name.lower().endswith(_UI_SUFFIXES) and safe_scan_path(name) and name not in out):
            out.append(name)
    return out[:settings.max_files]


def parse_detect_output(code: str, raw: bytes, err: str = "") -> list[Any]:
    """Interpret detector exit code + stdout. Raises ScanUnavailable on failure."""
    code = (code or "").strip()
    if code not in {"0", "2"}:
        detail = "" if code == "1" else f" (exit {code or 'unknown'})"
        raise ScanUnavailable(_STAGE_FAILURES[26] if code == "1"
                              else f"The Impeccable detector failed to run{detail}.")
    try:
        data = json.loads(raw.decode("utf-8") or "[]")
    except (ValueError, UnicodeDecodeError):
        raise ScanUnavailable(_STAGE_FAILURES[27]) from None
    if isinstance(data, dict):
        data = data.get("findings") or data.get("results") or []
    if not isinstance(data, list):
        raise ScanUnavailable(_STAGE_FAILURES[27])
    return data


# -- local execution ---------------------------------------------------------

def _wanted_member(name: str, wanted: set[str], prefix: str) -> bool:
    rel = name[len(prefix):] if prefix and name.startswith(prefix) else name
    return rel in wanted or rel in _CONTEXT_NAMES or rel.lower().endswith(_UI_SUFFIXES)


def extract_local(archive: bytes, dest: str, paths: list[str]) -> None:
    """Safely extract just the UI/context files from a GitHub tarball."""
    wanted = set(paths)
    total = count = 0
    with tarfile.open(fileobj=BytesIO(archive), mode="r:gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            parts = PurePosixPath(member.name).parts
            if len(parts) < 2:
                continue
            rel = "/".join(parts[1:])  # strip the "<owner>-<repo>-<sha>/" root
            if not safe_scan_path(rel) and rel not in _CONTEXT_NAMES:
                continue
            if not _wanted_member(rel, wanted, ""):
                continue
            count += 1
            total += max(0, member.size)
            if count > MAX_LOCAL_MEMBERS or total > MAX_LOCAL_BYTES:
                raise ScanUnavailable("The repository's UI files exceed the local scan size limit.")
            member.name = rel
            tar.extract(member, dest, filter="data")


async def _scan_local(settings: ImpeccableSettings, paths: list[str], archive: bytes) -> list[Any]:
    npx = shutil.which("npx")
    if not npx:
        raise ScanUnavailable("npx is not installed on the backend host, so a local scan is unavailable.")
    with TemporaryDirectory(prefix="impeccable-") as temp:
        try:
            await asyncio.to_thread(extract_local, archive, temp, paths)
        except (tarfile.TarError, OSError, EOFError):
            raise ScanUnavailable(_STAGE_FAILURES[22]) from None
        rel_dir = _safe_project_dir(settings.project_dir)
        temp_root = Path(temp).resolve()
        cwd_path = (temp_root / rel_dir).resolve() if rel_dir else temp_root
        try:
            cwd_path.relative_to(temp_root)
        except ValueError:
            raise ScanUnavailable("Project directory escaped temporary scan workspace.") from None
        if not cwd_path.is_dir():
            raise ScanUnavailable(_STAGE_FAILURES[22])
        env = {**os.environ, "CI": "1", "NO_COLOR": "1", "npm_config_update_notifier": "false"}
        proc = await asyncio.create_subprocess_exec(
            npx, "-y", IMPECCABLE_PACKAGE, *detect_args(settings, paths),
            cwd=str(cwd_path), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=SCAN_SECONDS)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise ScanUnavailable("The Impeccable scan reached its time limit.") from None
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        if len(out) > MAX_FINDINGS_BYTES:
            raise ScanUnavailable(_STAGE_FAILURES[27])
        return parse_detect_output(str(proc.returncode), out, err.decode("utf-8", "replace")[:500])


# -- sandbox execution -------------------------------------------------------

async def _exec_vercel(script: str, payload: dict[str, bytes]) -> tuple[str, bytes, str]:
    from vercel import sandbox
    from vercel.api import session

    token = os.environ.get("VERCEL_TOKEN") or os.environ.get("VERCEL_API_TOKEN")
    options = []
    if token:
        team = os.environ.get("VERCEL_TEAM_ID")
        project = os.environ.get("VERCEL_PROJECT_ID")
        if not team or not project:
            raise ScanUnavailable("Set VERCEL_TEAM_ID and VERCEL_PROJECT_ID for Vercel access-token authentication.")

        async def credentials():
            return sandbox.SandboxCredentials(token=token, team_id=team, project_id=project)

        options.append(sandbox.SandboxServiceOptions(credentials_factory=credentials))
    elif not os.environ.get("VERCEL_OIDC_TOKEN"):
        raise ScanUnavailable("Vercel sandbox credentials are missing.")

    async with session(service_options=options):
        async with sandbox.create_sandbox(persistent=False, execution_time_limit=SANDBOX_SECONDS) as box:
            for name, data in payload.items():
                await box.fs.write_bytes(name, data)
            import subprocess
            command = await box.run_command("bash", ["-c", script],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if command.returncode != 0:
                raise ScanUnavailable(_STAGE_FAILURES.get(command.returncode, "Sandbox command failed."))

            async def read(name: str, limit: int) -> bytes:
                try:
                    async with box.fs.open(name, "rb") as file:
                        return await file.read(limit)
                except sandbox.SandboxPathNotFoundError:
                    return b""

            return ((await read("detect.code", 16)).decode("ascii", "replace"),
                    await read("findings.json", MAX_FINDINGS_BYTES + 1),
                    (await read("detect.err", 600)).decode("utf-8", "replace"))


async def _exec_box(script_for, payload: dict[str, bytes], logs: list[str]) -> tuple[str, bytes, str]:
    import base64
    from upstash_box import AsyncEphemeralBox

    key = os.environ.get("UPSTASH_BOX_API_KEY")
    if not key:
        raise ScanUnavailable("Upstash Box credentials are missing.")
    box = await AsyncEphemeralBox.create(api_key=key, runtime="node", ttl=SANDBOX_SECONDS)
    async with box:
        try:
            directory = box.cwd
            with TemporaryDirectory() as temp:
                files = []
                for name, data in payload.items():
                    path = os.path.join(temp, name)
                    with open(path, "wb") as handle:
                        handle.write(data)
                    files.append({"path": path, "destination": f"{directory}/{name}"})
                await box.files.upload(files)
            result = await box.exec.command(
                "bash -c " + shell_quote(script_for(directory)) + '; printf "%s" "$?"')
            code = str(result.result or "").strip()
            if result.status != "completed" or code != "0":
                raise ScanUnavailable(_STAGE_FAILURES.get(int(code) if code.isdecimal() and len(code) < 4 else 0,
                                                          "Sandbox command failed."))

            async def read(name: str, limit: int) -> bytes:
                try:
                    data = await box.files.read(f"{directory}/{name}", encoding="base64", length=limit)
                    return base64.b64decode(data, validate=True)
                except Exception:
                    return b""

            return ((await read("detect.code", 16)).decode("ascii", "replace"),
                    await read("findings.json", MAX_FINDINGS_BYTES + 1),
                    (await read("detect.err", 600)).decode("utf-8", "replace"))
        finally:
            try:
                async with asyncio.timeout(10):
                    await box.delete()
            except Exception:
                logs.append("impeccable: Box cleanup deferred to the sandbox TTL.")


async def run_scan(provider: str, settings: ImpeccableSettings, paths: list[str],
                   archive: bytes, logs: list[str]) -> list[Any]:
    """Return raw detector findings for ``paths``; raises ScanUnavailable on failure."""
    if not paths:
        return []
    async with asyncio.timeout(SCAN_SECONDS + 40):
        if provider == "local":
            return await _scan_local(settings, paths, archive)
        payload = {"source.tar.gz": archive}
        if provider == "vercel_sandbox":
            code, raw, err = await _exec_vercel(build_scan_script(settings, ".", paths), payload)
        elif provider == "upstash_box":
            code, raw, err = await _exec_box(lambda d: build_scan_script(settings, d, paths), payload, logs)
        else:
            raise ScanUnavailable("No scan runtime was available.")
    if len(raw) > MAX_FINDINGS_BYTES:
        raise ScanUnavailable(_STAGE_FAILURES[27])
    return parse_detect_output(code, raw, err)
