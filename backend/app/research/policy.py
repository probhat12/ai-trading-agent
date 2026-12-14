"""Data-derived engine/regime policy for the adaptive selector.

The policy answers one narrow question: does the simulated evidence support
letting this engine trade in this market regime? It is fitted only on trades
whose entries fall inside the chronological training and validation segments, so
the out-of-sample segment is never used to choose a rule.

Decision rule (no tuned thresholds):

1. An engine is eligible only when the one-sided 95% lower confidence bound of
   its mean net R is above zero over at least ``MINIMUM_SAMPLES`` closed trades.
   That sample floor is the same evidence minimum used by ``calibration.py``.
2. Inside an eligible engine, an ``(engine, regime)`` cell is suppressed when it
   has at least ``MINIMUM_SAMPLES`` trades and its own lower bound is at or below
   zero. Thin cells inherit the engine-level decision instead of being
   suppressed on anecdote.

The one-sided z value is the standard normal 95% quantile, not a strategy knob.
A suppressed cell is not a claim that the engine can never work; it is a
statement that the fitted window contains no positive evidence for it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from statistics import fmean, stdev
from typing import Any, Iterable, Sequence

from app.research.calibration import MINIMUM_SAMPLES, wilson_interval

CLOSED_STATUSES = ("target_reached", "stopped_out", "timeout")
ONE_SIDED_Z = 1.6448536269514722

ALLOW = "allow"
SUPPRESS = "suppress"
INSUFFICIENT = "insufficient"


def _closed(trades: Iterable[Any]) -> list[Any]:
    return [trade for trade in trades if getattr(trade, "status", None) in CLOSED_STATUSES]


def engine_name(value: str) -> str:
    """Selector trades are prefixed with ``selector:``; policy keys are not."""
    return value.split(":", 1)[1] if value.startswith("selector:") else value


@dataclass(frozen=True)
class EvidenceCell:
    engine: str
    regime: str | None
    n: int
    wins: int
    win_rate: float
    mean_r: float
    stdev_r: float | None
    lower_r: float | None
    upper_r: float | None
    wilson_low: float
    wilson_high: float
    decision: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "regime": self.regime,
            "n": self.n,
            "wins": self.wins,
            "win_rate": round(self.win_rate, 4),
            "mean_r": round(self.mean_r, 4),
            "stdev_r": None if self.stdev_r is None else round(self.stdev_r, 4),
            "lower_r": None if self.lower_r is None else round(self.lower_r, 4),
            "upper_r": None if self.upper_r is None else round(self.upper_r, 4),
            "wilson_low": round(self.wilson_low, 4),
            "wilson_high": round(self.wilson_high, 4),
            "decision": self.decision,
            "reason": self.reason,
        }


def _measure(engine: str, regime: str | None, trades: Sequence[Any],
             confidence_z: float) -> EvidenceCell:
    values = [float(trade.net_r or 0.0) for trade in trades]
    n = len(values)
    wins = sum(1 for value in values if value > 0)
    mean = fmean(values) if values else 0.0
    deviation = stdev(values) if n > 1 else None
    standard_error = (deviation / math.sqrt(n)) if deviation is not None and n > 0 else None
    lower = mean - confidence_z * standard_error if standard_error is not None else None
    upper = mean + confidence_z * standard_error if standard_error is not None else None
    wilson_low, wilson_high = wilson_interval(wins, n)
    return EvidenceCell(
        engine=engine, regime=regime, n=n, wins=wins,
        win_rate=(wins / n) if n else 0.0, mean_r=mean,
        stdev_r=deviation, lower_r=lower, upper_r=upper,
        wilson_low=wilson_low, wilson_high=wilson_high,
        decision=INSUFFICIENT, reason="not evaluated",
    )


def _verdict(cell: EvidenceCell, minimum_samples: int) -> EvidenceCell:
    if cell.n < minimum_samples:
        return replace(
            cell, decision=INSUFFICIENT,
            reason=(f"only {cell.n} closed trades; at least {minimum_samples} are "
                    "required before a policy decision is made"))
    if cell.lower_r is None:
        return replace(cell, decision=INSUFFICIENT,
                       reason="the confidence interval is undefined for this sample")
    if cell.lower_r > 0:
        return replace(
            cell, decision=ALLOW,
            reason=(f"{cell.n} trades, mean {cell.mean_r:+.3f}R, one-sided 95% lower "
                    f"bound {cell.lower_r:+.3f}R is above zero"))
    return replace(
        cell, decision=SUPPRESS,
        reason=(f"{cell.n} trades, mean {cell.mean_r:+.3f}R, one-sided 95% lower "
                f"bound {cell.lower_r:+.3f}R is not above zero"))


@dataclass(frozen=True)
class RegimePolicy:
    """Frozen engine/regime eligibility learned from train + validation trades."""

    engine_level: dict[str, EvidenceCell]
    cells: dict[tuple[str, str], EvidenceCell]
    minimum_samples: int = MINIMUM_SAMPLES
    confidence_z: float = ONE_SIDED_Z
    fitted_from: str = "train_plus_validation"
    samples: int = 0

    def allow(self, engine: str, regime: str) -> tuple[bool, str]:
        cell = self.cells.get((engine, regime))
        if cell is not None and cell.decision in (ALLOW, SUPPRESS):
            return cell.decision == ALLOW, cell.reason
        level = self.engine_level.get(engine)
        if level is None:
            return False, f"no simulated evidence exists for {engine}"
        if level.decision == ALLOW:
            return True, (f"no regime-specific evidence for {engine} in {regime}; "
                          f"engine-level evidence is positive: {level.reason}")
        return False, level.reason

    def to_dict(self) -> dict[str, Any]:
        cells = [cell.to_dict() for _, cell in sorted(self.cells.items())]
        return {
            "method": ("an engine trades only when the one-sided 95% lower confidence "
                       "bound of its mean net R is above zero over at least "
                       f"{self.minimum_samples} closed trades; a regime cell is "
                       "suppressed when its own lower bound is not above zero"),
            "minimum_samples": self.minimum_samples,
            "confidence_z": round(self.confidence_z, 6),
            "fitted_from": self.fitted_from,
            "samples": self.samples,
            "engine_level": [cell.to_dict()
                             for _, cell in sorted(self.engine_level.items())],
            "cells": cells,
            "suppressed_cells": [
                {"engine": cell["engine"], "regime": cell["regime"],
                 "reason": cell["reason"]}
                for cell in cells if cell["decision"] == SUPPRESS
            ],
            "allowed_cells": [
                {"engine": cell["engine"], "regime": cell["regime"],
                 "n": cell["n"], "mean_r": cell["mean_r"]}
                for cell in cells if cell["decision"] == ALLOW
            ],
        }


def learn_policy(trades: Iterable[Any], *, minimum_samples: int = MINIMUM_SAMPLES,
                 confidence_z: float = ONE_SIDED_Z,
                 fitted_from: str = "train_plus_validation") -> RegimePolicy:
    """Fit the policy on closed trades only; callers must pass train+validation."""
    closed = _closed(trades)
    by_engine: dict[str, list[Any]] = {}
    by_cell: dict[tuple[str, str], list[Any]] = {}
    for trade in closed:
        engine = engine_name(str(trade.engine))
        regime = str(trade.regime)
        by_engine.setdefault(engine, []).append(trade)
        by_cell.setdefault((engine, regime), []).append(trade)

    engine_level = {
        engine: _verdict(_measure(engine, None, rows, confidence_z), minimum_samples)
        for engine, rows in by_engine.items()
    }
    cells: dict[tuple[str, str], EvidenceCell] = {}
    for (engine, regime), rows in by_cell.items():
        cell = _verdict(_measure(engine, regime, rows, confidence_z), minimum_samples)
        level = engine_level[engine]
        if level.decision != ALLOW:
            cell = replace(cell, decision=SUPPRESS,
                           reason=("engine-level evidence is not positive: "
                                   f"{level.reason}"))
        cells[(engine, regime)] = cell
    return RegimePolicy(engine_level=engine_level, cells=cells,
                        minimum_samples=minimum_samples, confidence_z=confidence_z,
                        fitted_from=fitted_from, samples=len(closed))
