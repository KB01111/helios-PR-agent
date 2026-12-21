"""Run a bounded visual preview in a fresh sandbox and read back PNG files."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import subprocess
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx

try:
    from datamodel import DesignSettings
    from sandboxes.safety import UnsafeSandboxInput, safe_repo, shell_quote
except ImportError:  # pragma: no cover - repo-root layout
    from backend.datamodel import DesignSettings
    from backend.sandboxes.safety import UnsafeSandboxInput, safe_repo, shell_quote

MAX_PNG = 1_000_000
MAX_ARCHIVE = 24 * 1024 * 1024
CAPTURE_SECONDS = 280
SANDBOX_SECONDS = 300
VIEWPORTS = {"desktop": (1440, 900), "mobile": (390, 844), "tablet": (834, 1112)}


class CaptureUnavailable(RuntimeError):
    """A safe, user-facing explanation of why capture could not run."""


def capture_plan(settings: DesignSettings) -> list[dict]:
    themes = ["light", "dark"] if settings.themes == "both" else [settings.themes]
    return [
        {"name": f"view-{idx}.png", "route": route, "viewport": viewport,
         "theme": theme, "width": VIEWPORTS[viewport][0], "height": VIEWPORTS[viewport][1]}
        for idx, (route, viewport, theme) in enumerate(
            product(settings.routes, settings.viewports, themes), start=1)
    ]


def preview_origin(value: str) -> str:
    try:
        url = urlsplit(value.strip())
        if (url.scheme in {"http", "https"} and url.hostname in {"localhost", "127.0.0.1", "::1"}
                and url.username is None and url.password is None and not url.query and not url.fragment
                and url.path in {"", "/"}):
            port = url.port
            default_port = 80 if url.scheme == "http" else 443
            host = f"[{url.hostname}]" if url.hostname == "::1" else url.hostname
            return f"{url.scheme}://{host}" + (f":{port}" if port and port != default_port else "")
    except ValueError:
        pass
    raise CaptureUnavailable("Preview URL must be a sandbox loopback origin, such as http://localhost:5173.")


def safe_project_dir(project_dir: str | None) -> str:
    """Validate a relative project subdirectory so it can never escape ``work/``."""
    raw = str(project_dir or "").strip()
    if not raw or raw == ".":
        return ""
    if raw.startswith(("/", "\\")) or "\\" in raw or re.search(r"[\x00-\x1f\x7f]", raw):
        raise CaptureUnavailable("Project directory must be a safe relative path.")
    parts = raw.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise CaptureUnavailable("Project directory must not contain path traversal segments.")
    return "/".join(parts)


async def fetch_archive(client: httpx.AsyncClient, repo: str, sha: str, headers: dict) -> bytes:
    try:
        repo = safe_repo(repo)
    except UnsafeSandboxInput:
        raise CaptureUnavailable("Invalid repository name for source archive.") from None
    if not re.fullmatch(r"[a-fA-F0-9]{40}", sha):
        raise CaptureUnavailable("GitHub did not supply a valid commit SHA.")
    api_url = f"https://api.github.com/repos/{repo}/tarball/{sha}"
    async with client.stream("GET", api_url, headers=headers, follow_redirects=False) as response:
        location = response.headers.get("location", "")
        if response.status_code not in {301, 302, 307, 308}:
            raise CaptureUnavailable(f"GitHub source archive returned HTTP {response.status_code}.")
    target = urlsplit(location)
    if target.scheme != "https" or target.netloc != "codeload.github.com":
        raise CaptureUnavailable("GitHub source archive redirected to an unexpected host.")
    # The codeload URL is already signed for private repos. Keep both the URL and
    # GitHub authorization in the backend, outside the sandbox.
    archive = bytearray()
    async with client.stream("GET", location, follow_redirects=False) as response:
        if response.status_code != 200:
            raise CaptureUnavailable(f"GitHub archive download returned HTTP {response.status_code}.")
        async for chunk in response.aiter_bytes(chunk_size=65_536):
            archive.extend(chunk)
            if len(archive) > MAX_ARCHIVE:
                raise CaptureUnavailable("The source archive exceeds the 24 MiB capture limit.")
    if not archive.startswith(b"\x1f\x8b"):
        raise CaptureUnavailable("GitHub did not return a gzip source archive.")
    return bytes(archive)


def build_capture_script(settings: DesignSettings, directory: str, *, vercel: bool = False) -> str:
    install = settings.install_command or (
        "if [ -f pnpm-lock.yaml ]; then npx -y pnpm install --frozen-lockfile; "
        "elif [ -f yarn.lock ]; then npx -y yarn install --frozen-lockfile; "
        "elif [ -f package-lock.json ]; then npm ci --no-audit --no-fund; "
        "else npm install --no-audit --no-fund; fi"
    )
    dev = settings.dev_command or "npm run dev -- --host localhost"
    rel_dir = safe_project_dir(settings.project_dir)
    project = "work/" + rel_dir if rel_dir else "work"
    origin = preview_origin(settings.preview_url)
    return "\n".join([
        "set -eu",
        "export CI=1",
        f"cd {shell_quote(directory)}",
        "npm install --no-audit --no-fund --no-save playwright@1.65.2 @sparticuz/chromium@158.0.0 >/tmp/design-browser.log 2>&1 || exit 21",
        "mkdir work && tar -xzf source.tar.gz --strip-components=1 -C work || exit 22",
        f"(cd {shell_quote(project)} && {install}) >/tmp/design-install.log 2>&1 || exit 23",
        f"(cd {shell_quote(project)} && exec bash -c {shell_quote(dev)}) >/tmp/design-preview.log 2>&1 &",
        "preview_pid=$!",
        "trap 'kill \"$preview_pid\" 2>/dev/null || true' EXIT",
        f"for i in $(seq 1 45); do curl -sS -o /dev/null --max-time 1 {shell_quote(origin)} && break; sleep 1; done",
        f"curl -sS -o /dev/null --max-time 2 {shell_quote(origin)} || exit 24",
        ("VERCEL=1 " if vercel else "") + "node capture.cjs || exit 25",
    ])


_STAGE_FAILURES = {
    21: "Browser installation failed.", 22: "Source archive could not be extracted.",
    23: "Project dependency installation failed.", 24: "The preview did not start at the configured URL.",
    25: "Chromium could not finish the capture.",
}


async def _read_results(read_file, views: list[dict], *, read_errors=()) -> tuple[list[dict], list[dict]]:
    try:
        raw = json.loads(await read_file("results.json", 16_384))
    except (ValueError, OSError, *read_errors):
        raw = []
    results = {item.get("name"): item for item in raw if isinstance(item, dict)
               and isinstance(item.get("name"), str)} if isinstance(raw, list) else {}
    shots, failures = [], []
    for view in views:
        name = view["name"]
        record = results.get(name, {})
        reason = record.get("reason")
        if record and reason is None:
            try:
                png = await read_file(name, MAX_PNG + 1)
            except Exception:
                png = b""
            if 33 <= len(png) <= MAX_PNG and png.startswith(b"\x89PNG\r\n\x1a\n"):
                shots.append({**view, "data": base64.b64encode(png).decode("ascii")})
                continue
        allowed_reasons = {"navigation failed", "preview redirected", "preview never became ready",
                           "screenshot failed", "screenshot exceeded size limit"}
        safe_reason = reason if isinstance(reason, str) and (
            reason in allowed_reasons or re.fullmatch(r"HTTP [1-5][0-9]{2}", reason)
        ) else "capture incomplete"
        failures.append({**view, "reason": safe_reason})
    return shots, failures


async def run_capture(provider: str, settings: DesignSettings, views: list[dict],
                      archive: bytes, logs: list[str]) -> tuple[list[dict], list[dict], str]:
    payload = {
        "source.tar.gz": archive,
        "plan.json": json.dumps({"origin": preview_origin(settings.preview_url),
                                 "readySelector": settings.ready_selector, "views": views}).encode(),
        "capture.cjs": Path(__file__).with_name("capture.cjs").read_bytes(),
    }
    async with asyncio.timeout(CAPTURE_SECONDS):
        if provider == "vercel_sandbox":
            return await _exec_vercel(settings, views, payload)
        return await _exec_box(settings, views, payload, logs)


async def _exec_vercel(settings, views, payload):
    from vercel import sandbox
    from vercel.api import session

    token = os.environ.get("VERCEL_TOKEN") or os.environ.get("VERCEL_API_TOKEN")
    options = []
    if token:
        team = os.environ.get("VERCEL_TEAM_ID")
        project = os.environ.get("VERCEL_PROJECT_ID")
        if not team or not project:
            raise CaptureUnavailable("Set VERCEL_TEAM_ID and VERCEL_PROJECT_ID for Vercel access-token authentication.")

        async def credentials():
            return sandbox.SandboxCredentials(token=token, team_id=team, project_id=project)

        options.append(sandbox.SandboxServiceOptions(credentials_factory=credentials))
    elif not os.environ.get("VERCEL_OIDC_TOKEN"):
        raise CaptureUnavailable("Vercel sandbox credentials are missing.")

    async with session(service_options=options):
        async with sandbox.create_sandbox(persistent=False, execution_time_limit=SANDBOX_SECONDS) as box:
            for name, data in payload.items():
                await box.fs.write_bytes(name, data)
            command = await box.run_command(
                "bash", ["-c", build_capture_script(settings, ".", vercel=True)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if command.returncode not in (0, 25):
                raise CaptureUnavailable(_STAGE_FAILURES.get(command.returncode, "Sandbox command failed."))

            async def read_file(name, limit):
                async with box.fs.open(name, "rb") as file:
                    return await file.read(limit)

            shots, failures = await _read_results(read_file, views, read_errors=(sandbox.SandboxPathNotFoundError,))
            return shots, failures, _STAGE_FAILURES.get(command.returncode, "")


async def _exec_box(settings, views, payload, logs):
    from upstash_box import AsyncEphemeralBox, BoxError

    key = os.environ.get("UPSTASH_BOX_API_KEY")
    if not key:
        raise CaptureUnavailable("Upstash Box credentials are missing.")
    box = await AsyncEphemeralBox.create(api_key=key, runtime="node", ttl=SANDBOX_SECONDS)
    async with box:
        try:
            directory = box.cwd
            with TemporaryDirectory() as temp:
                files = []
                for name, data in payload.items():
                    path = Path(temp, name)
                    path.write_bytes(data)
                    files.append({"path": str(path), "destination": f"{directory}/{name}"})
                await box.files.upload(files)
            script = build_capture_script(settings, directory)
            result = await box.exec.command("bash -c " + shell_quote(script) + '; printf "%s" "$?"')
            code = str(result.result or "").strip()
            if result.status != "completed" or code not in {"0", "25"}:
                raise CaptureUnavailable(_STAGE_FAILURES.get(int(code) if code.isdecimal() and len(code) < 4 else 0,
                                                            "Sandbox command failed."))

            async def read_file(name, limit):
                data = await box.files.read(f"{directory}/{name}", encoding="base64", length=limit)
                return base64.b64decode(data, validate=True)

            shots, failures = await _read_results(read_file, views, read_errors=(BoxError,))
            return shots, failures, _STAGE_FAILURES.get(int(code), "")
        finally:
            try:
                async with asyncio.timeout(10):
                    await box.delete()
            except Exception:
                logs.append("design: Box cleanup deferred to the sandbox TTL.")
