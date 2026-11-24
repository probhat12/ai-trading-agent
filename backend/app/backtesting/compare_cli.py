"""Run registered strategy versions on one saved candle snapshot."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from app.backtesting.comparison import run_comparison, write_comparison_artifacts
from app.backtesting.engine import BacktestConfig, CostModel
from app.backtesting.snapshots import dataset_from_snapshot
from app.strategies.engine import StrategyConfig
from app.strategies.versions import DEFAULT_REGISTRY


def _date(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamps must include a UTC offset")
    return parsed.astimezone(timezone.utc)


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare registered strategies using one saved candle snapshot.")
    parser.add_argument("--snapshot", required=True, help="Existing candle snapshot JSON")
    trust = parser.add_mutually_exclusive_group(required=True)
    trust.add_argument("--manifest", help="Trusted Stage 5 metadata JSON referencing this snapshot")
    trust.add_argument("--expected-sha256", help="Trusted canonical dataset SHA-256")
    trust.add_argument("--new-dataset", action="store_true", help="Explicitly import this as a new, untrusted dataset")
    parser.add_argument("--start", required=True, type=_date, help="UTC-aware inclusive timestamp")
    parser.add_argument("--end", required=True, type=_date, help="UTC-aware exclusive timestamp")
    parser.add_argument("--output-root", required=True, help="New comparison runs are written below this directory")
    parser.add_argument("--strategy", action="append", dest="strategies", help="strategy_id@version; repeatable (default: all executable versions)")
    parser.add_argument("--walk-forward-folds", type=int, default=3)
    parser.add_argument("--in-sample-fraction", type=float, default=0.7)
    parser.add_argument("--use-5m", action="store_true")
    args = parser.parse_args()
    dataset = dataset_from_snapshot(args.snapshot, expected_sha256=args.expected_sha256,
                                    manifest_path=args.manifest, new_dataset=args.new_dataset)
    config = BacktestConfig(
        strategy=StrategyConfig(use_5m_entry_refinement=args.use_5m),
        crypto_costs=CostModel.crypto_default(), forex_costs=CostModel.forex_default(),
        walk_forward_folds=args.walk_forward_folds,
        in_sample_fraction=args.in_sample_fraction)
    comparison = run_comparison(dataset, config, start=args.start, end=args.end,
                                strategy_keys=args.strategies, registry=DEFAULT_REGISTRY,
                                snapshot_path=args.snapshot)
    run_dir = write_comparison_artifacts(comparison, Path(args.output_root))
    print(f"Comparison report: {run_dir / 'comparison.json'}")
    for run in comparison.strategy_runs:
        print(f"{run.strategy.key}: {run.report_path} ({run.runtime_seconds:.3f}s)")


if __name__ == "__main__":
    main()
