"""Structured movement explanation: measured evidence kept separate from interpretation.

No catalyst is invented. If no verified event reference is supplied the result
explicitly reports "No confirmed catalyst".
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Sequence

from app.analysis.structure import detect_structure
from app.indicators.technical import atr
from app.models.market import OHLCVCandle

from .models import (
    Contract, ContractFeature, MovementExplanation, OrderBookSummary, PerpTicker,
)
from .scanner import _funding_8h


def returns_by_time(candles: Sequence[OHLCVCandle]) -> dict[datetime, float]:
    ordered = sorted((c for c in candles if c.is_closed), key=lambda c: c.open_time)
    result: dict[datetime, float] = {}
    for previous, current in zip(ordered, ordered[1:]):
        if float(previous.close) > 0:
            result[current.open_time] = float(current.close) / float(previous.close) - 1.0
    return result


def pearson_correlation(left: Sequence[float], right: Sequence[float]) -> float | None:
    if len(left) != len(right) or len(left) < 8:
        return None
    n = len(left)
    mean_l = sum(left) / n
    mean_r = sum(right) / n
    cov = sum((a - mean_l) * (b - mean_r) for a, b in zip(left, right))
    var_l = sum((a - mean_l) ** 2 for a in left)
    var_r = sum((b - mean_r) ** 2 for b in right)
    if var_l <= 0 or var_r <= 0:
        return None
    return cov / (var_l * var_r) ** 0.5


def btc_correlation(candles: Sequence[OHLCVCandle], btc_candles: Sequence[OHLCVCandle] | None) -> tuple[float | None, str | None]:
    if not btc_candles:
        return None, "btc_candles_unavailable"
    left = returns_by_time(candles)
    right = returns_by_time(btc_candles)
    common = sorted(set(left) & set(right))
    if len(common) < 8:
        return None, "insufficient_aligned_btc_returns"
    value = pearson_correlation([left[key] for key in common], [right[key] for key in common])
    if value is None:
        return None, "btc_correlation_not_defined"
    return round(value, 4), None


def market_structure_summary(candles: Sequence[OHLCVCandle] | None) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    if not candles or len(candles) < 14:
        return {"available": False}, ["market_structure_unavailable_insufficient_candles"]
    atr_values = atr(candles, 14)
    atr_value = atr_values[-1] if atr_values else None
    if not atr_value or atr_value <= 0:
        return {"available": False}, ["market_structure_unavailable_atr"]
    structure = detect_structure(candles, atr_value=float(atr_value))
    last_close = float(candles[-1].close)
    atr_percent = float(atr_value) / last_close * 100.0 if last_close > 0 else None
    volatility_regime = ("low" if atr_percent is not None and atr_percent < 0.5
                         else "high" if atr_percent is not None and atr_percent > 2.0 else "normal")
    bos = structure.last_bos
    choch = structure.last_choch
    return {
        "available": True,
        "bias": structure.bias,
        "sequence": list(structure.sequence),
        "last_bos": ({"kind": bos.kind, "direction": bos.direction, "level": bos.level,
                      "bars_ago": bos.bars_ago} if bos else None),
        "last_choch": ({"kind": choch.kind, "direction": choch.direction, "level": choch.level,
                        "bars_ago": choch.bars_ago} if choch else None),
        "supports": list(structure.supports),
        "resistances": list(structure.resistances),
        "atr": float(atr_value),
        "atr_percent": atr_percent,
        "volatility_regime": volatility_regime,
    }, warnings


def build_movement_explanation(
    contract: Contract, ticker: PerpTicker, *,
    feature: ContractFeature | None = None,
    orderbook: OrderBookSummary | None = None,
    candles: Sequence[OHLCVCandle] | None = None,
    btc_candles: Sequence[OHLCVCandle] | None = None,
    verified_events: Sequence[dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> MovementExplanation:
    current = now or datetime.now(timezone.utc)
    warnings: list[str] = []
    if ticker.missing_fields:
        warnings.append("ticker_missing_fields:" + ",".join(ticker.missing_fields))
    if contract.missing_fields:
        warnings.append("contract_missing_fields:" + ",".join(contract.missing_fields))
    volume_ratio = feature.volume_expansion_ratio if feature else None
    oi_ratio = feature.oi_change_ratio if feature else None
    liquidations = feature.liquidation_notional_24h if feature else None
    taker = feature.taker_buy_sell_imbalance if feature else None
    funding_8h = _funding_8h(ticker)
    if funding_8h is None and ticker.funding_rate is not None:
        warnings.append("funding_interval_unknown_8h_normalization_not_possible")
    if volume_ratio is None:
        warnings.append("volume_expansion_unavailable")
    if oi_ratio is None:
        warnings.append("oi_expansion_unavailable")
    if liquidations is None:
        warnings.append("liquidation_data_unavailable_or_not_measured")
    if taker is None:
        warnings.append("taker_buy_sell_imbalance_unavailable")
    effective_orderbook = orderbook or (feature.orderbook if feature else None)
    if effective_orderbook is None or effective_orderbook.imbalance is None:
        warnings.append("orderbook_imbalance_unavailable")
    correlation, correlation_warning = btc_correlation(candles or [], btc_candles)
    if correlation_warning:
        warnings.append(correlation_warning)
    structure, structure_warnings = market_structure_summary(candles)
    warnings.extend(structure_warnings)

    reference_events: list[dict[str, str]] = []
    for event in verified_events or []:
        if (isinstance(event, dict) and event.get("source") and event.get("title")
                and (event.get("url") or event.get("reference"))):
            reference_events.append({
                "source": str(event["source"]), "title": str(event["title"]),
                "reference": str(event.get("url") or event.get("reference")),
                "published_at": str(event.get("published_at") or ""),
            })
        else:
            warnings.append("unverified_event_reference_ignored")
    if not reference_events:
        warnings.append("no_verified_news_source_supplied")

    observed = {
        "price_change_24h_percent": ticker.price_change_24h_percent,
        "quote_volume_24h": ticker.quote_volume_24h,
        "volume_expansion_ratio": volume_ratio,
        "open_interest_base": ticker.open_interest_base,
        "oi_change_ratio": oi_ratio,
        "funding_rate": ticker.funding_rate,
        "funding_interval_hours": ticker.funding_interval_hours,
        "funding_rate_8h": funding_8h,
        "liquidation_notional_24h": liquidations,
        "taker_buy_sell_imbalance": taker,
        "orderbook_imbalance": effective_orderbook.imbalance if effective_orderbook else None,
        "spread_bps": effective_orderbook.spread_bps if effective_orderbook else None,
        "btc_return_correlation": correlation,
        "market_structure": structure,
        "source_timestamp": ticker.source_timestamp.isoformat() if ticker.source_timestamp else None,
        "fetched_at": ticker.fetched_at.isoformat(),
    }

    measured: list[str] = []
    if ticker.price_change_24h_percent is not None:
        measured.append(f"24h price change is {ticker.price_change_24h_percent:.2f}%.")
    if ticker.quote_volume_24h is not None:
        measured.append(f"24h quote volume is {ticker.quote_volume_24h:.2f}.")
    if volume_ratio is not None:
        measured.append(f"24h quote volume is {volume_ratio:.2f}x the prior daily average.")
    if oi_ratio is not None:
        measured.append(f"Current open interest is {oi_ratio:.2f}x the prior daily baseline.")
    if funding_8h is not None:
        measured.append(f"Funding is {funding_8h * 100:.5f}% per 8h (interval normalized).")
    if liquidations is not None:
        measured.append(f"Recent reported liquidation notional is {liquidations:.2f} (exchange-defined window).")
    if taker is not None:
        measured.append(f"Taker buy/sell imbalance is {taker:+.3f} on a -1 to +1 scale.")
    if effective_orderbook is not None and effective_orderbook.imbalance is not None:
        measured.append(f"Order-book depth imbalance is {effective_orderbook.imbalance:+.3f} on a -1 to +1 scale.")
    if correlation is not None:
        measured.append(f"Return correlation with BTC over aligned candles is {correlation:+.2f}.")
    if structure.get("available"):
        measured.append(f"Measured structure bias is {structure['bias']}; volatility regime is "
                        f"{structure['volatility_regime']} (ATR {structure['atr_percent']:.2f}% of price).")

    interpretation: list[str] = []
    change = ticker.price_change_24h_percent
    if change is not None and volume_ratio is not None:
        if change > 0 and volume_ratio >= 1.5:
            interpretation.append("The move is accompanied by above-average volume; this is consistent "
                                  "with momentum expansion, but it does not prove a cause.")
        elif change < 0 and volume_ratio >= 1.5:
            interpretation.append("The decline is accompanied by above-average volume; this is consistent "
                                  "with active selling pressure, but it does not prove a cause.")
        elif volume_ratio < 1.0:
            interpretation.append("Price changed on below-average volume; the move has weaker participation evidence.")
    if oi_ratio is not None:
        interpretation.append("Open-interest context is measured relative to a short daily baseline and "
                              "should be read with position direction data that this layer does not have.")
    if features_missing := [w for w in warnings if w.endswith("_unavailable")]:
        interpretation.append("Missing evidence: " + ", ".join(sorted(set(features_missing))) + ".")

    catalyst_status = "confirmed" if reference_events else "no_confirmed_catalyst"
    catalyst_text = "No confirmed catalyst" if not reference_events else "Verified event references supplied"
    return MovementExplanation(
        contract_id=contract.contract_id, exchange=contract.exchange,
        underlying=contract.underlying, observed=observed,
        measured_evidence=measured, interpretation=interpretation,
        catalyst_status=catalyst_status, catalyst_text=catalyst_text,
        catalyst_references=reference_events,
        data_warnings=sorted(set(warnings)), generated_at=current,
    )
