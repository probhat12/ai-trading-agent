"""Independent-engine versus adaptive-selector comparison.

Both modes receive the same feature series, the same decision bars, the same
warmup, the same cost model and the same one-position-at-a-time rule. Only the
arbitration layer differs:

- **independent_engines** lets every engine trade its own best setup in its own
  pass, so different engines may hold positions at the same time;
- **adaptive_selector** sees all engines at once and applies regime eligibility,
  quality floors, higher-timeframe conflict checks and duplicate suppression
  before at most one trade can be opened.

Because only that layer changes, a performance difference is attributable to the
selector rather than to a different dataset, date range or fee assumption.

Nothing here is a probability claim. ``quality`` and ``confidence`` are
structural scores; ``raw_quality_vs_outcome`` measures how far they are from an
empirical win rate.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Sequence

from app.research.calibration import TradeConfidence, brier_score
from app.research.engines import ENGINES, StrategyEngine
from app.research.features import SeriesFeatures
from app.research.simulator import (ResearchCosts, SelectionRecord, SimulatedTrade,
                                    breakdown, metrics, simulate_engine,
                                    simulate_selector, split_metrics)

SeriesInput = tuple[SeriesFeatures, "SeriesFeatures | None"]

LIMITATIONS = (
    "Signal-level study: independent engines may hold overlapping positions, so "
    "pooled sums assume every engine traded concurrently at the stated risk "
    "fraction. Compare expectancy and profit factor across modes, not raw "
    "compounded equity.",
    "No parameter was fitted on the out-of-sample segment, but engine thresholds "
    "are fixed a priori and were not cross-validated.",
    "Costs are a single flat assumption (fees, half-spread, slippage). Real "
    "execution quality, funding and borrow costs are not modelled.",
    "Trade confidence is reported as uncalibrated unless a bucket has at least "
    "30 closed trades; a structural quality score is never presented as a "
    "probability.",
    "Results are hypothetical simulations, not live performance. No order was "
    "placed and the production strategy is unchanged.",
)


def series_digest(base: SeriesFeatures) -> str:
    """Deterministic digest of one feature series, used to prove input identity."""
    payload = [
        [candle.symbol, candle.timeframe, candle.open_time.isoformat(),
         repr(float(candle.open)), repr(float(candle.high)),
         repr(float(candle.low)), repr(float(candle.close)),
         None if candle.volume is None else repr(float(candle.volume))]
        for candle in base.candles
    ]
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _mode_section(trades: Sequence[SimulatedTrade], *, start: datetime, end: datetime,
                  in_sample_fraction: float, validation_fraction: float) -> dict[str, Any]:
    return {
        "overall": metrics(trades),
        "segments": split_metrics(trades, start, end,
                                  in_sample_fraction=in_sample_fraction,
                                  validation_fraction=validation_fraction),
        "by_regime": breakdown(trades, "regime"),
        "by_engine": breakdown(trades, "engine"),
        "by_direction": breakdown(trades, "direction"),
        "records": [trade.to_dict() for trade in trades],
    }


def _selection_section(selections: Sequence[SelectionRecord]) -> dict[str, Any]:
    total = len(selections)
    actions = Counter(record.action for record in selections)
    decisions = Counter(record.regime for record in selections)
    trades = Counter(record.regime for record in selections if record.action == "TRADE")
    engines = Counter(record.engine for record in selections if record.engine)
    reasons = Counter(reason for record in selections for reason in record.rejection_reasons)
    return {
        "decision_bars": total,
        "trade_decisions": actions.get("TRADE", 0),
        "no_trade_decisions": actions.get("NO_TRADE", 0),
        "trade_rate": round(actions.get("TRADE", 0) / total, 4) if total else None,
        "duplicate_setups_suppressed": sum(record.duplicate_suppressed
                                           for record in selections),
        "decision_bars_by_regime": dict(sorted(decisions.items())),
        "trade_decisions_by_regime": dict(sorted(trades.items())),
        "trade_decisions_by_engine": dict(sorted(engines.items())),
        "confidence_states": dict(sorted(Counter(record.confidence_state
                                                 for record in selections).items())),
        "most_common_rejections": [
            {"reason": reason, "count": count} for reason, count in reasons.most_common(12)],
    }


def _differences(independent: dict[str, Any], adaptive: dict[str, Any]) -> dict[str, Any]:
    keys = ("trades", "win_rate", "profit_factor", "expectancy_r", "net_r",
            "maximum_drawdown_r", "sharpe_per_trade", "max_consecutive_losses")

    def delta(key: str) -> float | None:
        left = independent["overall"].get(key)
        right = adaptive["overall"].get(key)
        if left is None or right is None:
            return None
        return round(right - left, 6)

    return {"adaptive_minus_independent": {key: delta(key) for key in keys}}


def compare_modes(
    series: Sequence[SeriesInput],
    *,
    engines: Sequence[StrategyEngine] = ENGINES,
    warmup_bars: int = 200,
    costs: ResearchCosts | None = None,
    in_sample_fraction: float = 0.6,
    validation_fraction: float = 0.8,
    calibration: TradeConfidence | None = None,
    require_calibrated: bool = False,
) -> dict[str, Any]:
    """Run both modes over identical inputs and return an auditable report."""
    if not series:
        raise ValueError("at least one feature series is required")
    if not (0.1 <= in_sample_fraction < validation_fraction <= 0.95):
        raise ValueError("split fractions must satisfy 0.1 <= in_sample < validation <= 0.95")
    costs = costs or ResearchCosts.crypto_default()
    engine_set = tuple(engines)

    independent_trades: list[SimulatedTrade] = []
    standalone: dict[str, list[SimulatedTrade]] = {}
    selector_trades: list[SimulatedTrade] = []
    selector_selections: list[SelectionRecord] = []
    independent_decisions = 0
    ranges: list[dict[str, Any]] = []
    digests: list[str] = []

    for base, htf in series:
        if warmup_bars + 2 >= len(base):
            raise ValueError("not enough candles for the requested warmup")
        digests.append(series_digest(base))
        counts: list[int] = []
        for engine in engine_set:
            trades, selections = simulate_engine(
                base, engine, htf=htf, warmup_bars=warmup_bars, costs=costs)
            standalone.setdefault(engine.name, []).extend(trades)
            independent_trades.extend(trades)
            counts.append(len(selections))
        if len(set(counts)) != 1:
            raise RuntimeError("independent engine passes disagree on decision bars")
        independent_decisions += counts[0]

        selected, records = simulate_selector(
            base, engine_set, htf=htf, warmup_bars=warmup_bars, costs=costs,
            calibration=calibration, require_calibrated=require_calibrated)
        selector_trades.extend(selected)
        selector_selections.extend(records)
        ranges.append({
            "symbol": base.candles[0].symbol,
            "timeframe": base.candles[0].timeframe,
            "bars": len(base),
            "first_decision": base.candles[warmup_bars].close_time.isoformat(),
            "last_decision": base.candles[-3].close_time.isoformat(),
            "digest": digests[-1],
        })

    start = min(base.candles[warmup_bars].close_time for base, _ in series)
    end = max(base.candles[-1].close_time for base, _ in series)
    independent = _mode_section(independent_trades, start=start, end=end,
                                in_sample_fraction=in_sample_fraction,
                                validation_fraction=validation_fraction)
    adaptive = _mode_section(selector_trades, start=start, end=end,
                             in_sample_fraction=in_sample_fraction,
                             validation_fraction=validation_fraction)

    fairness = {
        "identical_inputs": independent_decisions == len(selector_selections),
        "independent_decision_bars": independent_decisions,
        "selector_decision_bars": len(selector_selections),
        "same_costs": True,
        "same_warmup_bars": warmup_bars,
        "same_start": start.isoformat(),
        "same_end": end.isoformat(),
        "same_engines": [engine.name for engine in engine_set],
        "independent_positions": "each engine may hold its own position; pooled trades can overlap",
        "selector_positions": "at most one position across all engines",
    }

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "assumptions": {
            "decision_rule": ("a decision at bar i uses only completed candles up to and including i "
                              "and fills at the open of bar i + 1"),
            "execution": ("stop is checked before target; a gap fills at the candle open when it is "
                          "worse than the level"),
            "costs": {
                "fee_bps_per_side": costs.fee_bps_per_side,
                "spread_bps_round_trip": costs.spread_bps_round_trip,
                "slippage_bps_per_side": costs.slippage_bps_per_side,
            },
            "risk_fraction_per_trade": 0.01,
            "one_position_at_a_time": True,
            "warmup_bars": warmup_bars,
            "in_sample_fraction": in_sample_fraction,
            "validation_fraction": validation_fraction,
            "engines": [engine.name for engine in engine_set],
            "require_calibrated": require_calibrated,
            "probability_claim": ("none: engine quality is an uncalibrated structural score, "
                                  "not a win probability"),
        },
        "dataset": {
            "series": len(series),
            "bars": sum(len(base) for base, _ in series),
            "symbols": sorted({base.candles[0].symbol for base, _ in series}),
            "timeframes": sorted({base.candles[0].timeframe for base, _ in series}),
            "combined_digest": hashlib.sha256("".join(sorted(digests)).encode()).hexdigest(),
            "ranges": ranges,
        },
        "fairness": fairness,
        "modes": {
            "independent_engines": independent,
            "adaptive_selector": adaptive,
        },
        "engine_standalone": {
            name: {
                "overall": metrics(trades),
                "segments": split_metrics(trades, start, end,
                                          in_sample_fraction=in_sample_fraction,
                                          validation_fraction=validation_fraction),
                "by_regime": breakdown(trades, "regime"),
            }
            for name, trades in sorted(standalone.items())
        },
        "adaptive_selection": _selection_section(selector_selections),
        "comparison": {
            **_differences(independent, adaptive),
            "automatic_winner_selection": False,
        },
        "raw_quality_vs_outcome": {
            "adaptive_selector": brier_score(selector_trades),
            "independent_engines": brier_score(independent_trades),
        },
        "calibration": calibration.report() if calibration is not None else None,
        "limitations": list(LIMITATIONS),
    }
