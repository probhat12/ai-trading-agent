"""Chronological, cost-aware simulation of research setups.

Rules that keep the comparison honest:

- a decision at bar ``i`` uses only candles up to and including ``i`` and fills
  at the open of bar ``i + 1``;
- only one position is open at a time by default, so trades cannot overlap;
- stop is checked before target when both are touched in one candle;
- gaps fill at the candle open when it is worse than the level;
- fees, half-spread and slippage are charged on both sides;
- expired trades, unfilled entries and open trades are reported separately and
  are never counted as wins;
- no parameter is fitted on the test period.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from statistics import fmean, stdev
from typing import Any, Iterable, Sequence

from app.research.calibration import TradeConfidence
from app.research.engines import ENGINES, EntryContext, Setup, StrategyEngine
from app.research.features import SeriesFeatures, build_features
from app.research.policy import RegimePolicy
from app.research.regime import MarketRegime, RegimeAssessment, classify_regime
from app.research.selector import Selection, select


CLOSED_STATUSES = ("target_reached", "stopped_out", "timeout")


@dataclass(frozen=True)
class ResearchCosts:
    fee_bps_per_side: float = 10.0
    spread_bps_round_trip: float = 2.0
    slippage_bps_per_side: float = 5.0

    def __post_init__(self) -> None:
        if any(not math.isfinite(value) or value < 0
               for value in (self.fee_bps_per_side, self.spread_bps_round_trip,
                             self.slippage_bps_per_side)):
            raise ValueError("costs must be finite and nonnegative")

    @classmethod
    def crypto_default(cls) -> "ResearchCosts":
        return cls()

    @classmethod
    def low_cost(cls) -> "ResearchCosts":
        return cls(fee_bps_per_side=2.0, spread_bps_round_trip=1.0, slippage_bps_per_side=1.0)


@dataclass
class SimulatedTrade:
    trade_id: str
    engine: str
    direction: str
    symbol: str
    timeframe: str
    regime: str
    quality: float
    signal_time: datetime
    entry_time: datetime
    entry_index: int
    reference_price: float
    entry_price: float
    stop_loss: float
    target: float
    exit_time: datetime | None = None
    exit_price: float | None = None
    gross_pnl: float | None = None
    fees: float | None = None
    net_pnl: float | None = None
    net_r: float | None = None
    net_return_pct: float | None = None
    bars_held: int | None = None
    max_bars: int = 0
    status: str = "open_at_end"
    exit_reason: str | None = None
    htf_trend: str = "unknown"
    confidence_state: str = "uncalibrated"
    trade_confidence: float | None = None
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        output = asdict(self)
        for key in ("signal_time", "entry_time", "exit_time"):
            value = output.get(key)
            output[key] = value.isoformat() if isinstance(value, datetime) else value
        return output


@dataclass(frozen=True)
class SelectionRecord:
    time: datetime
    regime: str
    action: str
    engine: str | None
    direction: str | None
    quality: float | None
    confidence_state: str
    reasons: tuple[str, ...]
    rejected: int
    rejection_reasons: tuple[str, ...] = ()
    duplicate_suppressed: int = 0

    def to_dict(self) -> dict[str, Any]:
        output = asdict(self)
        output["time"] = self.time.isoformat()
        return output


@dataclass
class SimulationResult:
    trades: list[SimulatedTrade]
    selections: list[SelectionRecord]
    bar_count: int
    decision_count: int
    start: datetime
    end: datetime
    warmup_bars: int
    engines: tuple[str, ...]
    in_sample_fraction: float = 0.6
    validation_fraction: float = 0.8

    @property
    def closed(self) -> list[SimulatedTrade]:
        return [t for t in self.trades if t.status in CLOSED_STATUSES]

    def metrics(self, *, risk_fraction: float = 0.01) -> dict[str, Any]:
        return _metrics(self.trades, risk_fraction=risk_fraction)

    def splits(self) -> dict[str, Any]:
        """Chronological in-sample, validation and out-of-sample metrics."""
        return _split_metrics(self.trades, self.start, self.end,
                              (self.in_sample_fraction, self.validation_fraction))


def _fill_with_costs(direction: str, raw: float, entering: bool,
                     costs: ResearchCosts) -> tuple[float, float]:
    """Return (fill price, fee per unit) for one side."""
    half_spread = costs.spread_bps_round_trip / 2.0 / 10_000
    slip = costs.slippage_bps_per_side / 10_000
    fee = costs.fee_bps_per_side / 10_000
    if direction == "LONG":
        price = raw * (1 + half_spread + slip) if entering else raw * (1 - half_spread - slip)
    else:
        price = raw * (1 - half_spread - slip) if entering else raw * (1 + half_spread + slip)
    return price, price * fee


def _close(trade: SimulatedTrade, *, candle, raw_exit: float, reason: str,
           costs: ResearchCosts, exit_time: datetime, bars_held: int) -> None:
    exit_price, exit_fee = _fill_with_costs(trade.direction, raw_exit, False, costs)
    # ``entry_price`` already includes half-spread and slippage; only the fee is
    # charged again here.
    entry_fee = trade.entry_price * costs.fee_bps_per_side / 10_000
    if trade.direction == "LONG":
        gross = exit_price - trade.entry_price
    else:
        gross = trade.entry_price - exit_price
    fees = entry_fee + exit_fee
    net = gross - fees
    risk = abs(trade.entry_price - trade.stop_loss)
    trade.exit_time = exit_time
    trade.exit_price = exit_price
    trade.gross_pnl = gross
    trade.fees = fees
    trade.net_pnl = net
    trade.net_r = net / risk if risk > 0 else None
    trade.net_return_pct = (net / trade.entry_price * 100.0) if trade.entry_price else None
    trade.bars_held = bars_held
    trade.status = reason
    trade.exit_reason = reason


def _manage(trade: SimulatedTrade, base: SeriesFeatures, index: int, costs: ResearchCosts) -> bool:
    """Apply stop, target, then timeout to one bar. Returns True if closed."""
    candle = base.candles[index]
    bars_held = index - trade.entry_index
    stop_hit = (float(candle.low) <= trade.stop_loss if trade.direction == "LONG"
                else float(candle.high) >= trade.stop_loss)
    target_hit = (float(candle.high) >= trade.target if trade.direction == "LONG"
                  else float(candle.low) <= trade.target)
    if stop_hit:
        raw = (min(float(candle.open), trade.stop_loss) if trade.direction == "LONG"
               else max(float(candle.open), trade.stop_loss))
        _close(trade, candle=candle, raw_exit=raw, reason="stopped_out",
               costs=costs, exit_time=candle.close_time, bars_held=bars_held)
        return True
    if target_hit:
        raw = (max(float(candle.open), trade.target) if trade.direction == "LONG"
               else min(float(candle.open), trade.target))
        _close(trade, candle=candle, raw_exit=raw, reason="target_reached",
               costs=costs, exit_time=candle.close_time, bars_held=bars_held)
        return True
    if trade.max_bars > 0 and bars_held >= trade.max_bars:
        _close(trade, candle=candle, raw_exit=float(candle.close), reason="timeout",
               costs=costs, exit_time=candle.close_time, bars_held=bars_held)
        return True
    return False


def _metrics(trades: Sequence[SimulatedTrade], *, risk_fraction: float = 0.01) -> dict[str, Any]:
    closed = [t for t in trades if t.status in CLOSED_STATUSES]
    winners = [t for t in closed if (t.net_r or 0.0) > 0]
    losers = [t for t in closed if (t.net_r or 0.0) < 0]
    breakeven = len(closed) - len(winners) - len(losers)
    positive = sum(t.net_r or 0.0 for t in winners)
    negative = abs(sum(t.net_r or 0.0 for t in losers))
    ordered = sorted(closed, key=lambda t: t.exit_time or t.entry_time)
    r_values = [t.net_r or 0.0 for t in ordered]

    cumulative_r = 0.0
    peak_r = 0.0
    max_drawdown_r = 0.0
    equity = 1.0
    peak_equity = 1.0
    max_drawdown_pct = 0.0
    loss_streak = 0
    max_loss_streak = 0
    for value in r_values:
        cumulative_r += value
        peak_r = max(peak_r, cumulative_r)
        max_drawdown_r = max(max_drawdown_r, peak_r - cumulative_r)
        equity *= max(0.0, 1.0 + risk_fraction * value)
        peak_equity = max(peak_equity, equity)
        if peak_equity > 0:
            max_drawdown_pct = max(max_drawdown_pct, (peak_equity - equity) / peak_equity * 100.0)
        if value < 0:
            loss_streak += 1
            max_loss_streak = max(max_loss_streak, loss_streak)
        elif value > 0:
            loss_streak = 0

    deviations = stdev(r_values) if len(r_values) > 1 else None
    sharpe = (fmean(r_values) / deviations) if deviations else None

    return {
        "trades": len(closed),
        "wins": len(winners),
        "losses": len(losers),
        "breakeven": breakeven,
        "win_rate": (len(winners) / (len(winners) + len(losers))
                     if (len(winners) + len(losers)) else None),
        "profit_factor": (positive / negative) if negative > 0 else None,
        "expectancy_r": fmean(r_values) if r_values else None,
        "average_win_r": fmean(t.net_r or 0.0 for t in winners) if winners else None,
        "average_loss_r": fmean(t.net_r or 0.0 for t in losers) if losers else None,
        "maximum_drawdown_r": max_drawdown_r,
        "maximum_drawdown_pct_at_1pct_risk": max_drawdown_pct,
        "sharpe_per_trade": sharpe,
        "max_consecutive_losses": max_loss_streak,
        "net_r": cumulative_r,
        "compounded_return_at_1pct_risk": equity - 1.0,
        "average_bars_held": (fmean(t.bars_held or 0 for t in closed) if closed else None),
        "excluded_open_at_end": sum(1 for t in trades if t.status == "open_at_end"),
        "excluded_unfilled": sum(1 for t in trades if t.status == "unfilled"),
    }


def _breakdown(trades: Sequence[SimulatedTrade], attribute: str) -> dict[str, Any]:
    values = sorted({str(getattr(trade, attribute)) for trade in trades})
    return {value: _metrics([t for t in trades if str(getattr(t, attribute)) == value])
            for value in values}


def _split_metrics(trades: Sequence[SimulatedTrade], start: datetime, end: datetime,
                   fractions: tuple[float, float]) -> dict[str, Any]:
    total = (end - start).total_seconds()
    if total <= 0:
        return {}
    first = start.timestamp() + total * fractions[0]
    second = start.timestamp() + total * fractions[1]
    train = [t for t in trades if t.entry_time.timestamp() < first]
    validation = [t for t in trades if first <= t.entry_time.timestamp() < second]
    test = [t for t in trades if t.entry_time.timestamp() >= second]
    return {
        "train": _metrics(train),
        "validation": _metrics(validation),
        "test": _metrics(test),
    }


def metrics(trades: Sequence[SimulatedTrade], *,
            risk_fraction: float = 0.01) -> dict[str, Any]:
    """Public performance summary for one trade set."""
    return _metrics(trades, risk_fraction=risk_fraction)


def breakdown(trades: Sequence[SimulatedTrade], attribute: str) -> dict[str, Any]:
    """Public per-attribute performance summary, for example ``by_regime``."""
    return _breakdown(trades, attribute)


def split_metrics(trades: Sequence[SimulatedTrade], start: datetime, end: datetime, *,
                  in_sample_fraction: float = 0.6,
                  validation_fraction: float = 0.8) -> dict[str, Any]:
    """Chronological in-sample / validation / out-of-sample metrics."""
    return _split_metrics(trades, start, end, (in_sample_fraction, validation_fraction))


def run_engines(
    base: SeriesFeatures,
    *,
    engines: Sequence[StrategyEngine] = ENGINES,
    htf: SeriesFeatures | None = None,
    warmup_bars: int = 200,
    costs: ResearchCosts | None = None,
    calibration: TradeConfidence | None = None,
    require_calibrated: bool = False,
    one_position_at_a_time: bool = True,
    in_sample_fraction: float = 0.6,
    validation_fraction: float = 0.8,
    policy: RegimePolicy | None = None,
) -> SimulationResult:
    """Simulate every engine independently plus the adaptive selector.

    Each engine is simulated in its own pass so that results are independent.
    The selector is simulated with all engines available at once.
    """
    costs = costs or ResearchCosts.crypto_default()
    if warmup_bars < 1:
        raise ValueError("warmup_bars must be positive")
    if not (0.1 <= in_sample_fraction < validation_fraction <= 0.95):
        raise ValueError("split fractions must satisfy 0.1 <= in_sample < validation <= 0.95")
    if len(base) <= warmup_bars + 2:
        raise ValueError("not enough candles for the requested warmup")

    all_trades: list[SimulatedTrade] = []
    all_selections: list[SelectionRecord] = []
    for engine in engines:
        trades, selections = simulate_engine(
            base, engine, htf=htf, warmup_bars=warmup_bars, costs=costs)
        all_trades.extend(trades)
        all_selections.extend(selections)
    selected_trades, selected_selections = simulate_selector(
        base, engines, htf=htf, warmup_bars=warmup_bars, costs=costs,
        calibration=calibration, require_calibrated=require_calibrated,
        policy=policy)
    decisions = len(selected_selections)
    all_trades.extend(replace(trade, engine=f"selector:{trade.engine}") for trade in selected_trades)
    all_selections.extend(selected_selections)

    start = base.candles[warmup_bars].close_time
    end = base.candles[-1].close_time
    return SimulationResult(
        trades=all_trades, selections=all_selections, bar_count=len(base),
        decision_count=decisions, start=start, end=end, warmup_bars=warmup_bars,
        engines=tuple(engine.name for engine in engines),
        in_sample_fraction=in_sample_fraction, validation_fraction=validation_fraction)


def simulate_engine(base: SeriesFeatures, engine: StrategyEngine, *,
                    htf: SeriesFeatures | None = None, warmup_bars: int = 200,
                    costs: ResearchCosts | None = None,
                    ) -> tuple[list[SimulatedTrade], list[SelectionRecord]]:
    """Simulate one engine's own rules, without selector regime gating."""
    trades, selections, _ = _simulate(
        base, [engine], htf=htf, warmup_bars=warmup_bars,
        costs=costs or ResearchCosts.crypto_default(), calibration=None,
        require_calibrated=False, one_position_at_a_time=True, use_selector=False,
        policy=None)
    return trades, selections


def simulate_selector(base: SeriesFeatures, engines: Sequence[StrategyEngine] = ENGINES, *,
                      htf: SeriesFeatures | None = None, warmup_bars: int = 200,
                      costs: ResearchCosts | None = None,
                      calibration: TradeConfidence | None = None,
                      require_calibrated: bool = False,
                      policy: RegimePolicy | None = None,
                      ) -> tuple[list[SimulatedTrade], list[SelectionRecord]]:
    """Simulate the adaptive selector over all engines at once."""
    trades, selections, _ = _simulate(
        base, list(engines), htf=htf, warmup_bars=warmup_bars,
        costs=costs or ResearchCosts.crypto_default(), calibration=calibration,
        require_calibrated=require_calibrated, one_position_at_a_time=True,
        use_selector=True, policy=policy)
    return trades, selections


def _simulate(base: SeriesFeatures, engines: Sequence[StrategyEngine], *,
              htf: SeriesFeatures | None, warmup_bars: int, costs: ResearchCosts,
              calibration: TradeConfidence | None, require_calibrated: bool,
              one_position_at_a_time: bool,
              use_selector: bool,
              policy: RegimePolicy | None = None) -> tuple[list[SimulatedTrade], list[SelectionRecord], int]:
    symbol = base.candles[0].symbol
    timeframe = base.candles[0].timeframe
    trades: list[SimulatedTrade] = []
    selections: list[SelectionRecord] = []
    open_trade: SimulatedTrade | None = None
    pending_setup: Setup | None = None
    pending_selection: Selection | None = None
    pending_time: datetime | None = None
    decision_count = 0
    last_index = len(base) - 3  # leave one bar for the entry fill and one for management

    for index in range(warmup_bars, len(base)):
        candle = base.candles[index]

        if open_trade is not None and _manage(open_trade, base, index, costs):
            open_trade = None

        # Fill a signal generated on the previous bar.
        if pending_setup is not None and (open_trade is None or not one_position_at_a_time):
            assert pending_selection is not None
            assert pending_time is not None
            raw_entry = float(candle.open)
            direction = pending_setup.direction
            immediate_stop = (raw_entry <= pending_setup.stop_loss if direction == "LONG"
                              else raw_entry >= pending_setup.stop_loss)
            entry_price, _ = _fill_with_costs(direction, raw_entry, True, costs)
            trade = SimulatedTrade(
                trade_id=f"{pending_setup.engine}:{symbol}:{pending_time.isoformat()}",
                engine=pending_setup.engine, direction=direction, symbol=symbol,
                timeframe=timeframe, regime=pending_setup.regime,
                quality=pending_setup.quality, signal_time=pending_time,
                entry_time=candle.close_time, entry_index=index,
                reference_price=pending_setup.reference_price, entry_price=entry_price,
                stop_loss=pending_setup.stop_loss, target=pending_setup.target,
                max_bars=pending_setup.max_bars,
                htf_trend=pending_selection.htf_trend,
                confidence_state=pending_selection.confidence_state,
                trade_confidence=pending_selection.trade_confidence,
                reasons=pending_setup.reasons,
            )
            trades.append(trade)
            if immediate_stop:
                _close(trade, candle=candle, raw_exit=raw_entry, reason="stopped_out",
                       costs=costs, exit_time=candle.close_time, bars_held=0)
            elif not _manage(trade, base, index, costs):
                # The entry bar is part of the position's life; stop takes
                # precedence if it and the target are both touched.
                open_trade = trade
            pending_setup = None
            pending_selection = None
            pending_time = None

        if index > last_index:
            continue

        ctx = EntryContext(features=base, index=index, htf=htf,
                           htf_index=htf.htf_index(candle.close_time) if htf is not None else None)
        assessment = classify_regime(base, index, htf=htf, htf_index=ctx.htf_index)
        candidates = tuple(
            setup for engine in engines
            for setup in (engine.evaluate(ctx, assessment.regime),)
            if setup is not None)
        if use_selector:
            selection = select(ctx, assessment, candidates, calibration,
                               require_calibrated=require_calibrated, policy=policy)
        else:
            best = max(candidates, key=lambda item: (item.quality, item.reward_risk), default=None)
            if best is None:
                selection = Selection("NO_TRADE", None, assessment,
                                      ("No setup from this engine at this bar.",), (), 0,
                                      "not_applicable", None, ctx.htf_trend())
            else:
                best = replace(best, regime=assessment.regime.value)
                selection = Selection("TRADE", best, assessment,
                                      (f"Independent {best.engine} evaluation.",), (), 0,
                                      "uncalibrated", None, ctx.htf_trend())
        decision_count += 1
        selections.append(SelectionRecord(
            time=candle.close_time, regime=assessment.regime.value,
            action=selection.action,
            engine=selection.setup.engine if selection.setup else None,
            direction=selection.setup.direction if selection.setup else None,
            quality=selection.setup.quality if selection.setup else None,
            confidence_state=selection.confidence_state,
            reasons=selection.reasons, rejected=len(selection.rejected),
            rejection_reasons=tuple(item.reason for item in selection.rejected),
            duplicate_suppressed=selection.duplicate_suppressed))
        if selection.action == "TRADE" and selection.setup is not None and (
                open_trade is None or not one_position_at_a_time):
            pending_setup = replace(selection.setup, regime=assessment.regime.value)
            pending_selection = selection
            pending_time = candle.close_time

    return trades, selections, decision_count
