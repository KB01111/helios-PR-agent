"""Measured reviewer performance (standalone, stdlib + pydantic only).

Reviewer memory is *metrics only; record() accepts outcomes only, no
instruction text field exists*. Recorded outcomes are measurements of what
happened after a finding was judged, never instructions: nothing recorded
here can mark a finding correct. ``routing_hints()`` may only influence
validation order / waiting (which providers' findings are validated first,
or quietly trusted enough not to block on), never correctness.

Pure and deterministic given the recorded outcomes -- no store/redis/LLM.
"""

from __future__ import annotations

import statistics
import time
from typing import Literal

from pydantic import BaseModel

__all__ = ["ReviewerStats", "ReviewerMemory"]

Outcome = Literal["confirmed", "false_positive", "duplicate", "unresolved"]

_OUTCOMES = frozenset({"confirmed", "false_positive", "duplicate", "unresolved"})

#: Minimum samples before a provider can earn a non-"normal" hint.
_MIN_SAMPLES_FOR_HINT = 5
_HIGH_PRECISION = 0.9
_HIGH_MAX_DUPLICATE_RATE = 0.05  # strict: high requires dup_rate < this
_LOW_PRECISION = 0.5  # precision < this (with enough samples) is "low"
_LOW_MIN_DUPLICATE_RATE = 0.2  # dup_rate >= this (with enough samples) is "low"


class ReviewerStats(BaseModel):
    provider: str
    confirmed_unique: int = 0
    false_positives: int = 0
    duplicates: int = 0
    total: int = 0
    median_latency_s: float | None = None
    last_seen_at: float | None = None


class ReviewerMemory:
    """metrics only; record() accepts outcomes only, no instruction text field exists

    Outcomes are measured results (``confirmed`` / ``false_positive`` /
    ``duplicate`` / ``unresolved``), not text instructions. Routing hints
    derived from these metrics NEVER mark a finding correct; they only
    affect validation order and waiting.
    """

    def __init__(self) -> None:
        self._stats: dict[str, ReviewerStats] = {}
        self._latencies: dict[str, list[float]] = {}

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
        name = str(provider or "").strip()
        if not name:
            raise ValueError("provider must be a non-empty string")
        if outcome not in _OUTCOMES:
            raise ValueError(
                f"outcome must be one of {sorted(_OUTCOMES)}, got {outcome!r}"
            )
        if latency_s is not None and float(latency_s) < 0:
            raise ValueError("latency_s must be >= 0")
        stats = self._stats.get(name)
        if stats is None:
            stats = ReviewerStats(provider=name)
            self._stats[name] = stats
            self._latencies[name] = []

        stats.total += 1
        if outcome == "confirmed":
            stats.confirmed_unique += 1
        elif outcome == "false_positive":
            stats.false_positives += 1
        elif outcome == "duplicate":
            stats.duplicates += 1
        # "unresolved" counts toward total only.

        if latency_s is not None:
            self._latencies[name].append(float(latency_s))
            stats.median_latency_s = float(statistics.median(self._latencies[name]))

        stats.last_seen_at = float(at) if at is not None else time.time()
        return stats.model_copy(deep=True)

    # -- metrics --------------------------------------------------------------
    def get_stats(self, provider: str) -> ReviewerStats | None:
        stats = self._stats.get(str(provider).strip())
        return None if stats is None else stats.model_copy(deep=True)

    def precision(self, provider: str) -> float | None:
        """confirmed / (confirmed + false_positives); None if denominator 0."""
        stats = self._stats.get(str(provider).strip())
        if stats is None:
            return None
        denom = stats.confirmed_unique + stats.false_positives
        if denom == 0:
            return None
        return stats.confirmed_unique / denom

    def duplicate_rate(self, provider: str) -> float | None:
        """duplicates / total; None if no samples recorded."""
        stats = self._stats.get(str(provider).strip())
        if stats is None or stats.total == 0:
            return None
        return stats.duplicates / stats.total

    def snapshot(self) -> dict[str, dict]:
        """Provider -> stats dict (copies; safe for the caller to mutate)."""
        return {name: stats.model_dump() for name, stats in self._stats.items()}

    # -- routing ----------------------------------------------------------------
    def routing_hints(self) -> dict[str, dict]:
        """Pure validation-order hints from measured metrics.

        Returns ``provider -> {"validation_priority": ..., "suggested_quiet_trust": bool}``:

        - ``"high"``: >= 5 samples, precision >= 0.9 and duplicate rate < 0.05.
        - ``"low"``: >= 5 samples and (precision < 0.5 or duplicate rate >= 0.2).
        - ``"normal"``: everything else (including < 5 samples).

        ``suggested_quiet_trust`` is True only for ``"high"``. These hints
        NEVER mark a finding correct -- they only affect validation order
        and waiting.
        """
        hints: dict[str, dict] = {}
        for name, stats in self._stats.items():
            priority = "normal"
            if stats.total >= _MIN_SAMPLES_FOR_HINT:
                prec = self.precision(name)
                dup = self.duplicate_rate(name)
                if prec is not None and prec >= _HIGH_PRECISION and dup is not None and dup < _HIGH_MAX_DUPLICATE_RATE:
                    priority = "high"
                elif (prec is not None and prec < _LOW_PRECISION) or (
                    dup is not None and dup >= _LOW_MIN_DUPLICATE_RATE
                ):
                    priority = "low"
            hints[name] = {
                "validation_priority": priority,
                "suggested_quiet_trust": priority == "high",
            }
        return hints
