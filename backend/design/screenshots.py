"""Publish captured evidence to the repository that owns the PR."""
from __future__ import annotations

import hashlib
import re
from urllib.parse import quote

import httpx

DESIGN_BRANCH = "pr-agent-design"
GITHUB_API = "https://api.github.com"


async def upload_screenshots(client: httpx.AsyncClient, *, repo: str, base_sha: str,
                             head_sha: str, pr_number: int, agent_key: str, private: bool,
                             shots: list[dict], headers: dict, logs: list[str]) -> list[dict]:
    if not shots or not re.fullmatch(r"[a-fA-F0-9]{40}", base_sha):
        return []
    api = f"{GITHUB_API}/repos/{repo}"
    ref = await client.get(f"{api}/git/ref/heads/{DESIGN_BRANCH}", headers=headers)
    if ref.status_code == 404:
        created = await client.post(f"{api}/git/refs", headers=headers,
                                    json={"ref": f"refs/heads/{DESIGN_BRANCH}", "sha": base_sha})
        if created.status_code != 201:
            ref = await client.get(f"{api}/git/ref/heads/{DESIGN_BRANCH}", headers=headers)
            if ref.status_code != 200:
                logs.append(f"design: creating screenshot branch returned HTTP {created.status_code}.")
                return []
    elif ref.status_code != 200:
        logs.append(f"design: screenshot branch lookup returned HTTP {ref.status_code}.")
        return []

    uploaded = []
    agent_path = hashlib.sha256(agent_key.encode()).hexdigest()[:12]
    for shot in shots:
        data = shot["data"]
        digest = hashlib.sha256(data.encode("ascii")).hexdigest()[:20]
        filename = f"{shot['name'].removesuffix('.png')}-{digest}.png"
        path = f".pr-agent/design/pr-{pr_number}/{head_sha}/{agent_path}/{filename}"
        contents = f"{api}/contents/{path}"
        try:
            # A retry can reuse a blob from an earlier delivery. A concurrent branch
            # update may return a conflict, so check the path again before retrying.
            for _ in range(2):
                existing = await client.get(contents, headers=headers, params={"ref": DESIGN_BRANCH})
                if existing.status_code == 200:
                    break
                if existing.status_code != 404:
                    break
                saved = await client.put(contents, headers=headers, json={
                    "message": f"chore(design): attach screenshot for PR #{pr_number}",
                    "branch": DESIGN_BRANCH,
                    "content": data,
                })
                if saved.status_code in {200, 201}:
                    break
                if saved.status_code not in {409, 422}:
                    logs.append(f"design: screenshot upload returned HTTP {saved.status_code}.")
                    break
            else:
                existing = await client.get(contents, headers=headers, params={"ref": DESIGN_BRANCH})
            if existing.status_code != 200 and not (
                existing.status_code == 404 and saved.status_code in {200, 201}
            ):
                continue
        except httpx.TransportError as exc:
            logs.append(f"design: screenshot upload transport error ({type(exc).__name__}).")
            continue
        url = f"https://github.com/{repo}/blob/{DESIGN_BRANCH}/{quote(path)}"
        uploaded.append({
            **{key: value for key, value in shot.items() if key != "data"},
            "url": url,
            "image_url": "" if private else f"https://raw.githubusercontent.com/{repo}/{DESIGN_BRANCH}/{quote(path)}",
        })
    return uploaded
