"""Research-only large-movement opportunity assessment for perpetual contracts.

Liquidity-first rules:
- analyze swings, equal highs/lows, sweeps, supports/resistances and order-book depth first;
- place structural invalidation beyond the relevant liquidity boundary plus volatility and
  execution buffer (no fixed-percentage stop);
- derive targets from structure/liquidity, reject if net reward/risk after costs fails;
- recommend leverage only from the structural stop distance, margin and liquidation buffer.
This module is not wired into production signal generation or trading.
"""
from __future__ import annotations

from datetime import datetime, timezone
from math import floor
from typing import Any, Sequence

from app.analysis.liquidity import detect_liquidity
from app.analysis.multitimeframe import aggregate_candles, build_view
from app.analysis.regime import analyze_context
from app.analysis.risk import MAINTENANCE_MARGIN_RATE, position_sizing
from app.analysis.structure import detect_structure
from app.analysis.volume import analyze_volume
from app.indicators.technical import atr, macd, rsi
from app.models.market import OHLCVCandle
from app.strategies.engine import DecisionDirection, SignalPlan

from .explanation import build_movement_explanation
from .models import (
    Contract, MovementExplanation, OpportunityAssessment, OrderBookSummary, PerpTicker,
)
from .reversal import classify_exhaustion, compute_intraday_change_percent
from .scanner import ScannerSettings, _funding_8h

STANDARD_LEVERAGES = (2, 3, 5, 10, 20, 25, 50)


def _dedupe_levels(levels: Sequence[float], tolerance: float) -> list[float]:
    ordered = sorted(levels)
    result: list[float] = []
    for level in ordered:
        if not result or abs(level - result[-1]) > tolerance:
            result.append(level)
    return result


def _wait(contract: Contract, reason: str, warnings: list[str], explanation: MovementExplanation | None,
          *, now: datetime, liquidity_zones: dict[str, Any] | None = None,
          decision_evidence: Sequence[str] | None = None,
          exhaustion_state: str | None = None,
          reversal_evidence: Sequence[str] | None = None) -> OpportunityAssessment:
    return OpportunityAssessment(
        contract_id=contract.contract_id, exchange=contract.exchange,
        native_symbol=contract.native_symbol, underlying=contract.underlying,
        direction="WAIT", reason=reason, explanation=explanation,
        liquidity_zones=liquidity_zones or {}, confidence="low",
        exhaustion_state=exhaustion_state,
        reversal_evidence=list(reversal_evidence or []),
        decision_evidence=list(dict.fromkeys(decision_evidence or [])),
        missing_data_warnings=sorted(set(warnings)), generated_at=now,
    )


def assess_opportunity(
    contract: Contract,
    candles: Sequence[OHLCVCandle],
    *,
    ticker: PerpTicker | None = None,
    orderbook: OrderBookSummary | None = None,
    settings: ScannerSettings | None = None,
    explanation: MovementExplanation | None = None,
    btc_candles: Sequence[OHLCVCandle] | None = None,
    verified_events: Sequence[dict[str, Any]] | None = None,
    liquidation_zones: Sequence[dict[str, Any]] | None = None,
    equity: float | None = None,
    risk_percent: float | None = None,
    fee_bps_per_side: float = 5.0,
    slippage_bps_per_side: float = 2.0,
    default_spread_bps: float = 2.0,
    funding_intervals_assumed: float = 1.0,
    max_recommended_leverage: float = 20.0,
    max_stop_atr: float = 5.0,
    max_stop_fraction: float = 0.08,
    max_margin_fraction: float = 0.5,
    maintenance_margin_rate: float = MAINTENANCE_MARGIN_RATE,
    now: datetime | None = None,
) -> OpportunityAssessment:
    current = now or datetime.now(timezone.utc)
    settings = settings or ScannerSettings()
    account_equity = float(equity if equity is not None else settings.account_equity)
    used_risk = float(risk_percent if risk_percent is not None else settings.risk_percent)
    warnings: list[str] = []
    ordered = sorted((c for c in candles if c.is_closed), key=lambda c: c.open_time)
    if len(ordered) < 30:
        return _wait(contract, "insufficient_completed_candles_for_structure", warnings, explanation, now=current)
    atr_values = atr(ordered, 14)
    atr_value = atr_values[-1] if atr_values else None
    if not atr_value or atr_value <= 0:
        return _wait(contract, "atr_unavailable", warnings, explanation, now=current)
    atr_value = float(atr_value)
    structure = detect_structure(ordered, atr_value=atr_value)
    liquidity = detect_liquidity(ordered, atr_value=atr_value, swings=structure.swings)
    # Keep the decision evidence list for the final assessment.
    latest_close = float(ordered[-1].close)
    if structure.bias == "bullish":
        direction = DecisionDirection.LONG
    elif structure.bias == "bearish":
        direction = DecisionDirection.SHORT
    else:
        return _wait(contract, "market_structure_bias_is_range_no_directional_setup", warnings, explanation,
                     now=current, liquidity_zones={
                         "historical": {"equal_highs": list(liquidity.equal_highs),
                                        "equal_lows": list(liquidity.equal_lows),
                                        "nearest_liquidity_above": liquidity.nearest_liquidity_above,
                                        "nearest_liquidity_below": liquidity.nearest_liquidity_below},
                         "current_orderbook": orderbook.model_dump(mode="json") if orderbook else None,
                     })
    # A large pump alone must never produce a SHORT (and a large dump alone must
    # never produce a LONG). The reversal needs a recent structure break in the
    # reversal direction plus a price confirmation. Risk validation still follows.
    intraday_change = compute_intraday_change_percent(ordered)
    change_24h = ticker.price_change_24h_percent if ticker is not None else None
    if change_24h is None and len(ordered) >= 25 and float(ordered[-25].close) > 0:
        change_24h = (float(ordered[-1].close) / float(ordered[-25].close) - 1.0) * 100.0
    exhaustion = classify_exhaustion(
        ordered, structure, price_change_24h_percent=change_24h,
        intraday_change_percent=intraday_change,
        pump_threshold_percent=settings.pump_exhaustion_threshold_percent,
        intraday_threshold_percent=settings.intraday_move_threshold_percent,
    )
    setup_type = "structure_continuation"
    if direction == DecisionDirection.SHORT and exhaustion["pump"] and not exhaustion["reversal_confirmed"]:
        return _wait(contract, "large_pump_without_structural_reversal_evidence", warnings, explanation,
                     now=current, exhaustion_state=exhaustion["state"],
                     reversal_evidence=exhaustion["evidence"])
    if direction == DecisionDirection.LONG and exhaustion["dump"] and not exhaustion["reversal_confirmed"]:
        return _wait(contract, "large_dump_without_structural_reversal_evidence", warnings, explanation,
                     now=current, exhaustion_state=exhaustion["state"],
                     reversal_evidence=exhaustion["evidence"])
    if direction == DecisionDirection.SHORT and exhaustion["pump"] and exhaustion["reversal_confirmed"]:
        setup_type = "pump_exhaustion_reversal"
    elif direction == DecisionDirection.LONG and exhaustion["dump"] and exhaustion["reversal_confirmed"]:
        setup_type = "dump_reversal"
    if explanation is None and ticker is not None:
        explanation = build_movement_explanation(
            contract, ticker, orderbook=orderbook, candles=ordered, btc_candles=btc_candles,
            verified_events=verified_events, now=current)

    # All evidence below participates in the decision. WAIT is returned when
    # structure, liquidity, volume, regime or multi-timeframe evidence is
    # missing or conflicts with the proposed direction.
    decision_evidence: list[str] = [
        f"1h structure: {structure.summary}",
        f"liquidity: nearest above {liquidity.nearest_liquidity_above}, "
        f"nearest below {liquidity.nearest_liquidity_below}, "
        f"equal highs {len(liquidity.equal_highs)}, equal lows {len(liquidity.equal_lows)}",
    ]
    if exhaustion["state"]:
        evidence_text = ", ".join(exhaustion["evidence"]) if exhaustion["evidence"] else "no reversal evidence"
        decision_evidence.append(f"exhaustion: {exhaustion['state']} ({evidence_text})")
    is_reversal = setup_type in ("pump_exhaustion_reversal", "dump_reversal")
    if structure.last_bos is None or structure.last_bos.direction != structure.bias:
        return _wait(contract, "no_recent_bos_or_choch_in_setup_direction", warnings, explanation,
                     now=current)
    if structure.last_choch is not None:
        decision_evidence.append(
            f"CHOCH {structure.last_choch.direction} at {structure.last_choch.level:.8g} "
            f"({structure.last_choch.bars_ago} bars ago)")
    volume = analyze_volume(ordered, swings=structure.swings, break_event=structure.last_bos)
    if not volume.available:
        return _wait(contract, "volume_confirmation_unavailable", warnings, explanation, now=current)
    decision_evidence.append(f"volume: {volume.summary}")
    if volume.relative_volume is not None and volume.relative_volume < 1.0:
        return _wait(contract, "volume_not_expanded_for_breakout", warnings, explanation, now=current)
    if direction == DecisionDirection.LONG and volume.pressure == "selling":
        return _wait(contract, "volume_pressure_opposes_long_setup", warnings, explanation, now=current)
    if direction == DecisionDirection.SHORT and volume.pressure == "buying":
        return _wait(contract, "volume_pressure_opposes_short_setup", warnings, explanation, now=current)
    if direction == DecisionDirection.LONG and volume.divergence == "bearish":
        return _wait(contract, "bearish_volume_divergence_opposes_long_setup", warnings, explanation, now=current)
    if direction == DecisionDirection.SHORT and volume.divergence == "bullish":
        return _wait(contract, "bullish_volume_divergence_opposes_short_setup", warnings, explanation, now=current)
    if (structure.last_bos.bars_ago <= 8 and volume.breakout_volume == "weak"):
        return _wait(contract, "recent_breakout_volume_not_confirmed", warnings, explanation, now=current)

    closes = [float(candle.close) for candle in ordered]
    rsi_values = rsi(closes, 14)
    rsi_now = rsi_values[-1] if rsi_values else None
    macd_values = macd(closes)
    macd_now = macd_values[-1] if macd_values else None
    macd_prev = macd_values[-2] if len(macd_values) > 1 else None
    context = analyze_context(
        ordered, atr_value=atr_value, rsi14=float(rsi_now if rsi_now is not None else 50.0),
        structure_bias=structure.bias, macd_histogram=float(macd_now.histogram if macd_now else 0.0),
        macd_histogram_previous=(float(macd_prev.histogram) if macd_prev is not None else None),
        volume_available=volume.available, relative_volume=volume.relative_volume,
    )
    decision_evidence.append(f"market regime: {context.summary}")
    if direction == DecisionDirection.LONG and context.momentum_exhaustion == "overbought":
        return _wait(contract, "momentum_exhaustion_overbought_blocks_long", warnings, explanation, now=current)
    if direction == DecisionDirection.SHORT and context.momentum_exhaustion == "oversold":
        return _wait(contract, "momentum_exhaustion_oversold_blocks_short", warnings, explanation, now=current)
    if direction == DecisionDirection.LONG and context.regime in ("trending_down", "distribution") and not is_reversal:
        return _wait(contract, "market_regime_opposes_long_setup", warnings, explanation, now=current)
    if direction == DecisionDirection.SHORT and context.regime in ("trending_up", "accumulation") and not is_reversal:
        return _wait(contract, "market_regime_opposes_short_setup", warnings, explanation, now=current)

    four_hour = aggregate_candles(ordered, 4, "4h")
    if len(four_hour) < 12:
        return _wait(contract, "insufficient_4h_history_for_multi_timeframe_confirmation", warnings,
                     explanation, now=current)
    higher_view = build_view(four_hour, "4h")
    decision_evidence.append(f"multi-timeframe: 1h {structure.bias}; 4h {higher_view.bias} ({higher_view.trend})")
    if not is_reversal:
        if higher_view.bias != structure.bias:
            return _wait(contract, "higher_timeframe_not_aligned_with_1h_structure", warnings,
                         explanation, now=current, decision_evidence=decision_evidence,
                         exhaustion_state=exhaustion["state"],
                         reversal_evidence=exhaustion["evidence"])
    else:
        if higher_view.bias != "range" and higher_view.bias != structure.bias:
            warnings.append("reversal_against_4h_trend_requires_exhaustion_confirmation")
            decision_evidence.append(
                f"reversal confirmed by exhaustion evidence despite opposing 4h bias {higher_view.bias}")
        else:
            decision_evidence.append(
                "reversal confirmed by exhaustion evidence; 4h trend is not opposed")

    if btc_candles:
        btc_closed = sorted((c for c in btc_candles if c.is_closed), key=lambda c: c.open_time)
        btc_atr_values = atr(btc_closed, 14) if len(btc_closed) >= 30 else []
        if btc_atr_values and btc_atr_values[-1] and btc_atr_values[-1] > 0:
            btc_structure = detect_structure(btc_closed, atr_value=float(btc_atr_values[-1]))
            decision_evidence.append(f"market-wide BTC 1h bias: {btc_structure.bias}")
            btc_opposes = (btc_structure.bias != "range"
                           and btc_structure.bias != structure.bias)
            if contract.underlying.upper() == "BTC":
                decision_evidence.append("market-wide BTC context check skipped for BTC contract itself")
            elif btc_opposes and not is_reversal:
                return _wait(contract, "market_wide_btc_trend_opposes_setup", warnings, explanation,
                             now=current, decision_evidence=decision_evidence,
                             exhaustion_state=exhaustion["state"],
                             reversal_evidence=exhaustion["evidence"])
            elif btc_opposes and is_reversal:
                warnings.append("reversal_against_market_wide_btc_trend_requires_exhaustion_confirmation")
                decision_evidence.append(
                    "reversal confirmed by exhaustion evidence despite opposing market-wide BTC 1h bias")
        else:
            warnings.append("btc_market_context_unavailable_insufficient_history")
    else:
        warnings.append("btc_market_context_unavailable")
    if explanation is not None:
        explanation = explanation.model_copy(update={
            "measured_evidence": list(dict.fromkeys([
                *explanation.measured_evidence, *decision_evidence])),
        })

    if orderbook is None or orderbook.spread_bps is None:
        warnings.append("orderbook_spread_unavailable_default_spread_used")
        spread_bps = default_spread_bps
    else:
        spread_bps = float(orderbook.spread_bps)
    if orderbook is None:
        warnings.append("orderbook_depth_unavailable_liquidity_confidence_reduced")
    funding_rate = ticker.funding_rate if ticker is not None else None
    funding_interval = ticker.funding_interval_hours if ticker is not None else None
    if funding_rate is None:
        warnings.append("funding_rate_unavailable_not_included_in_cost")
        funding_cost_rate = 0.0
    else:
        funding_cost_rate = abs(float(funding_rate)) * funding_intervals_assumed
        if funding_interval is None:
            warnings.append("funding_interval_unknown_using_reported_rate_as_one_interval")
    fee_rate = 2.0 * fee_bps_per_side / 10_000.0
    slippage_rate = 2.0 * slippage_bps_per_side / 10_000.0
    spread_rate = spread_bps / 10_000.0
    total_cost_rate = fee_rate + slippage_rate + spread_rate + funding_cost_rate

    zone = atr_value * 0.15
    entry_mid = latest_close
    entry_low, entry_high = entry_mid - zone, entry_mid + zone
    entry_ref = entry_high if direction == DecisionDirection.LONG else entry_low
    cost_per_unit = entry_ref * total_cost_rate

    if direction == DecisionDirection.LONG:
        swing_lows = [sw.price for sw in structure.swings if sw.kind == "low" and sw.price < entry_low]
        structural_low = max(swing_lows) if swing_lows else None
        anchors = [level for level in (structural_low, liquidity.nearest_liquidity_below) if level is not None]
        for zone_item in liquidation_zones or []:
            price = zone_item.get("price")
            if isinstance(price, (int, float)) and price < entry_low and str(zone_item.get("side", "")).lower() == "long":
                anchors.append(float(price))
        if not anchors:
            supports = [level for level in structure.supports if level < entry_low]
            if supports:
                anchors.append(max(supports))
        if not anchors:
            return _wait(contract, "no_structural_or_liquidity_invalidation_below_entry", warnings,
                         explanation, now=current)
        anchor = min(anchors)
        execution_buffer = entry_ref * (slippage_bps_per_side + spread_bps) / 10_000.0
        buffer = 0.30 * atr_value + execution_buffer
        stop = anchor - buffer
        if stop >= entry_low:
            return _wait(contract, "stop_not_beyond_entry_zone", warnings, explanation, now=current)
        risk = entry_ref - stop
        stop_move = risk / entry_ref
        if stop_move > max_stop_fraction or (entry_low - stop) > max_stop_atr * atr_value:
            return _wait(contract, "structural_stop_too_wide_for_risk_model", warnings, explanation, now=current)
        level_candidates: list[tuple[float, str]] = []
        for level in liquidity.equal_highs:
            level_candidates.append((level, "equal_highs_liquidity"))
        for sw in structure.swings:
            if sw.kind == "high":
                level_candidates.append((sw.price, "swing_high_structure"))
        for level in structure.resistances:
            level_candidates.append((level, "resistance_structure"))
        for zone_item in structure.supply_zones:
            level_candidates.append((zone_item.low, "supply_zone_boundary"))
        for zone_item in liquidation_zones or []:
            price = zone_item.get("price")
            if isinstance(price, (int, float)) and price > entry_high and str(zone_item.get("side", "")).lower() == "short":
                level_candidates.append((float(price), "liquidation_cluster_target"))
        eligible = [(level, source) for level, source in level_candidates
                    if level > entry_high + cost_per_unit]
        eligible.sort(key=lambda item: item[0])
        deduped: list[tuple[float, str]] = []
        tolerance = atr_value * 0.15
        for level, source in eligible:
            if not deduped or abs(level - deduped[-1][0]) > tolerance:
                deduped.append((level, source))
        if len(deduped) < 2:
            return _wait(contract, "insufficient_structural_or_liquidity_targets", warnings, explanation,
                         now=current)
        tp1, tp1_source = deduped[0]
        tp2, tp2_source = deduped[1]
        if len(deduped) >= 3:
            tp3, tp3_source = deduped[2]
        else:
            highs = [sw.price for sw in structure.swings if sw.kind == "high"]
            lows = [sw.price for sw in structure.swings if sw.kind == "low"]
            measured = (max(highs[-3:]) - min(lows[-3:])) if highs and lows else 0.0
            tp3 = entry_ref + measured if measured > 0 else 0.0
            tp3_source = "measured_move_from_recent_swing_range"
            if tp3 <= tp2:
                return _wait(contract, "third_structural_or_measured_target_unavailable", warnings,
                             explanation, now=current)
        target_distances = [(tp1 - entry_ref, tp1_source), (tp2 - entry_ref, tp2_source),
                            (tp3 - entry_ref, tp3_source)]
        structural_invalidation = f"Completed candle close below {anchor:.8g} invalidates bullish structure."
        invalidation_side = "below"
    else:
        swing_highs = [sw.price for sw in structure.swings if sw.kind == "high" and sw.price > entry_high]
        structural_high = min(swing_highs) if swing_highs else None
        anchors = [level for level in (structural_high, liquidity.nearest_liquidity_above) if level is not None]
        for zone_item in liquidation_zones or []:
            price = zone_item.get("price")
            if isinstance(price, (int, float)) and price > entry_high and str(zone_item.get("side", "")).lower() == "short":
                anchors.append(float(price))
        if not anchors:
            resistances = [level for level in structure.resistances if level > entry_high]
            if resistances:
                anchors.append(min(resistances))
        if not anchors:
            return _wait(contract, "no_structural_or_liquidity_invalidation_above_entry", warnings,
                         explanation, now=current)
        anchor = max(anchors)
        execution_buffer = entry_ref * (slippage_bps_per_side + spread_bps) / 10_000.0
        buffer = 0.30 * atr_value + execution_buffer
        stop = anchor + buffer
        if stop <= entry_high:
            return _wait(contract, "stop_not_beyond_entry_zone", warnings, explanation, now=current)
        risk = stop - entry_ref
        stop_move = risk / entry_ref
        if stop_move > max_stop_fraction or (stop - entry_high) > max_stop_atr * atr_value:
            return _wait(contract, "structural_stop_too_wide_for_risk_model", warnings, explanation, now=current)
        level_candidates = []
        for level in liquidity.equal_lows:
            level_candidates.append((level, "equal_lows_liquidity"))
        for sw in structure.swings:
            if sw.kind == "low":
                level_candidates.append((sw.price, "swing_low_structure"))
        for level in structure.supports:
            level_candidates.append((level, "support_structure"))
        for zone_item in structure.demand_zones:
            level_candidates.append((zone_item.high, "demand_zone_boundary"))
        for zone_item in liquidation_zones or []:
            price = zone_item.get("price")
            if isinstance(price, (int, float)) and price < entry_low and str(zone_item.get("side", "")).lower() == "long":
                level_candidates.append((float(price), "liquidation_cluster_target"))
        eligible = [(level, source) for level, source in level_candidates
                    if level < entry_low - cost_per_unit]
        eligible.sort(key=lambda item: item[0], reverse=True)
        deduped = []
        tolerance = atr_value * 0.15
        for level, source in eligible:
            if not deduped or abs(level - deduped[-1][0]) > tolerance:
                deduped.append((level, source))
        if len(deduped) < 2:
            return _wait(contract, "insufficient_structural_or_liquidity_targets", warnings, explanation,
                         now=current)
        tp1, tp1_source = deduped[0]
        tp2, tp2_source = deduped[1]
        if len(deduped) >= 3:
            tp3, tp3_source = deduped[2]
        else:
            highs = [sw.price for sw in structure.swings if sw.kind == "high"]
            lows = [sw.price for sw in structure.swings if sw.kind == "low"]
            measured = (max(highs[-3:]) - min(lows[-3:])) if highs and lows else 0.0
            tp3 = entry_ref - measured if measured > 0 else 0.0
            tp3_source = "measured_move_from_recent_swing_range"
            if tp3 >= tp2:
                return _wait(contract, "third_structural_or_measured_target_unavailable", warnings,
                             explanation, now=current)
        target_distances = [(entry_ref - tp1, tp1_source), (entry_ref - tp2, tp2_source),
                            (entry_ref - tp3, tp3_source)]
        structural_invalidation = f"Completed candle close above {anchor:.8g} invalidates bearish structure."
        invalidation_side = "above"

    targets_payload: list[dict[str, Any]] = []
    for label, (price, distance), (_, source) in zip(("TP1", "TP2", "TP3"),
                                                      [(tp1, target_distances[0][0]),
                                                       (tp2, target_distances[1][0]),
                                                       (tp3, target_distances[2][0])],
                                                      target_distances):
        gross_rr = distance / risk
        net_rr = (distance - cost_per_unit) / (risk + cost_per_unit)
        targets_payload.append({
            "label": label, "price": price, "source": source,
            "gross_reward_risk": gross_rr, "net_reward_risk": net_rr,
            "underlying_move_percent": distance / entry_ref * 100.0,
        })
    tp2_net_rr = targets_payload[1]["net_reward_risk"]
    if targets_payload[0]["net_reward_risk"] <= 0 or tp2_net_rr < settings.min_net_reward_risk:
        return _wait(
            contract,
            f"net reward/risk at TP2 {tp2_net_rr:.2f}:1 is below the "
            f"{settings.min_net_reward_risk:.2f}:1 initial research gate",
            warnings, explanation, now=current,
            decision_evidence=decision_evidence,
            exhaustion_state=exhaustion["state"],
            reversal_evidence=exhaustion["evidence"],
            liquidity_zones={
                "historical": {
                    "equal_highs": list(liquidity.equal_highs), "equal_lows": list(liquidity.equal_lows),
                    "nearest_liquidity_above": liquidity.nearest_liquidity_above,
                    "nearest_liquidity_below": liquidity.nearest_liquidity_below,
                    "recent_events": [{"kind": event.kind, "level": event.level, "bars_ago": event.bars_ago}
                                      for event in liquidity.events[:8]],
                    "note": "Historical sweeps/levels do not prove open positions remain there.",
                },
                "current_orderbook": orderbook.model_dump(mode="json") if orderbook else None,
                "current_liquidation_clusters": list(liquidation_zones or []) or None,
            })

    gross_rr1 = targets_payload[0]["gross_reward_risk"]
    gross_rr2 = targets_payload[1]["gross_reward_risk"]
    gross_rr3 = targets_payload[2]["gross_reward_risk"]
    plan = SignalPlan(
        entry_low=entry_low, entry_high=entry_high, stop_loss=stop,
        target1=tp1, target2=tp2, risk_per_unit=risk,
        reward_risk=gross_rr1, target2_reward_risk=gross_rr2,
        target3=tp3, target3_reward_risk=gross_rr3,
        stop_source="liquidity_structure_plus_buffer",
        stop_distance_percent=stop_move,
        stop_atr_multiple=risk / entry_ref * entry_ref / atr_value,
        net_reward_risk=targets_payload[0]["net_reward_risk"],
        net_target2_reward_risk=targets_payload[1]["net_reward_risk"],
        net_target3_reward_risk=targets_payload[2]["net_reward_risk"],
        target1_source=tp1_source, target2_source=tp2_source, target3_source=tp3_source,
        round_trip_cost_rate=total_cost_rate,
        stop_explanation=(
            f"Structural stop {stop:.8g} sits beyond liquidity/structure boundary {anchor:.8g} "
            f"by a {buffer:.8g} volatility+execution buffer ({buffer / atr_value:.2f} ATR equivalent). "
            f"Invalidation: {structural_invalidation}"
        ),
    )
    max_safe_fraction = 2.0 * stop_move + maintenance_margin_rate
    max_safe_leverage = floor(1.0 / max_safe_fraction) if max_safe_fraction > 0 else 0
    contract_cap = contract.max_leverage if contract.max_leverage else max_recommended_leverage
    leverage_cap = min(float(max_recommended_leverage), float(contract_cap))
    candidates = [lev for lev in STANDARD_LEVERAGES if lev <= leverage_cap and lev <= max_safe_leverage]
    if not candidates:
        return _wait(contract, "no_safe_leverage_satisfies_liquidation_buffer_for_this_stop", warnings,
                     explanation, now=current)
    recommended = max(candidates)
    sizing = position_sizing(
        plan, direction, account_equity=account_equity, leverage=float(recommended),
        risk_percent=used_risk, cost_rate=total_cost_rate,
        maintenance_margin_rate=maintenance_margin_rate,
    )
    if sizing["required_margin"] > account_equity * max_margin_fraction:
        return _wait(contract, "required_margin_above_configured_margin_limit", warnings, explanation,
                     now=current)
    if not sizing["stop_inside_safe_liquidation_buffer"]:
        return _wait(contract, "stop_inside_unsafe_liquidation_distance", warnings, explanation, now=current)
    margin = sizing["required_margin"]
    for row, key in zip(targets_payload, ("estimated_profit_tp1", "estimated_profit_tp2", "estimated_profit_tp3")):
        net_profit = sizing[key]
        row["gross_leveraged_return_on_margin_percent"] = row["underlying_move_percent"] * recommended
        row["net_return_on_margin_percent"] = (net_profit / margin * 100.0) if margin > 0 else None
        row["estimated_net_profit"] = net_profit
    loss_amount = sizing["estimated_loss_at_stop"]
    liquidation_price = sizing["liquidation_price"]
    liquidation_buffer = (abs(liquidation_price - stop) / entry_ref * 100.0) if entry_ref else None
    loss_payload = {
        "estimated_amount": loss_amount,
        "percent_of_account_equity": loss_amount / account_equity * 100.0 if account_equity > 0 else None,
        "percent_of_margin": loss_amount / margin * 100.0 if margin > 0 else None,
        "gross_loss_at_stop": sizing["gross_loss_at_stop"],
        "note": "Includes estimated costs; a gap or failed stop can lose more.",
    }
    cost_payload = {
        "fee_bps_per_side": fee_bps_per_side,
        "slippage_bps_per_side": slippage_bps_per_side,
        "spread_bps": spread_bps,
        "round_trip_fee_and_slippage_spread_rate": fee_rate + slippage_rate + spread_rate,
        "funding_rate_per_interval": funding_rate,
        "funding_interval_hours": funding_interval,
        "funding_intervals_assumed": funding_intervals_assumed,
        "funding_cost_rate": funding_cost_rate,
        "total_round_trip_cost_rate": total_cost_rate,
        "cost_per_unit": cost_per_unit,
        "note": "Funding is conservative (absolute rate for assumed intervals); actual funding varies.",
    }
    leverage_payload = {
        "recommended": recommended,
        "calculation": (
            "Highest standard leverage <= contract cap and <= floor(1 / (2 * stop_distance_fraction + "
            f"maintenance_margin_rate)). stop_fraction={stop_move:.6f}, maintenance_margin_rate="
            f"{maintenance_margin_rate}, max_safe={max_safe_leverage}, contract_cap={contract_cap}, "
            f"recommended_cap={max_recommended_leverage}. Leverage is set by stop distance and liquidation "
            "safety, never by a return target."
        ),
        "max_safe_leverage_for_stop": max_safe_leverage,
        "contract_max_leverage": contract.max_leverage,
        "max_recommended_leverage": max_recommended_leverage,
        "position_size": sizing["position_size"],
        "notional_exposure": sizing["notional_exposure"],
    }
    liquidation_payload = {
        "mark_price_liquidation_estimate": liquidation_price,
        "liquidation_move_percent": sizing["liquidation_move_percent"],
        "stop_distance_percent": sizing["stop_distance_percent"],
        "buffer_beyond_stop_percent_of_price": liquidation_buffer,
        "stop_inside_safe_liquidation_buffer": sizing["stop_inside_safe_liquidation_buffer"],
        "formula": "linear isolated estimate: entry * (1 - (1/leverage - maintenance_margin_rate)) for LONG; "
                   "entry * (1 + (1/leverage - maintenance_margin_rate)) for SHORT",
        "note": "Mark-price liquidation estimate; exchange tiers, fees and funding can change it.",
    }
    liquidity_zones_payload = {
        "historical": {
            "equal_highs": list(liquidity.equal_highs),
            "equal_lows": list(liquidity.equal_lows),
            "nearest_liquidity_above": liquidity.nearest_liquidity_above,
            "nearest_liquidity_below": liquidity.nearest_liquidity_below,
            "recent_events": [{"kind": event.kind, "level": event.level, "bars_ago": event.bars_ago}
                              for event in liquidity.events[:10]],
            "note": "Built from completed candles. Historical sweeps do not prove open positions remain.",
        },
        "current_observable": {
            "order_book": orderbook.model_dump(mode="json") if orderbook else None,
            "liquidation_clusters": list(liquidation_zones or []) or None,
            "note": "Only supplied current order-book depth and current liquidation clusters are observable.",
        },
    }
    critical_missing = [
        warning for warning in warnings
        if warning in {"orderbook_depth_unavailable_liquidity_confidence_reduced",
                       "funding_rate_unavailable_not_included_in_cost"}
    ]
    if critical_missing or not liquidation_zones:
        confidence = "low"
    elif orderbook is not None and orderbook.imbalance is not None and funding_rate is not None:
        confidence = "medium"
    else:
        confidence = "low"
    if explanation is not None:
        warnings.extend(explanation.data_warnings)
    reason = (
        f"{direction.value} setup from measured {structure.bias} structure. "
        f"Stop sits {invalidation_side} liquidity/structure boundary {anchor:.8g} with buffer. "
        f"TP2 net reward/risk is {tp2_net_rr:.2f}:1 after estimated costs. "
        f"Setup type: {setup_type}. "
        "Research assessment only; not a production signal."
    )
    return OpportunityAssessment(
        contract_id=contract.contract_id, exchange=contract.exchange,
        native_symbol=contract.native_symbol, underlying=contract.underlying,
        direction=direction.value, reason=reason, explanation=explanation,
        entry_low=entry_low, entry_high=entry_high, stop_loss=stop,
        stop_anchor=anchor, structural_invalidation=structural_invalidation,
        setup_type=setup_type, exhaustion_state=exhaustion["state"],
        reversal_evidence=list(exhaustion["evidence"]),
        liquidity_zones=liquidity_zones_payload, targets=targets_payload,
        reward_risk={
            "tp1_gross": gross_rr1, "tp1_net": targets_payload[0]["net_reward_risk"],
            "tp2_gross": gross_rr2, "tp2_net": tp2_net_rr,
            "tp3_gross": gross_rr3, "tp3_net": targets_payload[2]["net_reward_risk"],
            "minimum_initial_gate_net": settings.min_net_reward_risk,
            "risk_per_unit": risk, "cost_per_unit": cost_per_unit,
        },
        leverage=leverage_payload, margin_requirement=margin,
        loss_at_stop=loss_payload, costs=cost_payload, liquidation=liquidation_payload,
        confidence=confidence, missing_data_warnings=sorted(set(warnings)),
        decision_evidence=list(dict.fromkeys(decision_evidence)), generated_at=current,
    )
