"""Secure, content-addressed, tenant-scoped visual artifact storage (P0/P1).

Design invariants:
- Binary artifacts (PNGs, diffs, heatmaps, Playwright traces, HTML reports) are
  NEVER stored in Redis; only metadata, manifests, and authorized references
  live in Redis/store.
- Immutable content-addressed keys (SHA-256 digest) deduplicate identical
  screenshots across retries and cached baselines.
- Tenant isolation: every artifact metadata record carries ``tenant_id`` and
  ``repo``; cross-tenant reads are unconditionally denied (403/PermissionError).
- Private repository screenshots NEVER receive public raw URLs; they are served
  strictly through authenticated backend endpoints or short-lived HMAC-signed
  tenant-scoped tokens.
- Supports Local FS, Cloudflare R2 / S3-compatible object storage (pure SigV4
  over httpx — zero extra pip dependencies), GitHub Actions artifact references,
  and backward-compatible GitHub design branch uploads.
- Preserves metadata when binaries expire and explicitly marks ``expired=True``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

import httpx

from .comparison import ArtifactValidationError, MAX_IMAGE_BYTES, validate_png_bytes
from .models import ArtifactReference, now_iso

DEFAULT_RETENTION_DAYS = 14
DEFAULT_TENANT_QUOTA_BYTES = 250 * 1024 * 1024  # 250 MiB per tenant
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9/_.-]{1,512}$")


class ArtifactAccessDenied(PermissionError):
    """Raised on cross-tenant or unauthorized artifact access."""


class ArtifactQuotaExceeded(RuntimeError):
    """Raised when a tenant exceeds its configured binary storage quota."""


class ArtifactExpiredError(FileNotFoundError):
    """Raised when artifact metadata still exists but binary payload has expired."""


class ArtifactBackend(Protocol):
    name: str

    def put_bytes(self, storage_key: str, data: bytes, *, content_type: str) -> None: ...

    def get_bytes(self, storage_key: str) -> bytes | None: ...

    def delete_bytes(self, storage_key: str) -> bool: ...

    def exists(self, storage_key: str) -> bool: ...


def _safe_storage_key(key: str) -> str:
    cleaned = str(key or "").replace("\\", "/").lstrip("/")
    if not cleaned or ".." in cleaned.split("/") or not _SAFE_KEY_RE.fullmatch(cleaned):
        raise ArtifactValidationError(f"Unsafe artifact storage key: {key!r}")
    return cleaned


class LocalFsArtifactBackend:
    """Path-traversal-safe local filesystem object backend (dev, CI, self-hosted)."""

    name = "local"

    def __init__(self, root_dir: str | Path) -> None:
        self.root = Path(root_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _resolve(self, storage_key: str) -> Path:
        safe_key = _safe_storage_key(storage_key)
        target = (self.root / safe_key).resolve()
        try:
            target.relative_to(self.root)
        except ValueError as exc:
            raise ArtifactValidationError("Artifact path escaped storage root.") from exc
        return target

    def put_bytes(self, storage_key: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
        target = self._resolve(storage_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
            os.replace(tmp_path, target)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def get_bytes(self, storage_key: str) -> bytes | None:
        target = self._resolve(storage_key)
        if not target.is_file():
            return None
        return target.read_bytes()

    def delete_bytes(self, storage_key: str) -> bool:
        target = self._resolve(storage_key)
        if target.is_file():
            target.unlink()
            return True
        return False

    def exists(self, storage_key: str) -> bool:
        return self._resolve(storage_key).is_file()


class S3R2ArtifactBackend:
    """Cloudflare R2 / S3-compatible object storage adapter using pure AWS SigV4 + httpx."""

    name = "r2"

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        region: str = "auto",
        http_client: httpx.Client | None = None,
    ) -> None:
        parsed = urlsplit(endpoint_url.strip())
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            raise ValueError("Invalid S3/R2 endpoint URL.")
        self.endpoint_url = endpoint_url.rstrip("/")
        self.bucket = bucket.strip()
        self.access_key_id = access_key_id.strip()
        self.secret_access_key = secret_access_key.strip()
        self.region = region.strip() or "auto"
        self._client = http_client or httpx.Client(timeout=30.0)

    def _sign(self, method: str, path: str, payload_hash: str, extra_headers: dict[str, str] | None = None) -> dict[str, str]:
        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        parsed = urlsplit(self.endpoint_url)
        host = parsed.netloc
        headers: dict[str, str] = {
            "host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        for k, v in (extra_headers or {}).items():
            headers[k.lower()] = v
        signed_keys = sorted(headers.keys())
        canonical_headers = "".join(f"{k}:{headers[k].strip()}\n" for k in signed_keys)
        signed_headers = ";".join(signed_keys)
        canonical_request = "\n".join([
            method,
            quote(path, safe="/-_.~"),
            "",
            canonical_headers,
            signed_headers,
            payload_hash,
        ])
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join([
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ])

        def _hmac(key: bytes, msg: str) -> bytes:
            return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

        k_date = _hmac(("AWS4" + self.secret_access_key).encode("utf-8"), date_stamp)
        k_region = _hmac(k_date, self.region)
        k_service = _hmac(k_region, "s3")
        k_signing = _hmac(k_service, "aws4_request")
        sig = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        out = {k: v for k, v in headers.items() if k != "host"}
        out["Authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key_id}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={sig}"
        )
        return out

    def _object_path(self, storage_key: str) -> str:
        safe_key = _safe_storage_key(storage_key)
        return f"/{self.bucket}/{safe_key}"

    def put_bytes(self, storage_key: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
        path = self._object_path(storage_key)
        payload_hash = hashlib.sha256(data).hexdigest()
        headers = self._sign("PUT", path, payload_hash, {"content-type": content_type})
        resp = self._client.put(f"{self.endpoint_url}{path}", content=data, headers=headers)
        if resp.status_code not in (200, 201, 204):
            raise RuntimeError(f"R2/S3 PUT failed with HTTP {resp.status_code}.")

    def get_bytes(self, storage_key: str) -> bytes | None:
        path = self._object_path(storage_key)
        payload_hash = hashlib.sha256(b"").hexdigest()
        headers = self._sign("GET", path, payload_hash)
        resp = self._client.get(f"{self.endpoint_url}{path}", headers=headers)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise RuntimeError(f"R2/S3 GET failed with HTTP {resp.status_code}.")
        return resp.content

    def delete_bytes(self, storage_key: str) -> bool:
        path = self._object_path(storage_key)
        payload_hash = hashlib.sha256(b"").hexdigest()
        headers = self._sign("DELETE", path, payload_hash)
        resp = self._client.delete(f"{self.endpoint_url}{path}", headers=headers)
        return resp.status_code in (200, 204)

    def exists(self, storage_key: str) -> bool:
        path = self._object_path(storage_key)
        payload_hash = hashlib.sha256(b"").hexdigest()
        headers = self._sign("HEAD", path, payload_hash)
        resp = self._client.head(f"{self.endpoint_url}{path}", headers=headers)
        return resp.status_code == 200


class GitHubActionsArtifactBackend:
    """Reference-only adapter for CI-uploaded GitHub Actions visual artifact bundles."""

    name = "github_actions"

    def __init__(self, mirror_root: str | Path | None = None) -> None:
        self._mirror = LocalFsArtifactBackend(mirror_root) if mirror_root else None

    def put_bytes(self, storage_key: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
        if self._mirror is None:
            raise RuntimeError(
                "GitHubActionsArtifactBackend cannot store binary artifacts without a configured mirror_root."
            )
        self._mirror.put_bytes(storage_key, data, content_type=content_type)

    def get_bytes(self, storage_key: str) -> bytes | None:
        return self._mirror.get_bytes(storage_key) if self._mirror else None

    def delete_bytes(self, storage_key: str) -> bool:
        return self._mirror.delete_bytes(storage_key) if self._mirror else False

    def exists(self, storage_key: str) -> bool:
        return self._mirror.exists(storage_key) if self._mirror else False


class InMemoryKV:
    """Minimal KV adapter matching backend/store.py for standalone tests."""

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def rget(self, key: str) -> str | None:
        return self._data.get(key)

    def rset(self, key: str, value: str, ex: int | None = None) -> bool:
        self._data[key] = value
        return True

    def rkeys(self, pattern: str) -> list[str]:
        if pattern.endswith("*"):
            prefix = pattern[:-1]
            return [k for k in self._data if k.startswith(prefix)]
        return [pattern] if pattern in self._data else []


class VisualArtifactStore:
    """Tenant-scoped, content-addressed visual artifact manager.

    Persists metadata in KV/Redis under ``visart:{artifact_id}`` and binary
    objects in the configured :class:`ArtifactBackend` outside Redis.
    """

    def __init__(
        self,
        *,
        backend: ArtifactBackend | None = None,
        kv_store: Any | None = None,
        signing_secret: str | None = None,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        tenant_quota_bytes: int = DEFAULT_TENANT_QUOTA_BYTES,
    ) -> None:
        if backend is None:
            root = os.environ.get("HELIOS_VISUAL_ARTIFACT_DIR") or str(
                Path.cwd() / ".helios-visual-artifacts"
            )
            backend = LocalFsArtifactBackend(root)
        self.backend = backend
        self.kv = kv_store if kv_store is not None else InMemoryKV()
        self.signing_secret = (
            signing_secret
            or os.environ.get("HELIOS_VISUAL_SIGNING_SECRET")
            or os.environ.get("BACKEND_API_TOKEN")
            or "helios-local-visual-signing-key"
        )
        self.retention_days = max(1, int(retention_days))
        self.tenant_quota_bytes = max(1024 * 1024, int(tenant_quota_bytes))
        self._last_prune_ts: float = 0.0
        self._quota_locks_guard = threading.Lock()
        self._quota_locks: dict[str, threading.Lock] = {}

    def _tenant_lock(self, tenant_id: str) -> threading.Lock:
        key = (tenant_id or "default").strip().lower() or "default"
        with self._quota_locks_guard:
            lock = self._quota_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._quota_locks[key] = lock
            return lock

    def _meta_key(self, artifact_id: str) -> str:
        if not _SAFE_ID_RE.fullmatch(artifact_id):
            raise ArtifactValidationError("Invalid artifact_id.")
        return f"visart:{artifact_id}"

    def _quota_key(self, tenant_id: str) -> str:
        return f"visquota:{tenant_id.lower()}"

    def _read_json(self, key: str) -> dict[str, Any] | None:
        raw = self.kv.rget(key) if hasattr(self.kv, "rget") else self.kv.get(key)
        if not raw:
            return None
        if isinstance(raw, dict):
            return raw
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (TypeError, ValueError):
            return None

    def _write_json(self, key: str, payload: dict[str, Any], ttl_s: int | None = None) -> bool:
        raw = json.dumps(payload, separators=(",", ":"))
        if hasattr(self.kv, "rset"):
            res = self.kv.rset(key, raw, ex=ttl_s)
        else:
            res = self.kv.set(key, raw)
        if res is False:
            raise RuntimeError(f"Failed to persist visual artifact metadata for key '{key}'.")
        return True

    def _tenant_used_bytes(self, tenant_id: str) -> int:
        rec = self._read_json(self._quota_key(tenant_id)) or {}
        return max(0, int(rec.get("bytes", 0)))

    def _add_tenant_bytes(self, tenant_id: str, delta: int) -> None:
        cur = self._tenant_used_bytes(tenant_id)
        self._write_json(self._quota_key(tenant_id), {"bytes": max(0, cur + delta), "updated_at": now_iso()})

    def store_artifact(
        self,
        *,
        data: bytes,
        kind: str,
        tenant_id: str,
        repo: str,
        pr_number: int,
        baseline_sha: str,
        head_sha: str,
        scenario_id: str,
        checkpoint_id: str,
        mime_type: str = "image/png",
        installation_id: int | None = None,
        private_repo: bool = True,
        public_url: str = "",
        retention_days: int | None = None,
    ) -> tuple[ArtifactReference, bool]:
        """Validate, deduplicate, and persist a visual artifact.

        Returns ``(ArtifactReference, deduplicated)``.
        """
        width: int | None = None
        height: int | None = None
        if mime_type == "image/png":
            width, height = validate_png_bytes(data)
        else:
            if not data or len(data) > MAX_IMAGE_BYTES * 2:
                raise ArtifactValidationError("Artifact payload is empty or exceeds size cap.")

        content_hash = hashlib.sha256(data).hexdigest()
        safe_tenant = re.sub(r"[^A-Za-z0-9_.-]+", "_", tenant_id.strip() or "default").lower()
        safe_repo = repo.lower().replace("/", "__")
        ext = "png" if mime_type == "image/png" else ("zip" if mime_type == "application/zip" else "json")
        # Content-addressed storage key scoped by tenant to prevent cross-tenant side-channel leakage.
        storage_key = f"tenants/{safe_tenant}/blobs/{content_hash[:2]}/{content_hash}.{ext}"
        artifact_id = f"va-{hashlib.sha256(f'{safe_tenant}|{safe_repo}|{pr_number}|{baseline_sha}|{head_sha}|{scenario_id}|{checkpoint_id}|{kind}|{content_hash}'.encode()).hexdigest()[:24]}"

        deduplicated = False
        wrote_blob = False
        reserved_quota = False
        with self._tenant_lock(safe_tenant):
            deduplicated = self.backend.exists(storage_key)
            if not deduplicated:
                used = self._tenant_used_bytes(safe_tenant)
                if used + len(data) > self.tenant_quota_bytes:
                    raise ArtifactQuotaExceeded(
                        f"Tenant '{safe_tenant}' visual artifact quota exceeded ({used + len(data)} > {self.tenant_quota_bytes} bytes)."
                    )
                # Reserve quota atomically before writing the blob; release on failure.
                self._add_tenant_bytes(safe_tenant, len(data))
                reserved_quota = True
                try:
                    self.backend.put_bytes(storage_key, data, content_type=mime_type)
                    wrote_blob = True
                except Exception:
                    if reserved_quota:
                        try:
                            self._add_tenant_bytes(safe_tenant, -len(data))
                        except Exception:
                            pass
                    raise

        days = max(1, int(retention_days or self.retention_days))
        expires_at = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
        owner, _, name = repo.partition("/")
        auth_path = f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/pulls/{int(pr_number)}/visual/artifacts/{artifact_id}"

        # Private repo screenshots NEVER receive a public URL.
        safe_public_url = "" if private_repo else public_url

        ref = ArtifactReference(
            artifact_id=artifact_id,
            kind=kind,  # type: ignore[arg-type]
            content_hash=content_hash,
            mime_type=mime_type,
            byte_size=len(data),
            width=width,
            height=height,
            tenant_id=safe_tenant,
            installation_id=installation_id,
            repo=repo,
            pr_number=int(pr_number),
            baseline_sha=baseline_sha,
            head_sha=head_sha,
            scenario_id=scenario_id,
            checkpoint_id=checkpoint_id,
            storage_backend=self.backend.name,
            storage_key=storage_key,
            public_url=safe_public_url,
            authenticated_path=auth_path,
            private_repo=private_repo,
            expires_at=expires_at,
            expired=False,
            cleaned_up=False,
        )
        # Keep metadata longer than binary retention so expired UI states remain explicit.
        meta_ttl = (days + 30) * 24 * 3600
        try:
            self._write_json(self._meta_key(artifact_id), ref.model_dump(mode="json"), ttl_s=meta_ttl)
        except Exception:
            if wrote_blob:
                with self._tenant_lock(safe_tenant):
                    if not self._has_other_live_references(storage_key, exclude_artifact_id=artifact_id):
                        try:
                            if self.backend.delete_bytes(storage_key) and reserved_quota:
                                self._add_tenant_bytes(safe_tenant, -len(data))
                        except Exception:
                            pass
            raise
        if isinstance(self.backend, LocalFsArtifactBackend):
            self.maybe_prune_expired()
        return ref, deduplicated

    def _has_other_live_references(self, storage_key: str, *, exclude_artifact_id: str = "") -> bool:
        keys = self.kv.rkeys("visart:*") if hasattr(self.kv, "rkeys") else []
        for k in keys:
            raw = self._read_json(k)
            if not raw:
                continue
            try:
                other = ArtifactReference.model_validate(raw)
            except Exception:
                continue
            if other.artifact_id == exclude_artifact_id:
                continue
            if other.storage_key == storage_key and not other.cleaned_up and not self._is_expired(other):
                return True
        return False

    def get_metadata(
        self,
        artifact_id: str,
        *,
        tenant_id: str,
        repo: str | None = None,
        pr_number: int | None = None,
    ) -> ArtifactReference | None:
        raw = self._read_json(self._meta_key(artifact_id))
        if not raw:
            return None
        ref = ArtifactReference.model_validate(raw)
        self._assert_tenant_access(ref, tenant_id=tenant_id, repo=repo, pr_number=pr_number)
        if self._is_expired(ref) and not ref.expired:
            ref.expired = True
            try:
                self._write_json(self._meta_key(artifact_id), ref.model_dump(mode="json"))
            except Exception:
                pass
        return ref

    def read_artifact(
        self,
        artifact_id: str,
        *,
        tenant_id: str,
        repo: str | None = None,
        pr_number: int | None = None,
    ) -> tuple[ArtifactReference, bytes]:
        """Read artifact metadata and binary payload with strict tenant authorization."""
        ref = self.get_metadata(artifact_id, tenant_id=tenant_id, repo=repo, pr_number=pr_number)
        if ref is None:
            raise FileNotFoundError(f"Artifact {artifact_id!r} not found.")
        if ref.expired or self._is_expired(ref):
            if not ref.expired:
                ref.expired = True
                try:
                    self._write_json(self._meta_key(artifact_id), ref.model_dump(mode="json"))
                except Exception:
                    pass
            raise ArtifactExpiredError("Visual artifact binary has expired; metadata is preserved.")
        data = self.backend.get_bytes(ref.storage_key)
        if data is None:
            ref.expired = True
            try:
                self._write_json(self._meta_key(artifact_id), ref.model_dump(mode="json"))
            except Exception:
                pass
            raise ArtifactExpiredError("Visual artifact binary is no longer available in storage.")
        return ref, data

    def sign_access_token(
        self,
        artifact_id: str,
        *,
        tenant_id: str,
        repo: str,
        ttl_s: int = 300,
    ) -> str:
        """Create a short-lived HMAC-signed token scoped to one artifact, tenant, and repo."""
        exp = int(time.time()) + max(30, min(3600, int(ttl_s)))
        payload = f"{artifact_id}|{tenant_id.lower()}|{repo.lower()}|{exp}"
        sig = hmac.new(
            self.signing_secret.encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        raw = f"{payload}|{sig}".encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")

    def verify_access_token(
        self,
        token: str,
        *,
        artifact_id: str,
        tenant_id: str,
        repo: str,
    ) -> bool:
        try:
            decoded = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
            t_art, t_tenant, t_repo, t_exp, t_sig = decoded.split("|", 4)
            if int(t_exp) < int(time.time()):
                return False
            if t_art != artifact_id or t_tenant != tenant_id.lower() or t_repo != repo.lower():
                return False
            expected = hmac.new(
                self.signing_secret.encode("utf-8"),
                f"{t_art}|{t_tenant}|{t_repo}|{t_exp}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            return hmac.compare_digest(t_sig, expected)
        except Exception:
            return False

    def maybe_prune_expired(self, *, min_interval_s: int = 3600) -> int:
        """Opportunistically prune expired artifacts when ``min_interval_s`` has elapsed."""
        now_ts = time.monotonic()
        if self._last_prune_ts > 0 and (now_ts - self._last_prune_ts) < max(1, min_interval_s):
            return 0
        self._last_prune_ts = now_ts
        try:
            return self.prune_expired()
        except Exception:
            return 0

    def prune_expired(self, *, now: datetime | None = None) -> int:
        """Delete expired binaries safely once no live reference points to a shared blob.

        Separates expired-read denial (``ref.expired``) from cleanup completion
        (``ref.cleaned_up``) so failed deletions stay eligible for a later retry
        and quota is only released once the blob is confirmed absent.
        """
        cur = now or datetime.now(timezone.utc)
        pruned = 0
        keys = self.kv.rkeys("visart:*") if hasattr(self.kv, "rkeys") else []
        loaded: list[tuple[str, ArtifactReference]] = []
        live_refs_by_blob: dict[str, int] = {}

        for k in keys:
            raw = self._read_json(k)
            if not raw:
                continue
            try:
                ref = ArtifactReference.model_validate(raw)
            except Exception:
                continue
            loaded.append((k, ref))
            if not ref.cleaned_up and not ref.expired and not self._is_expired(ref, now=cur):
                live_refs_by_blob[ref.storage_key] = live_refs_by_blob.get(ref.storage_key, 0) + 1

        reclaimed_blobs: set[str] = set()
        for k, ref in loaded:
            if ref.cleaned_up:
                continue
            if not (ref.expired or self._is_expired(ref, now=cur)):
                continue

            if live_refs_by_blob.get(ref.storage_key, 0) > 0:
                # Shared blob is still referenced by at least one live artifact; mark this ref expired & cleaned_up
                # without deleting the blob or prematurely releasing quota.
                ref.expired = True
                ref.cleaned_up = True
                self._write_json(k, ref.model_dump(mode="json"))
                continue

            blob_absent = False
            if ref.storage_key in reclaimed_blobs:
                blob_absent = True
            else:
                try:
                    with self._tenant_lock(ref.tenant_id):
                        if self._has_other_live_references(ref.storage_key, exclude_artifact_id=ref.artifact_id):
                            ref.expired = True
                            ref.cleaned_up = True
                            self._write_json(k, ref.model_dump(mode="json"))
                            continue
                        existed = self.backend.exists(ref.storage_key)
                        if not existed:
                            blob_absent = True
                        else:
                            deleted = self.backend.delete_bytes(ref.storage_key)
                            if deleted or not self.backend.exists(ref.storage_key):
                                blob_absent = True
                                reclaimed_blobs.add(ref.storage_key)
                                self._add_tenant_bytes(ref.tenant_id, -ref.byte_size)
                except Exception:
                    blob_absent = False

            if not blob_absent:
                # Deletion failed; keep cleaned_up=False so a future prune retries.
                if not ref.expired:
                    ref.expired = True
                    try:
                        self._write_json(k, ref.model_dump(mode="json"))
                    except Exception:
                        pass
                continue

            ref.expired = True
            ref.cleaned_up = True
            self._write_json(k, ref.model_dump(mode="json"))
            pruned += 1
        return pruned

    def _assert_tenant_access(
        self,
        ref: ArtifactReference,
        *,
        tenant_id: str,
        repo: str | None = None,
        pr_number: int | None = None,
    ) -> None:
        caller = (tenant_id or "default").strip().lower()
        owner = (ref.tenant_id or "default").strip().lower()
        if caller != owner:
            raise ArtifactAccessDenied("Cross-tenant access to visual artifact is forbidden.")
        if repo and ref.repo and ref.repo.lower() != repo.lower():
            raise ArtifactAccessDenied("Artifact does not belong to the requested repository.")
        if pr_number is not None and ref.pr_number and int(ref.pr_number) != int(pr_number):
            raise ArtifactAccessDenied("Artifact does not belong to the requested pull request.")

    def _is_expired(self, ref: ArtifactReference, *, now: datetime | None = None) -> bool:
        if not ref.expires_at:
            return False
        try:
            exp = datetime.fromisoformat(ref.expires_at.replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            cur = now or datetime.now(timezone.utc)
            return exp <= cur
        except ValueError:
            return False
