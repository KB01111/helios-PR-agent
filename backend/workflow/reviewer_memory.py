"""Measured reviewer performance (standalone, stdlib + pydantic only).

Reviewer memory is *metrics only; record() accepts outcomes only, no
instruction text field exists*. Recorded outcomes are measurements of what
happened after a finding was judged, never instructions: nothing recorded
here can mark a finding correct. ``routing_hints()`` and
``routing_influences()`` may only influence validation order, waiting,
specialist activation priority, model selection preference, and budget
allocation — NEVER correctness or validation bypass.

Pure and deterministic given the recorded outcomes -- no store/redis/LLM
required at import time (optional persistence via ``save_to_store`` /
``load_from_store``).
"""

from __future__ import annotations

import logging
import math
import re
import statistics
import time
from contextlib import nullcontext
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

log = logging.getLogger("pr-agent.reviewer_memory")

__all__ = [
    "DIMENSIONS",
    "STORE_KEY",
    "ReviewerStats",
    "ReviewerMemory",
    "store_key_for_tenant",
    "record_outcome_to_store",
]

Outcome = Literal["confirmed", "false_positive", "duplicate", "unresolved"]

_OUTCOMES = frozenset({"confirmed", "false_positive", "duplicate", "unresolved"})
_TENANT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_MAX_KEY_LEN = 200
_MAX_LATENCY_SAMPLES = 256
_MAX_KEYS_PER_DIMENSION = 500

#: Tracked reputation dimensions.
DIMENSIONS: tuple[str, ...] = (
    "provider",
    "external_reviewer",
    "specialist_role",
    "model",
    "repo",
    "language",
    "category",
    "risk_class",
)

_DIMENSIONS_SET = frozenset(DIMENSIONS)

#: Store key for optional snapshot persistence.
STORE_KEY = "wfrepmem:snapshot"

#: Minimum samples before a provider can earn a non-"normal" hint.
_MIN_SAMPLES_FOR_HINT = 5
_HIGH_PRECISION = 0.9
_HIGH_MAX_DUPLICATE_RATE = 0.05  # strict: high requires dup_rate < this
_LOW_PRECISION = 0.5  # precision < this (with enough samples) is "low"
_LOW_MIN_DUPLICATE_RATE = 0.2  # dup_rate >= this (with enough samples) is "low"
_DEFAULT_PRIOR_ALPHA = 2.0
_DEFAULT_PRIOR_BETA = 2.0


class ReviewerStats(BaseModel):
    provider: str
    confirmed_unique: int = Field(default=0, ge=0)
    false_positives: int = Field(default=0, ge=0)
    duplicates: int = Field(default=0, ge=0)
    total: int = Field(default=0, ge=0)
    median_latency_s: float | None = None
    last_seen_at: float | None = None
    repair_useful_count: int = Field(default=0, ge=0)
    repair_total_count: int = Field(default=0, ge=0)
    known_cost_usd: float = Field(default=0.0, ge=0.0)
    unknown_cost_count: int = Field(default=0, ge=0)


def _clean_dim_key(value: Any) -> str:
    cleaned = _CONTROL_CHARS_RE.sub("", str(value or "")).strip()
    return cleaned[:_MAX_KEY_LEN]


def _validate_timestamp(at: float | None) -> float:
    ts = float(at) if at is not None else time.time()
    if not math.isfinite(ts) or ts < 0:
        raise ValueError("at must be finite and >= 0")
    return ts


def _validate_dimension(dimension: str) -> str:
    dim = str(dimension or "").strip().lower()
    if dim not in _DIMENSIONS_SET:
        raise ValueError(
            f"dimension must be one of {list(DIMENSIONS)}, got {dimension!r}"
        )
    return dim


def _resolve_store(store_mod: Any | None) -> Any:
    if store_mod is not None:
        return store_mod
    try:  # cwd=backend
        import store as default_store  # type: ignore[import-not-found]
        return default_store
    except ImportError:
        from backend import store as default_store  # type: ignore[no-redef]
        return default_store


class ReviewerMemory:
    """metrics only; record() accepts outcomes only, no instruction text field exists

    Outcomes are measured results (``confirmed`` / ``false_positive`` /
    ``duplicate`` / ``unresolved``), not text instructions. Routing hints and
    influences derived from these metrics NEVER mark a finding correct and
    NEVER bypass validation; they only affect validation order, waiting,
    specialist priority, model selection preference, and budget weighting.
    """

    def __init__(self) -> None:
        self._stats: dict[str, ReviewerStats] = {}
        self._latencies: dict[str, list[float]] = {}
        self._dimensions: dict[str, dict[str, ReviewerStats]] = {
            dim: (self._stats if dim == "provider" else {}) for dim in DIMENSIONS
        }
        self._dim_latencies: dict[str, dict[str, list[float]]] = {
            dim: (self._latencies if dim == "provider" else {}) for dim in DIMENSIONS
        }

    def _update_bucket(
        self,
        dimension: str,
        key: str,
        *,
        outcome: Outcome,
        latency_s: float | None = None,
        repair_useful: bool | None = None,
        cost_usd: float | None = None,
        cost_unknown: bool = False,
        at: float,
    ) -> ReviewerStats:
        buckets = self._dimensions[dimension]
        lat_map = self._dim_latencies[dimension]
        stats = buckets.get(key)
        if stats is None:
            stats = ReviewerStats(provider=key)
            buckets[key] = stats
            lat_map[key] = []

        stats.total += 1
        if outcome == "confirmed":
            stats.confirmed_unique += 1
        elif outcome == "false_positive":
            stats.false_positives += 1
        elif outcome == "duplicate":
            stats.duplicates += 1
        # "unresolved" counts toward total only.

        if latency_s is not None:
            samples = lat_map[key]
            samples.append(float(latency_s))
            if len(samples) > _MAX_LATENCY_SAMPLES:
                del samples[:-_MAX_LATENCY_SAMPLES]
            stats.median_latency_s = float(statistics.median(samples))

        if repair_useful is not None:
            stats.repair_total_count += 1
            if repair_useful:
                stats.repair_useful_count += 1

        if cost_usd is not None:
            stats.known_cost_usd = round(stats.known_cost_usd + float(cost_usd), 8)
        elif cost_unknown:
            stats.unknown_cost_count += 1

        stats.last_seen_at = at
        if len(buckets) > _MAX_KEYS_PER_DIMENSION:
            self._evict_oldest_key(dimension, protect_key=key)
        return stats.model_copy(deep=True)

    def _evict_oldest_key(self, dimension: str, *, protect_key: str) -> None:
        buckets = self._dimensions[dimension]
        lat_map = self._dim_latencies[dimension]
        excess = len(buckets) - _MAX_KEYS_PER_DIMENSION
        if excess <= 0:
            return
        candidates = sorted(
            (k for k in buckets if k != protect_key),
            key=lambda k: (
                buckets[k].last_seen_at if buckets[k].last_seen_at is not None else -1.0,
                buckets[k].total,
                k,
            ),
        )
        for victim in candidates[:excess]:
            buckets.pop(victim, None)
            lat_map.pop(victim, None)

    # -- recording ----------------------------------------------------------
    def record(
        self,
        provider: str,
        *,
        outcome: Outcome,
        latency_s: float | None = None,
        at: float | None = None,
    ) -> ReviewerStats:
        """Record one measured outcome for ``provider``; returns updated stats."""
        name = _clean_dim_key(provider)
        if not name:
            raise ValueError("provider must be a non-empty string")
        if outcome not in _OUTCOMES:
            raise ValueError(
                f"outcome must be one of {sorted(_OUTCOMES)}, got {outcome!r}"
            )
        if latency_s is not None:
            lat_val = float(latency_s)
            if not math.isfinite(lat_val) or lat_val < 0:
                raise ValueError("latency_s must be finite and >= 0")
        ts = _validate_timestamp(at)
        return self._update_bucket(
            "provider",
            name,
            outcome=outcome,
            latency_s=latency_s,
            at=ts,
        )

    def record_detailed(
        self,
        *,
        outcome: Outcome,
        provider: str | None = None,
        external_reviewer: str | None = None,
        specialist_role: str | None = None,
        model: str | None = None,
        repo: str | None = None,
        language: str | None = None,
        category: str | None = None,
        risk_class: str | None = None,
        latency_s: float | None = None,
        repair_useful: bool | None = None,
        cost_usd: float | None = None,
        cost_unknown: bool = False,
        at: float | None = None,
    ) -> dict[str, ReviewerStats]:
        """Record one measured outcome across all provided reputation dimensions.

        Metrics only: accepts outcomes, latencies, repair usefulness, and cost
        accounting; no instruction text field exists.
        """
        if outcome not in _OUTCOMES:
            raise ValueError(
                f"outcome must be one of {sorted(_OUTCOMES)}, got {outcome!r}"
            )
        if latency_s is not None:
            lat_val = float(latency_s)
            if not math.isfinite(lat_val) or lat_val < 0:
                raise ValueError("latency_s must be finite and >= 0")
        if cost_usd is not None:
            cost_val = float(cost_usd)
            if not math.isfinite(cost_val) or cost_val < 0:
                raise ValueError("cost_usd must be finite and >= 0")

        dim_values: dict[str, str] = {}
        raw_dims = {
            "provider": provider,
            "external_reviewer": external_reviewer,
            "specialist_role": specialist_role,
            "model": model,
            "repo": repo,
            "language": language,
            "category": category,
            "risk_class": risk_class,
        }
        for dim, val in raw_dims.items():
            cleaned = _clean_dim_key(val)
            if cleaned:
                dim_values[dim] = cleaned

        if not dim_values:
            raise ValueError("at least one dimension value must be provided")

        ts = _validate_timestamp(at)
        updated: dict[str, ReviewerStats] = {}
        for dim, key in dim_values.items():
            updated[dim] = self._update_bucket(
                dim,
                key,
                outcome=outcome,
                latency_s=latency_s,
                repair_useful=repair_useful,
                cost_usd=cost_usd,
                cost_unknown=cost_unknown,
                at=ts,
            )
        return updated

    # -- metrics --------------------------------------------------------------
    def get_stats(self, provider: str) -> ReviewerStats | None:
        stats = self._stats.get(str(provider).strip())
        return None if stats is None else stats.model_copy(deep=True)

    def get_dimension_stats(self, dimension: str, key: str) -> ReviewerStats | None:
        dim = _validate_dimension(dimension)
        stats = self._dimensions[dim].get(str(key).strip())
        return None if stats is None else stats.model_copy(deep=True)

    def precision(self, provider: str, *, dimension: str = "provider") -> float | None:
        """confirmed / (confirmed + false_positives); None if denominator 0."""
        dim = _validate_dimension(dimension)
        stats = self._dimensions[dim].get(str(provider).strip())
        if stats is None:
            return None
        denom = stats.confirmed_unique + stats.false_positives
        if denom == 0:
            return None
        return stats.confirmed_unique / denom

    def smoothed_precision(
        self,
        key: str,
        *,
        dimension: str = "provider",
        prior_alpha: float = _DEFAULT_PRIOR_ALPHA,
        prior_beta: float = _DEFAULT_PRIOR_BETA,
    ) -> float | None:
        """Conservative Beta/Laplace smoothed precision for ``key``.

        Computes ``(confirmed_unique + prior_alpha) /
        (confirmed_unique + false_positives + prior_alpha + prior_beta)``.
        Returns ``None`` if ``key`` has never been observed in ``dimension``.
        """
        if float(prior_alpha) <= 0 or float(prior_beta) <= 0:
            raise ValueError("prior_alpha and prior_beta must be > 0")
        dim = _validate_dimension(dimension)
        stats = self._dimensions[dim].get(str(key).strip())
        if stats is None:
            return None
        alpha = float(prior_alpha)
        beta = float(prior_beta)
        return (stats.confirmed_unique + alpha) / (
            stats.confirmed_unique + stats.false_positives + alpha + beta
        )

    def duplicate_rate(self, provider: str, *, dimension: str = "provider") -> float | None:
        """duplicates / total; None if no samples recorded."""
        dim = _validate_dimension(dimension)
        stats = self._dimensions[dim].get(str(provider).strip())
        if stats is None or stats.total == 0:
            return None
        return stats.duplicates / stats.total

    def repair_usefulness_rate(
        self, key: str, *, dimension: str = "provider"
    ) -> float | None:
        """repair_useful_count / repair_total_count; None if denominator 0."""
        dim = _validate_dimension(dimension)
        stats = self._dimensions[dim].get(str(key).strip())
        if stats is None or stats.repair_total_count == 0:
            return None
        return stats.repair_useful_count / stats.repair_total_count

    def snapshot(self) -> dict[str, dict]:
        """Provider -> stats dict (copies; safe for the caller to mutate)."""
        return {name: stats.model_dump() for name, stats in self._stats.items()}

    def dimension_snapshot(self, dimension: str) -> dict[str, dict]:
        """Key -> stats dict for one dimension (copies; safe to mutate)."""
        dim = _validate_dimension(dimension)
        return {
            name: stats.model_dump() for name, stats in self._dimensions[dim].items()
        }

    # -- persistence ---------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        """Serialize all dimensions and latency samples to a plain JSON dict."""
        return {
            "version": 2,
            "dimensions": {
                dim: {
                    name: stats.model_dump()
                    for name, stats in self._dimensions[dim].items()
                }
                for dim in DIMENSIONS
            },
            "latencies": {
                dim: {
                    name: list(vals) for name, vals in self._dim_latencies[dim].items()
                }
                for dim in DIMENSIONS
            },
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> ReviewerMemory:
        """Reconstruct a ``ReviewerMemory`` instance from ``to_dict()`` output.

        Tolerates corrupt or partially malformed entries by skipping invalid
        records and sanitizing non-finite numeric fields instead of crashing.
        """
        mem = cls()
        if not isinstance(payload, dict):
            return mem
        dims_data = payload.get("dimensions")
        lats_data = payload.get("latencies") if isinstance(payload.get("latencies"), dict) else {}
        if isinstance(dims_data, dict):
            for dim in DIMENSIONS:
                raw_bucket = dims_data.get(dim)
                if not isinstance(raw_bucket, dict):
                    continue
                raw_lats = lats_data.get(dim) if isinstance(lats_data.get(dim), dict) else {}
                for raw_name, raw_stats in raw_bucket.items():
                    name = _clean_dim_key(raw_name)
                    if not name or not isinstance(raw_stats, dict):
                        continue
                    try:
                        stats = ReviewerStats.model_validate(raw_stats)
                    except (ValidationError, ValueError, TypeError) as exc:
                        log.warning(
                            "reviewer_memory: skipping malformed %s/%s (%s)",
                            dim,
                            name,
                            type(exc).__name__,
                        )
                        continue
                    # Repair non-finite floats or inconsistent totals from corrupt snapshots.
                    if stats.median_latency_s is not None and (
                        not math.isfinite(stats.median_latency_s) or stats.median_latency_s < 0
                    ):
                        stats.median_latency_s = None
                    if stats.last_seen_at is not None and (
                        not math.isfinite(stats.last_seen_at) or stats.last_seen_at < 0
                    ):
                        stats.last_seen_at = None
                    if not math.isfinite(stats.known_cost_usd) or stats.known_cost_usd < 0:
                        stats.known_cost_usd = 0.0
                    min_total = stats.confirmed_unique + stats.false_positives + stats.duplicates
                    if stats.total < min_total:
                        stats.total = min_total
                    if stats.repair_total_count < stats.repair_useful_count:
                        stats.repair_total_count = stats.repair_useful_count

                    lat_list = raw_lats.get(raw_name)
                    clean_lats: list[float] = []
                    if isinstance(lat_list, list):
                        for x in lat_list[-_MAX_LATENCY_SAMPLES:]:
                            try:
                                val = float(x)
                            except (TypeError, ValueError):
                                continue
                            if math.isfinite(val) and val >= 0:
                                clean_lats.append(val)
                    mem._dimensions[dim][name] = stats
                    mem._dim_latencies[dim][name] = clean_lats
                    if len(mem._dimensions[dim]) > _MAX_KEYS_PER_DIMENSION:
                        mem._evict_oldest_key(dim, protect_key=name)
        return mem

    def save_to_store(
        self,
        store_mod: Any = None,
        *,
        key: str = STORE_KEY,
        ex: int | None = None,
    ) -> bool:
        """Persist reputation snapshot to ``store_mod`` under ``wfrepmem:snapshot``."""
        mod = _resolve_store(store_mod)
        return bool(mod.rset_json(key, self.to_dict(), ex=ex))

    @classmethod
    def load_from_store(
        cls,
        store_mod: Any = None,
        *,
        key: str = STORE_KEY,
    ) -> ReviewerMemory:
        """Load persisted reputation snapshot from ``store_mod``."""
        mod = _resolve_store(store_mod)
        raw = mod.rget_json(key)
        if not isinstance(raw, dict):
            return cls()
        return cls.from_dict(raw)

    # -- routing ----------------------------------------------------------------
    def routing_hints(self, *, min_samples: int = _MIN_SAMPLES_FOR_HINT) -> dict[str, dict]:
        """Pure validation-order hints from measured metrics.

        Returns ``provider -> {"validation_priority": ..., "suggested_quiet_trust": bool}``:

        - ``"high"``: ``confirmed_unique + false_positives >= min_samples``,
          precision >= 0.9 and duplicate rate < 0.05.
        - ``"low"``: ``confirmed_unique + false_positives >= min_samples`` with
          precision < 0.5, OR ``total >= min_samples`` with duplicate rate >= 0.2.
        - ``"normal"``: everything else (including insufficient judged samples).

        ``suggested_quiet_trust`` is True only for ``"high"``. These hints
        NEVER mark a finding correct -- they only affect validation order
        and waiting.
        """
        threshold = max(1, int(min_samples))
        hints: dict[str, dict] = {}
        for name, stats in self._stats.items():
            priority = "normal"
            judged = stats.confirmed_unique + stats.false_positives
            prec = self.precision(name)
            dup = self.duplicate_rate(name)
            if (
                judged >= threshold
                and stats.total >= threshold
                and prec is not None
                and prec >= _HIGH_PRECISION
                and dup is not None
                and dup < _HIGH_MAX_DUPLICATE_RATE
            ):
                priority = "high"
            elif (judged >= threshold and prec is not None and prec < _LOW_PRECISION) or (
                stats.total >= threshold
                and dup is not None
                and dup >= _LOW_MIN_DUPLICATE_RATE
            ):
                priority = "low"
            hints[name] = {
                "validation_priority": priority,
                "suggested_quiet_trust": priority == "high",
            }
        return hints

    def routing_influences(
        self,
        provider_or_role: str,
        *,
        dimension: str = "provider",
        min_samples: int = _MIN_SAMPLES_FOR_HINT,
        prior_alpha: float = _DEFAULT_PRIOR_ALPHA,
        prior_beta: float = _DEFAULT_PRIOR_BETA,
    ) -> dict[str, Any]:
        """Return bounded routing influences for one provider, role, model, or slice.

        Reputation influences validation order, collection window multiplier,
        specialist activation priority, model selection preference, and budget
        weight. ``can_bypass_validation`` is ALWAYS ``False``: reputation never
        overrides evidence or bypasses validation.
        """
        dim = _validate_dimension(dimension)
        name = str(provider_or_role or "").strip()
        threshold = max(1, int(min_samples))
        stats = self._dimensions[dim].get(name)

        if stats is None:
            return {
                "key": name,
                "dimension": dim,
                "sample_count": 0,
                "judged_count": 0,
                "sufficient_samples": False,
                "raw_precision": None,
                "smoothed_precision": None,
                "duplicate_rate": None,
                "repair_usefulness_rate": None,
                "validation_priority": "normal",
                "validation_order_rank": 2,
                "collection_window_multiplier": 1.0,
                "specialist_activation_priority": 1.0,
                "model_selection_preference": "neutral",
                "budget_weight": 1.0,
                "can_bypass_validation": False,
            }

        judged = stats.confirmed_unique + stats.false_positives
        raw_prec = self.precision(name, dimension=dim)
        smoothed = self.smoothed_precision(
            name, dimension=dim, prior_alpha=prior_alpha, prior_beta=prior_beta
        )
        dup = self.duplicate_rate(name, dimension=dim)
        repair_rate = self.repair_usefulness_rate(name, dimension=dim)
        sufficient = judged >= threshold

        priority = "normal"
        order_rank = 2
        window_mult = 1.0
        specialist_priority = 1.0
        model_pref = "neutral"
        budget_weight = 1.0

        if (
            sufficient
            and smoothed is not None
            and raw_prec is not None
            and raw_prec >= _HIGH_PRECISION
            and smoothed >= 0.75
            and dup is not None
            and dup < _HIGH_MAX_DUPLICATE_RATE
        ):
            priority = "high"
            order_rank = 1
            window_mult = 1.25
            specialist_priority = 1.25
            model_pref = "preferred"
            budget_weight = 1.2
        elif (
            (sufficient and raw_prec is not None and raw_prec < _LOW_PRECISION)
            or (
                stats.total >= threshold
                and dup is not None
                and dup >= _LOW_MIN_DUPLICATE_RATE
            )
        ):
            priority = "low"
            order_rank = 3
            window_mult = 0.75
            specialist_priority = 0.75
            model_pref = "deprioritized"
            budget_weight = 0.7

        return {
            "key": name,
            "dimension": dim,
            "sample_count": stats.total,
            "judged_count": judged,
            "sufficient_samples": sufficient,
            "raw_precision": raw_prec,
            "smoothed_precision": smoothed,
            "duplicate_rate": dup,
            "repair_usefulness_rate": repair_rate,
            "validation_priority": priority,
            "validation_order_rank": order_rank,
            "collection_window_multiplier": window_mult,
            "specialist_activation_priority": specialist_priority,
            "model_selection_preference": model_pref,
            "budget_weight": budget_weight,
            "can_bypass_validation": False,
        }


def store_key_for_tenant(tenant_id: str | None = None) -> str:
    """Return the persisted reputation snapshot key matching ``GET /workflow/reputation``."""
    tid = str(tenant_id or "").strip()
    if not tid or tid.lower() == "default":
        return STORE_KEY
    if not _TENANT_RE.fullmatch(tid) or tid in (".", ".."):
        raise ValueError(f"invalid tenant_id: {tenant_id!r}")
    return f"wfrepmem:tenant:{tid.lower()}"


def record_outcome_to_store(
    *,
    outcome: Outcome,
    provider: str | None = None,
    external_reviewer: str | None = None,
    specialist_role: str | None = None,
    model: str | None = None,
    repo: str | None = None,
    language: str | None = None,
    category: str | None = None,
    risk_class: str | None = None,
    latency_s: float | None = None,
    repair_useful: bool | None = None,
    cost_usd: float | None = None,
    cost_unknown: bool = False,
    tenant_id: str | None = None,
    store_mod: Any = None,
) -> bool:
    """Load, update, and persist a measured reviewer outcome under a per-key lock."""
    mod = _resolve_store(store_mod)
    key = store_key_for_tenant(tenant_id)
    lock_fn = getattr(mod, "key_lock", None) or getattr(mod, "lock", None)
    ctx = lock_fn(f"wfrepmem-lock:{key}") if callable(lock_fn) else nullcontext()
    with ctx:
        mem = ReviewerMemory.load_from_store(mod, key=key)
        mem.record_detailed(
            outcome=outcome,
            provider=provider,
            external_reviewer=external_reviewer,
            specialist_role=specialist_role,
            model=model,
            repo=repo,
            language=language,
            category=category,
            risk_class=risk_class,
            latency_s=latency_s,
            repair_useful=repair_useful,
            cost_usd=cost_usd,
            cost_unknown=cost_unknown,
        )
        return mem.save_to_store(mod, key=key)
