"""Shared risk-management calculations for the production signal pipeline.

This module contains the selective V2-V4 engineering and risk findings that are
integrated into the live precision (v2) analyzer:

* structural stops that respect invalidation levels, with an ATR noise floor and
  a cost-aware minimum distance (V3.2's 2.5-3.5 ATR experiments are calibration
  evidence, not a universal profitable rule);
* three targets: structural levels where available, measured-move fallbacks
  labelled as such (TP1 is never universally shortened);
* reward/risk after illustrative round-trip trading costs;
* position sizing from account equity (or risk amount), entry, stop distance
  and costs, separate from the user-selected 5x/10x/20x leverage;
* liquidation-risk warnings and suitability checks;
* configurable portfolio exposure limits.

Nothing here is a profitability claim. The cost model is an illustrative
estimate and funding is not included.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from math import isfinite
import json
import os
from typing import Any, Collection, Iterable, Mapping, Sequence

from app.strategies.engine import DecisionDirection, SignalPlan


# Illustrative cost model: 10 bps fee per side, 5 bps slippage per side and
# 2 bps spread round trip (~32 bps round trip), matching the preserved research.
FEE_BPS_PER_SIDE = 10.0
SLIPPAGE_BPS_PER_SIDE = 5.0
SPREAD_BPS_ROUND_TRIP = 2.0
ROUND_TRIP_COST_RATE = (2 * FEE_BPS_PER_SIDE + SPREAD_BPS_ROUND_TRIP
                        + 2 * SLIPPAGE_BPS_PER_SIDE) / 10_000.0  # 0.0032
FEE_RATE_ROUND_TRIP = 2 * FEE_BPS_PER_SIDE / 10_000.0
SLIPPAGE_RATE_ROUND_TRIP = 2 * SLIPPAGE_BPS_PER_SIDE / 10_000.0
SPREAD_RATE_ROUND_TRIP = SPREAD_BPS_ROUND_TRIP / 10_000.0

SUPPORTED_LEVERAGES: tuple[int, ...] = (5, 10, 20)
MAINTENANCE_MARGIN_RATE = 0.005
MAX_SAFE_LEVERAGE_STOP_FRACTION = 0.5
DEFAULT_ACCOUNT_EQUITY = 10_000.0
DEFAULT_RISK_PERCENT = 1.0
# V3.1/V3.2 train-window median used as a quality consideration only, never as
# a hard universal rule.
LOW_VOLATILITY_ATR_PERCENT_THRESHOLD = 0.004339


@dataclass(frozen=True)
class RiskParameters:
    entry_zone_atr: float = 0.1
    structure_buffer_atr: float = 0.35
    # V3.2 calibrated structural stop minimums were 2.5-3.5 ATR. 2.5 ATR is the
    # lower calibration bound and is combined with structure and costs; it is
    # not applied as a universal fixed stop distance.
    stop_min_atr: float = 2.5
    stop_max_atr: float = 5.0
    stop_max_percent: float = 0.05
    min_reward_risk: float = 2.0
    target2_min_rr: float = 2.0
    target3_min_rr: float = 3.0
    min_net_reward_risk: float = 1.0
    max_cost_fraction_of_risk: float = 0.33
    round_trip_cost_rate: float = ROUND_TRIP_COST_RATE


DEFAULT_RISK_PARAMETERS = RiskParameters()

# Named reward/risk exit configurations for comparison. Each preset only sets
# the minimum reward/risk targets; stops, costs and entry logic stay the same.
# Whether any preset works must be decided by candle replay after costs, not by
# assuming a 1:2 target will be reached.
EXIT_CONFIGURATIONS: dict[str, RiskParameters] = {
    "1:1.5": RiskParameters(min_reward_risk=1.5, target2_min_rr=2.0, target3_min_rr=3.0),
    "1:2": RiskParameters(min_reward_risk=2.0, target2_min_rr=2.0, target3_min_rr=3.0),
    "1:3": RiskParameters(min_reward_risk=3.0, target2_min_rr=4.0, target3_min_rr=5.0),
}


def _entry_reference(plan: SignalPlan, direction: DecisionDirection) -> float:
    """Worst-case fill at the adverse edge of the entry zone."""
    if direction == DecisionDirection.LONG:
        return plan.entry_high
    if direction == DecisionDirection.SHORT:
        return plan.entry_low
    raise ValueError("no entry reference exists for a WAIT decision")


def _target_moves(entry_low: float, entry_high: float, targets: Sequence[float],
                  direction: DecisionDirection) -> list[float]:
    if direction == DecisionDirection.LONG:
        return [target - entry_high for target in targets]
    return [entry_low - target for target in targets]


def _cost_floor_distance(entry_reference: float, parameters: RiskParameters) -> float:
    return entry_reference * parameters.round_trip_cost_rate / parameters.max_cost_fraction_of_risk


def build_risk_plan(
    direction: DecisionDirection,
    *,
    entry: float,
    atr_value: float,
    structure_entry: Any,
    structure_primary: Any,
    liquidity: Any,
    parameters: RiskParameters = DEFAULT_RISK_PARAMETERS,
) -> SignalPlan:
    """Build entry, structural/volatility stop, three targets and cost-aware R/R.

    Raises ``ValueError`` when a sensible stop, target or net reward/risk
    cannot be constructed. Such setups must become WAIT rather than being
    forced with an arbitrary tiny stop.
    """
    if direction == DecisionDirection.WAIT:
        raise ValueError("no plan is built for a WAIT decision")
    if atr_value <= 0 or entry <= 0:
        raise ValueError("atr and entry must be positive")

    zone = atr_value * parameters.entry_zone_atr
    entry_low, entry_high = entry - zone, entry + zone
    buffer = atr_value * parameters.structure_buffer_atr
    entry_reference = entry_high if direction == DecisionDirection.LONG else entry_low
    max_stop_distance = min(parameters.stop_max_atr * atr_value,
                            parameters.stop_max_percent * entry)
    # Cost-aware floor: modelled round-trip cost must stay below the configured
    # fraction of one R, so tiny percentage stops are never accepted.
    noise_floor_distance = max(parameters.stop_min_atr * atr_value,
                               _cost_floor_distance(entry_reference, parameters))

    if direction == DecisionDirection.LONG:
        candidates: list[tuple[float, str]] = []
        if structure_entry.supports:
            candidates.append((structure_entry.supports[0] - buffer, "15m support"))
        if structure_primary.supports:
            candidates.append((structure_primary.supports[0] - buffer, "1h support"))
        if liquidity.nearest_liquidity_below is not None:
            candidates.append((liquidity.nearest_liquidity_below - buffer, "liquidity level below"))
        below = [(level, label) for level, label in candidates if level < entry_low - 0.2 * atr_value]
        structural, structural_label = max(below, key=lambda item: item[0]) if below else (None, None)
        allowed_stop = entry_reference - noise_floor_distance
        if structural is None:
            stop = allowed_stop
            stop_source = "volatility_cost_floor"
            stop_anchor = "no structural support below the entry zone"
        elif structural <= allowed_stop:
            stop = structural
            stop_source = "structure"
            stop_anchor = f"{structural_label} at {structural + buffer:.8g}"
        else:
            stop = allowed_stop
            stop_source = "structure_widened_to_noise_floor"
            stop_anchor = f"{structural_label} at {structural + buffer:.8g}"
        risk = entry_high - stop
        if risk <= 0 or stop >= entry_low:
            raise ValueError("stop does not leave a positive risk distance")
        if entry - stop > max_stop_distance:
            raise ValueError("structural stop is wider than the maximum volatility stop")
        cost_per_unit = entry_reference * parameters.round_trip_cost_rate
        if cost_per_unit / risk > parameters.max_cost_fraction_of_risk + 1e-12:
            raise ValueError("estimated round-trip cost is too large relative to the stop distance")
        levels = sorted({level - buffer for level in list(structure_entry.resistances) + list(structure_primary.resistances)
                         if level - buffer > entry_high})
        qualifying = [level for level in levels
                      if (level - entry_high) / risk >= parameters.min_reward_risk]
        if not qualifying:
            raise ValueError("no structural resistance reaches the minimum reward/risk")
        target1 = qualifying[0]
        target1_source = "structure"
        further = [level for level in qualifying if level > target1]
        if further and (further[0] - entry_high) / risk >= parameters.target2_min_rr:
            target2 = further[0]
            target2_source = "structure"
        else:
            target2 = entry_high + risk * parameters.target2_min_rr
            target2_source = "measured_move"
        if target2 <= target1:
            target2 = target1 + risk
            target2_source = "measured_move"
        third_levels = [level for level in qualifying if level > target2]
        if third_levels and (third_levels[0] - entry_high) / risk >= parameters.target3_min_rr:
            target3 = third_levels[0]
            target3_source = "structure"
        else:
            target3 = entry_high + risk * parameters.target3_min_rr
            target3_source = "measured_move"
        if target3 <= target2:
            target3 = target2 + risk
            target3_source = "measured_move"
        rr1 = (target1 - entry_high) / risk
        rr2 = (target2 - entry_high) / risk
        rr3 = (target3 - entry_high) / risk
        stop_side = "below"
        invalidation_side = "at or below"
        structure_side = "bullish"
    else:
        candidates = []
        if structure_entry.resistances:
            candidates.append((structure_entry.resistances[0] + buffer, "15m resistance"))
        if structure_primary.resistances:
            candidates.append((structure_primary.resistances[0] + buffer, "1h resistance"))
        if liquidity.nearest_liquidity_above is not None:
            candidates.append((liquidity.nearest_liquidity_above + buffer, "liquidity level above"))
        above = [(level, label) for level, label in candidates if level > entry_high + 0.2 * atr_value]
        structural, structural_label = min(above, key=lambda item: item[0]) if above else (None, None)
        allowed_stop = entry_reference + noise_floor_distance
        if structural is None:
            stop = allowed_stop
            stop_source = "volatility_cost_floor"
            stop_anchor = "no structural resistance above the entry zone"
        elif structural >= allowed_stop:
            stop = structural
            stop_source = "structure"
            stop_anchor = f"{structural_label} at {structural - buffer:.8g}"
        else:
            stop = allowed_stop
            stop_source = "structure_widened_to_noise_floor"
            stop_anchor = f"{structural_label} at {structural - buffer:.8g}"
        risk = stop - entry_low
        if risk <= 0 or stop <= entry_high:
            raise ValueError("stop does not leave a positive risk distance")
        if stop - entry > max_stop_distance:
            raise ValueError("structural stop is wider than the maximum volatility stop")
        cost_per_unit = entry_reference * parameters.round_trip_cost_rate
        if cost_per_unit / risk > parameters.max_cost_fraction_of_risk + 1e-12:
            raise ValueError("estimated round-trip cost is too large relative to the stop distance")
        levels = sorted({level + buffer for level in list(structure_entry.supports) + list(structure_primary.supports)
                         if level + buffer < entry_low}, reverse=True)
        qualifying = [level for level in levels
                      if (entry_low - level) / risk >= parameters.min_reward_risk]
        if not qualifying:
            raise ValueError("no structural support reaches the minimum reward/risk")
        target1 = qualifying[0]
        target1_source = "structure"
        further = [level for level in qualifying if level < target1]
        if further and (entry_low - further[0]) / risk >= parameters.target2_min_rr:
            target2 = further[0]
            target2_source = "structure"
        else:
            target2 = entry_low - risk * parameters.target2_min_rr
            target2_source = "measured_move"
        if target2 >= target1:
            target2 = target1 - risk
            target2_source = "measured_move"
        third_levels = [level for level in qualifying if level < target2]
        if third_levels and (entry_low - third_levels[0]) / risk >= parameters.target3_min_rr:
            target3 = third_levels[0]
            target3_source = "structure"
        else:
            target3 = entry_low - risk * parameters.target3_min_rr
            target3_source = "measured_move"
        if target3 >= target2:
            target3 = target2 - risk
            target3_source = "measured_move"
        rr1 = (entry_low - target1) / risk
        rr2 = (entry_low - target2) / risk
        rr3 = (entry_low - target3) / risk
        stop_side = "above"
        invalidation_side = "at or above"
        structure_side = "bearish"

    values = (entry_low, entry_high, stop, target1, target2, target3, risk, rr1, rr2, rr3)
    if not all(value == value and abs(value) != float("inf") for value in values):
        raise ValueError("calculated trade levels are invalid")
    if direction == DecisionDirection.LONG and not (stop < entry_low <= entry_high < target1 < target2 < target3):
        raise ValueError("calculated LONG levels are not ordered")
    if direction == DecisionDirection.SHORT and not (target3 < target2 < target1 < entry_low <= entry_high < stop):
        raise ValueError("calculated SHORT levels are not ordered")
    if rr1 < parameters.min_reward_risk:
        raise ValueError(f"reward/risk {rr1:.2f}:1 is below the {parameters.min_reward_risk:.2f}:1 minimum")

    gross_moves = _target_moves(entry_low, entry_high, (target1, target2, target3), direction)
    net_rrs = [(move - cost_per_unit) / (risk + cost_per_unit) for move in gross_moves]
    if net_rrs[0] < parameters.min_net_reward_risk:
        raise ValueError(f"net reward/risk after estimated costs {net_rrs[0]:.2f}:1 is below the "
                         f"{parameters.min_net_reward_risk:.2f}:1 minimum")

    entry_mid = (entry_low + entry_high) / 2
    stop_distance = abs(entry_mid - stop)
    stop_distance_percent = stop_distance / entry_mid
    atr_multiple = stop_distance / atr_value
    stop_explanation = (
        f"Stop-loss {stop:.8g} sits {stop_distance_percent:.2%} from entry ({atr_multiple:.2f} ATR) "
        f"on the {stop_side}. It is anchored to {stop_anchor} with a {parameters.structure_buffer_atr:.2f} ATR "
        f"structure buffer and a minimum noise/cost-aware distance ({parameters.stop_min_atr:.1f} ATR and "
        f"round-trip cost no more than {parameters.max_cost_fraction_of_risk:.0%} of one R). "
        f"A completed 15m candle trading {invalidation_side} this price invalidates the {structure_side} setup "
        "because the protected structure has broken; the stop is a suggestion, not an automatic order."
    )

    return SignalPlan(
        entry_low=entry_low,
        entry_high=entry_high,
        stop_loss=stop,
        target1=target1,
        target2=target2,
        risk_per_unit=risk,
        reward_risk=rr1,
        target2_reward_risk=rr2,
        target3=target3,
        target3_reward_risk=rr3,
        stop_explanation=stop_explanation,
        stop_source=stop_source,
        stop_distance_percent=stop_distance_percent,
        stop_atr_multiple=atr_multiple,
        net_reward_risk=net_rrs[0],
        net_target2_reward_risk=net_rrs[1],
        net_target3_reward_risk=net_rrs[2],
        target1_source=target1_source,
        target2_source=target2_source,
        target3_source=target3_source,
        round_trip_cost_rate=parameters.round_trip_cost_rate,
    )


def position_sizing(
    plan: SignalPlan,
    direction: DecisionDirection,
    *,
    account_equity: float = DEFAULT_ACCOUNT_EQUITY,
    leverage: float = 10.0,
    risk_percent: float | None = DEFAULT_RISK_PERCENT,
    risk_amount: float | None = None,
    cost_rate: float = ROUND_TRIP_COST_RATE,
    maintenance_margin_rate: float = MAINTENANCE_MARGIN_RATE,
) -> dict[str, Any]:
    """Size a position from account equity/risk, entry, stop and costs.

    Position size depends on the stop distance and costs, never on leverage.
    Leverage only changes required margin and liquidation distance, so the
    account loss at the stop stays consistent across 5x, 10x and 20x.
    """
    if direction == DecisionDirection.WAIT:
        raise ValueError("no position sizing exists for a WAIT decision")
    if not isfinite(account_equity) or account_equity <= 0:
        raise ValueError("account_equity must be finite and positive")
    if not isfinite(leverage) or leverage <= 1:
        raise ValueError("leverage must be greater than 1")
    if risk_amount is None:
        if risk_percent is None or not isfinite(risk_percent) or risk_percent <= 0:
            raise ValueError("risk_percent must be finite and positive")
        risk_budget = account_equity * risk_percent / 100.0
        used_risk_percent = risk_percent
    else:
        if not isfinite(risk_amount) or risk_amount <= 0:
            raise ValueError("risk_amount must be finite and positive")
        risk_budget = risk_amount
        used_risk_percent = risk_amount / account_equity * 100.0
    if not isfinite(cost_rate) or cost_rate < 0:
        raise ValueError("cost_rate must be finite and nonnegative")

    entry_reference = _entry_reference(plan, direction)
    stop_distance = abs(entry_reference - plan.stop_loss)
    if stop_distance <= 0:
        raise ValueError("stop distance must be positive")
    cost_per_unit = entry_reference * cost_rate
    loss_per_unit = stop_distance + cost_per_unit
    position_size = risk_budget / loss_per_unit
    notional = position_size * entry_reference
    required_margin = notional / leverage
    free_margin_after = account_equity - required_margin
    fees = notional * (FEE_BPS_PER_SIDE * 2 / 10_000.0)
    slippage = notional * (SLIPPAGE_BPS_PER_SIDE * 2 / 10_000.0)
    spread = notional * (SPREAD_BPS_ROUND_TRIP / 10_000.0)
    estimated_costs = notional * cost_rate
    gross_loss_at_stop = position_size * stop_distance
    estimated_loss_at_stop = position_size * loss_per_unit
    stop_distance_percent = stop_distance / entry_reference

    targets = [plan.target1, plan.target2]
    if plan.target3 is not None:
        targets.append(plan.target3)
    gross_profits: list[float] = []
    net_profits: list[float] = []
    for target in targets:
        reward_distance = abs(target - entry_reference)
        gross_profits.append(position_size * reward_distance)
        net_profits.append(position_size * (reward_distance - cost_per_unit))

    liquidation_move = 1.0 / leverage - maintenance_margin_rate
    if direction == DecisionDirection.LONG:
        liquidation_price = entry_reference * (1.0 - liquidation_move)
    else:
        liquidation_price = entry_reference * (1.0 + liquidation_move)
    safe_buffer = MAX_SAFE_LEVERAGE_STOP_FRACTION * max(liquidation_move, 0.0)
    stop_inside_safe_buffer = stop_distance_percent <= safe_buffer

    reasons: list[str] = []
    if risk_budget > account_equity:
        reasons.append(f"Risk amount {risk_budget:.2f} exceeds account equity {account_equity:.2f}.")
    if required_margin > account_equity:
        reasons.append(f"Required margin {required_margin:.2f} exceeds available account equity {account_equity:.2f}.")
    if free_margin_after < 0:
        reasons.append("Free margin after opening this position would be negative.")
    liquidation_warning = None
    if not stop_inside_safe_buffer:
        liquidation_warning = (
            f"Stop is {stop_distance_percent:.2%} from entry, which is more than half of the estimated "
            f"liquidation distance ({max(liquidation_move, 0.0):.2%} price move at {int(leverage)}x). "
            "A lower leverage or a tighter structural stop reduces liquidation risk."
        )
    if stop_distance_percent >= max(liquidation_move, 0.0):
        reasons.append(
            f"Stop distance {stop_distance_percent:.2%} is at or beyond the estimated liquidation "
            f"distance {max(liquidation_move, 0.0):.2%} at {int(leverage)}x."
        )
    if not isfinite(position_size) or position_size <= 0 or not isfinite(notional):
        reasons.append("Calculated position size is invalid.")
    # Suitability here covers margin/risk limits; a stop inside half the
    # liquidation distance is shown as a separate liquidation warning.
    suitable = not reasons

    return {
        "account_equity": account_equity,
        "risk_percent": used_risk_percent,
        "risk_amount": risk_budget,
        "leverage": leverage,
        "entry_price": entry_reference,
        "stop_loss": plan.stop_loss,
        "stop_distance": stop_distance,
        "stop_distance_percent": stop_distance_percent * 100.0,
        "cost_per_unit": cost_per_unit,
        "position_size": position_size,
        "notional_exposure": notional,
        "required_margin": required_margin,
        "available_margin": account_equity,
        "free_margin_after": free_margin_after,
        "gross_loss_at_stop": gross_loss_at_stop,
        "estimated_loss_at_stop": estimated_loss_at_stop,
        "estimated_fees": fees,
        "estimated_slippage": slippage,
        "estimated_spread": spread,
        "estimated_total_costs": estimated_costs,
        "estimated_gross_profit_tp1": gross_profits[0],
        "estimated_gross_profit_tp2": gross_profits[1],
        "estimated_gross_profit_tp3": gross_profits[2] if len(gross_profits) > 2 else None,
        "estimated_profit_tp1": net_profits[0],
        "estimated_profit_tp2": net_profits[1],
        "estimated_profit_tp3": net_profits[2] if len(net_profits) > 2 else None,
        "liquidation_price": liquidation_price,
        "liquidation_move_percent": max(liquidation_move, 0.0) * 100.0,
        "stop_inside_safe_liquidation_buffer": stop_inside_safe_buffer,
        "liquidation_warning": liquidation_warning,
        "suitable": suitable,
        "suitability_reason": " | ".join(reasons) if reasons else None,
    }


def leverage_options(
    plan: SignalPlan,
    direction: DecisionDirection,
    *,
    account_equity: float = DEFAULT_ACCOUNT_EQUITY,
    risk_percent: float = DEFAULT_RISK_PERCENT,
    risk_amount: float | None = None,
    leverages: Iterable[int] = SUPPORTED_LEVERAGES,
) -> dict[str, dict[str, Any]]:
    options: dict[str, dict[str, Any]] = {}
    for leverage in leverages:
        options[f"{int(leverage)}x"] = position_sizing(
            plan, direction, account_equity=account_equity, leverage=float(leverage),
            risk_percent=risk_percent, risk_amount=risk_amount,
        )
    return options


def build_risk_profile(
    plan: SignalPlan,
    direction: DecisionDirection,
    *,
    context: Any | None = None,
    mtf: Any | None = None,
    volume: Any | None = None,
    account_equity: float = DEFAULT_ACCOUNT_EQUITY,
    risk_percent: float = DEFAULT_RISK_PERCENT,
    portfolio_limits: "PortfolioLimits | None" = None,
) -> dict[str, Any]:
    """Serialize the full risk view stored with a signal and shown by the UI."""
    limits = portfolio_limits or PortfolioLimits.from_env()
    sizing = leverage_options(plan, direction, account_equity=account_equity,
                              risk_percent=risk_percent)
    suitable = [key for key, view in sizing.items() if view["suitable"]]
    buy_side = direction == DecisionDirection.LONG
    targets = [
        {"label": "TP1", "price": plan.target1, "reward_risk": plan.reward_risk,
         "net_reward_risk": plan.net_reward_risk, "source": plan.target1_source or "structure"},
        {"label": "TP2", "price": plan.target2, "reward_risk": plan.target2_reward_risk,
         "net_reward_risk": plan.net_target2_reward_risk, "source": plan.target2_source or "structure"},
    ]
    if plan.target3 is not None:
        targets.append({
            "label": "TP3", "price": plan.target3,
            "reward_risk": plan.target3_reward_risk,
            "net_reward_risk": plan.net_target3_reward_risk,
            "source": plan.target3_source or "structure",
        })

    market_context: dict[str, Any] = {}
    warnings: list[str] = []
    if context is not None:
        atr_percent = getattr(context, "atr_percent", None)
        volatility_regime = getattr(context, "volatility_regime", None)
        regime = getattr(context, "regime", None)
        efficiency = getattr(context, "efficiency_ratio", None)
        low_vol_quality = atr_percent is not None and atr_percent <= LOW_VOLATILITY_ATR_PERCENT_THRESHOLD
        notes: list[str] = []
        if low_vol_quality:
            notes.append(
                f"Low-volatility quality consideration: ATR is {atr_percent:.2%} of price "
                f"(at or below the {LOW_VOLATILITY_ATR_PERCENT_THRESHOLD:.2%} calibration median). "
                "This is a quality note, not a proven edge or a guarantee."
            )
        elif atr_percent is not None:
            notes.append(
                f"Volatility is above the low-volatility calibration median "
                f"(ATR {atr_percent:.2%}); position size is recalculated from the wider stop."
            )
        if volatility_regime == "high":
            warning = "High-volatility conditions: a wider stop reduces position size for the same account risk."
            warnings.append(warning)
            notes.append(warning)
        market_context = {
            "regime": regime,
            "volatility_regime": volatility_regime,
            "atr_percent": atr_percent,
            "efficiency_ratio": efficiency,
            "low_volatility_quality": low_vol_quality,
            "low_volatility_threshold": LOW_VOLATILITY_ATR_PERCENT_THRESHOLD,
            "notes": notes,
        }
    if mtf is not None:
        market_context["multi_timeframe_alignment"] = getattr(mtf, "alignment", None)
        market_context["multi_timeframe_summary"] = getattr(mtf, "summary", None)
    if volume is not None:
        market_context["volume_available"] = getattr(volume, "available", None)
        market_context["relative_volume"] = getattr(volume, "relative_volume", None)

    if not suitable:
        warnings.append(
            "No supported leverage (5x, 10x, 20x) is suitable for the default account sizing: "
            + "; ".join(f"{key}: {view['suitability_reason']}" for key, view in sizing.items()
                        if view["suitability_reason"])
        )
    for key, view in sizing.items():
        if view["liquidation_warning"] and key not in ("5x",):
            warnings.append(f"{key}: {view['liquidation_warning']}")

    return {
        "version": "risk_management_v1",
        "disclaimer": ("Sizing, margin and profit figures are deterministic estimates from the suggested stop, "
                       "selected leverage and illustrative costs. They are not a profitability or win-rate claim. "
                       "Funding, order-book depth and live slippage may differ."),
        "cost_model": {
            "fee_bps_per_side": FEE_BPS_PER_SIDE,
            "slippage_bps_per_side": SLIPPAGE_BPS_PER_SIDE,
            "spread_bps_round_trip": SPREAD_BPS_ROUND_TRIP,
            "round_trip_cost_rate": ROUND_TRIP_COST_RATE,
            "round_trip_cost_percent": ROUND_TRIP_COST_RATE * 100.0,
            "note": "Illustrative retail taker model; funding is not included.",
        },
        "account_defaults": {
            "account_equity": account_equity,
            "risk_percent": risk_percent,
            "risk_amount": account_equity * risk_percent / 100.0,
            "leverage_options": list(SUPPORTED_LEVERAGES),
        },
        "stop": {
            "price": plan.stop_loss,
            "distance_percent": (plan.stop_distance_percent or 0.0) * 100.0,
            "atr_multiple": plan.stop_atr_multiple,
            "source": plan.stop_source,
            "explanation": plan.stop_explanation,
            "never_hidden": True,
        },
        "targets": targets,
        "net_reward_risk": plan.net_reward_risk,
        "round_trip_cost_percent": ROUND_TRIP_COST_RATE * 100.0,
        "position_sizing": sizing,
        "suitable_leverages": suitable,
        "market_context": market_context,
        "portfolio_limits": asdict(limits),
        "warnings": list(dict.fromkeys(warnings)),
        "direction": direction.value,
        "entry_reference_price": plan.entry_high if buy_side else plan.entry_low,
    }


# ---------------------------------------------------------------------------
# Portfolio-level safeguards
# ---------------------------------------------------------------------------

DEFAULT_CORRELATION_GROUPS: dict[str, tuple[str, ...]] = {
    "crypto_major": ("BTC/USDT", "ETH/USDT"),
    "metals": ("XAU/USD", "XAG/USD"),
}
FOREX_BASES = frozenset({"EUR", "GBP", "AUD", "NZD", "JPY", "CAD", "CHF", "USD"})


def _parse_positive_int(value: str | None, default: int) -> int:
    try:
        parsed = int(str(value))
        return parsed if parsed > 0 else default
    except (TypeError, ValueError):
        return default


def _parse_positive_float(value: str | None, default: float) -> float:
    try:
        parsed = float(str(value))
        return parsed if isfinite(parsed) and parsed > 0 else default
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class PortfolioLimits:
    """Configurable, transparent portfolio limits (not blindly copied from V4)."""

    max_open_positions: int = 5
    max_same_direction_positions: int = 3
    max_positions_per_symbol: int = 1
    max_correlated_positions: int = 3
    max_aggregate_risk_percent: float = 3.0
    correlation_groups: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: dict(DEFAULT_CORRELATION_GROUPS))

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "PortfolioLimits":
        env = os.environ if environ is None else environ
        groups: dict[str, tuple[str, ...]] = dict(DEFAULT_CORRELATION_GROUPS)
        raw_groups = env.get("PORTFOLIO_CORRELATION_GROUPS")
        if raw_groups:
            try:
                parsed = json.loads(raw_groups)
                if isinstance(parsed, dict):
                    groups = {str(group): tuple(str(symbol).upper() for symbol in symbols)
                              for group, symbols in parsed.items() if isinstance(symbols, list)}
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
        return cls(
            max_open_positions=_parse_positive_int(env.get("PORTFOLIO_MAX_OPEN_POSITIONS"), 5),
            max_same_direction_positions=_parse_positive_int(env.get("PORTFOLIO_MAX_SAME_DIRECTION"), 3),
            max_positions_per_symbol=_parse_positive_int(env.get("PORTFOLIO_MAX_PER_SYMBOL"), 1),
            max_correlated_positions=_parse_positive_int(env.get("PORTFOLIO_MAX_CORRELATED_POSITIONS"), 3),
            max_aggregate_risk_percent=_parse_positive_float(env.get("PORTFOLIO_MAX_AGGREGATE_RISK_PERCENT"), 3.0),
            correlation_groups=groups,
        )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["correlation_groups"] = {key: list(value) for key, value in self.correlation_groups.items()}
        return data


@dataclass(frozen=True)
class OpenExposure:
    symbol: str
    direction: str
    risk_percent: float = DEFAULT_RISK_PERCENT


@dataclass(frozen=True)
class PortfolioDecision:
    allowed: bool
    reasons: tuple[str, ...]
    open_positions: int
    same_direction_positions: int
    symbol_positions: int
    correlated_positions: int
    aggregate_risk_percent: float
    correlation_group: str


def correlation_group_for(
    symbol: str,
    *,
    market_type: str | None = None,
    limits: PortfolioLimits | None = None,
) -> str:
    normalized = str(symbol).upper()
    groups = (limits.correlation_groups if limits is not None else DEFAULT_CORRELATION_GROUPS)
    for group, symbols in groups.items():
        if normalized in {str(item).upper() for item in symbols}:
            return group
    if market_type == "forex":
        return "forex"
    if market_type == "crypto":
        return "crypto_alt"
    base = normalized.split("/", 1)[0]
    if base in FOREX_BASES:
        return "forex"
    return "crypto_alt"


def open_exposure_from_signals(signals: Iterable[Any], *, default_risk_percent: float = DEFAULT_RISK_PERCENT) -> list[OpenExposure]:
    exposures: list[OpenExposure] = []
    for signal in signals:
        direction = signal.direction.value if hasattr(signal.direction, "value") else str(signal.direction)
        if direction not in ("LONG", "SHORT"):
            continue
        risk_percent = default_risk_percent
        profile = getattr(signal, "risk_profile", None)
        if isinstance(profile, Mapping):
            defaults = profile.get("account_defaults")
            if isinstance(defaults, Mapping):
                value = defaults.get("risk_percent")
                if isinstance(value, (int, float)) and isfinite(float(value)) and float(value) > 0:
                    risk_percent = float(value)
        exposures.append(OpenExposure(str(signal.symbol), direction, risk_percent))
    return exposures


def evaluate_portfolio(
    *,
    proposed_symbol: str,
    proposed_direction: str,
    open_positions: Sequence[OpenExposure],
    limits: PortfolioLimits | None = None,
    proposed_risk_percent: float = DEFAULT_RISK_PERCENT,
    market_type: str | None = None,
) -> PortfolioDecision:
    """Check one proposed position against transparent portfolio limits."""
    policy = limits or PortfolioLimits.from_env()
    direction = proposed_direction.upper()
    symbol = proposed_symbol.upper()
    group = correlation_group_for(symbol, market_type=market_type, limits=policy)
    active = [position for position in open_positions if position.direction in ("LONG", "SHORT")]
    open_count = len(active)
    same_direction = sum(1 for position in active if position.direction == direction)
    same_symbol = sum(1 for position in active if position.symbol.upper() == symbol)
    correlated = sum(1 for position in active if correlation_group_for(position.symbol, limits=policy) == group)
    aggregate_risk = sum(float(position.risk_percent) for position in active) + float(proposed_risk_percent)
    reasons: list[str] = []
    if symbol and same_symbol >= policy.max_positions_per_symbol:
        reasons.append(f"one position per symbol: {symbol} already has {same_symbol} active position(s) "
                       f"(limit {policy.max_positions_per_symbol}).")
    if open_count >= policy.max_open_positions:
        reasons.append(f"maximum open positions reached: {open_count} active, limit {policy.max_open_positions}.")
    if same_direction >= policy.max_same_direction_positions:
        reasons.append(f"maximum {direction} positions reached: {same_direction} active, "
                       f"limit {policy.max_same_direction_positions}.")
    if correlated >= policy.max_correlated_positions:
        reasons.append(f"correlated exposure limit reached in group '{group}': {correlated} active, "
                       f"limit {policy.max_correlated_positions}.")
    if aggregate_risk > policy.max_aggregate_risk_percent + 1e-9:
        reasons.append(
            f"aggregate account risk {aggregate_risk:.2f}% would exceed the "
            f"{policy.max_aggregate_risk_percent:.2f}% limit "
            f"(existing {aggregate_risk - proposed_risk_percent:.2f}% + proposed {proposed_risk_percent:.2f}%)."
        )
    return PortfolioDecision(
        allowed=not reasons,
        reasons=tuple(reasons),
        open_positions=open_count,
        same_direction_positions=same_direction,
        symbol_positions=same_symbol,
        correlated_positions=correlated,
        aggregate_risk_percent=aggregate_risk,
        correlation_group=group,
    )


__all__ = [
    "DEFAULT_ACCOUNT_EQUITY",
    "DEFAULT_RISK_PERCENT",
    "DEFAULT_RISK_PARAMETERS",
    "EXIT_CONFIGURATIONS",
    "FEE_BPS_PER_SIDE",
    "LOW_VOLATILITY_ATR_PERCENT_THRESHOLD",
    "MAINTENANCE_MARGIN_RATE",
    "OpenExposure",
    "PortfolioDecision",
    "PortfolioLimits",
    "ROUND_TRIP_COST_RATE",
    "RiskParameters",
    "SLIPPAGE_BPS_PER_SIDE",
    "SPREAD_BPS_ROUND_TRIP",
    "SUPPORTED_LEVERAGES",
    "build_risk_plan",
    "build_risk_profile",
    "correlation_group_for",
    "evaluate_portfolio",
    "leverage_options",
    "open_exposure_from_signals",
    "position_sizing",
]
