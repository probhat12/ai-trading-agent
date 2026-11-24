"""Hypothetical historical evaluation and controlled strategy comparisons."""
from .engine import BacktestConfig, BacktestDataset, BacktestReport, CostModel, evaluate_backtest, run_backtest
from .comparison import run_comparison, summarize_run, write_comparison_artifacts
from .snapshots import dataset_from_snapshot

__all__ = [
    "BacktestConfig", "BacktestDataset", "BacktestReport", "CostModel",
    "evaluate_backtest", "run_backtest", "run_comparison", "summarize_run",
    "write_comparison_artifacts", "dataset_from_snapshot",
]
