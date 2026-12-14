"""Fetch historical candles and compare the adaptive selector with independent engines.

Example (from the ``backend`` directory):

    python -m scripts.research_compare \\
        --symbols BTC/USDT ETH/USDT SOL/USDT \\
        --start 2025-12-01T00:00:00Z --end 2026-12-01T00:00:00Z \\
        --output ../research-artifacts/adaptive-strategy/comparison.json

The output file is evidence of one run and is never overwritten. Nothing here
places orders, mutates production signals, or touches ``backtest-artifacts/``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.data.binance import BinanceMarketData
from app.models.market import timeframe_delta
from app.research.comparison import compare_modes
from app.research.features import build_features, resample
from app.research.simulator import ResearchCosts


def _date(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamps must include a UTC offset")
    return parsed.astimezone(timezone.utc)


def _summary(report: dict) -> str:
    lines = []
    dataset = report["dataset"]
    lines.append(f"dataset: {dataset['series']} series, {dataset['bars']} bars, "
                 f"digest {dataset['combined_digest'][:16]}")
    lines.append(f"window: {report['fairness']['same_start']} -> {report['fairness']['same_end']}")
    header = f"{'mode':<22}{'trades':>7}{'win%':>7}{'PF':>7}{'exp R':>8}{'net R':>8}{'maxDD R':>9}"
    lines.append(header)
    for name in ("independent_engines", "adaptive_selector"):
        overall = report["modes"][name]["overall"]
        def fmt(value, digits=2):
            return "n/a" if value is None else f"{value:.{digits}f}"
        win = overall["win_rate"]
        lines.append(f"{name:<22}{overall['trades']:>7}"
                     f"{'n/a' if win is None else f'{win * 100:.1f}':>7}"
                     f"{fmt(overall['profit_factor']):>7}"
                     f"{fmt(overall['expectancy_r'], 3):>8}"
                     f"{fmt(overall['net_r']):>8}"
                     f"{fmt(overall['maximum_drawdown_r']):>9}")
    segments = report["modes"]["adaptive_selector"]["segments"]
    for name in ("train", "validation", "test"):
        section = segments.get(name) or {}
        lines.append(f"  selector {name:<10} trades={section.get('trades')} "
                     f"expectancy_r={section.get('expectancy_r')} "
                     f"net_r={section.get('net_r')}")
    selection = report["adaptive_selection"]
    lines.append(f"selector decisions: {selection['decision_bars']} bars, "
                 f"{selection['trade_decisions']} trades "
                 f"({selection['trade_rate']} of bars)")
    return "\n".join(lines)


async def _run(args: argparse.Namespace) -> Path:
    step = timeframe_delta(args.timeframe)
    warmup = timedelta(seconds=step.total_seconds() * (args.warmup_bars + 1))
    fetch_start = args.start - warmup
    adapter = BinanceMarketData()
    series = []
    try:
        for symbol in args.symbols:
            candles = await adapter.fetch_historical_klines(
                symbol, args.timeframe, fetch_start, args.end)
            base = build_features(candles)
            higher = build_features(resample(base.candles, args.htf_timeframe)) if args.htf_timeframe else None
            print(f"{symbol}: {len(base)} {args.timeframe} bars, "
                  f"htf {0 if higher is None else len(higher)}", file=sys.stderr, flush=True)
            series.append((base, higher))
    finally:
        await adapter.aclose()

    costs = ResearchCosts(fee_bps_per_side=args.fee_bps,
                          spread_bps_round_trip=args.spread_bps,
                          slippage_bps_per_side=args.slippage_bps)
    report = compare_modes(
        series, warmup_bars=args.warmup_bars, costs=costs,
        in_sample_fraction=args.in_sample_fraction,
        validation_fraction=args.validation_fraction)
    report["request"] = {
        "symbols": args.symbols,
        "timeframe": args.timeframe,
        "htf_timeframe": args.htf_timeframe,
        "start": args.start.isoformat(),
        "end": args.end.isoformat(),
        "fetch_start_including_warmup": fetch_start.isoformat(),
        "source": "binance_spot",
        "command": "python -m scripts.research_compare",
    }

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise SystemExit(f"refusing to overwrite existing evidence: {output}")
    output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(_summary(report))
    print(f"report: {output}")
    return output


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compare independent research engines with the adaptive selector.")
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--timeframe", default="1h")
    parser.add_argument("--htf-timeframe", default="4h")
    parser.add_argument("--start", type=_date, required=True)
    parser.add_argument("--end", type=_date, required=True)
    parser.add_argument("--warmup-bars", type=int, default=240)
    parser.add_argument("--in-sample-fraction", type=float, default=0.6)
    parser.add_argument("--validation-fraction", type=float, default=0.8)
    parser.add_argument("--fee-bps", type=float, default=10.0)
    parser.add_argument("--spread-bps", type=float, default=2.0)
    parser.add_argument("--slippage-bps", type=float, default=5.0)
    parser.add_argument("--output", default="../research-artifacts/adaptive-strategy/comparison.json")
    args = parser.parse_args()
    if args.start >= args.end:
        raise SystemExit("--start must be before --end")
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
