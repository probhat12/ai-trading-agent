"""Phase 3 research run: independent strategy validation.

This is a continuation of Phase 2. It does **not** refit or retune anything. It
loads the frozen engine/regime policy that Phase 2 learned from its train +
validation segment, then applies that exact policy, unchanged, to a period that
neither earlier research run used:

    fresh evaluation window: 2022-12-01T00:00:00Z -> 2023-11-30T23:59:59Z

Earlier windows for reference:

* Phase 1 ``research_compare`` evaluated 2024-12-01 -> 2026-12-01.
* Phase 2 ``research_phase2`` fitted/evaluated 2023-12-01 -> 2024-12-01 and its
  policy was fitted on entries before 2024-09-20.

So the fresh window is a genuine backward out-of-sample holdout for the frozen
policy. Four views are measured over the same candles and cost model:

1. ``stage3.baseline@1.0.0`` executed by the real backtesting engine.
2. the current adaptive selector (no policy).
3. the improved adaptive selector with the frozen Phase 2 policy.
4. standalone 1H trend following (the Phase 2 challenger engine on its own).

Resumability
------------
The production baseline is slow (roughly half an hour per symbol-year), so the
run is checkpointed:

* ``checkpoints/measurements.json`` holds the current / improved / 1H-trend
  results and the dataset identity. If it exists and matches the request, those
  experiments are **not** repeated.
* ``checkpoints/baseline-<SYMBOL>.json`` holds one completed baseline symbol
  (trade records, metrics and the dataset identity). A rerun skips every symbol
  already present and continues with the rest.

Every checkpoint stores the SHA-256 digests of the 15m and 1h series and the
frozen-policy digest. A resume that does not reproduce the same data aborts
instead of silently mixing two datasets.

Nothing here places an order, writes to a database, alters a production signal
or touches ``backtest-artifacts/``. The output report is never overwritten.

Example (from the ``backend`` directory)::

    python -m scripts.research_phase3 \
        --symbols BTC/USDT ETH/USDT SOL/USDT \
        --start 2022-12-01T00:00:00Z --end 2023-11-30T23:59:59Z \
        --jobs 3 \
        --output ../research-artifacts/phase3/phase3-report.json
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import multiprocessing
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import fmean, stdev
from types import SimpleNamespace
from typing import Any, Sequence

from app.backtesting.engine import (BacktestConfig, BacktestDataset, CostModel,
                                   run_backtest)
from app.data.binance import BinanceMarketData
from app.models.market import MarketType
from app.research.calibration import wilson_interval
from app.research.comparison import series_digest
from app.research.engines import TrendFollowing
from app.research.features import build_features, resample
from app.research.policy import ALLOW, SUPPRESS, EvidenceCell, RegimePolicy
from app.research.regime import classify_regime
from app.research.simulator import (ResearchCosts, breakdown, metrics,
                                    simulate_engine, simulate_selector)
from app.strategies.versions import DEFAULT_REGISTRY

BASELINE_KEY = "stage3.baseline@1.0.0"
BASELINE_CLOSED = ("target_reached", "stopped_out", "expired")
CHECKPOINT_DIR = "checkpoints"
CI_Z = 1.96


def _date(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamps must include a UTC offset")
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(timezone.utc).isoformat()


def _log(message: str) -> None:
    print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {message}",
          file=sys.stderr, flush=True)


def _cell_from_dict(row: dict[str, Any]) -> EvidenceCell:
    return EvidenceCell(
        engine=row["engine"], regime=row.get("regime"), n=row["n"],
        wins=row["wins"], win_rate=float(row["win_rate"]), mean_r=float(row["mean_r"]),
        stdev_r=row.get("stdev_r"), lower_r=row.get("lower_r"), upper_r=row.get("upper_r"),
        wilson_low=float(row["wilson_low"]), wilson_high=float(row["wilson_high"]),
        decision=row["decision"], reason=row["reason"],
    )


def policy_from_dict(payload: dict[str, Any]) -> RegimePolicy:
    """Rebuild the exact frozen policy Phase 2 wrote into its report.

    The serialized ``to_dict`` output contains every ``EvidenceCell`` field, so
    the policy can be reconstructed without refetching the Phase 2 data or
    refitting anything.
    """
    engine_level = {row["engine"]: _cell_from_dict(row)
                    for row in payload["engine_level"]}
    cells = {(row["engine"], row["regime"]): _cell_from_dict(row)
             for row in payload["cells"]}
    return RegimePolicy(
        engine_level=engine_level, cells=cells,
        minimum_samples=int(payload.get("minimum_samples", 30)),
        confidence_z=float(payload.get("confidence_z", 1.6448536269514722)),
        fitted_from=str(payload.get("fitted_from", "train_plus_validation")),
        samples=int(payload.get("samples", 0)),
    )


# --------------------------------------------------------------------------- #
# Statistics helpers
# --------------------------------------------------------------------------- #

def _mean_ci(values: Sequence[float | None]) -> dict[str, Any]:
    """Normal-approximation 95% confidence interval for the mean R multiple."""
    usable = [float(value) for value in values if value is not None]
    if not usable:
        return {"n": 0, "mean": None, "low": None, "high": None,
                "method": "normal approximation, 95%"}
    mean = fmean(usable)
    if len(usable) < 2:
        return {"n": len(usable), "mean": mean, "low": None, "high": None,
                "method": "normal approximation, 95% (n < 2, no spread)"}
    half = CI_Z * stdev(usable) / math.sqrt(len(usable))
    return {"n": len(usable), "mean": mean, "low": mean - half, "high": mean + half,
            "method": "normal approximation, 95%"}


def _win_ci(wins: int, total: int) -> dict[str, Any]:
    low, high = wilson_interval(wins, total, z=CI_Z)
    return {"n": total, "low": low, "high": high,
            "method": "Wilson score interval, 95%"}


def _ci_from_trades(trades: Sequence[Any]) -> dict[str, Any]:
    values = [getattr(trade, "net_r", None) for trade in trades]
    wins = sum(1 for value in values if value is not None and value > 0)
    losses = sum(1 for value in values if value is not None and value < 0)
    return {
        "expectancy_r": _mean_ci(values),
        "win_rate": _win_ci(wins, wins + losses),
    }


def _ci_by(trades: Sequence[Any], attribute: str) -> dict[str, Any]:
    groups: dict[str, list[Any]] = {}
    for trade in trades:
        groups.setdefault(str(getattr(trade, attribute)), []).append(trade)
    return {key: _ci_from_trades(value) for key, value in sorted(groups.items())}


# --------------------------------------------------------------------------- #
# Production baseline
# --------------------------------------------------------------------------- #

def _baseline_metrics(closed: Sequence[Any]) -> dict[str, Any]:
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
        "win_rate_ci_95": _win_ci(len(wins), denominator),
        "profit_factor": positive / negative if negative > 0 else None,
        "expectancy_r": fmean(values) if values else None,
        "expectancy_r_ci_95": _mean_ci(values),
        "average_net_return_pct": fmean(returns) if returns else None,
        "net_r": sum(values),
        "maximum_drawdown_pct_summed": drawdown,
    }


def _baseline_closed(trades) -> list[Any]:
    return [trade for trade in trades
            if trade.entry_price is not None and trade.status in BASELINE_CLOSED]


def _trade_record(trade: Any) -> dict[str, Any]:
    return {
        "net_pnl_quote": trade.net_pnl_quote,
        "net_r": trade.net_r,
        "net_return_pct": trade.net_return_pct,
        "signal_time": _iso(trade.signal_time),
        "exit_time": _iso(trade.exit_time),
    }


def _record_trade(record: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        net_pnl_quote=record.get("net_pnl_quote"),
        net_r=record.get("net_r"),
        net_return_pct=record.get("net_return_pct"),
        signal_time=_date(record["signal_time"]) if record.get("signal_time") else None,
        exit_time=_date(record["exit_time"]) if record.get("exit_time") else None,
    )


def _baseline_symbol(symbol: str, fifteen, hourly, *,
                     costs: dict[str, float], start: datetime,
                     end: datetime) -> dict[str, Any]:
    """Run one baseline symbol. Safe to call in a worker process."""
    model = CostModel(fee_bps_per_side=costs["fee_bps_per_side"],
                      spread_bps_round_trip=costs["spread_bps_round_trip"],
                      slippage_bps_per_side=costs["slippage_bps_per_side"])
    config = BacktestConfig(crypto_costs=model, in_sample_fraction=0.5,
                            walk_forward_folds=1)
    version = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0")
    dataset = BacktestDataset(symbol=symbol, market_type=MarketType.CRYPTO,
                              hourly=hourly, fifteen_minute=fifteen)
    total = sum(1 for candle in fifteen.candles if start <= candle.close_time < end)
    _log(f"baseline {symbol}: start ({total} 15m decision bars)")

    def progress(phase: str, done: int, bars: int) -> None:
        _log(f"baseline {symbol}: {phase} {done}/{bars} ({done / bars:.0%})")

    # ``evaluate_backtest`` runs its "overall" phase first, with empty caches,
    # through exactly this call. Calling it directly produces the same trades
    # without the three extra in-sample / out-of-sample / walk-forward passes.
    result = run_backtest(dataset, config, start=start, end=end,
                          strategy_version=version, _phase="overall",
                          _progress=progress)
    closed = _baseline_closed(result.trades)
    _log(f"baseline {symbol}: done ({len(closed)} closed trades)")
    records = []
    for trade in closed:
        record = _trade_record(trade)
        record["symbol"] = symbol
        records.append(record)
    return {
        "symbol": symbol,
        "window": {"start": _iso(start), "end": _iso(end)},
        "metrics": _baseline_metrics(closed),
        "wait_signals": result.metrics["wait_signals"],
        "total_signals": result.metrics["total_signals"],
        "trades": records,
    }


def _regime_index(bars: Sequence[Any], when: datetime) -> int:
    low, high = 0, len(bars)
    while low < high:
        middle = (low + high) // 2
        if bars[middle].close_time <= when:
            low = middle + 1
        else:
            high = middle
    return low - 1


def _label_regimes(section: dict[str, Any], frames_1h, frames_4h) -> None:
    """Attach post-hoc research regime labels to baseline trade records."""
    bars_1h, bars_4h = frames_1h.candles, frames_4h.candles
    for record in section["trades"]:
        record["regime"] = "unknown"
        when = record.get("signal_time")
        if not when:
            continue
        moment = _date(when)
        index_1h = _regime_index(bars_1h, moment)
        index_4h = _regime_index(bars_4h, moment)
        if index_1h < 1 or index_4h < 1:
            continue
        try:
            assessment = classify_regime(frames_1h, index_1h, htf=frames_4h,
                                         htf_index=index_4h)
        except ValueError:
            continue
        record["regime"] = assessment.regime.value


def _baseline_section(results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    records = [record for section in results.values() for record in section["trades"]]
    trades = [_record_trade(record) for record in records]
    by_regime: dict[str, list[Any]] = {}
    by_symbol: dict[str, list[Any]] = {}
    for record in records:
        trade = _record_trade(record)
        by_regime.setdefault(record.get("regime") or "unknown", []).append(trade)
        by_symbol.setdefault(record.get("symbol") or "unknown", []).append(trade)
    return {
        "strategy": BASELINE_KEY,
        "overall": _baseline_metrics(trades),
        "by_regime": {key: _baseline_metrics(value)
                      for key, value in sorted(by_regime.items())},
        "by_symbol": {key: _baseline_metrics(value)
                      for key, value in sorted(by_symbol.items())},
        "per_symbol": {
            symbol: {
                "overall": section["metrics"],
                "wait_signals": section["wait_signals"],
                "total_signals": section["total_signals"],
            }
            for symbol, section in sorted(results.items())
        },
    }


# --------------------------------------------------------------------------- #
# Adaptive challengers
# --------------------------------------------------------------------------- #

def _summary(trades: list[Any]) -> dict[str, Any]:
    return {
        "overall": metrics(trades),
        "overall_ci_95": _ci_from_trades(trades),
        "by_regime": breakdown(trades, "regime"),
        "by_regime_ci_95": _ci_by(trades, "regime"),
        "by_engine": breakdown(trades, "engine"),
        "by_symbol": breakdown(trades, "symbol"),
        "by_symbol_ci_95": _ci_by(trades, "symbol"),
        "by_direction": breakdown(trades, "direction"),
    }


def _delta(improved: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    keys = ("trades", "win_rate", "profit_factor", "expectancy_r", "net_r",
            "maximum_drawdown_r", "maximum_drawdown_pct_at_1pct_risk")
    output = {}
    for key in keys:
        left, right = improved.get(key), current.get(key)
        output[key] = (None if left is None or right is None
                       else round(float(left) - float(right), 6))
    return output


def _describe_policy(policy: RegimePolicy) -> dict[str, Any]:
    return {
        "minimum_samples": policy.minimum_samples,
        "confidence_z": round(policy.confidence_z, 6),
        "fitted_from": policy.fitted_from,
        "samples": policy.samples,
        "engine_level": [
            {"engine": cell.engine, "decision": cell.decision, "n": cell.n,
             "mean_r": round(cell.mean_r, 4)}
            for cell in sorted(policy.engine_level.values(), key=lambda c: c.engine)
        ],
        "allowed_cells": [
            {"engine": engine, "regime": regime, "decision": cell.decision,
             "n": cell.n, "mean_r": round(cell.mean_r, 4)}
            for (engine, regime), cell in sorted(policy.cells.items())
            if cell.decision == ALLOW
        ],
        "suppressed_cells": [
            {"engine": engine, "regime": regime, "decision": cell.decision,
             "n": cell.n, "mean_r": round(cell.mean_r, 4)}
            for (engine, regime), cell in sorted(policy.cells.items())
            if cell.decision == SUPPRESS
        ],
    }


# --------------------------------------------------------------------------- #
# Data and checkpoints
# --------------------------------------------------------------------------- #

async def _fetch(args: argparse.Namespace) -> dict[str, tuple[Any, Any]]:
    adapter = BinanceMarketData()
    fetched: dict[str, tuple[Any, Any]] = {}
    try:
        for symbol in args.symbols:
            fifteen = await adapter.fetch_historical_klines(symbol, "15m", args.start, args.end)
            hourly = await adapter.fetch_historical_klines(symbol, "1h", args.start, args.end)
            _log(f"fetched {symbol}: {len(fifteen.candles)} 15m, "
                 f"{len(hourly.candles)} 1h")
            fetched[symbol] = (fifteen, hourly)
    finally:
        await adapter.aclose()
    return fetched


def _slug(symbol: str) -> str:
    return symbol.replace("/", "-").replace(":", "_").lower()


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n",
                         encoding="utf-8")
    os.replace(temporary, path)


def _read_json(path: Path) -> Any | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _identity(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _build_series(fetched: dict[str, tuple[Any, Any]]) -> dict[str, dict[str, Any]]:
    return {
        symbol: {
            "15m": build_features(fifteen),
            "1h": build_features(hourly),
            "4h": build_features(resample(hourly.candles, "4h")),
        }
        for symbol, (fifteen, hourly) in fetched.items()
    }


# --------------------------------------------------------------------------- #
# Stages
# --------------------------------------------------------------------------- #

def _measure(args: argparse.Namespace, series: dict[str, dict[str, Any]],
             policy: RegimePolicy) -> dict[str, Any]:
    warmup = args.warmup_bars
    costs = ResearchCosts(fee_bps_per_side=args.fee_bps,
                          spread_bps_round_trip=args.spread_bps,
                          slippage_bps_per_side=args.slippage_bps)

    _log("current adaptive selector (no policy)...")
    current: list[Any] = []
    for symbol, frames in series.items():
        trades, _ = simulate_selector(frames["1h"], htf=frames["4h"],
                                      warmup_bars=warmup, costs=costs)
        current.extend(trades)
        _log(f"  {symbol}: {len(trades)} trades")

    _log("improved adaptive selector (frozen Phase 2 policy)...")
    improved: list[Any] = []
    decisions = 0
    refusals: dict[str, int] = {}
    for symbol, frames in series.items():
        trades, selections = simulate_selector(frames["1h"], htf=frames["4h"],
                                               warmup_bars=warmup, costs=costs,
                                               policy=policy)
        improved.extend(trades)
        decisions += len(selections)
        for selection in selections:
            for reason in selection.rejection_reasons:
                if reason.startswith("engine policy suppresses this setup"):
                    refusals[reason] = refusals.get(reason, 0) + 1
        _log(f"  {symbol}: {len(trades)} trades")

    _log("standalone 1H trend following...")
    trend: list[Any] = []
    for symbol, frames in series.items():
        trades, _ = simulate_engine(frames["1h"], TrendFollowing(), htf=frames["4h"],
                                    warmup_bars=warmup, costs=costs)
        trend.extend(trades)
        _log(f"  {symbol}: {len(trades)} trades")

    return {
        "current_adaptive": _summary(current),
        "improved_adaptive_frozen_policy": _summary(improved),
        "trend_following_1h": _summary(trend),
        "selector_decisions": decisions,
        "policy_refusal_counts": refusals,
    }


def _baseline_stage(args: argparse.Namespace,
                    fetched: dict[str, tuple[Any, Any]],
                    identity_digest: str,
                    start: datetime, end: datetime,
                    checkpoint_root: Path) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    costs = {"fee_bps_per_side": args.fee_bps,
             "spread_bps_round_trip": args.spread_bps,
             "slippage_bps_per_side": args.slippage_bps}
    results: dict[str, dict[str, Any]] = {}
    status: dict[str, str] = {}
    pending: list[str] = []

    for symbol in args.symbols:
        path = checkpoint_root / f"baseline-{_slug(symbol)}.json"
        saved = _read_json(path)
        if saved and saved.get("identity") == identity_digest:
            results[symbol] = saved
            status[symbol] = "restored from checkpoint"
            _log(f"baseline {symbol}: restored from checkpoint "
                 f"({saved['metrics']['trades']} trades)")
        elif saved:
            _log(f"baseline {symbol}: checkpoint identity mismatch, rerunning")
            pending.append(symbol)
        else:
            pending.append(symbol)

    if pending:
        jobs = max(1, min(args.jobs, len(pending)))
        if jobs == 1:
            for symbol in pending:
                fifteen, hourly = fetched[symbol]
                payload = _baseline_symbol(symbol, fifteen, hourly, costs=costs,
                                           start=start, end=end)
                payload["identity"] = identity_digest
                _write_json(checkpoint_root / f"baseline-{_slug(symbol)}.json", payload)
                results[symbol] = payload
                status[symbol] = "computed this run"
        else:
            context = multiprocessing.get_context("fork")
            with context.Pool(processes=jobs) as pool:
                jobs_map = {
                    pool.apply_async(
                        _baseline_worker,
                        (symbol, fetched[symbol][0], fetched[symbol][1]),
                        {"costs": costs, "start": start, "end": end,
                         "identity_digest": identity_digest,
                         "checkpoint_root": str(checkpoint_root)},
                    ): symbol
                    for symbol in pending
                }
                for result, symbol in jobs_map.items():
                    payload = result.get()
                    results[symbol] = payload
                    status[symbol] = "computed this run"
    ordered = {symbol: results[symbol] for symbol in args.symbols}
    return ordered, status


def _baseline_worker(symbol: str, fifteen, hourly, *, costs: dict[str, float],
                     start: datetime, end: datetime, identity_digest: str,
                     checkpoint_root: str) -> dict[str, Any]:
    payload = _baseline_symbol(symbol, fifteen, hourly, costs=costs,
                               start=start, end=end)
    payload["identity"] = identity_digest
    _write_json(Path(checkpoint_root) / f"baseline-{_slug(symbol)}.json", payload)
    return payload


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

async def _run(args: argparse.Namespace) -> Path:
    started = time.time()
    output = Path(args.output)
    if output.exists():
        raise SystemExit(f"refusing to overwrite existing evidence: {output}")

    policy_path = Path(args.policy_report)
    raw_policy = policy_path.read_bytes()
    policy_digest = hashlib.sha256(raw_policy).hexdigest()
    phase2 = json.loads(raw_policy)
    phase2_policy = phase2["task3_selector_policy"]
    policy = policy_from_dict(phase2_policy["policy"])

    _log(f"fetching {', '.join(args.symbols)}...")
    fetched = await _fetch(args)
    series = _build_series(fetched)

    warmup = args.warmup_bars
    start = min(frames["1h"].candles[warmup].close_time for frames in series.values())
    end = max(frames["1h"].candles[-1].close_time for frames in series.values())
    digests = {
        "15m": {symbol: series_digest(frames["15m"]) for symbol, frames in series.items()},
        "1h": {symbol: series_digest(frames["1h"]) for symbol, frames in series.items()},
    }
    bars = {
        "15m": sum(len(frames["15m"]) for frames in series.values()),
        "1h": sum(len(frames["1h"]) for frames in series.values()),
        "4h": sum(len(frames["4h"]) for frames in series.values()),
    }
    identity_payload = {
        "symbols": sorted(args.symbols),
        "warmup_bars": warmup,
        "requested": {"start": _iso(args.start), "end": _iso(args.end)},
        "evaluated": {"start": _iso(start), "end": _iso(end)},
        "costs": {"fee_bps_per_side": args.fee_bps,
                  "spread_bps_round_trip": args.spread_bps,
                  "slippage_bps_per_side": args.slippage_bps},
        "policy_sha256": policy_digest,
        "digests": digests,
    }
    identity_digest = _identity(identity_payload)
    _log(f"data identity {identity_digest[:16]}… window {_iso(start)} -> {_iso(end)}")

    checkpoint_root = output.parent / CHECKPOINT_DIR
    measurements_path = checkpoint_root / "measurements.json"
    measurements = _read_json(measurements_path)
    stages: dict[str, str] = {}
    if measurements is not None:
        if measurements.get("identity") != identity_digest:
            raise SystemExit(
                "existing measurements checkpoint was produced from a different "
                f"dataset/window/cost assumption ({measurements_path}); refusing to "
                "mix evidence. Move it aside to recompute.")
        stages["measurements"] = "restored from checkpoint"
        _log("measurements: restored from checkpoint (current, improved, 1H trend)")
    else:
        measurements = _measure(args, series, policy)
        measurements["identity"] = identity_digest
        measurements["created_at"] = datetime.now(timezone.utc).isoformat()
        _write_json(measurements_path, measurements)
        stages["measurements"] = "computed this run"

    _log(f"production baseline backtest {_iso(start)} -> {_iso(end)}...")
    baseline_results, baseline_status = _baseline_stage(
        args, fetched, identity_digest, start, end, checkpoint_root)

    for symbol, section in baseline_results.items():
        _label_regimes(section, series[symbol]["1h"], series[symbol]["4h"])
    for symbol, section in baseline_results.items():
        section["regime_labels"] = "post-hoc research regime classification at signal time"
    baseline = _baseline_section(baseline_results)
    baseline["window"] = {"start": _iso(start), "end": _iso(end)}
    baseline["per_symbol_status"] = baseline_status

    current_summary = measurements["current_adaptive"]
    improved_summary = measurements["improved_adaptive_frozen_policy"]
    trend_summary = measurements["trend_following_1h"]
    current_overall = current_summary["overall"]
    improved_overall = improved_summary["overall"]

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "request": {
            "symbols": args.symbols,
            "start": _iso(args.start),
            "end": _iso(args.end),
            "evaluated_start": _iso(start),
            "evaluated_end": _iso(end),
            "warmup_bars": warmup,
            "jobs": args.jobs,
            "source": "binance_spot",
            "command": "python -m scripts.research_phase3",
        },
        "run_metadata": {
            "duration_seconds": round(time.time() - started, 1),
            "stages": stages,
            "baseline_symbols": baseline_status,
            "checkpoint_dir": str(checkpoint_root),
            "data_identity_sha256": identity_digest,
            "resumed_from_earlier_session": True,
            "note": ("An earlier Phase 3 session was interrupted while the production "
                     "baseline was running and persisted no result files; the baseline "
                     "is checkpointed per symbol here."),
        },
        "design": {
            "purpose": ("independent out-of-sample validation of the frozen Phase 2 "
                        "adaptive policy; nothing is refitted or tuned here"),
            "fresh_window_reason": ("earlier runs used 2024-12-01->2026-12-01 (Phase 1) "
                                    "and 2023-12-01->2024-12-01 (Phase 2); this window "
                                    "is before both, so it is untouched by every prior "
                                    "experiment"),
            "data_direction": ("backward out-of-sample: the policy was learned on "
                               "2023-12/2024-12 data and is applied to an earlier period"),
            "arms": [
                "stage3.baseline@1.0.0 (production strategy, real backtesting engine)",
                "current adaptive selector (research, no policy)",
                "improved adaptive selector (frozen Phase 2 policy)",
                "standalone 1H trend following (Phase 2 challenger engine alone)",
            ],
        },
        "frozen_policy_source": {
            "path": args.policy_report,
            "sha256": policy_digest,
            "phase2_fitted_from": phase2_policy.get("fitted_from"),
            "phase2_fitted_boundary": phase2_policy.get("fitted_boundary"),
            "phase2_training_trades": phase2_policy.get("training_trades"),
            "phase2_test_trades_seen_by_fit": phase2_policy.get("test_trades_seen_by_fit"),
            "policy": _describe_policy(policy),
        },
        "assumptions": {
            "decision_rule": ("a decision at bar i uses completed candles up to and "
                              "including i and fills at the open of bar i + 1"),
            "execution": ("stop before target; a gap fills at the candle open when it "
                          "is worse than the level"),
            "costs": {
                "fee_bps_per_side": args.fee_bps,
                "spread_bps_round_trip": args.spread_bps,
                "slippage_bps_per_side": args.slippage_bps,
                "identical_for_all_arms": True,
            },
            "risk_fraction_per_trade": 0.01,
            "confidence_intervals": ("expectancy: normal approximation of the mean R; "
                                     "win rate: Wilson score interval; both 95%"),
            "probability_claim": ("none: engine quality is an uncalibrated structural "
                                  "score, not a win probability"),
        },
        "dataset": {
            "symbols": sorted(series),
            "bars": bars,
            "digests": digests,
            "identity_sha256": identity_digest,
        },
        "results": {
            "window": {"start": _iso(start), "end": _iso(end)},
            "production_baseline": baseline,
            "current_adaptive": current_summary,
            "improved_adaptive_frozen_policy": improved_summary,
            "trend_following_1h": trend_summary,
            "improved_minus_current": _delta(improved_overall, current_overall),
            "selector_decisions": measurements["selector_decisions"],
            "policy_refusal_counts": measurements["policy_refusal_counts"],
            "identical_dataset": True,
            "same_costs": True,
            "automatic_winner_selection": False,
        },
        "limitations": [
            "Signal-level study; the research modes hold one position at a time and "
            "sum R at 1% risk. Compounded equity is illustrative.",
            "The production baseline reports its own engine's execution model; the "
            "research arms use the research simulator. Costs are matched, but entry "
            "and exit mechanics differ by design.",
            "The policy is applied frozen; no parameter was fitted on this window.",
            "The window precedes the policy's training period (backward out-of-sample), "
            "so regime composition may differ from the fit era.",
            "Baseline regime buckets use post-hoc research regime labels, not labels "
            "the production engine saw.",
            "Costs are one flat assumption; funding, borrow and variable liquidity are "
            "not modelled. The production strategy was not replaced.",
        ],
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise SystemExit(f"refusing to overwrite existing evidence: {output}")
    _write_json(output, report)
    _print_summary(report)
    print(f"report: {output}")
    _log(f"finished in {time.time() - started:.0f}s")
    return output


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #

def _row(name: str, values: dict[str, Any], ci: dict[str, Any] | None = None) -> str:
    if not values:
        return f"{name:<34} no data"
    win = values.get("win_rate")
    pf = values.get("profit_factor")
    exp = values.get("expectancy_r")
    def fmt(value, spec):
        return "n/a" if value is None else format(value, spec)
    interval = values.get("expectancy_r_ci_95") or ci or {}
    low, high = interval.get("low"), interval.get("high")
    ci_text = ("" if low is None or high is None
               else f" [{low:+.3f},{high:+.3f}]")
    return (f"{name:<34}{values.get('trades', 0):>7}"
            f"{fmt(None if win is None else win * 100, '.1f'):>7}"
            f"{fmt(pf, '.3f'):>7}"
            f"{fmt(exp, '+.3f'):>8}"
            f"{ci_text:<18}"
            f"{fmt(values.get('net_r'), '.1f'):>9}")


def _print_summary(report: dict[str, Any]) -> None:
    results = report["results"]
    print(f"\nPhase 3 — independent validation on fresh window "
          f"{results['window']['start'][:10]} -> {results['window']['end'][:10]}")
    print(f"{'strategy':<34}{'trades':>7}{'win%':>7}{'PF':>7}{'exp R':>8}"
          f"{'95% CI':<18}{'net R':>9}")
    print(_row("stage3.baseline",
               results["production_baseline"]["overall"]))
    current = results["current_adaptive"]
    print(_row("current adaptive", current["overall"],
               current["overall_ci_95"]["expectancy_r"]))
    improved = results["improved_adaptive_frozen_policy"]
    print(_row("improved adaptive (frozen)",
               improved["overall"], improved["overall_ci_95"]["expectancy_r"]))
    trend = results["trend_following_1h"]
    print(_row("standalone 1H trend", trend["overall"],
               trend["overall_ci_95"]["expectancy_r"]))
    delta = results["improved_minus_current"]
    if delta.get("expectancy_r") is not None:
        print(f"\nfrozen policy vs current: expectancy {delta['expectancy_r']:+.3f}R, "
              f"profit factor {delta['profit_factor']:+.3f}, "
              f"trades {delta['trades']:+.0f}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Phase 3 independent out-of-sample validation of the frozen "
                    "Phase 2 adaptive policy.")
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--start", type=_date, required=True)
    parser.add_argument("--end", type=_date, required=True)
    parser.add_argument("--warmup-bars", type=int, default=240)
    parser.add_argument("--fee-bps", type=float, default=10.0)
    parser.add_argument("--spread-bps", type=float, default=2.0)
    parser.add_argument("--slippage-bps", type=float, default=5.0)
    parser.add_argument("--jobs", type=int, default=1,
                        help="parallel baseline symbols (each is a separate process)")
    parser.add_argument("--policy-report",
                        default="../research-artifacts/phase2/phase2-report.json")
    parser.add_argument("--output",
                        default="../research-artifacts/phase3/phase3-report.json")
    args = parser.parse_args()
    if args.start >= args.end:
        raise SystemExit("--start must be before --end")
    if args.jobs < 1:
        raise SystemExit("--jobs must be positive")
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
