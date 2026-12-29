"""Forward observation aggregation and clearly separated historical baseline."""
from __future__ import annotations

from datetime import datetime, timezone
from statistics import mean
from typing import Any, Iterable, Mapping

from app.signals.excursions import time_to_extreme_hours

# Small samples are shown descriptively only. This threshold is a presentation
# guard, not a statistical proof of reliability.
MIN_RELIABLE_SAMPLE = 30

# Verified historical replay baseline from
# research-artifacts/strategy-quality-phase2/STRATEGY_QUALITY_PHASE2_REPORT.md
# and stopout_results.json. It is reconstructed from historical candles and is
# never mixed with forward observations.
HISTORICAL_BACKTEST_BASELINE: dict[str, Any] = {
    "source": "research-artifacts/strategy-quality-phase2/stopout_results.json",
    "label": "historical_replay_reconstructed",
    "note": ("Historical candle replay with reconstructed MFE/MAE. Separate from forward "
             "paper observations. Descriptive only; the research recommendation is NO-GO "
             "for profitability claims."),
    "period": {"first_signal": "2026-08-09", "last_signal": "2026-12-19"},
    "symbols": 30,
    "signals": 3024,
    "closed_trades": 2992,
    "target_reached": 1031,
    "stopped_out": 1961,
    "stop_out_rate": 0.6554,
    "win_rate": 0.3446,
    "gross_expectancy_r": 0.0692,
    "net_expectancy_r": -0.1111,
    "cost_r": 0.1802,
    "mfe_mean_r": 1.299,
    "mae_mean_r": 0.914,
    "cost_model": "32 bps round trip illustrative (10 bps fee/side + 2 bps spread + 5 bps slippage/side); funding 0 on spot",
    "execution_model": "synthetic historical candle replay; stop-first on ambiguous 15m candles",
}


def _market_bucket(record: Mapping[str, Any]) -> str:
    """Classify a signal as spot or perpetual without inferring from prices."""
    strategy = str(record.get("strategy_name") or "")
    market = str(record.get("market_type") or "")
    if strategy == "perpetuals_structural_v1" or strategy.startswith("perpetuals_"):
        return "perpetual"
    if market == "forex" or market == "metals":
        return "spot_forex"
    return "spot_crypto"


def _summarize_bucket(records: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Generation, lifecycle and excursion totals for one market family."""
    status_counts: dict[str, int] = {}
    long_count = short_count = 0
    excursion_states: list[Mapping[str, Any]] = []
    closed: list[Mapping[str, Any]] = []
    for record in records:
        status = str(record.get("status") or "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
        direction = str(record.get("direction") or "")
        if direction == "LONG":
            long_count += 1
        elif direction == "SHORT":
            short_count += 1
        excursion = record.get("excursion")
        if isinstance(excursion, Mapping):
            excursion_states.append(excursion)
            if excursion.get("gross_r_at_close") is not None or excursion.get("net_r_at_close") is not None:
                closed.append(excursion)
    sample_n = len(closed)
    return {
        "total_signals": len(records),
        "generated_long": long_count,
        "generated_short": short_count,
        "status_counts": status_counts,
        "active_unresolved": status_counts.get("active", 0),
        "target_reached": status_counts.get("target_reached", 0),
        "stopped_out": status_counts.get("stopped_out", 0),
        "expired": status_counts.get("expired", 0),
        "invalidated": status_counts.get("invalidated", 0),
        "excursion": {
            "signals_with_observations": len(excursion_states),
            "average_mfe_r": _mean(state.get("mfe_r") for state in excursion_states),
            "average_mae_r": _mean(state.get("mae_r") for state in excursion_states),
            "target1_touched": sum(1 for state in excursion_states if state.get("target1_touched")),
            "target2_touched": sum(1 for state in excursion_states if state.get("target2_touched")),
            "target3_touched": sum(1 for state in excursion_states if state.get("target3_touched")),
            "gross_expectancy_r": _mean(state.get("gross_r_at_close") for state in closed),
            "net_expectancy_r": _mean(state.get("net_r_at_close") for state in closed),
            "expectancy_sample_size": sample_n,
        },
        "sample_quality": {
            "minimum_reliable_sample": MIN_RELIABLE_SAMPLE,
            "sample_size": sample_n,
            "reliable": sample_n >= MIN_RELIABLE_SAMPLE,
        },
    }


def _mean(values: Iterable[float | None]) -> float | None:
    clean = [float(value) for value in values if value is not None]
    return round(mean(clean), 6) if clean else None


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 6) if denominator else None


def _count(mapping: Mapping[str, int] | list[tuple[str, int]], key: str) -> int:
    if isinstance(mapping, Mapping):
        return int(mapping.get(key, 0))
    return sum(value for name, value in mapping if name == key)


def summarize_forward(records: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate forward signal observations without mixing in backtests.

    Each record is expected to contain the stored signal fields plus
    ``status`` (lifecycle), ``excursion`` and ``paper`` dictionaries.
    """
    status_counts: dict[str, int] = {}
    paper_counts: dict[str, int] = {}
    excursion_states: list[Mapping[str, Any]] = []
    paper_states: list[Mapping[str, Any]] = []
    strategy_versions: dict[str, int] = {}
    strategy_commits: dict[str, int] = {}
    observation_times: list[str] = []
    first_signal = None
    last_observation = None

    for record in records:
        status = str(record.get("status") or "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
        created = record.get("created_at")
        if created:
            observation_times.append(str(created))
            if first_signal is None or str(created) < str(first_signal):
                first_signal = str(created)
        version = record.get("strategy_version")
        commit = record.get("strategy_commit")
        if version and commit:
            strategy_versions[str(version)] = strategy_versions.get(str(version), 0) + 1
            strategy_commits[str(commit)] = strategy_commits.get(str(commit), 0) + 1
        else:
            strategy_commits["legacy_unversioned"] = strategy_commits.get("legacy_unversioned", 0) + 1
        excursion = record.get("excursion")
        if isinstance(excursion, Mapping):
            excursion_states.append(excursion)
            last_seen = excursion.get("last_observed_at")
            if last_seen and (last_observation is None or str(last_seen) > str(last_observation)):
                last_observation = str(last_seen)
        paper = record.get("paper")
        if isinstance(paper, Mapping):
            paper_states.append(paper)
            pstatus = str(paper.get("status") or "unknown")
            paper_counts[pstatus] = paper_counts.get(pstatus, 0) + 1
            last_seen = paper.get("last_observed_at")
            if last_seen and (last_observation is None or str(last_seen) > str(last_observation)):
                last_observation = str(last_seen)

    observed_excursions = [state for state in excursion_states
                           if int(state.get("bar_count") or 0) > 0]
    closed_excursions = [state for state in excursion_states
                         if state.get("close_reason") in {"target_reached", "stopped_out"}]
    stopped_excursions = [state for state in closed_excursions
                          if state.get("close_reason") == "stopped_out"]

    mfe_values = [state.get("mfe_r") for state in observed_excursions]
    mae_values = [state.get("mae_r") for state in observed_excursions]
    time_mfe = [time_to_extreme_hours(state, "mfe_at") for state in observed_excursions]
    time_mae = [time_to_extreme_hours(state, "mae_at") for state in observed_excursions]

    favorable_stops = sum(1 for state in stopped_excursions
                          if state.get("favorable_before_stop"))
    approached_stops = sum(1 for state in stopped_excursions
                           if state.get("approached_tp1_before_stop"))
    gross_values = [state.get("gross_r_at_close") for state in closed_excursions]
    net_values = [state.get("net_r_at_close") for state in closed_excursions]

    paper_closed = [state for state in paper_states
                    if state.get("status") in {"closed_target", "closed_stop"}]
    paper_targets = [state for state in paper_states if state.get("status") == "closed_target"]
    paper_stops = [state for state in paper_states if state.get("status") == "closed_stop"]
    paper_unresolved = [state for state in paper_states
                        if state.get("status") in {"observing_unfilled", "open"}]

    total_observed = len(records)
    sample_n = len(closed_excursions)
    reliable = sample_n >= MIN_RELIABLE_SAMPLE

    buckets: dict[str, list[Mapping[str, Any]]] = {
        "spot": [], "spot_crypto": [], "spot_forex": [], "perpetual": [],
    }
    for record in records:
        family = _market_bucket(record)
        buckets[family].append(record)
        if family.startswith("spot"):
            buckets["spot"].append(record)
    by_market = {name: _summarize_bucket(items) for name, items in buckets.items()}

    return {
        "source": "forward_signal_observation",
        "total_observed_signals": total_observed,
        "active_unresolved": status_counts.get("active", 0),
        "target_reached": status_counts.get("target_reached", 0),
        "stopped_out": status_counts.get("stopped_out", 0),
        "expired": status_counts.get("expired", 0),
        "invalidated": status_counts.get("invalidated", 0),
        "expired_or_invalidated": status_counts.get("expired", 0)
                                  + status_counts.get("invalidated", 0),
        "lifecycle_status_counts": status_counts,
        "observation_period": {
            "first_signal_at": first_signal,
            "last_observation_at": last_observation,
        },
        "strategy_versions": strategy_versions,
        "strategy_commits": strategy_commits,
        "excursion": {
            "signals_with_observations": len(observed_excursions),
            "signals_with_any_state": len(excursion_states),
            "closed_with_excursion_outcome": sample_n,
            "average_mfe_r": _mean(mfe_values),
            "average_mae_r": _mean(mae_values),
            "average_time_to_mfe_hours": _mean(time_mfe),
            "average_time_to_mae_hours": _mean(time_mae),
            "stopped_with_excursion": len(stopped_excursions),
            "stopped_meaningful_favorable_count": favorable_stops,
            "stopped_meaningful_favorable_pct": _rate(favorable_stops, len(stopped_excursions)),
            "stopped_approached_tp1_count": approached_stops,
            "stopped_approached_tp1_pct": _rate(approached_stops, len(stopped_excursions)),
            "meaningful_favorable_threshold_r": 0.5,
            "approach_fraction": 0.9,
            "target1_touched": sum(1 for state in excursion_states if state.get("target1_touched")),
            "target2_touched": sum(1 for state in excursion_states if state.get("target2_touched")),
            "target3_touched": sum(1 for state in excursion_states if state.get("target3_touched")),
            "target1_approached": sum(1 for state in excursion_states if state.get("target1_approached")),
            "target2_approached": sum(1 for state in excursion_states if state.get("target2_approached")),
            "target3_approached": sum(1 for state in excursion_states if state.get("target3_approached")),
            "post_stop_target_touched": sum(1 for state in excursion_states
                                            if state.get("post_stop_target_touched")),
            "ambiguous_signals": sum(1 for state in excursion_states if state.get("ambiguous")),
            "signals_with_gaps": sum(1 for state in excursion_states if state.get("gap_detected")),
            "gap_count": sum(int(state.get("gap_count") or 0) for state in excursion_states),
            "gross_expectancy_r": _mean(gross_values),
            "net_expectancy_r": _mean(net_values),
            "expectancy_sample_size": sample_n,
            "cost_model_note": ("net expectancy subtracts the illustrative round-trip cost "
                                "in R for each closed excursion"),
        },
        "paper": {
            "execution_mode": "paper_simulated",
            "execution_source": "simulated_from_completed_market_candles",
            "exchange_execution": False,
            "entry_fill_model": "conservative_touch_of_adverse_edge",
            "total_observations": len(paper_states),
            "observing_unfilled": paper_counts.get("observing_unfilled", 0),
            "open": paper_counts.get("open", 0),
            "unresolved": len(paper_unresolved),
            "closed_target": len(paper_targets),
            "closed_stop": len(paper_stops),
            "expired_unfilled": paper_counts.get("expired_unfilled", 0),
            "closed_unfilled": paper_counts.get("closed_unfilled", 0),
            "status_counts": paper_counts,
            "closed_observations": len(paper_closed),
            "gross_expectancy_r": _mean(state.get("gross_r") for state in paper_closed),
            "net_expectancy_r": _mean(state.get("net_r") for state in paper_closed),
            "expectancy_sample_size": len(paper_closed),
            "average_cost_r": _mean(state.get("cost_r") for state in paper_closed),
            "average_fees_r": _mean(state.get("fees_r") for state in paper_closed),
            "average_slippage_r": _mean(state.get("slippage_r") for state in paper_closed),
            "average_spread_r": _mean(state.get("spread_r") for state in paper_closed),
            "average_funding_r": _mean(state.get("funding_r") for state in paper_closed),
            "total_funding_r": (sum(float(state.get("funding_r") or 0.0)
                                    for state in paper_closed)
                                if any(state.get("funding_r") is not None for state in paper_closed)
                                else None),
            "funding_r": (_mean(state.get("funding_r") for state in paper_closed)
                          if any(state.get("funding_r") is not None for state in paper_closed)
                          else None),
            "funding_note": ("actual historical funding payments included in net P&L and net R"
                            if any(state.get("funding_r") is not None for state in paper_states)
                            else "unavailable: no actual historical funding payments recorded"),
            "cost_source": "illustrative_bps_model_not_exchange_quotes",
            "ambiguous_observations": sum(1 for state in paper_states if state.get("ambiguous")),
        },
        "by_market": by_market,
        "sample_quality": {
            "minimum_reliable_sample": MIN_RELIABLE_SAMPLE,
            "sample_size": sample_n,
            "reliable": reliable,
            "note": ("Descriptive forward observations only. "
                     + ("Sample is below the presentation threshold; do not treat as statistically reliable."
                        if not reliable else
                        "Sample meets the presentation threshold only; no statistical significance is claimed.")),
        },
    }


def historical_backtest_summary() -> dict[str, Any]:
    """Return the separately labelled historical replay baseline."""
    return dict(HISTORICAL_BACKTEST_BASELINE)
