"""Empirical trade-confidence calibration.

This module is separate from ``app.predictions.calibration``:

- prediction confidence answers "how often is the directional label right?";
- trade confidence answers "given this engine, regime and structural quality,
  how often did a simulated trade reach its target before its stop?".

Only synthetic/historical simulated outcomes are used. With fewer than
``MINIMUM_SAMPLES`` closed trades in a bucket the score is explicitly
``insufficient``; the raw engine quality is never relabelled as a probability.
Wilson intervals are reported instead of a bare point estimate.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from statistics import fmean
from typing import Any, Iterable

MINIMUM_SAMPLES = 30
BUCKET_WIDTH = 0.10


def wilson_interval(wins: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """Two-sided Wilson score interval for a binomial proportion."""
    if total <= 0:
        return (0.0, 0.0)
    p = wins / total
    denominator = 1.0 + z * z / total
    center = (p + z * z / (2 * total)) / denominator
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return (max(0.0, center - margin), min(1.0, center + margin))


def _bucket(quality: float) -> float:
    return round(math.floor(max(0.0, min(1.0, quality)) / BUCKET_WIDTH) * BUCKET_WIDTH, 2)


def _field(item: Any, name: str) -> Any:
    if isinstance(item, dict):
        return item[name]
    return getattr(item, name)


@dataclass(frozen=True)
class Evidence:
    state: str  # "calibrated" | "insufficient"
    win_probability: float | None
    lower_bound: float | None
    upper_bound: float | None
    samples: int
    expected_r: float | None
    method: str


@dataclass(frozen=True)
class Bucket:
    engine: str
    regime: str
    quality_low: float
    quality_high: float
    n: int
    wins: int
    mean_r: float

    @property
    def win_rate(self) -> float:
        return self.wins / self.n if self.n else 0.0

    @property
    def interval(self) -> tuple[float, float]:
        return wilson_interval(self.wins, self.n)


@dataclass
class TradeConfidence:
    buckets: dict[tuple[str, str, float], Bucket] = field(default_factory=dict)
    engine_regime: dict[tuple[str, str], Bucket] = field(default_factory=dict)
    engine_level: dict[str, Bucket] = field(default_factory=dict)
    global_win_rate: float | None = None
    global_mean_r: float | None = None
    samples: int = 0
    generated_from: str = "unspecified"

    @classmethod
    def fit(cls, trades: Iterable[Any], *, generated_from: str = "simulated trades") -> "TradeConfidence":
        grouped: dict[tuple[str, str, float], list[Any]] = {}
        engine_regime: dict[tuple[str, str], list[Any]] = {}
        engine_level: dict[str, list[Any]] = {}
        rows = list(trades)
        for trade in rows:
            if _field(trade, "status") not in ("target_reached", "stopped_out", "timeout"):
                continue
            engine = str(_field(trade, "engine"))
            regime = str(_field(trade, "regime"))
            quality = float(_field(trade, "quality"))
            grouped.setdefault((engine, regime, _bucket(quality)), []).append(trade)
            engine_regime.setdefault((engine, regime), []).append(trade)
            engine_level.setdefault(engine, []).append(trade)

        def make(engine: str, regime: str, low: float, items: list[Any]) -> Bucket:
            wins = sum(1 for item in items if (_field(item, "net_r") or 0.0) > 0)
            mean_r = fmean((_field(item, "net_r") or 0.0) for item in items)
            return Bucket(engine, regime, low, round(low + BUCKET_WIDTH, 2),
                          len(items), wins, mean_r)

        result = cls(generated_from=generated_from)
        for (engine, regime, low), items in grouped.items():
            result.buckets[(engine, regime, low)] = make(engine, regime, low, items)
        for (engine, regime), items in engine_regime.items():
            result.engine_regime[(engine, regime)] = make(engine, regime, 0.0, items)
        for engine, items in engine_level.items():
            result.engine_level[engine] = make(engine, "", 0.0, items)
        closed = [item for item in rows if _field(item, "status") in ("target_reached", "stopped_out", "timeout")]
        result.samples = len(closed)
        if closed:
            result.global_win_rate = sum(1 for item in closed if (_field(item, "net_r") or 0.0) > 0) / len(closed)
            result.global_mean_r = fmean((_field(item, "net_r") or 0.0) for item in closed)
        return result

    def estimate(self, engine: str, regime: str, quality: float) -> Evidence:
        candidates = (
            self.buckets.get((engine, regime, _bucket(quality))),
            self.engine_regime.get((engine, regime)),
            self.engine_level.get(engine),
        )
        for bucket in candidates:
            if bucket is None or bucket.n < MINIMUM_SAMPLES:
                continue
            low, high = bucket.interval
            return Evidence("calibrated", bucket.win_rate, low, high, bucket.n,
                            bucket.mean_r,
                            f"empirical {engine}/{regime or 'all'} bucket "
                            f"(n={bucket.n}) from {self.generated_from}")
        return Evidence("insufficient", None, None, None, 0, None,
                        "no bucket has the required minimum samples; raw quality is "
                        "not a probability")

    def report(self) -> dict[str, Any]:
        def row(bucket: Bucket) -> dict[str, Any]:
            low, high = bucket.interval
            return {
                "engine": bucket.engine,
                "regime": bucket.regime,
                "quality_range": [bucket.quality_low, bucket.quality_high],
                "n": bucket.n,
                "wins": bucket.wins,
                "win_rate": round(bucket.win_rate, 4),
                "wilson_low": round(low, 4),
                "wilson_high": round(high, 4),
                "mean_r": round(bucket.mean_r, 4),
                "calibrated": bucket.n >= MINIMUM_SAMPLES,
            }

        return {
            "samples": self.samples,
            "minimum_samples": MINIMUM_SAMPLES,
            "bucket_width": BUCKET_WIDTH,
            "generated_from": self.generated_from,
            "global_win_rate": round(self.global_win_rate, 4) if self.global_win_rate is not None else None,
            "global_mean_r": round(self.global_mean_r, 4) if self.global_mean_r is not None else None,
            "buckets": [row(bucket) for bucket in sorted(
                self.buckets.values(), key=lambda b: (b.engine, b.regime, b.quality_low))],
        }


def brier_score(trades: Iterable[Any], key: str = "quality") -> dict[str, Any] | None:
    """Brier score of a raw score pretending to be a probability.

    A high score next to the empirical win rate is direct evidence that the raw
    score is not calibrated. Returns ``None`` when there are no closed trades.
    """
    rows = [trade for trade in trades if _field(trade, "status") in ("target_reached", "stopped_out", "timeout")]
    if not rows:
        return None
    values = []
    for trade in rows:
        probability = float(_field(trade, key))
        outcome = 1.0 if (_field(trade, "net_r") or 0.0) > 0 else 0.0
        values.append((probability - outcome) ** 2)
    return {
        "samples": len(rows),
        "raw_score_brier": round(fmean(values), 6),
        "empirical_win_rate": round(sum(1 for t in rows if (_field(t, "net_r") or 0) > 0) / len(rows), 4),
        "interpretation": ("The raw structural score is a ranking heuristic, not a "
                           "probability. A Brier score near the empirical win rate is "
                           "expected; a large gap measures miscalibration."),
    }
