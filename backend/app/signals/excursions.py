"""MFE/MAE excursion tracking for observed signals.

This module is deliberately pure and deterministic. It does not fetch market
data, touch a database, or change strategy decisions. Callers supply completed
or explicitly partial candles; the repository persists the resulting state and
the per-candle observations.

Conventions
-----------
* Entry price is the adverse edge of the published entry zone
  (``entry_high`` for LONG, ``entry_low`` for SHORT), which is the same
  conservative fill reference used by the existing risk planner.
* Initial risk is ``risk_per_unit`` when present, otherwise the positive
  distance between the entry reference and the initial stop.
* MFE is the greatest favourable move from entry. MAE is the greatest adverse
  move from entry. Both are reported in price units (the extreme price level),
  percent of entry, and R multiples of the initial risk.
* A candle that touches both the stop and target 1 is marked ambiguous. The
  favourable side of that candle is never counted as "before stop" and the
  lifecycle keeps its existing conservative stop-first rule.
* Missing candles are recorded as explicit gaps. No price is interpolated.
"""

from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite
from typing import Any, Mapping

from app.analysis.risk import (
    FEE_BPS_PER_SIDE,
    ROUND_TRIP_COST_RATE,
    SLIPPAGE_BPS_PER_SIDE,
    SPREAD_BPS_ROUND_TRIP,
)

# A target counts as "approached" once MFE reaches this fraction of the
# target's R distance. The threshold is fixed and documented so results are
# reproducible.
APPROACH_FRACTION = 0.9
# A stopped trade counts as having first reached a "meaningful favourable
# excursion" at or above this R multiple. Matches the 0.5R near-miss research
# measure.
MEANINGFUL_FAVORABLE_R = 0.5
_EPSILON = 1e-12


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("excursion timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return _utc(value).isoformat() if value is not None else None


def _parse(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _utc(value)
    return _utc(datetime.fromisoformat(value))


def direction_value(direction: Any) -> str:
    return direction.value if hasattr(direction, "value") else str(direction)


def entry_reference(direction: Any, entry_low: float, entry_high: float) -> float:
    """Adverse edge of the entry zone: worst-case fill reference."""
    side = direction_value(direction)
    if side == "LONG":
        return float(entry_high)
    if side == "SHORT":
        return float(entry_low)
    raise ValueError("excursions are defined only for LONG/SHORT signals")


def initial_risk_distance(entry_price: float, stop_loss: float,
                          risk_per_unit: float | None = None) -> float:
    if risk_per_unit is not None and isfinite(float(risk_per_unit)) and float(risk_per_unit) > 0:
        return float(risk_per_unit)
    risk = abs(float(entry_price) - float(stop_loss))
    if not isfinite(risk) or risk <= 0:
        raise ValueError("initial risk distance must be positive")
    return risk


def cost_in_r(entry_price: float, risk_distance: float) -> float:
    """Illustrative round-trip cost expressed in R units."""
    return ROUND_TRIP_COST_RATE * float(entry_price) / float(risk_distance)


def initial_state(*, signal_id: str, strategy_name: str,
                  strategy_version: str | None, strategy_commit: str | None,
                  symbol: str, market_type: Any, direction: Any,
                  entry_low: float, entry_high: float, stop_loss: float,
                  target1: float, target2: float | None = None,
                  target3: float | None = None, risk_per_unit: float | None = None,
                  entry_timestamp: datetime) -> dict[str, Any]:
    side = direction_value(direction)
    entry = entry_reference(side, entry_low, entry_high)
    risk = initial_risk_distance(entry, stop_loss, risk_per_unit)
    entry_time = _iso(entry_timestamp)
    return {
        "signal_id": signal_id,
        "strategy_name": strategy_name,
        "strategy_version": strategy_version,
        "strategy_commit": strategy_commit,
        "cohort": "forward",
        "tracking_started_at": entry_time,
        "tracking_start_price": entry,
        "legacy_reason": None,
        "symbol": symbol,
        "market_type": market_type.value if hasattr(market_type, "value") else str(market_type),
        "direction": side,
        "entry_price": entry,
        "entry_timestamp": entry_time,
        "initial_stop": float(stop_loss),
        "target1": float(target1) if target1 is not None else None,
        "target2": float(target2) if target2 is not None else None,
        "target3": float(target3) if target3 is not None else None,
        "initial_risk_distance": risk,
        "initial_risk_percent": risk / entry * 100.0 if entry else None,
        "mfe_price": entry,
        "mfe_pct": 0.0,
        "mfe_r": 0.0,
        "mfe_at": None,
        "mae_price": entry,
        "mae_pct": 0.0,
        "mae_r": 0.0,
        "mae_at": None,
        "current_price": entry,
        "current_favorable_price": entry,
        "current_favorable_pct": 0.0,
        "current_favorable_r": 0.0,
        "current_adverse_price": entry,
        "current_adverse_pct": 0.0,
        "current_adverse_r": 0.0,
        "target1_touched": False,
        "target2_touched": False,
        "target3_touched": False,
        "target1_approached": False,
        "target2_approached": False,
        "target3_approached": False,
        "mfe_before_stop_r": 0.0,
        "mae_before_stop_r": 0.0,
        "favorable_before_stop": False,
        "approached_tp1_before_stop": False,
        "post_stop_target_touched": False,
        "post_stop_target_level": None,
        "ambiguous": False,
        "ambiguous_details": [],
        "gap_detected": False,
        "gap_count": 0,
        "gap_details": [],
        "bar_count": 0,
        "last_observed_at": None,
        "last_candle_open_time": None,
        "close_reason": None,
        "closed_at": None,
        "gross_r_at_close": None,
        "net_r_at_close": None,
        "cost_r_at_close": None,
    }


def _target_r(entry: float, risk: float, target: float | None,
              side: str) -> float | None:
    if target is None:
        return None
    if side == "LONG":
        return (float(target) - entry) / risk
    return (entry - float(target)) / risk


def _target_hit(side: str, target: float | None, low: float, high: float) -> bool:
    if target is None:
        return False
    if side == "LONG":
        return high >= float(target)
    return low <= float(target)


def _stop_hit(side: str, stop: float, low: float, high: float) -> bool:
    if side == "LONG":
        return low <= float(stop)
    return high >= float(stop)


def record_gap(state: Mapping[str, Any], *, missing_from: datetime,
               missing_to: datetime, reason: str) -> dict[str, Any]:
    """Record an explicit collection gap without inventing prices."""
    result = dict(state)
    details = list(result.get("gap_details") or [])
    details.append({
        "missing_from": _iso(missing_from),
        "missing_to": _iso(missing_to),
        "reason": str(reason),
    })
    result["gap_details"] = details
    result["gap_count"] = int(result.get("gap_count") or 0) + 1
    result["gap_detected"] = True
    return result


def apply_candle(state: Mapping[str, Any], *, low: float, high: float,
                 close: float, observed_at: datetime,
                 candle_open_time: datetime | None = None,
                 is_partial: bool = False,
                 candle_key: str | None = None) -> dict[str, Any]:
    """Apply one observed candle to the cumulative excursion state.

    The caller must pass only validated candles that are newer than the last
    observed candle. Duplicate and out-of-order protection lives in the
    repository, keyed by the candle identifier.
    """
    values = (float(low), float(high), float(close))
    if not all(isfinite(value) for value in values) or values[0] > values[1]:
        raise ValueError("candle values must be finite with low <= high")
    side = state["direction"]
    if side not in ("LONG", "SHORT"):
        raise ValueError("excursions are defined only for LONG/SHORT signals")
    when = _utc(observed_at)
    entry = float(state["entry_price"])
    risk = float(state["initial_risk_distance"])
    prior_mfe_r = float(state["mfe_r"])
    prior_mae_r = float(state["mae_r"])
    was_closed = state.get("close_reason") is not None

    result = dict(state)
    # Keep JSON list fields mutable-safe.
    result["ambiguous_details"] = list(state.get("ambiguous_details") or [])
    result["gap_details"] = list(state.get("gap_details") or [])

    # Cumulative price extremes.
    if side == "LONG":
        mfe_price = max(float(state["mfe_price"]), values[1])
        mae_price = min(float(state["mae_price"]), values[0])
    else:
        mfe_price = min(float(state["mfe_price"]), values[0])
        mae_price = max(float(state["mae_price"]), values[1])
    mfe_move = max(0.0, mfe_price - entry) if side == "LONG" else max(0.0, entry - mfe_price)
    mae_move = max(0.0, entry - mae_price) if side == "LONG" else max(0.0, mae_price - entry)
    mfe_r = mfe_move / risk
    mae_r = mae_move / risk
    result["mfe_price"] = mfe_price
    result["mfe_pct"] = mfe_move / entry * 100.0 if entry else 0.0
    result["mfe_r"] = mfe_r
    result["mae_price"] = mae_price
    result["mae_pct"] = mae_move / entry * 100.0 if entry else 0.0
    result["mae_r"] = mae_r
    previous_mfe_move = max(
        0.0,
        (float(state["mfe_price"]) - entry) if side == "LONG" else (entry - float(state["mfe_price"])),
    )
    previous_mae_move = max(
        0.0,
        (entry - float(state["mae_price"])) if side == "LONG" else (float(state["mae_price"]) - entry),
    )
    if mfe_move > previous_mfe_move + _EPSILON:
        result["mfe_at"] = when.isoformat()
    elif result.get("mfe_at") is None and mfe_move > 0:
        result["mfe_at"] = when.isoformat()
    if mae_move > previous_mae_move + _EPSILON:
        result["mae_at"] = when.isoformat()
    elif result.get("mae_at") is None and mae_move > 0:
        result["mae_at"] = when.isoformat()

    # Current unrealised excursion measured from the latest observed close.
    if side == "LONG":
        current_fav_move = max(0.0, values[2] - entry)
        current_adv_move = max(0.0, entry - values[2])
    else:
        current_fav_move = max(0.0, entry - values[2])
        current_adv_move = max(0.0, values[2] - entry)
    result["current_price"] = values[2]
    result["current_favorable_price"] = values[2]
    result["current_favorable_pct"] = current_fav_move / entry * 100.0 if entry else 0.0
    result["current_favorable_r"] = current_fav_move / risk
    result["current_adverse_price"] = values[2]
    result["current_adverse_pct"] = current_adv_move / entry * 100.0 if entry else 0.0
    result["current_adverse_r"] = current_adv_move / risk

    # Targets: touched / approached on the cumulative favourable excursion.
    for index in (1, 2, 3):
        target = state.get(f"target{index}")
        target_r = _target_r(entry, risk, target, side)
        if target_r is None:
            continue
        result[f"target{index}_touched"] = bool(
            state.get(f"target{index}_touched") or mfe_r >= target_r - _EPSILON)
        result[f"target{index}_approached"] = bool(
            state.get(f"target{index}_approached")
            or mfe_r >= APPROACH_FRACTION * target_r - _EPSILON)

    stop_hit = _stop_hit(side, float(state["initial_stop"]), values[0], values[1])
    target1_hit = _target_hit(side, state.get("target1"), values[0], values[1])
    target2_hit = _target_hit(side, state.get("target2"), values[0], values[1])
    target3_hit = _target_hit(side, state.get("target3"), values[0], values[1])

    if not was_closed:
        if stop_hit and target1_hit:
            # Order inside the candle is unknown. Do not assume the favourable
            # outcome, and do not count this candle's favourable extreme as
            # occurring "before stop".
            result["ambiguous"] = True
            result["ambiguous_details"].append({
                "candle_key": candle_key,
                "observed_at": when.isoformat(),
                "low": values[0],
                "high": values[1],
                "stop_loss": float(state["initial_stop"]),
                "target1": float(state["target1"]) if state.get("target1") is not None else None,
                "note": "stop and target1 touched in one candle; sequence unknown, stop-first conservative",
            })
        if stop_hit:
            result["mfe_before_stop_r"] = prior_mfe_r
            result["mae_before_stop_r"] = prior_mae_r
            result["favorable_before_stop"] = prior_mfe_r >= MEANINGFUL_FAVORABLE_R
            target1_r = _target_r(entry, risk, state.get("target1"), side)
            result["approached_tp1_before_stop"] = bool(
                target1_r is not None and target1_r > 0
                and prior_mfe_r >= APPROACH_FRACTION * target1_r - _EPSILON)
            result["close_reason"] = "stopped_out"
            result["closed_at"] = when.isoformat()
            result["gross_r_at_close"] = -1.0
            result["cost_r_at_close"] = cost_in_r(entry, risk)
            result["net_r_at_close"] = -1.0 - result["cost_r_at_close"]
        elif target1_hit:
            target1_r = _target_r(entry, risk, state.get("target1"), side)
            result["close_reason"] = "target_reached"
            result["closed_at"] = when.isoformat()
            result["gross_r_at_close"] = float(target1_r or 0.0)
            result["cost_r_at_close"] = cost_in_r(entry, risk)
            result["net_r_at_close"] = result["gross_r_at_close"] - result["cost_r_at_close"]
    else:
        # Excursion collection continues after the lifecycle closes so TP2/TP3
        # and post-stop target touches can be recorded. The lifecycle status is
        # never rewritten.
        closed_at = _parse(state.get("closed_at"))
        if (state.get("close_reason") == "stopped_out" and closed_at is not None
                and when > closed_at and not state.get("post_stop_target_touched")):
            reached = None
            for level, hit in (("TP1", target1_hit), ("TP2", target2_hit), ("TP3", target3_hit)):
                if hit:
                    reached = level
                    break
            if reached is not None:
                result["post_stop_target_touched"] = True
                result["post_stop_target_level"] = reached

    result["bar_count"] = int(state.get("bar_count") or 0) + 1
    result["last_observed_at"] = when.isoformat()
    if candle_open_time is not None:
        result["last_candle_open_time"] = _iso(candle_open_time)
    return result


def time_to_extreme_hours(state: Mapping[str, Any], at_key: str) -> float | None:
    """Hours from entry timestamp to the MFE/MAE observation timestamp."""
    start = _parse(state.get("entry_timestamp"))
    end = _parse(state.get(at_key))
    if start is None or end is None:
        return None
    hours = (end - start).total_seconds() / 3600.0
    return hours if hours >= 0 else None


def reconstructed_excursion(*, signal: Mapping[str, Any],
                            candles: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Reconstruct MFE/MAE from an explicit, ordered list of historical candles.

    Historical reconstruction is separate from forward observation and must be
    labelled by the caller. Missing candles are accepted as explicit gaps; no
    missing bar is interpolated. The result is not merged into forward tables.
    """
    state = initial_state(
        signal_id=f"reconstructed:{signal.get('signal_id', 'unknown')}",
        strategy_name=str(signal.get("strategy_name") or "unknown"),
        strategy_version=signal.get("strategy_version"),
        strategy_commit=signal.get("strategy_commit"),
        symbol=str(signal["symbol"]),
        market_type=str(signal["market_type"]),
        direction=signal["direction"],
        entry_low=float(signal["entry_low"]),
        entry_high=float(signal["entry_high"]),
        stop_loss=float(signal["stop_loss"]),
        target1=float(signal["target1"]),
        target2=signal.get("target2"),
        target3=signal.get("target3"),
        risk_per_unit=signal.get("risk_per_unit"),
        entry_timestamp=_utc(signal["entry_timestamp"])
        if isinstance(signal.get("entry_timestamp"), datetime)
        else datetime.fromisoformat(signal["entry_timestamp"]),
    )
    previous_open: datetime | None = None
    for candle in candles:
        opened = candle.get("open_time") or candle.get("observed_at")
        opened_dt = opened if isinstance(opened, datetime) else datetime.fromisoformat(str(opened))
        observed = candle.get("close_time") or candle.get("observed_at") or opened
        observed_dt = observed if isinstance(observed, datetime) else datetime.fromisoformat(str(observed))
        step_expected = 15 * 60
        if previous_open is not None:
            delta = (opened_dt.astimezone(timezone.utc)
                     - previous_open.astimezone(timezone.utc)).total_seconds()
            if delta > step_expected:
                state = record_gap(state, missing_from=previous_open,
                                   missing_to=opened_dt, reason="missing historical candle")
        state = apply_candle(
            state, low=float(candle["low"]), high=float(candle["high"]),
            close=float(candle["close"]), observed_at=observed_dt,
            candle_open_time=opened_dt,
            candle_key=str(candle.get("candle_key") or opened_dt.isoformat()),
        )
        previous_open = opened_dt
    state["data_label"] = "reconstructed_historical_candles"
    return state
