"""Configurable eligibility filters, dynamic rankings and cross-exchange checks."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from statistics import median
from typing import Any, Iterable, Sequence

from .models import (
    Contract, ContractFeature, ContractStatus, Eligibility, MarginType, OrderBookSummary,
    PerpExchange, PerpTicker,
)

FEATURE_NAMES = ("change_24h", "volume_expansion", "oi_expansion", "liquidations",
                 "funding_extreme", "cross_exchange_divergence")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if value < 0:
        raise ValueError(f"{name} must be nonnegative")
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < 0:
        raise ValueError(f"{name} must be nonnegative")
    return value


@dataclass(frozen=True)
class ScannerSettings:
    """Initial research defaults; every threshold is configurable by environment.

    Rationale (not validated as optimal):
    - min_quote_volume_usd: filters contracts where typical sizing would move price.
    - max_spread_bps / min_depth_usd: execution-cost and observable-liquidity floor.
    - min_candle_history_bars: enough completed bars for ATR(14)/structure readings.
    - max_data_age_seconds: avoid ranking stale values.
    - suspicious bounds: flag likely bad prints or illiquid manipulation-like moves.
    """
    min_quote_volume_usd: float = 5_000_000.0
    max_spread_bps: float = 15.0
    min_depth_usd: float = 50_000.0
    min_candle_history_bars: int = 24
    max_data_age_seconds: float = 300.0
    max_candle_age_seconds: float = 3900.0
    max_abs_change_24h_percent: float = 500.0
    max_high_low_range_ratio: float = 10.0
    depth_band_bps: float = 50.0
    enrichment_limit: int = 30
    max_cross_exchange_lag_seconds: float = 60.0
    min_net_reward_risk: float = 2.0
    account_equity: float = 10_000.0
    risk_percent: float = 1.0
    intraday_move_threshold_percent: float = 5.0
    pump_exhaustion_threshold_percent: float = 10.0
    funding_extreme_threshold_8h: float = 0.0005
    crowding_oi_ratio: float = 1.2

    @classmethod
    def from_env(cls) -> "ScannerSettings":
        return cls(
            min_quote_volume_usd=_env_float("PERP_MIN_QUOTE_VOLUME_USD", 5_000_000.0),
            max_spread_bps=_env_float("PERP_MAX_SPREAD_BPS", 15.0),
            min_depth_usd=_env_float("PERP_MIN_DEPTH_USD", 50_000.0),
            min_candle_history_bars=_env_int("PERP_MIN_CANDLE_HISTORY_BARS", 24),
            max_data_age_seconds=_env_float("PERP_MAX_DATA_AGE_SECONDS", 300.0),
            max_candle_age_seconds=_env_float("PERP_MAX_CANDLE_AGE_SECONDS", 3900.0),
            max_abs_change_24h_percent=_env_float("PERP_MAX_ABS_CHANGE_24H_PERCENT", 500.0),
            max_high_low_range_ratio=_env_float("PERP_MAX_HIGH_LOW_RANGE_RATIO", 10.0),
            depth_band_bps=_env_float("PERP_DEPTH_BAND_BPS", 50.0),
            enrichment_limit=_env_int("PERP_ENRICHMENT_LIMIT", 30),
            max_cross_exchange_lag_seconds=_env_float("PERP_MAX_CROSS_EXCHANGE_LAG_SECONDS", 60.0),
            min_net_reward_risk=_env_float("PERP_MIN_NET_REWARD_RISK", 2.0),
            account_equity=_env_float("PERP_ACCOUNT_EQUITY", 10_000.0),
            risk_percent=_env_float("PERP_RISK_PERCENT", 1.0),
            intraday_move_threshold_percent=_env_float("PERP_INTRADAY_MOVE_THRESHOLD_PERCENT", 5.0),
            pump_exhaustion_threshold_percent=_env_float("PERP_PUMP_EXHAUSTION_THRESHOLD_PERCENT", 10.0),
            funding_extreme_threshold_8h=_env_float("PERP_FUNDING_EXTREME_THRESHOLD_8H", 0.0005),
            crowding_oi_ratio=_env_float("PERP_CROWDING_OI_RATIO", 1.2),
        )


def suspicious_flags(ticker: PerpTicker, settings: ScannerSettings) -> list[str]:
    flags: list[str] = []
    change = ticker.price_change_24h_percent
    if change is not None and abs(change) > settings.max_abs_change_24h_percent:
        flags.append("extreme_24h_price_change")
    if ticker.high_24h and ticker.low_24h and ticker.high_24h / ticker.low_24h > settings.max_high_low_range_ratio:
        flags.append("extreme_intraday_range")
    if (ticker.quote_volume_24h or 0) > 0 and (ticker.base_volume_24h == 0):
        flags.append("volume_inconsistency")
    if ticker.last_price is None and ticker.mark_price is None:
        flags.append("missing_price")
    return flags


def evaluate_eligibility(
    contract: Contract, ticker: PerpTicker, *,
    now: datetime, settings: ScannerSettings,
    orderbook: OrderBookSummary | None = None,
    candle_history_bars: int | None = None,
    latest_candle_at: datetime | None = None,
    final: bool = True,
    extra_flags: Iterable[str] = (),
) -> Eligibility:
    reasons: list[str] = []
    warnings: list[str] = []
    if contract.status != ContractStatus.ACTIVE:
        reasons.append("contract_not_active")
    age = (now - ticker.fetched_at).total_seconds()
    if age < -5 or age > settings.max_data_age_seconds:
        reasons.append("stale_ticker")
    if ticker.last_price is None and ticker.mark_price is None:
        reasons.append("missing_price")
    volume = ticker.quote_volume_24h
    if volume is None:
        reasons.append("missing_quote_volume")
    elif volume < settings.min_quote_volume_usd:
        reasons.append("below_min_quote_volume")
    if ticker.source_timestamp is None:
        warnings.append("exchange_source_timestamp_missing")
    flags = list(dict.fromkeys([*suspicious_flags(ticker, settings), *extra_flags]))
    if flags:
        reasons.extend(f"suspicious_{flag}" for flag in flags)
    if final:
        if orderbook is None:
            reasons.append("orderbook_unverified")
        else:
            if orderbook.spread_bps is None:
                reasons.append("spread_unverified")
            elif orderbook.spread_bps > settings.max_spread_bps:
                reasons.append("spread_above_limit")
            depth = orderbook.bid_depth_usd
            ask_depth = orderbook.ask_depth_usd
            if depth is None or ask_depth is None:
                reasons.append("depth_unverified")
            elif min(depth, ask_depth) < settings.min_depth_usd:
                reasons.append("below_min_depth")
        if candle_history_bars is None:
            reasons.append("candle_history_unverified")
        elif candle_history_bars < settings.min_candle_history_bars:
            reasons.append("below_min_candle_history")
        if latest_candle_at is not None:
            candle_age = (now - latest_candle_at).total_seconds()
            if candle_age < -5 or candle_age > settings.max_candle_age_seconds:
                reasons.append("stale_candle")
    return Eligibility(eligible=not reasons, reasons=sorted(set(reasons)),
                       warnings=sorted(set(warnings)))


def _funding_8h(ticker: PerpTicker) -> float | None:
    if ticker.funding_rate is None or ticker.funding_interval_hours is None:
        return None
    return ticker.funding_rate * (8.0 / ticker.funding_interval_hours)


def _percentile_ranks(values: dict[str, float]) -> dict[str, float]:
    if not values:
        return {}
    ordered = sorted(values.items(), key=lambda item: item[1])
    if len(ordered) == 1:
        return {ordered[0][0]: 1.0}
    ranks: dict[str, float] = {}
    for index, (key, _) in enumerate(ordered):
        ranks[key] = index / (len(ordered) - 1)
    return ranks


def score_features(
    features: Sequence[ContractFeature],
    *, divergence_by_contract: dict[str, float] | None = None,
) -> list[ContractFeature]:
    """Add a composite percentile rank score using several independent features.

    Missing values are excluded for that contract, never filled with zero as if
    measured. 24h change is only one of up to six components.
    """
    enabled = [item for item in features if item.eligibility.eligible]
    divergence_by_contract = divergence_by_contract or {}
    components: dict[str, dict[str, float]] = {name: {} for name in FEATURE_NAMES}
    for item in enabled:
        cid = item.contract.contract_id
        change = item.ticker.price_change_24h_percent
        if change is not None:
            components["change_24h"][cid] = abs(change)
        if item.volume_expansion_ratio is not None:
            components["volume_expansion"][cid] = item.volume_expansion_ratio
        if item.oi_change_ratio is not None:
            components["oi_expansion"][cid] = item.oi_change_ratio
        if item.liquidation_notional_24h is not None:
            components["liquidations"][cid] = item.liquidation_notional_24h
        funding = _funding_8h(item.ticker)
        if funding is not None:
            components["funding_extreme"][cid] = abs(funding)
        if cid in divergence_by_contract:
            components["cross_exchange_divergence"][cid] = abs(divergence_by_contract[cid])
    ranks = {name: _percentile_ranks(values) for name, values in components.items()}
    scored: list[ContractFeature] = []
    for item in features:
        if not item.eligibility.eligible:
            scored.append(item.model_copy(update={"rank_score": None, "enriched": False}))
            continue
        cid = item.contract.contract_id
        parts = [ranks[name][cid] for name in FEATURE_NAMES if cid in ranks[name]]
        score = sum(parts) / len(parts) if parts else 0.0
        scored.append(item.model_copy(update={"rank_score": round(score, 6)}))
    return scored


def make_feature(
    contract: Contract, ticker: PerpTicker, *, now: datetime, settings: ScannerSettings,
    orderbook: OrderBookSummary | None = None, candle_history_bars: int | None = None,
    latest_candle_at: datetime | None = None, volume_baseline: float | None = None,
    oi_baseline: float | None = None, liquidation_notional: float | None = None,
    taker_imbalance: float | None = None, enriched: bool = False,
    intraday_change_percent: float | None = None, exhaustion_state: str | None = None,
    reversal_evidence: Iterable[str] = (),
    extra_flags: Iterable[str] = (), extra_warnings: Iterable[str] = (),
) -> ContractFeature:
    volume_ratio = None
    if volume_baseline and volume_baseline > 0 and ticker.quote_volume_24h is not None:
        volume_ratio = ticker.quote_volume_24h / volume_baseline
    oi_ratio = None
    if oi_baseline and oi_baseline > 0 and ticker.open_interest_base is not None:
        oi_ratio = ticker.open_interest_base / oi_baseline
    funding_8h = _funding_8h(ticker)
    funding_extreme = (funding_8h is not None and
                       abs(funding_8h) >= settings.funding_extreme_threshold_8h)
    crowding: str | None = None
    change = ticker.price_change_24h_percent
    oi_expanded = oi_ratio is None or oi_ratio >= settings.crowding_oi_ratio
    if funding_extreme and funding_8h is not None:
        if (funding_8h >= settings.funding_extreme_threshold_8h
                and (change is None or change >= 0) and oi_expanded):
            crowding = "crowded_long"
        elif (funding_8h <= -settings.funding_extreme_threshold_8h
                and (change is None or change <= 0) and oi_expanded):
            crowding = "crowded_short"
    eligibility = evaluate_eligibility(
        contract, ticker, now=now, settings=settings, orderbook=orderbook,
        candle_history_bars=candle_history_bars, latest_candle_at=latest_candle_at,
        final=enriched, extra_flags=extra_flags)
    warnings = list(eligibility.warnings)
    if ticker.funding_interval_hours is None and ticker.funding_rate is not None:
        warnings.append("funding_interval_missing_cannot_normalize_to_8h")
    if enriched and oi_ratio is None:
        warnings.append("oi_expansion_unavailable")
    if enriched and volume_ratio is None:
        warnings.append("volume_expansion_unavailable")
    warnings.extend(extra_warnings)
    return ContractFeature(
        contract=contract, ticker=ticker, eligibility=eligibility, orderbook=orderbook,
        candle_history_bars=candle_history_bars, latest_candle_at=latest_candle_at,
        volume_expansion_ratio=volume_ratio, oi_change_ratio=oi_ratio,
        liquidation_notional_24h=liquidation_notional,
        funding_rate_8h=funding_8h, funding_extreme=funding_extreme, crowding=crowding,
        intraday_change_percent=intraday_change_percent,
        exhaustion_state=exhaustion_state,
        reversal_evidence=sorted(set(reversal_evidence)),
        taker_buy_sell_imbalance=taker_imbalance,
        suspicious_flags=suspicious_flags(ticker, settings), enriched=enriched,
        feature_warnings=sorted(set(warnings)),
    )


def _top(features: Sequence[ContractFeature], key, limit: int, *, eligible_only: bool = True,
         reverse: bool = True) -> list[dict[str, Any]]:
    rows = [item for item in features if (item.eligibility.eligible or not eligible_only)]
    rows = [item for item in rows if key(item) is not None]
    rows.sort(key=key, reverse=reverse)
    return [feature_summary(item) for item in rows[:limit]]


def feature_summary(item: ContractFeature) -> dict[str, Any]:
    ticker = item.ticker
    return {
        "contract_id": item.contract.contract_id,
        "exchange": item.contract.exchange.value,
        "native_symbol": item.contract.native_symbol,
        "underlying": item.contract.underlying,
        "quote_currency": item.contract.quote_currency,
        "margin_type": item.contract.margin_type.value,
        "last_price": ticker.last_price or ticker.mark_price,
        "mark_price": ticker.mark_price,
        "price_change_24h_percent": ticker.price_change_24h_percent,
        "quote_volume_24h": ticker.quote_volume_24h,
        "funding_rate": ticker.funding_rate,
        "funding_interval_hours": ticker.funding_interval_hours,
        "funding_rate_8h": item.funding_rate_8h,
        "funding_extreme": item.funding_extreme,
        "crowding": item.crowding,
        "intraday_change_percent": item.intraday_change_percent,
        "exhaustion_state": item.exhaustion_state,
        "reversal_evidence": item.reversal_evidence,
        "open_interest_base": ticker.open_interest_base,
        "oi_change_ratio": item.oi_change_ratio,
        "volume_expansion_ratio": item.volume_expansion_ratio,
        "liquidation_notional_24h": item.liquidation_notional_24h,
        "taker_buy_sell_imbalance": item.taker_buy_sell_imbalance,
        "spread_bps": item.orderbook.spread_bps if item.orderbook else None,
        "depth_usd": (min(item.orderbook.bid_depth_usd or 0.0, item.orderbook.ask_depth_usd or 0.0)
                      if item.orderbook else None),
        "orderbook_imbalance": item.orderbook.imbalance if item.orderbook else None,
        "rank_score": item.rank_score,
        "eligible": item.eligibility.eligible,
        "reasons": item.eligibility.reasons,
        "warnings": item.feature_warnings,
        "enriched": item.enriched,
        "source_timestamp": ticker.source_timestamp.isoformat() if ticker.source_timestamp else None,
        "fetched_at": ticker.fetched_at.isoformat(),
    }


def dynamic_rankings(features: Sequence[ContractFeature], *, limit: int = 10,
                     settings: ScannerSettings | None = None) -> dict[str, list[dict]]:
    settings = settings or ScannerSettings()
    pump_floor = settings.intraday_move_threshold_percent
    searching = ("pump_exhaustion_reversal_candidate", "dump_reversal_candidate")
    return {
        "gainers": _top(features, lambda item: item.ticker.price_change_24h_percent, limit),
        "losers": _top(features, lambda item: item.ticker.price_change_24h_percent, limit, reverse=False),
        "unusual": _top(features, lambda item: item.rank_score, limit),
        "volume_expansion": _top(features, lambda item: item.volume_expansion_ratio, limit),
        "oi_expansion": _top(features, lambda item: item.oi_change_ratio, limit),
        "liquidations": _top(features, lambda item: item.liquidation_notional_24h, limit),
        "funding_extremes": _top(
            features, lambda item: abs(item.funding_rate_8h) if item.funding_rate_8h is not None else None,
            limit),
        "intraday_pumps": _top(
            features,
            lambda item: item.intraday_change_percent
            if item.intraday_change_percent is not None and item.intraday_change_percent >= pump_floor
            else None,
            limit),
        "intraday_dumps": _top(
            features,
            lambda item: -item.intraday_change_percent
            if item.intraday_change_percent is not None and item.intraday_change_percent <= -pump_floor
            else None,
            limit),
        "crowded_positioning": _top(
            features,
            lambda item: abs(item.funding_rate_8h)
            if item.crowding is not None and item.funding_rate_8h is not None else None,
            limit),
        "exhaustion_reversal": _top(
            features,
            lambda item: abs(item.ticker.price_change_24h_percent or 0.0)
            if item.exhaustion_state in searching else None,
            limit),
    }


def _fresh_price(ticker: PerpTicker) -> tuple[float | None, str | None]:
    price = ticker.mark_price or ticker.last_price
    kind = "mark" if ticker.mark_price is not None else ("last" if ticker.last_price is not None else None)
    return price, kind


def cross_exchange_comparisons(
    contracts: dict[str, Contract], tickers: dict[str, PerpTicker], *,
    now: datetime, settings: ScannerSettings,
) -> list[dict[str, Any]]:
    """Compare same-underlying linear perpetuals across exchanges with timestamps.

    Only linear perpetual contracts are compared. Each entry keeps its quote and
    settlement currency, funding interval and contract specification. Prices
    from stale or time-skewed observations are marked non-comparable, never
    silently combined.
    """
    groups: dict[str, list[tuple[Contract, PerpTicker]]] = {}
    for cid, contract in contracts.items():
        ticker = tickers.get(cid)
        if ticker is None:
            continue
        if contract.margin_type != MarginType.LINEAR:
            continue
        if contract.status != ContractStatus.ACTIVE:
            continue
        groups.setdefault(contract.underlying.upper(), []).append((contract, ticker))
    results: list[dict[str, Any]] = []
    for underlying, entries in sorted(groups.items()):
        by_exchange: dict[str, tuple[Contract, PerpTicker]] = {}
        for contract, ticker in entries:
            exchange = contract.exchange.value
            current = by_exchange.get(exchange)
            if current is None or ticker.fetched_at > current[1].fetched_at:
                by_exchange[exchange] = (contract, ticker)
        if len(by_exchange) < 2:
            continue
        prices_entries: list[dict[str, Any]] = []
        reasons: list[str] = []
        fresh_prices: list[float] = []
        timestamps: list[datetime] = []
        for exchange, (contract, ticker) in sorted(by_exchange.items()):
            price, price_kind = _fresh_price(ticker)
            age = (now - ticker.fetched_at).total_seconds()
            stale = age < -5 or age > settings.max_data_age_seconds
            stamp = ticker.source_timestamp or ticker.fetched_at
            if stale:
                reasons.append(f"stale_{exchange}")
            if ticker.source_timestamp is None:
                reasons.append(f"source_timestamp_missing_{exchange}")
            if price is None:
                reasons.append(f"missing_price_{exchange}")
            if not stale and price is not None:
                fresh_prices.append(price)
                timestamps.append(stamp)
            prices_entries.append({
                "exchange": exchange, "contract_id": contract.contract_id,
                "native_symbol": contract.native_symbol,
                "quote_currency": contract.quote_currency,
                "settlement_currency": contract.settlement_currency,
                "margin_type": contract.margin_type.value,
                "price": price, "price_type": price_kind,
                "source_timestamp": ticker.source_timestamp.isoformat() if ticker.source_timestamp else None,
                "fetched_at": ticker.fetched_at.isoformat(),
                "stale": stale,
                "funding_rate": ticker.funding_rate,
                "funding_interval_hours": ticker.funding_interval_hours,
                "funding_rate_8h": _funding_8h(ticker),
                "max_leverage": contract.max_leverage,
                "tick_size": contract.tick_size,
                "min_notional": contract.min_notional,
            })
        timestamp_skew = (max(timestamps) - min(timestamps)).total_seconds() if len(timestamps) >= 2 else None
        if len(fresh_prices) < 2:
            reasons.append("fewer_than_two_fresh_exchanges")
        if timestamp_skew is not None and timestamp_skew > settings.max_cross_exchange_lag_seconds:
            reasons.append("timestamp_skew_above_limit")
        comparable = not reasons
        median_price = median(fresh_prices) if fresh_prices else None
        max_divergence = None
        if median_price and len(fresh_prices) >= 2:
            divergences = [(price - median_price) / median_price * 100.0 for price in fresh_prices]
            max_divergence = max(divergences, key=abs)
        for row in prices_entries:
            if median_price and row["price"] is not None and not row["stale"]:
                row["price_divergence_pct"] = (row["price"] - median_price) / median_price * 100.0
            else:
                row["price_divergence_pct"] = None
        results.append({
            "underlying": underlying, "comparable": comparable,
            "reasons": sorted(set(reasons)),
            "median_price": median_price,
            "max_divergence_pct": max_divergence,
            "timestamp_skew_seconds": timestamp_skew,
            "prices": prices_entries,
            "notes": [
                "Only linear perpetual contracts are compared; inverse contracts are excluded.",
                "Quote/settlement currencies are preserved per venue and are not assumed identical.",
                "Funding is normalized to 8h only when the funding interval is known.",
                "A non-comparable group is not used in ranking.",
            ],
        })
    return results
