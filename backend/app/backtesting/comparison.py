"""Controlled, versioned strategy comparisons over one immutable dataset."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any, Sequence
import json
import re

from app.backtesting.engine import BacktestConfig, BacktestDataset, BacktestReport, RunResult, evaluate_backtest
from app.strategies.context import ContextFeed
from app.strategies.versions import (CANONICAL_BASELINE_KEY, DEFAULT_REGISTRY, StrategyRegistry,
                                    StrategyVersion, engine_implementation_fingerprint, fingerprint)


def summarize_run(run: RunResult) -> dict[str, Any]:
    """Select comparable metrics and lifecycle counts from one run result."""
    metrics = run.metrics
    states = [trade.status for trade in run.trades]
    return {
        "total_signals": metrics["total_signals"],
        "long_signals": metrics["long_signals"],
        "short_signals": metrics["short_signals"],
        "wait_signals": metrics["wait_signals"],
        "closed_trades": metrics["closed_trades"],
        "wins": metrics["winning_trades"],
        "losses": metrics["losing_trades"],
        "win_rate_pct": metrics["win_rate_pct"],
        "profit_factor": metrics["profit_factor"],
        "average_net_r": metrics["average_reward_risk"],
        "summed_hypothetical_return_pct": metrics["net_hypothetical_return_pct"],
        "maximum_drawdown_pct": metrics["maximum_drawdown_pct"],
        "target_exits": states.count("target_reached"),
        "stop_exits": states.count("stopped_out"),
        "expired_trades": states.count("expired"),
        "unfilled_trades": states.count("unfilled"),
        "pending_trades": states.count("pending_entry"),
        "open_trades": states.count("open_at_end"),
        "unresolved_trades": states.count("unresolved_data_gap"),
    }


@dataclass
class StrategyRun:
    strategy: StrategyVersion
    configuration_fingerprint: str
    implementation_identity: dict[str, Any]
    runtime_seconds: float
    report: BacktestReport
    report_path: str | None = None

    def report_envelope(self) -> dict[str, Any]:
        return {
            "schema_version": "strategy-run-1.0",
            "strategy_registered_at": self.strategy.registered_at,
            "strategy": self.strategy.metadata(),
            "configuration_fingerprint": self.configuration_fingerprint,
            "implementation_identity": self.implementation_identity,
            "dataset_sha256": self.report.source_data_sha256,
            "snapshot_file": self.report.snapshot_file,
            "runtime_seconds": self.runtime_seconds,
            "backtest_report": self.report.to_dict(),
        }

    def summary(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy.metadata(),
            "configuration_fingerprint": self.configuration_fingerprint,
            "implementation_identity": self.implementation_identity,
            "runtime_seconds": self.runtime_seconds,
            "dataset_sha256": self.report.source_data_sha256,
            "summary": summarize_run(self.report.overall),
            "in_sample": summarize_run(self.report.in_sample),
            "out_of_sample": summarize_run(self.report.out_of_sample),
            "walk_forward": [summarize_run(fold) for fold in self.report.walk_forward],
            "report_path": self.report_path,
        }


@dataclass
class ComparisonRun:
    created_at: str
    dataset_sha256: str
    snapshot_path: str | None
    start: datetime
    end: datetime
    backtest_config: dict[str, Any]
    assumptions: dict[str, Any]
    context_sha256: str | None
    context_events: int
    strategy_runs: list[StrategyRun]
    context_data: list[dict[str, Any]]
    context_snapshot_path: str | None = None
    comparison_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        baseline = next(run for run in self.strategy_runs if run.strategy.key == CANONICAL_BASELINE_KEY)
        comparisons = {}
        for run in self.strategy_runs:
            periods = {"overall": run.report.overall, "in_sample": run.report.in_sample,
                       "out_of_sample": run.report.out_of_sample}
            periods.update({f"walk_forward_{i + 1}": fold for i, fold in enumerate(run.report.walk_forward)})
            baseline_periods = {"overall": baseline.report.overall, "in_sample": baseline.report.in_sample,
                                "out_of_sample": baseline.report.out_of_sample}
            baseline_periods.update({f"walk_forward_{i + 1}": fold for i, fold in enumerate(baseline.report.walk_forward)})
            sections = {}
            for name, result in periods.items():
                values = summarize_run(result)
                reference = summarize_run(baseline_periods[name])
                differences = {
                    key: (values[key] - reference[key]
                          if isinstance(values[key], (int, float)) and not isinstance(values[key], bool)
                          and isinstance(reference[key], (int, float)) and not isinstance(reference[key], bool)
                          else None)
                    for key in values
                }
                sections[name] = {"metrics": values, "difference_vs_baseline": differences}
            comparisons[run.strategy.key] = {
                **run.summary(),
                "sections": sections,
                "automatic_winner_selection": False,
            }
        return {
            "schema_version": "1.0",
            "created_at": self.created_at,
            "dataset_sha256": self.dataset_sha256,
            "snapshot_path": self.snapshot_path,
            "requested_range": {"start": self.start.isoformat(), "end_exclusive": self.end.isoformat()},
            "backtest_config": self.backtest_config,
            "assumptions": self.assumptions,
            "external_context": {"sha256": self.context_sha256, "event_count": self.context_events,
                                 "snapshot_path": self.context_snapshot_path, "integrated_live": False},
            "comparison_interpretation": {
                "automatic_winner_selection": False,
                "win_rate_is_not_profitability": True,
                "profitability_metric": "summed_hypothetical_return_pct",
                "risk_and_expectancy_metrics": ["average_net_r", "profit_factor", "maximum_drawdown_pct"],
                "differences": "challenger metric minus baseline metric; null when either value is undefined",
            },
            "strategies": comparisons,
            "comparison_path": self.comparison_path,
        }


def run_comparison(dataset: BacktestDataset, config: BacktestConfig, *, start: datetime, end: datetime,
                   strategy_keys: Sequence[str] | None = None,
                   registry: StrategyRegistry = DEFAULT_REGISTRY,
                   context_feed: ContextFeed | None = None,
                   snapshot_path: str | Path | None = None) -> ComparisonRun:
    """Run registered strategies independently with identical data and assumptions."""
    dataset.validate()
    keys = list(strategy_keys) if strategy_keys is not None else [
        strategy.key for strategy in registry.executable()]
    versions = registry.executable(keys)
    if len(set(keys)) != len(keys):
        raise ValueError("strategy versions in a comparison must be unique")
    if not any(version.key == CANONICAL_BASELINE_KEY and version.canonical_baseline for version in versions):
        raise ValueError("every comparison must include the pinned canonical Stage 3 baseline")
    if snapshot_path is not None:
        from app.backtesting.snapshots import dataset_from_snapshot
        dataset_from_snapshot(snapshot_path, expected_sha256=dataset.digest())
    feed = context_feed or ContextFeed()
    context_hash = feed.digest() if feed.events else None
    engine_hash = engine_implementation_fingerprint()
    created_at = datetime.now(timezone.utc).isoformat()
    runs: list[StrategyRun] = []
    for version in versions:
        implementation_identity = {
            "analyzer_sha256": version.analyzer_sha256,
            "engine_indicator_sha256": engine_hash,
            "accepts_external_context": version.accepts_external_context,
        }
        effective_config = {"strategy": {"strategy_id": version.strategy_id,
                                          "version": version.version,
                                          "parameters": version.parameters,
                                          "config_fingerprint": version.config_fingerprint},
                            "implementation_identity": implementation_identity,
                            "backtest": config.to_dict(),
                            "external_context_sha256": context_hash if version.accepts_external_context else None}
        config_hash = fingerprint(effective_config)
        began = perf_counter()
        report = evaluate_backtest(dataset, config, start=start, end=end,
                                   strategy_version=version, context_feed=feed)
        elapsed = perf_counter() - began
        if snapshot_path is not None:
            report.snapshot_file = Path(snapshot_path).name
        if version.key != CANONICAL_BASELINE_KEY:
            report.strategy_name = version.key
        runs.append(StrategyRun(version, config_hash, implementation_identity, elapsed, report))
    baseline = next(run for run in runs if run.strategy.key == CANONICAL_BASELINE_KEY)
    return ComparisonRun(
        created_at=created_at, dataset_sha256=dataset.digest(),
        snapshot_path=str(snapshot_path) if snapshot_path is not None else None,
        start=start, end=end, backtest_config=config.to_dict(),
        assumptions=baseline.report.assumptions, context_sha256=context_hash,
        context_events=len(feed.events), strategy_runs=runs,
        context_data=feed.to_list() if feed.events else [])


def write_comparison_artifacts(comparison: ComparisonRun, output_root: str | Path) -> Path:
    """Write immutable per-strategy reports and a comparison manifest.

    Each invocation creates a unique directory. Existing results are never
    overwritten; a path collision raises FileExistsError.
    """
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromisoformat(comparison.created_at).strftime("%Y%m%dT%H%M%S%fZ")
    run_dir = root / f"run-{stamp}-{comparison.dataset_sha256[:12]}"
    run_dir.mkdir(exist_ok=False)
    reports_dir = run_dir / "strategy-reports"
    reports_dir.mkdir()
    for run in comparison.strategy_runs:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", run.strategy.strategy_id)
        version = re.sub(r"[^A-Za-z0-9_.-]+", "_", run.strategy.version)
        key_hash = fingerprint({"strategy_id": run.strategy.strategy_id, "version": run.strategy.version})[:16]
        path = reports_dir / f"{safe}__{version}__{key_hash}.json"
        with path.open("x", encoding="utf-8") as report_file:
            report_file.write(json.dumps(run.report_envelope(), indent=2, sort_keys=True, allow_nan=False) + "\n")
        run.report_path = str(path.relative_to(root))
    if comparison.context_data:
        context_path = run_dir / "context-snapshot.json"
        with context_path.open("x", encoding="utf-8") as context_file:
            context_file.write(json.dumps(comparison.context_data, indent=2, sort_keys=True, allow_nan=False) + "\n")
        comparison.context_snapshot_path = str(context_path.relative_to(root))
    comparison.comparison_path = str((run_dir / "comparison.json").relative_to(root))
    with (run_dir / "comparison.json").open("x", encoding="utf-8") as comparison_file:
        comparison_file.write(json.dumps(comparison.to_dict(), indent=2, sort_keys=True, allow_nan=False) + "\n")
    return run_dir
