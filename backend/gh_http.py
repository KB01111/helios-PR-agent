"""Rate-limit-aware HTTP layer for every backend call to ``api.github.com``.

``client(**kw)`` is a drop-in replacement for ``httpx.AsyncClient(**kw)``. The
client it returns routes requests through :class:`GitHubTransport`, which only
acts on requests to ``api.github.com`` (everything else, such as LLM calls,
passes straight through):

* **Rate-limit bookkeeping**: ``X-RateLimit-*`` headers are recorded per
  credential and resource. Credentials are identified by a short SHA-256 of
  the ``Authorization`` header, never by the token itself.
* **Cooldown**: a primary-limit (``remaining: 0``) or secondary-limit
  (``Retry-After``, or the "secondary rate limit" message) 403/429 starts a
  cooldown for that credential. Until it ends, requests are answered locally
  with a synthetic ``429`` (header ``x-pr-agent-ratelimited: 1``) instead of
  being sent. Repeating requests during a secondary-limit penalty extends the
  penalty, so stopping early protects the whole installation.
* **Conditional requests**: GETs get ``If-None-Match`` from a bounded
  in-process ETag cache, and a ``304`` is turned back into the cached ``200``.
  GitHub does not count authorized ``304`` responses against the primary rate
  limit, so re-reading an unchanged PR, check runs or files is free. Callers
  that set their own ``If-None-Match`` are passed through untouched. Cache
  entries are keyed by credential because GitHub responses ``Vary`` on
  ``Authorization``.

State is per process. Each worker learns the limit from its own responses.
"""
from __future__ import annotations

import email.utils
import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

log = logging.getLogger("pr-agent.gh-http")

GITHUB_API_HOST = "api.github.com"

# Requests are refused locally until a cooldown ends; never longer than this.
_MAX_COOLDOWN_S = 3600.0
# Secondary limits without Retry-After: GitHub asks clients to wait at least a minute.
_SECONDARY_DEFAULT_S = 60.0
# Background jobs back off when a credential has fewer calls left than this.
_LOW_BUDGET_FLOOR = 200
_LOW_BUDGET_FRACTION = 0.05

_ETAG_MAX_ENTRIES = 1024
_ETAG_MAX_BODY_BYTES = 2 * 1024 * 1024

LOCAL_RATELIMIT_HEADER = "x-pr-agent-ratelimited"
ETAG_REPLAY_HEADER = "x-pr-agent-etag-replay"

_REAL_ASYNC_CLIENT = httpx.AsyncClient


@dataclass
class _Bucket:
    limit: int | None = None
    remaining: int | None = None
    reset_at: float | None = None
    used: int | None = None
    cooldown_until: float = 0.0
    cooldown_reason: str = ""
    requests: int = 0
    etag_hits: int = 0
    local_refusals: int = 0
    updated_at: float = field(default_factory=time.time)


@dataclass
class _CachedResponse:
    etag: str
    headers: list[tuple[bytes, bytes]]
    body: bytes


_lock = threading.Lock()
_buckets: dict[str, _Bucket] = {}
_etags: OrderedDict[tuple[str, str, str], _CachedResponse] = OrderedDict()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def credential_id(authorization: str | None) -> str:
    """Stable, non-reversible id for the credential in an ``Authorization`` header."""
    raw = (authorization or "").strip()
    if not raw:
        return "anon"
    scheme, _, token = raw.partition(" ")
    token = token.strip() or scheme
    # App JWTs are re-signed on every call; group them so their limit is tracked.
    if token.startswith("eyJ") and token.count(".") == 2:
        return "app-jwt"
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def token_credential_id(token: str | None) -> str:
    return credential_id(f"Bearer {token}" if token else "")


def _resource_for(path: str) -> str:
    if path.startswith("/search/"):
        return "search"
    if path.startswith("/graphql"):
        return "graphql"
    return "core"


def _bucket_key(cred: str, resource: str) -> str:
    return f"{cred}:{resource}"


def _int_header(headers: httpx.Headers, name: str) -> int | None:
    try:
        raw = headers.get(name)
        return int(raw) if raw is not None and str(raw).strip() != "" else None
    except (TypeError, ValueError):
        return None


def _is_github(request: httpx.Request) -> bool:
    return request.url.host == GITHUB_API_HOST


def _get_bucket(key: str) -> _Bucket:
    bucket = _buckets.get(key)
    if bucket is None:
        bucket = _buckets[key] = _Bucket()
    return bucket


def _is_secondary_message(body: bytes) -> bool:
    low = body[:2048].lower()
    return b"secondary rate limit" in low or b"abuse detection" in low


def _retry_after_seconds(headers: httpx.Headers, now: float) -> float | None:
    """Parse ``Retry-After`` as delta-seconds or an RFC 7231 HTTP-date."""
    raw = headers.get("retry-after")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        secs = int(text)
        return float(max(1, secs)) if secs >= 0 else None
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt is None:
            return None
        return max(1.0, dt.timestamp() - now)
    except (TypeError, ValueError, OverflowError):
        return None


def _cooldown_seconds(resp: httpx.Response, body: bytes, now: float) -> tuple[float, str] | None:
    """How long to stop calling GitHub after this response, or ``None``."""
    if resp.status_code not in (403, 429):
        return None
    retry_after = _retry_after_seconds(resp.headers, now)
    if retry_after is not None:
        return retry_after, "retry-after"
    remaining = _int_header(resp.headers, "x-ratelimit-remaining")
    reset = _int_header(resp.headers, "x-ratelimit-reset")
    if remaining == 0 and reset is not None:
        return max(1.0, reset - now + 1.0), "primary"
    if _is_secondary_message(body):
        return _SECONDARY_DEFAULT_S, "secondary"
    if resp.status_code == 429:
        return _SECONDARY_DEFAULT_S, "429"
    return None


def _record(key: str, resp: httpx.Response, body: bytes | None, now: float) -> None:
    headers = resp.headers
    with _lock:
        bucket = _get_bucket(key)
        bucket.requests += 1
        bucket.updated_at = now
        limit = _int_header(headers, "x-ratelimit-limit")
        remaining = _int_header(headers, "x-ratelimit-remaining")
        reset = _int_header(headers, "x-ratelimit-reset")
        used = _int_header(headers, "x-ratelimit-used")
        if limit is not None:
            bucket.limit = limit
        if remaining is not None:
            bucket.remaining = remaining
        if reset is not None:
            bucket.reset_at = float(reset)
        if used is not None:
            bucket.used = used
    cooldown = _cooldown_seconds(resp, body or b"", now)
    if cooldown is not None:
        seconds, reason = cooldown
        seconds = min(seconds, _MAX_COOLDOWN_S)
        with _lock:
            bucket = _get_bucket(key)
            until = now + seconds
            if until > bucket.cooldown_until:
                bucket.cooldown_until = until
                bucket.cooldown_reason = reason
        log.warning(
            "gh_http: GitHub rate limit hit (%s, credential %s); pausing calls for %ds",
            reason,
            key,
            int(seconds),
        )


def _active_cooldown(key: str, now: float) -> float:
    with _lock:
        bucket = _buckets.get(key)
        if bucket and bucket.cooldown_until > now:
            return bucket.cooldown_until - now
    return 0.0


def _local_429(request: httpx.Request, wait_s: float) -> httpx.Response:
    retry = max(1, int(wait_s + 0.999))
    body = json.dumps(
        {
            "message": "API rate limit cooldown active; request not sent to GitHub",
            "retry_after": retry,
        }
    ).encode("utf-8")
    return httpx.Response(
        429,
        headers={
            "content-type": "application/json",
            "retry-after": str(retry),
            LOCAL_RATELIMIT_HEADER: "1",
        },
        content=body,
        request=request,
    )


class _TeeStream(httpx.AsyncByteStream):
    """Pass the raw body through while keeping a bounded copy for the ETag cache."""

    def __init__(self, inner: Any, on_complete: Callable[[bytes], None]) -> None:
        self._inner = inner
        self._on_complete = on_complete
        self._chunks: list[bytes] | None = []
        self._size = 0

    async def __aiter__(self):  # type: ignore[override]
        async for chunk in self._inner:
            if self._chunks is not None:
                self._size += len(chunk)
                if self._size > _ETAG_MAX_BODY_BYTES:
                    self._chunks = None
                else:
                    self._chunks.append(chunk)
            yield chunk
        if self._chunks is not None:
            try:
                self._on_complete(b"".join(self._chunks))
            except Exception as exc:  # pragma: no cover - cache is best effort
                log.debug("gh_http: etag cache store failed (%s)", type(exc).__name__)
            self._chunks = None

    async def aclose(self) -> None:
        close = getattr(self._inner, "aclose", None)
        if close is not None:
            await close()


def _store_etag(cache_key: tuple[str, str, str], etag: str, headers: httpx.Headers, body: bytes) -> None:
    with _lock:
        _etags[cache_key] = _CachedResponse(etag=etag, headers=list(headers.raw), body=body)
        _etags.move_to_end(cache_key)
        while len(_etags) > _ETAG_MAX_ENTRIES:
            _etags.popitem(last=False)


def _cached_etag(cache_key: tuple[str, str, str]) -> _CachedResponse | None:
    with _lock:
        hit = _etags.get(cache_key)
        if hit is not None:
            _etags.move_to_end(cache_key)
        return hit


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


class GitHubTransport(httpx.AsyncBaseTransport):
    """Wraps another async transport; only ``api.github.com`` requests are managed."""

    def __init__(self, inner: httpx.AsyncBaseTransport | None = None) -> None:
        self._inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not _is_github(request):
            return await self._inner.handle_async_request(request)

        now = time.time()
        cred = credential_id(request.headers.get("authorization"))
        key = _bucket_key(cred, _resource_for(request.url.path))
        wait = _active_cooldown(key, now)
        if wait > 0:
            with _lock:
                _get_bucket(key).local_refusals += 1
            return _local_429(request, wait)

        cache_key: tuple[str, str, str] | None = None
        cached: _CachedResponse | None = None
        if request.method == "GET" and "if-none-match" not in request.headers:
            cache_key = (cred, str(request.url), request.headers.get("accept", ""))
            cached = _cached_etag(cache_key)
            if cached is not None:
                request.headers["If-None-Match"] = cached.etag

        response = await self._inner.handle_async_request(request)

        if response.status_code in (403, 429):
            body = await response.aread()
            _record(key, response, body, time.time())
            return response
        _record(key, response, None, time.time())

        if cache_key is None:
            return response
        if response.status_code == 304 and cached is not None:
            await response.aclose()
            with _lock:
                _get_bucket(key).etag_hits += 1
            headers = httpx.Headers(cached.headers)
            headers[ETAG_REPLAY_HEADER] = "1"
            return httpx.Response(
                200,
                headers=headers,
                stream=httpx.ByteStream(cached.body),
                request=request,
                extensions=response.extensions,
            )
        etag = response.headers.get("etag")
        if response.status_code == 200 and etag:
            headers = response.headers.copy()
            return httpx.Response(
                response.status_code,
                headers=response.headers,
                stream=_TeeStream(response.stream, lambda body: _store_etag(cache_key, etag, headers, body)),
                request=request,
                extensions=response.extensions,
            )
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


class _GitHubClient(_REAL_ASYNC_CLIENT):
    def _transport_for_url(self, url: httpx.URL) -> httpx.AsyncBaseTransport:
        # HTTPX selects and owns the transport, including proxy mounts and
        # NO_PROXY exceptions. Wrap only the request dispatch to GitHub.
        transport = super()._transport_for_url(url)
        return GitHubTransport(transport) if url.host == GITHUB_API_HOST else transport


def client(**kwargs: Any) -> httpx.AsyncClient:
    """``httpx.AsyncClient`` whose GitHub requests are rate-limit aware.

    When ``httpx.AsyncClient`` has been replaced (test doubles), the
    replacement is called with the original arguments unchanged.
    """
    factory = httpx.AsyncClient
    if factory is not _REAL_ASYNC_CLIENT:
        return factory(**kwargs)
    return _GitHubClient(**kwargs)


# ---------------------------------------------------------------------------
# Introspection for callers and /health
# ---------------------------------------------------------------------------


def cooldown_remaining(token: str | None = None, *, resource: str = "core") -> float:
    """Seconds until GitHub calls with ``token`` may resume (``0`` when allowed).

    Without a token, the longest cooldown across all credentials is returned.
    """
    now = time.time()
    if token is not None:
        return _active_cooldown(_bucket_key(token_credential_id(token), resource), now)
    with _lock:
        waits = [b.cooldown_until - now for b in _buckets.values() if b.cooldown_until > now]
    return max(waits, default=0.0)


def _low(bucket: _Bucket, now: float) -> bool:
    if bucket.cooldown_until > now:
        return True
    if bucket.remaining is None or bucket.limit is None:
        return False
    if bucket.reset_at is not None and bucket.reset_at <= now:
        return False  # the window has reset since we last heard
    floor = max(_LOW_BUDGET_FLOOR if bucket.limit >= 1000 else 0, int(bucket.limit * _LOW_BUDGET_FRACTION))
    return bucket.remaining < floor


def background_budget_ok(token: str | None = None) -> bool:
    """False when optional background GitHub work should wait.

    With ``token``, only that credential is checked; otherwise any low or
    cooling-down credential makes this False.
    """
    now = time.time()
    with _lock:
        if token is not None:
            bucket = _buckets.get(_bucket_key(token_credential_id(token), "core"))
            return not (bucket and _low(bucket, now))
        return not any(_low(b, now) for k, b in _buckets.items() if k.endswith(":core"))


def snapshot() -> dict[str, Any]:
    """Rate-limit state per credential (hashed ids only) for health output."""
    now = time.time()
    rows = []
    with _lock:
        for key, b in sorted(_buckets.items()):
            cred, _, resource = key.rpartition(":")
            rows.append(
                {
                    "credential": cred,
                    "resource": resource,
                    "limit": b.limit,
                    "remaining": b.remaining,
                    "reset_in_s": max(0, int(b.reset_at - now)) if b.reset_at else None,
                    "cooldown_s": max(0, int(b.cooldown_until - now)) if b.cooldown_until > now else 0,
                    "cooldown_reason": b.cooldown_reason if b.cooldown_until > now else "",
                    "requests": b.requests,
                    "etag_hits": b.etag_hits,
                    "local_refusals": b.local_refusals,
                    "low": _low(b, now),
                }
            )
        cache_entries = len(_etags)
    return {
        "buckets": rows,
        "etag_cache_entries": cache_entries,
        "cooling_down": any(r["cooldown_s"] > 0 for r in rows),
        "background_budget_ok": not any(r["low"] for r in rows if r["resource"] == "core"),
    }


def is_local_ratelimit(resp: Any) -> bool:
    headers = getattr(resp, "headers", None)
    try:
        return bool(headers and headers.get(LOCAL_RATELIMIT_HEADER) == "1")
    except Exception:
        return False


def reset_state() -> None:
    """Forget all rate-limit and ETag state (tests)."""
    with _lock:
        _buckets.clear()
        _etags.clear()
