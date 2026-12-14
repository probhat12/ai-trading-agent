"""Phase 2 research run: failure analysis, trend validation, policy improvement,
prediction accuracy and a three-way strategy comparison.

Example (from the ``backend`` directory):

    python -m scripts.research_phase2 \
        --symbols BTC/USDT ETH/USDT SOL/USDT \
        --start 2023-12-01T00:00:00Z --end 2024-12-01T00:00:00Z \
        --output ../research-artifacts/phase2/phase2-report.json

Every strategy in Task 5 receives the same native 15m and 1h candle batches and
the same flat cost model. The production baseline is executed by the real
backtesting engine (``app.backtesting.engine.evaluate_backtest``) with the
registered ``stage3.baseline@1.0.0`` analyzer; it is not re-implemented here.

Nothing in this script places an order, writes to a database, alters a
production signal or touches ``backtest-artifacts/``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from statistics import fmean
from typing import Any

from app.backtesting.engine import (BacktestConfig, BacktestDataset, CostModel,
                                   evaluate_backtest)
from app.data.binance import BinanceMarketData
from app.models.market import MarketType, normalize_candles
from app.research.comparison import series_digest
from app.research.engines import TrendFollowing
from app.research.features import build_features, resample
from app.research.improvement import failure_analysis
from app.research.policy import learn_policy
from app.research.prediction_audit import audit_symbol, pool_symbols
from app.research.simulator import (ResearchCosts, breakdown, metrics,
                                    simulate_engine, simulate_selector,
                                    split_metrics)
from app.strategies.versions import DEFAULT_REGISTRY


BASELINE_KEY = "stage3.baseline@1.0.0"
TREND_TIMEFRAMES = ("15m", "1h", "4h")
BASELINE_CLOSED = ("target_reached", "stopped_out", "expired")


def _date(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamps must include a UTC offset")
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(timezone.utc).isoformat()


def _boundary(start: datetime, end: datetime, fraction: float) -> float:
    return start.timestamp() + (end - start).total_seconds() * fraction


def _research_summary(trades, *, start: datetime, end: datetime,
                      in_sample_fraction: float,
                      validation_fraction: float) -> dict[str, Any]:
    boundary = _boundary(start, end, validation_fraction)
    test_only = [trade for trade in trades
                 if trade.entry_time.timestamp() >= boundary]
    return {
        "overall": metrics(trades),
        "segments": split_metrics(trades, start, end,
                                  in_sample_fraction=in_sample_fraction,
                                  validation_fraction=validation_fraction),
        "test_only": metrics(test_only),
        "by_regime": breakdown(trades, "regime"),
        "by_engine": breakdown(trades, "engine"),
        "by_symbol": breakdown(trades, "symbol"),
    }


def _baseline_metrics(closed: list[Any]) -> dict[str, Any]:
    wins = [trade for trade in closed if (trade.net_pnl_quote or 0.0) > 0]
    losses = [trade for trade in closed if (trade.net_pnl_quote or 0.0) < 0]
    positive = sum(trade.net_r or 0.0 for trade in wins)
    negative = abs(sum(trade.net_r or 0.0 for trade in losses))
    ordered = sorted(closed, key=lambda trade: trade.exit_time or trade.signal_time)
    equity = 100.0
    peak = equity
    drawdown = 0.0
    for trade in ordered:
        equity += trade.net_return_pct or 0.0
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    values = [trade.net_r for trade in closed if trade.net_r is not None]
    returns = [trade.net_return_pct for trade in closed if trade.net_return_pct is not None]
    denominator = len(wins) + len(losses)
    return {
        "trades": len(closed),
        "win_rate": len(wins) / denominator if denominator else None,
        "profit_factor": positive / negative if negative > 0 else None,
        "expectancy_r": fmean(values) if values else None,
        "average_net_return_pct": fmean(returns) if returns else None,
        "net_r": sum(values),
        "maximum_drawdown_pct_summed": drawdown,
    }


def _baseline_closed(trades) -> list[Any]:
    return [trade for trade in trades
            if trade.entry_price is not None and trade.status in BASELINE_CLOSED]


def _baseline_section(fetched: dict[str, tuple[Any, Any]], *,
                      args: argparse.Namespace, start: datetime,
                      end: datetime) -> dict[str, Any]:
    costs = CostModel(fee_bps_per_side=args.fee_bps,
                      spread_bps_round_trip=args.spread_bps,
                      slippage_bps_per_side=args.slippage_bps)
    config = BacktestConfig(crypto_costs=costs, in_sample_fraction=0.5,
                            walk_forward_folds=1)
    version = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0")
    overall: list[Any] = []
    per_symbol: dict[str, Any] = {}
    for symbol, (fifteen, hourly) in fetched.items():
        dataset = BacktestDataset(symbol=symbol, market_type=MarketType.CRYPTO,
                                  hourly=hourly, fifteen_minute=fifteen)
        print(f"baseline: {symbol} ({len(fifteen.candles)} 15m bars)",
              file=sys.stderr, flush=True)
        report = evaluate_backtest(dataset, config, start=start, end=end,
                                   strategy_version=version)
        overall.extend(report.overall.trades)
        per_symbol[symbol] = {
            "overall": _baseline_metrics(_baseline_closed(report.overall.trades)),
            "wait_signals": report.overall.metrics["wait_signals"],
            "total_signals": report.overall.metrics["total_signals"],
        }
    return {
        "strategy": BASELINE_KEY,
        "window": {"start": _iso(start), "end": _iso(end)},
        "overall": _baseline_metrics(_baseline_closed(overall)),
        "per_symbol": per_symbol,
        "note": ("Executed by app.backtesting.engine with the registered production "
                 "analyzer on the same native 15m/1h batches as every research mode."),
    }


def _trend_validation(series: dict[str, dict[str, Any]], *,
                      warmup_bars: int, costs: ResearchCosts,
                      in_sample_fraction: float,
                      validation_fraction: float) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for symbol, frames in series.items():
        for timeframe in TREND_TIMEFRAMES:
            base = frames[timeframe]
            if len(base) <= warmup_bars + 2:
                continue
            htf = frames["1h"] if timeframe == "15m" else (
                frames["4h"] if timeframe == "1h" else None)
            trades, _ = simulate_engine(base, TrendFollowing(), htf=htf,
                                        warmup_bars=warmup_bars, costs=costs)
            start = base.candles[warmup_bars].close_time
            end = base.candles[-1].close_time
            results.setdefault(timeframe, {"per_symbol": {}, "pooled_trades": []})
            results[timeframe]["per_symbol"][symbol] = _research_summary(
                trades, start=start, end=end,
                in_sample_fraction=in_sample_fraction,
                validation_fraction=validation_fraction)
            results[timeframe]["pooled_trades"].extend(trades)
    output: dict[str, Any] = {}
    for timeframe, section in results.items():
        trades = section.pop("pooled_trades")
        start = min(frames[timeframe].candles[warmup_bars].close_time
                    for frames in series.values())
        end = max(frames[timeframe].candles[-1].close_time
                  for frames in series.values())
        output[timeframe] = {
            "engine": "trend_following",
            "per_symbol": section["per_symbol"],
            "pooled": _research_summary(trades, start=start, end=end,
                                        in_sample_fraction=in_sample_fraction,
                                        validation_fraction=validation_fraction),
        }
    return output


def _policy_section(current_trades, series: dict[str, dict[str, Any]], *,
                    start: datetime, end: datetime, warmup_bars: int,
                    costs: ResearchCosts, in_sample_fraction: float,
                    validation_fraction: float) -> dict[str, Any]:
    boundary = _boundary(start, end, validation_fraction)
    training = [trade for trade in current_trades
                if trade.entry_time.timestamp() < boundary]
    policy = learn_policy(training, fitted_from="train_plus_validation")
    improved: list[Any] = []
    for symbol, frames in series.items():
        trades, _ = simulate_selector(frames["1h"], htf=frames["4h"],
                                      warmup_bars=warmup_bars, costs=costs,
                                      policy=policy)
        improved.extend(trades)
    return {
        "policy": policy.to_dict(),
        "fitted_boundary": _iso(datetime.fromtimestamp(boundary, tz=timezone.utc)),
        "training_trades": len(training),
        "test_trades_seen_by_fit": sum(
            1 for trade in training if trade.entry_time.timestamp() >= boundary),
        "current_challenger": _research_summary(
            current_trades, start=start, end=end,
            in_sample_fraction=in_sample_fraction,
            validation_fraction=validation_fraction),
        "improved_challenger": _research_summary(
            improved, start=start, end=end,
            in_sample_fraction=in_sample_fraction,
            validation_fraction=validation_fraction),
        "improvement_delta_test": _delta(
            metrics([t for t in improved if t.entry_time.timestamp() >= boundary]),
            metrics([t for t in current_trades if t.entry_time.timestamp() >= boundary])),
    }


def _delta(improved: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    keys = ("trades", "win_rate", "profit_factor", "expectancy_r", "net_r",
            "maximum_drawdown_r")
    output = {}
    for key in keys:
        left, right = improved.get(key), current.get(key)
        output[key] = (None if left is None or right is None
                       else round(float(left) - float(right), 6))
    return output


def _prediction_section(fetched: dict[str, tuple[Any, Any]]) -> dict[str, Any]:
    audits = []
    for symbol, (fifteen, hourly) in fetched.items():
        four_hour = normalize_candles(resample(hourly.candles, "4h"), detect_gaps=True)
        audits.append(audit_symbol(fifteen, hourly, four_hour, symbol=symbol))
    return {
        "separation": ("UP/DOWN/SIDEWAYS accuracy only; no entry, stop, target or "
                       "LONG/SHORT trade signal is produced by this audit"),
        "per_symbol": audits,
        "pooled": pool_symbols(audits),
    }


async def _run(args: argparse.Namespace) -> Path:
    adapter = BinanceMarketData()
    fetched: dict[str, tuple[Any, Any]] = {}
    try:
        for symbol in args.symbols:
            fifteen = await adapter.fetch_historical_klines(
                symbol, "15m", args.start, args.end)
            hourly = await adapter.fetch_historical_klines(
                symbol, "1h", args.start, args.end)
            print(f"fetched {symbol}: {len(fifteen.candles)} 15m, "
                  f"{len(hourly.candles)} 1h", file=sys.stderr, flush=True)
            fetched[symbol] = (fifteen, hourly)
    finally:
        await adapter.aclose()

    series = {
        symbol: {
            "15m": build_features(fifteen),
            "1h": build_features(hourly),
            "4h": build_features(resample(hourly.candles, "4h")),
        }
        for symbol, (fifteen, hourly) in fetched.items()
    }

    warmup = args.warmup_bars
    start = min(frames["1h"].candles[warmup].close_time for frames in series.values())
    end = max(frames["1h"].candles[-1].close_time for frames in series.values())
    costs = ResearchCosts(fee_bps_per_side=args.fee_bps,
                          spread_bps_round_trip=args.spread_bps,
                          slippage_bps_per_side=args.slippage_bps)

    print("current adaptive selector...", file=sys.stderr, flush=True)
    current: list[Any] = []
    for symbol, frames in series.items():
        trades, _ = simulate_selector(frames["1h"], htf=frames["4h"],
                                      warmup_bars=warmup, costs=costs)
        current.extend(trades)
        print(f"  {symbol}: {len(trades)} trades", file=sys.stderr, flush=True)

    print("failure analysis...", file=sys.stderr, flush=True)
    failures = failure_analysis(current, start=start, end=end,
                                in_sample_fraction=args.in_sample_fraction,
                                validation_fraction=args.validation_fraction)

    print("trend-following validation...", file=sys.stderr, flush=True)
    trend = _trend_validation(series, warmup_bars=warmup, costs=costs,
                              in_sample_fraction=args.in_sample_fraction,
                              validation_fraction=args.validation_fraction)

    print("selector policy...", file=sys.stderr, flush=True)
    policy = _policy_section(current, series, start=start, end=end,
                             warmup_bars=warmup, costs=costs,
                             in_sample_fraction=args.in_sample_fraction,
                             validation_fraction=args.validation_fraction)

    print("prediction accuracy audit...", file=sys.stderr, flush=True)
    predictions = _prediction_section(fetched)

    comparison_start = start + (end - start) * args.validation_fraction
    baseline = None
    if not args.skip_baseline:
        print(f"production baseline backtest on held-out window from "
              f"{_iso(comparison_start)}...", file=sys.stderr, flush=True)
        baseline = _baseline_section(fetched, args=args, start=comparison_start,
                                     end=end)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "request": {
            "symbols": args.symbols,
            "start": _iso(args.start),
            "end": _iso(args.end),
            "evaluated_start": _iso(start),
            "evaluated_end": _iso(end),
            "warmup_bars": warmup,
            "source": "binance_spot",
            "command": "python -m scripts.research_phase2",
        },
        "assumptions": {
            "decision_rule": ("a decision at bar i uses completed candles up to and "
                              "including i and fills at the open of bar i + 1"),
            "execution": ("stop before target; a gap fills at the candle open when it "
                          "is worse than the level"),
            "costs": {
                "fee_bps_per_side": costs.fee_bps_per_side,
                "spread_bps_round_trip": costs.spread_bps_round_trip,
                "slippage_bps_per_side": costs.slippage_bps_per_side,
            },
            "risk_fraction_per_trade": 0.01,
            "in_sample_fraction": args.in_sample_fraction,
            "validation_fraction": args.validation_fraction,
            "split_rule": "chronological by trade entry time; test is never fitted",
            "probability_claim": ("none: engine quality is an uncalibrated structural "
                                  "score, not a win probability"),
        },
        "dataset": {
            "symbols": sorted(series),
            "bars": {
                "15m": sum(len(frames["15m"]) for frames in series.values()),
                "1h": sum(len(frames["1h"]) for frames in series.values()),
                "4h": sum(len(frames["4h"]) for frames in series.values()),
            },
            "digests": {
                "15m": {symbol: series_digest(frames["15m"]) for symbol, frames in series.items()},
                "1h": {symbol: series_digest(frames["1h"]) for symbol, frames in series.items()},
            },
        },
        "task1_failure_analysis": failures,
        "task2_trend_following": trend,
        "task3_selector_policy": policy,
        "task4_predictions": predictions,
        "task5_comparison": {
            "window": {"start": _iso(comparison_start), "end": _iso(end)},
            "production_baseline": baseline,
            "current_adaptive_challenger": policy["current_challenger"],
            "improved_challenger": policy["improved_challenger"],
            "identical_dataset": True,
            "same_costs": True,
            "automatic_winner_selection": False,
            "note": ("All three are measured over the same held-out window on the same "
                     "candles and costs. The baseline decides on completed 15m bars "
                     "with its own 1h/15m rule set; the research modes decide on "
                     "completed 1h bars. They share data, window and costs, not a "
                     "decision cadence."),
        },
        "limitations": [
            "Signal-level study; research modes may hold one position at a time and "
            "sum R at 1% risk. Compounded equity is illustrative.",
            "The engine set and its structural thresholds were fixed a priori and "
            "were not cross-validated.",
            "The policy was fitted on train + validation entries only and evaluated on "
            "the untouched test segment; nothing was tuned after seeing test results.",
            "Costs are one flat assumption; funding, borrow and variable liquidity are "
            "not modelled.",
            "Results are hypothetical simulations, not live performance, and the "
            "production strategy was not replaced.",
        ],
    }

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise SystemExit(f"refusing to overwrite existing evidence: {output}")
    output.write_text(json.dumps(report, indent=2, sort_keys=True, default=str) + "\n",
                      encoding="utf-8")
    _print_summary(report)
    print(f"report: {output}")
    return output


def _print_summary(report: dict[str, Any]) -> None:
    def row(name: str, section: dict[str, Any], label: str = "overall") -> str:
        values = section.get(label) or {}
        if not values:
            return f"{name:<28} no data"
        win = values.get("win_rate")
        pf = values.get("profit_factor")
        exp = values.get("expectancy_r")
        return (f"{name:<28}{values.get('trades', 0):>7}"
                f"{'n/a' if win is None else f'{win * 100:.1f}':>7}"
                f"{'n/a' if pf is None else f'{pf:.3f}':>7}"
                f"{'n/a' if exp is None else f'{exp:+.3f}':>8}"
                f"{values.get('net_r', 0.0):>9.1f}")

    comparison = report["task5_comparison"]
    print(f"\nTask 5 — three-way comparison on held-out window "
          f"{comparison['window']['start'][:10]} -> {comparison['window']['end'][:10]}")
    print(f"{'strategy':<28}{'trades':>7}{'win%':>7}{'PF':>7}{'exp R':>8}{'net R':>9}")
    baseline = comparison.get("production_baseline")
    if baseline:
        print(row("stage3.baseline", baseline))
    else:
        print(f"{'stage3.baseline':<28} skipped")
    print(row("current adaptive", comparison["current_adaptive_challenger"], "test_only"))
    print(row("improved adaptive", comparison["improved_challenger"], "test_only"))
    selection = report["task3_selector_policy"]["policy"]
    allowed = len(selection.get("allowed_cells", []))
    suppressed = len(selection.get("suppressed_cells", []))
    print(f"\npolicy: {allowed} allowed cells, {suppressed} suppressed cells, "
          f"fitted on {report['task3_selector_policy']['training_trades']} train+validation trades")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Phase 2 strategy improvement research run.")
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--start", type=_date, required=True)
    parser.add_argument("--end", type=_date, required=True)
    parser.add_argument("--warmup-bars", type=int, default=240)
    parser.add_argument("--in-sample-fraction", type=float, default=0.6)
    parser.add_argument("--validation-fraction", type=float, default=0.8)
    parser.add_argument("--fee-bps", type=float, default=10.0)
    parser.add_argument("--spread-bps", type=float, default=2.0)
    parser.add_argument("--slippage-bps", type=float, default=5.0)
    parser.add_argument("--skip-baseline", action="store_true")
    parser.add_argument("--output",
                        default="../research-artifacts/phase2/phase2-report.json")
    args = parser.parse_args()
    if args.start >= args.end:
        raise SystemExit("--start must be before --end")
    if not (0.1 <= args.in_sample_fraction < args.validation_fraction <= 0.95):
        raise SystemExit("--in-sample-fraction must be below --validation-fraction")
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
