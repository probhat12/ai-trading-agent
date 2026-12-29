"""Forward paper-observation state for newly generated signals.

Paper observations never place orders and are always labelled as simulated.
The original entry, stop and targets are copied at creation and never mutated.
Limit/zone entries are not assumed to fill: the fill check requires an observed
completed candle to trade through the adverse edge of the entry zone. Costs are
modelled separately (fees, slippage, spread) from fixed illustrative basis
points; funding is not available from spot candles and is stored as NULL.
"""

from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite
from typing import Any, Mapping

from app.analysis.risk import (
    FEE_BPS_PER_SIDE,
    SLIPPAGE_BPS_PER_SIDE,
    SPREAD_BPS_ROUND_TRIP,
)
from app.signals.excursions import (
    direction_value,
    entry_reference,
    initial_risk_distance,
)

_EPSILON = 1e-12


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("paper timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return _utc(value).isoformat() if value is not None else None


def cost_components_r(entry_price: float, risk_distance: float) -> dict[str, float]:
    """Illustrative cost components in R units, kept separate for reporting."""
    entry = float(entry_price)
    risk = float(risk_distance)
    return {
        "fees_r": (2 * FEE_BPS_PER_SIDE / 10_000.0) * entry / risk,
        "slippage_r": (2 * SLIPPAGE_BPS_PER_SIDE / 10_000.0) * entry / risk,
        "spread_r": (SPREAD_BPS_ROUND_TRIP / 10_000.0) * entry / risk,
    }


def initial_state(*, signal_id: str, strategy_name: str,
                  strategy_version: str | None, strategy_commit: str | None,
                  symbol: str, market_type: Any, direction: Any,
                  entry_low: float, entry_high: float, stop_loss: float,
                  target1: float, target2: float | None = None,
                  target3: float | None = None, risk_per_unit: float | None = None,
                  entry_timestamp: datetime, expires_at: datetime,
                  now: datetime) -> dict[str, Any]:
    side = direction_value(direction)
    entry = entry_reference(side, entry_low, entry_high)
    risk = initial_risk_distance(entry, stop_loss, risk_per_unit)
    costs = cost_components_r(entry, risk)
    cost_r = sum(costs.values())
    created = _iso(now)
    return {
        "signal_id": signal_id,
        "mode": "paper_simulated",
        "execution_source": "simulated_from_completed_market_candles",
        "exchange_execution": False,
        "entry_fill_model": "conservative_touch_of_adverse_edge",
        "strategy_name": strategy_name,
        "strategy_version": strategy_version,
        "strategy_commit": strategy_commit,
        "cohort": "forward",
        "tracking_started_at": _iso(entry_timestamp),
        "tracking_start_price": entry,
        "legacy_reason": None,
        "symbol": symbol,
        "market_type": market_type.value if hasattr(market_type, "value") else str(market_type),
        "direction": side,
        "entry_low": float(entry_low),
        "entry_high": float(entry_high),
        "entry_price": entry,
        "stop_loss": float(stop_loss),
        "target1": float(target1),
        "target2": float(target2) if target2 is not None else None,
        "target3": float(target3) if target3 is not None else None,
        "initial_risk_distance": risk,
        "initial_risk_percent": risk / entry * 100.0 if entry else None,
        "entry_timestamp": _iso(entry_timestamp),
        "expires_at": _iso(expires_at),
        "status": "observing_unfilled",
        "entry_status": "unfilled",
        "entry_filled": False,
        "fill_price": None,
        "fill_at": None,
        "fill_at_precision": None,
        "fill_candle_close_at": None,
        "fill_candle_key": None,
        "exit_price": None,
        "exit_at": None,
        "exit_at_precision": None,
        "exit_candle_close_at": None,
        "exit_reason": None,
        "gross_r": None,
        "net_r": None,
        "cost_r": cost_r,
        "fees_r": costs["fees_r"],
        "slippage_r": costs["slippage_r"],
        "spread_r": costs["spread_r"],
        "funding_r": None,
        "funding_note": "not available from spot candles; no perpetual funding data",
        "cost_source": "illustrative_bps_model_not_exchange_quotes",
        "ambiguous": False,
        "ambiguous_details": [],
        "bar_count": 0,
        "last_observed_at": None,
        "created_at": created,
        "updated_at": created,
        "notes": "Simulated paper observation only. No real order was placed.",
    }


def _stop_hit(side: str, stop: float, low: float, high: float) -> bool:
    return low <= stop if side == "LONG" else high >= stop


def _target_hit(side: str, target: float, low: float, high: float) -> bool:
    return high >= target if side == "LONG" else low <= target


def _entry_hit(side: str, entry_low: float, entry_high: float,
               low: float, high: float) -> bool:
    # Conservative touch of the adverse edge. A limit/zone order that price
    # never reaches is not assumed to fill.
    return low <= entry_high if side == "LONG" else high >= entry_low


def _bar_value(bar: Any, key: str) -> Any:
    if isinstance(bar, Mapping):
        return bar.get(key)
    return getattr(bar, key, None)


def _bar_time(bar: Any, key: str) -> datetime | None:
    value = _bar_value(bar, key)
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return _utc(value)


def _first_touch_time(minutes: Any, side: str, *, kind: str,
                      threshold: float,
                      not_before: datetime | None = None) -> datetime | None:
    """First 1m bar open time that touches a level, when minute data exists.

    The returned time is the opening time of the first matching minute bar.
    It is minute-resolution evidence, not a claimed exact second. Returns None
    when no supplied minute bar establishes a touch.
    """
    for bar in minutes or ():
        opened = _bar_time(bar, "open_time")
        if opened is None:
            continue
        if not_before is not None and opened < not_before:
            continue
        low = _bar_value(bar, "low")
        high = _bar_value(bar, "high")
        if low is None or high is None:
            continue
        low = float(low)
        high = float(high)
        if kind == "entry":
            hit = low <= threshold if side == "LONG" else high >= threshold
        elif kind == "stop":
            hit = low <= threshold if side == "LONG" else high >= threshold
        elif kind == "target":
            hit = high >= threshold if side == "LONG" else low <= threshold
        else:
            hit = False
        if hit:
            return opened
    return None


def _target_r(entry: float, risk: float, target: float, side: str) -> float:
    return ((target - entry) if side == "LONG" else (entry - target)) / risk


def _close(state: Mapping[str, Any], *, exit_price: float, reason: str,
           when: datetime, status: str,
           exit_at: datetime | None = None,
           exit_at_precision: str | None = None) -> dict[str, Any]:
    result = dict(state)
    side = result["direction"]
    entry = float(result["entry_price"])
    risk = float(result["initial_risk_distance"])
    if reason == "target_reached":
        gross = _target_r(entry, risk, float(result["target1"]), side)
        result["exit_price"] = float(result["target1"])
    else:
        gross = -1.0
        result["exit_price"] = float(result["stop_loss"])
    result["status"] = status
    result["exit_reason"] = reason
    result["exit_at"] = _iso(exit_at or when)
    result["exit_at_precision"] = exit_at_precision or "candle_close"
    result["exit_candle_close_at"] = _iso(when)
    result["gross_r"] = gross
    result["net_r"] = gross - float(result["cost_r"]) - float(result.get("funding_r") or 0.0)
    return result


def apply_candle(state: Mapping[str, Any], *, low: float, high: float,
                 observed_at: datetime, candle_key: str | None = None,
                 close: float | None = None,
                 minutes: Any = None) -> dict[str, Any]:
    """Apply one completed candle to the paper observation.

    Callers apply duplicate/ordering protection. Closed observations are not
    changed. Unresolved entries are never counted as losses or wins.
    """
    values = (float(low), float(high))
    if not all(isfinite(value) for value in values) or values[0] > values[1]:
        raise ValueError("candle values must be finite with low <= high")
    when = _utc(observed_at)
    result = dict(state)
    result["ambiguous_details"] = list(state.get("ambiguous_details") or [])
    result["bar_count"] = int(state.get("bar_count") or 0) + 1
    result["last_observed_at"] = when.isoformat()
    if close is not None:
        result["last_close"] = float(close)
    status = result["status"]
    if status in {"closed_target", "closed_stop", "expired_unfilled", "closed_unfilled", "closed_expired"}:
        return result

    side = result["direction"]
    entry_low = float(result["entry_low"])
    entry_high = float(result["entry_high"])
    stop = float(result["stop_loss"])
    target = float(result["target1"])
    was_filled = bool(result["entry_filled"])
    expires = result.get("expires_at")
    expiry = (datetime.fromisoformat(expires).astimezone(timezone.utc)
              if expires is not None else None)

    entry_touch: datetime | None = None
    if not was_filled:
        if not _entry_hit(side, entry_low, entry_high, values[0], values[1]):
            if expiry is not None and when > expiry:
                result["status"] = "expired_unfilled"
                result["entry_status"] = "unfilled_expired"
                result["updated_at"] = when.isoformat()
            return result
        if expiry is not None and when > expiry:
            result["status"] = "expired_unfilled"
            result["entry_status"] = "unfilled_expired"
            result["updated_at"] = when.isoformat()
            return result
        # Fill at the adverse edge of the entry zone, never better than the plan.
        entry_touch = _first_touch_time(
            minutes, side, kind="entry", threshold=float(result["entry_price"]))
        result["entry_filled"] = True
        result["entry_status"] = "filled"
        result["fill_price"] = float(result["entry_price"])
        result["fill_at"] = (entry_touch or when).isoformat()
        result["fill_at_precision"] = "minute" if entry_touch is not None else "candle_close"
        result["fill_candle_close_at"] = when.isoformat()
        result["fill_candle_key"] = candle_key
        result["status"] = "open"

    if expiry is not None and when > expiry and close is not None:
        # The observation window ended while the paper position was still open.
        entry = float(result["entry_price"])
        risk = float(result["initial_risk_distance"])
        move = (float(close) - entry) if side == "LONG" else (entry - float(close))
        gross = move / risk
        result["status"] = "closed_expired"
        result["exit_reason"] = "expired_open"
        result["exit_price"] = float(close)
        result["exit_at"] = when.isoformat()
        result["exit_at_precision"] = "candle_close"
        result["exit_candle_close_at"] = when.isoformat()
        result["gross_r"] = gross
        result["net_r"] = gross - float(result["cost_r"]) - float(result.get("funding_r") or 0.0)
        result["updated_at"] = when.isoformat()
        return result
    stop_touched = _stop_hit(side, stop, values[0], values[1])
    target_touched = _target_hit(side, target, values[0], values[1])
    if stop_touched and target_touched:
        result["ambiguous"] = True
        result["ambiguous_details"].append({
            "candle_key": candle_key,
            "observed_at": when.isoformat(),
            "low": values[0],
            "high": values[1],
            "note": "stop and target1 touched in one candle; sequence unknown, stop-first conservative",
        })
    if stop_touched:
        exit_touch = _first_touch_time(
            minutes, side, kind="stop", threshold=stop, not_before=entry_touch)
        result = _close(result, exit_price=stop, reason="stopped_out",
                        when=when, status="closed_stop", exit_at=exit_touch,
                        exit_at_precision=("minute" if exit_touch is not None else "candle_close"))
    elif target_touched:
        if not was_filled:
            # Entry and target touched in the same candle: the intra-candle
            # order of fill vs target cannot be established. Do not assume the
            # favourable outcome; mark ambiguous and keep observing.
            result["ambiguous"] = True
            result["ambiguous_details"].append({
                "candle_key": candle_key,
                "observed_at": when.isoformat(),
                "low": values[0],
                "high": values[1],
                "note": "entry and target1 touched in one candle; order unknown, target not assumed",
            })
        else:
            exit_touch = _first_touch_time(
                minutes, side, kind="target", threshold=target, not_before=None)
            result = _close(result, exit_price=target, reason="target_reached",
                            when=when, status="closed_target", exit_at=exit_touch,
                            exit_at_precision=("minute" if exit_touch is not None else "candle_close"))
    result["updated_at"] = when.isoformat()
    return result


def close_unfilled(state: Mapping[str, Any], *, reason: str,
                   when: datetime) -> dict[str, Any]:
    """Close an unfilled paper observation without counting a win or loss."""
    if state.get("entry_filled") or state.get("status") not in {
            "observing_unfilled", "expired_unfilled"}:
        return dict(state)
    result = dict(state)
    result["status"] = "closed_unfilled"
    result["entry_status"] = "unfilled_expired" if reason == "expired" else "unfilled_invalidated"
    result["exit_reason"] = reason
    result["exit_at"] = _iso(when)
    result["exit_at_precision"] = "decision_time"
    result["exit_candle_close_at"] = None
    result["updated_at"] = _iso(when)
    return result


def close_expired(state: Mapping[str, Any], *, when: datetime) -> dict[str, Any]:
    """Close an observation when its recorded lifecycle window expires."""
    status = state.get("status")
    if status in {"observing_unfilled", "expired_unfilled"}:
        return close_unfilled(state, reason="expired", when=when)
    if status != "open" or state.get("last_close") is None:
        return dict(state)
    result = dict(state)
    side = result["direction"]
    entry = float(result["entry_price"])
    risk = float(result["initial_risk_distance"])
    close = float(result["last_close"])
    move = (close - entry) if side == "LONG" else (entry - close)
    gross = move / risk
    result["status"] = "closed_expired"
    result["exit_reason"] = "expired_open"
    result["exit_price"] = close
    result["exit_at"] = _iso(when)
    result["exit_at_precision"] = "lifecycle_time"
    result["exit_candle_close_at"] = None
    result["gross_r"] = gross
    result["net_r"] = gross - float(result["cost_r"]) - float(result.get("funding_r") or 0.0)
    result["updated_at"] = _iso(when)
    return result
