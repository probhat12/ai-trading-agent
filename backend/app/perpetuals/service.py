"""On-demand perpetual market-intelligence service (read-only, no scheduler).

The HTTP gateway caches and coalesces requests with explicit TTLs, so this
service does not start another background collector. Each API read refreshes
from available providers, isolates provider failures, and never combines stale
values with fresh values without timestamps.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Sequence

from app.analysis.structure import detect_structure
from app.indicators.technical import atr as compute_atr

from .explanation import build_movement_explanation
from .models import (
    Contract, ContractFeature, MovementExplanation, OpportunityAssessment, OrderBookSummary,
    PerpExchange, ProviderHealth,
)
from .opportunity import assess_opportunity
from .reversal import classify_exhaustion, compute_intraday_change_percent
from .publishing import signal_create_from_assessment
from app.signals.repository import ActiveSignalConflict
from .providers import (
    BinancePerpProvider, BybitPerpProvider, HyperliquidPerpProvider, OkxPerpProvider,
    PerpProvider,
)
from .scanner import (
    ScannerSettings, cross_exchange_comparisons, dynamic_rankings, feature_summary, make_feature,
    score_features,
)


class PerpetualIntelligenceService:
    def __init__(
        self,
        *,
        settings: ScannerSettings | None = None,
        providers: dict[PerpExchange, PerpProvider] | None = None,
        scan_cache_seconds: float = 15.0,
    ) -> None:
        self.settings = settings or ScannerSettings.from_env()
        self.providers: dict[PerpExchange, PerpProvider] = providers or {
            PerpExchange.BINANCE: BinancePerpProvider(BinancePerpProvider.build_gateway()),
            PerpExchange.BYBIT: BybitPerpProvider(BybitPerpProvider.build_gateway()),
            PerpExchange.OKX: OkxPerpProvider(OkxPerpProvider.build_gateway()),
            PerpExchange.HYPERLIQUID: HyperliquidPerpProvider(HyperliquidPerpProvider.build_gateway()),
        }
        self.scan_cache_seconds = float(scan_cache_seconds)
        self._last_scan_at: datetime | None = None
        self._last_scan: dict[str, Any] | None = None
        self._contracts: dict[str, Contract] = {}
        self._tickers: dict[str, Any] = {}
        self._features: dict[str, ContractFeature] = {}
        self._provider_errors: dict[str, str] = {}

    async def aclose(self) -> None:
        for provider in self.providers.values():
            try:
                await provider.aclose()
            except Exception:
                pass

    def provider_health(self) -> list[ProviderHealth]:
        result: list[ProviderHealth] = []
        for exchange, provider in self.providers.items():
            stats = provider.gateway.stats()
            error = self._provider_errors.get(exchange.value) or stats.get("last_error_type")
            if error and not stats.get("last_success_at"):
                availability = "unavailable"
            elif error:
                availability = "degraded"
            elif stats.get("last_success_at"):
                availability = "available"
            else:
                availability = "not_checked"
            result.append(ProviderHealth(
                exchange=exchange, availability=availability,
                last_attempt_at=stats.get("last_attempt_at"),
                last_success_at=stats.get("last_success_at"),
                last_error_type=self._provider_errors.get(exchange.value) or stats.get("last_error_type"),
                requests=stats.get("requests", 0), cache_hits=stats.get("cache_hits", 0),
                coalesced=stats.get("coalesced", 0), rate_limited=stats.get("rate_limited", 0),
                limitations=list(getattr(provider, "limitations", [])),
                capabilities=dict(getattr(provider, "capabilities", {})),
            ))
        return result

    async def _refresh_sources(self) -> dict[str, str]:
        errors: dict[str, str] = {}
        contracts: dict[str, Contract] = {}
        tickers: dict[str, Any] = {}
        for exchange, provider in self.providers.items():
            try:
                discovered = await provider.discover_contracts()
                current_tickers = await provider.fetch_tickers()
                kept = 0
                for ticker in current_tickers:
                    if ticker.contract_id in {c.contract_id for c in discovered}:
                        tickers[ticker.contract_id] = ticker
                        kept += 1
                for contract in discovered:
                    contracts[contract.contract_id] = contract
                if not discovered:
                    errors[exchange.value] = "EmptyContractDiscovery"
            except Exception as exc:
                errors[exchange.value] = type(exc).__name__
        self._provider_errors = errors
        self._contracts = contracts
        self._tickers = tickers
        return errors

    async def _enrich_one(
        self, contract: Contract, ticker: Any, provider: PerpProvider, now: datetime,
    ) -> ContractFeature:
        warnings: list[str] = []
        orderbook: OrderBookSummary | None = None
        candle_bars: int | None = None
        latest_candle_at: datetime | None = None
        volume_baseline: float | None = None
        oi_baseline: float | None = None
        liquidation_notional: float | None = None
        taker_imbalance: float | None = None
        updated_ticker = ticker

        async def safe(label: str, awaitable):
            try:
                return await awaitable
            except Exception as exc:
                warnings.append(f"{label}_failed:{type(exc).__name__}")
                return None

        taker_method = getattr(provider, "fetch_taker_buy_sell_imbalance", None)
        taker_task = (taker_method(contract.native_symbol) if callable(taker_method)
                      else asyncio.sleep(0, result=None))
        orderbook, candles, volume_baseline, taker_imbalance = await asyncio.gather(
            safe("orderbook", provider.fetch_order_book(
                contract.native_symbol, limit=20, band_bps=self.settings.depth_band_bps)),
            safe("candles", provider.fetch_candles(contract.native_symbol, "1h", limit=100)),
            safe("volume_baseline", provider.fetch_volume_baseline(contract.native_symbol, 7, now)),
            safe("taker_imbalance", taker_task),
        )
        intraday_change_percent: float | None = None
        exhaustion_state: str | None = None
        reversal_evidence: list[str] = []
        if candles:
            closed = sorted((c for c in candles if c.is_closed), key=lambda c: c.open_time)
            candle_bars = len(closed)
            latest_candle_at = closed[-1].close_time if closed else None
            if not closed:
                warnings.append("no_completed_candles")
            if closed:
                intraday_change_percent = compute_intraday_change_percent(closed)
                atr_values = compute_atr(closed, 14) if len(closed) >= 30 else []
                atr_value = atr_values[-1] if atr_values else None
                if atr_value and atr_value > 0:
                    structure = detect_structure(closed, atr_value=float(atr_value))
                    exhaustion = classify_exhaustion(
                        closed, structure,
                        price_change_24h_percent=updated_ticker.price_change_24h_percent,
                        intraday_change_percent=intraday_change_percent,
                        pump_threshold_percent=self.settings.pump_exhaustion_threshold_percent,
                        intraday_threshold_percent=self.settings.intraday_move_threshold_percent,
                    )
                    exhaustion_state = exhaustion["state"]
                    reversal_evidence = list(exhaustion["evidence"])
        # Fill funding / open interest where the bulk ticker omitted them.
        if updated_ticker.funding_rate is None and hasattr(provider, "fetch_funding_rate"):
            funding = await safe("funding_rate", provider.fetch_funding_rate(contract.native_symbol))
            if isinstance(funding, dict):
                patch: dict[str, Any] = {}
                if funding.get("rate") is not None:
                    patch["funding_rate"] = funding["rate"]
                if funding.get("funding_interval_hours") is not None:
                    patch["funding_interval_hours"] = funding["funding_interval_hours"]
                if funding.get("next_funding_time") is not None:
                    patch["next_funding_time"] = funding["next_funding_time"]
                if patch:
                    missing = [field for field in updated_ticker.missing_fields
                               if field not in patch and not (field == "funding_rate" and "funding_rate" in patch)]
                    updated_ticker = updated_ticker.model_copy(update={**patch, "missing_fields": missing})
        if updated_ticker.mark_price is None and hasattr(provider, "fetch_mark_price"):
            mark = await safe("mark_price", provider.fetch_mark_price(contract.native_symbol))
            if isinstance(mark, dict) and mark.get("mark_price") is not None:
                updated_ticker = updated_ticker.model_copy(update={
                    "mark_price": mark["mark_price"],
                    "missing_fields": [field for field in updated_ticker.missing_fields
                                       if field != "mark_price"],
                })
        if updated_ticker.open_interest_base is None and hasattr(provider, "fetch_open_interest"):
            oi = await safe("open_interest", provider.fetch_open_interest(contract.native_symbol))
            if isinstance(oi, dict) and oi.get("open_interest_base") is not None:
                updated_ticker = updated_ticker.model_copy(update={
                    "open_interest_base": oi["open_interest_base"],
                    "open_interest_quote": oi.get("open_interest_quote"),
                    "missing_fields": [field for field in updated_ticker.missing_fields
                                       if field != "open_interest_base"],
                })
        if hasattr(provider, "fetch_open_interest_history"):
            history = await safe("open_interest_history",
                                 provider.fetch_open_interest_history(contract.native_symbol, 8))
            if history and len(history) >= 2:
                # Last value may overlap the current snapshot; average the prior sample.
                baseline_values = history[:-1] if len(history) > 2 else history[:1]
                if baseline_values:
                    oi_baseline = sum(baseline_values) / len(baseline_values)
            elif history is None:
                warnings.append("open_interest_history_unavailable")
        capability = getattr(provider, "capabilities", {}).get("liquidations", "")
        if capability.startswith("supported") and hasattr(provider, "fetch_liquidations"):
            liquidation = await safe("liquidations", provider.fetch_liquidations(contract.native_symbol))
            if isinstance(liquidation, dict) and liquidation.get("notional_usd") is not None:
                liquidation_notional = float(liquidation["notional_usd"])
        return make_feature(
            contract, updated_ticker, now=now, settings=self.settings, orderbook=orderbook,
            candle_history_bars=candle_bars, latest_candle_at=latest_candle_at,
            volume_baseline=volume_baseline, oi_baseline=oi_baseline,
            liquidation_notional=liquidation_notional, taker_imbalance=taker_imbalance,
            enriched=True, intraday_change_percent=intraday_change_percent,
            exhaustion_state=exhaustion_state, reversal_evidence=reversal_evidence,
            extra_warnings=warnings,
        )

    async def eligible_contracts(self) -> list[ContractFeature]:
        """Return all basic-eligible contracts without enrichment.

        Used by the signal scheduler for broad coverage. Enrichment happens
        per contract in the scheduler's assessment step.
        """
        await self._refresh_sources()
        current = datetime.now(timezone.utc)
        basic: list[ContractFeature] = []
        for contract_id, contract in self._contracts.items():
            ticker = self._tickers.get(contract_id)
            if ticker is None:
                continue
            feature = make_feature(
                contract, ticker, now=current, settings=self.settings, enriched=False,
            )
            if feature.eligibility.eligible:
                basic.append(feature)
        return basic

    def provider_for(self, exchange: PerpExchange) -> PerpProvider | None:
        return self.providers.get(exchange)

    def ticker_for(self, contract_id: str) -> PerpTicker | None:
        return self._tickers.get(contract_id)

    async def refresh(self, *, force: bool = False, now: datetime | None = None) -> dict[str, Any]:
        current = now or datetime.now(timezone.utc)
        if (not force and self._last_scan is not None and self._last_scan_at is not None
                and (current - self._last_scan_at).total_seconds() < self.scan_cache_seconds):
            return self._last_scan
        await self._refresh_sources()
        now = current
        basic: dict[str, ContractFeature] = {}
        for contract_id, contract in self._contracts.items():
            ticker = self._tickers.get(contract_id)
            if ticker is None:
                continue
            basic[contract_id] = make_feature(contract, ticker, now=now, settings=self.settings,
                                              enriched=False)
        basic_eligible = [item for item in basic.values() if item.eligibility.eligible]
        by_volume = sorted(basic_eligible, key=lambda item: item.ticker.quote_volume_24h or 0.0,
                           reverse=True)
        movers = sorted(basic_eligible, key=lambda item: abs(item.ticker.price_change_24h_percent or 0.0),
                        reverse=True)
        selected_ids: list[str] = []
        for item in [*by_volume[:self.settings.enrichment_limit], *movers[:5]]:
            if item.contract.contract_id not in selected_ids:
                selected_ids.append(item.contract.contract_id)
        selected_ids = selected_ids[:max(self.settings.enrichment_limit, 1) * 2]
        semaphore = asyncio.Semaphore(5)

        async def enrich(contract_id: str) -> ContractFeature:
            item = basic[contract_id]
            provider = self.providers.get(item.contract.exchange)
            if provider is None:
                return item
            async with semaphore:
                return await self._enrich_one(item.contract, item.ticker, provider, now)

        enriched_results = await asyncio.gather(*(enrich(cid) for cid in selected_ids)) if selected_ids else []
        features = dict(basic)
        for feature in enriched_results:
            features[feature.contract.contract_id] = feature
        self._features = features
        comparisons = cross_exchange_comparisons(self._contracts, self._tickers, now=now,
                                                 settings=self.settings)
        divergence: dict[str, float] = {}
        for group in comparisons:
            if group["comparable"]:
                for row in group["prices"]:
                    if row["contract_id"] and row["price_divergence_pct"] is not None:
                        divergence[row["contract_id"]] = row["price_divergence_pct"]
        final_enriched = [feature for feature in features.values()
                          if feature.enriched and feature.eligibility.eligible]
        scored = score_features(final_enriched, divergence_by_contract=divergence)
        for feature in scored:
            features[feature.contract.contract_id] = feature
        self._features = features
        rankings = dynamic_rankings([f for f in features.values() if f.enriched], limit=10,
                                    settings=self.settings)
        scan = {
            "checked_at": now.isoformat(),
            "settings": {
                "min_quote_volume_usd": self.settings.min_quote_volume_usd,
                "max_spread_bps": self.settings.max_spread_bps,
                "min_depth_usd": self.settings.min_depth_usd,
                "min_candle_history_bars": self.settings.min_candle_history_bars,
                "max_data_age_seconds": self.settings.max_data_age_seconds,
                "max_candle_age_seconds": self.settings.max_candle_age_seconds,
                "max_abs_change_24h_percent": self.settings.max_abs_change_24h_percent,
                "depth_band_bps": self.settings.depth_band_bps,
                "enrichment_limit": self.settings.enrichment_limit,
                "intraday_move_threshold_percent": self.settings.intraday_move_threshold_percent,
                "pump_exhaustion_threshold_percent": self.settings.pump_exhaustion_threshold_percent,
                "funding_extreme_threshold_8h": self.settings.funding_extreme_threshold_8h,
                "crowding_oi_ratio": self.settings.crowding_oi_ratio,
                "note": "Research defaults; all thresholds are configurable via PERP_* environment variables.",
            },
            "providers": [item.model_dump(mode="json") for item in self.provider_health()],
            "counts": {
                "contracts_discovered": len(self._contracts),
                "tickers": len(self._tickers),
                "basic_eligible": len(basic_eligible),
                "enriched": len(enriched_results),
                "final_eligible": len(scored),
                "providers_failed": len(self._provider_errors),
            },
            "provider_errors": dict(self._provider_errors),
            "rankings": rankings,
            "cross_exchange": comparisons,
            "features": [feature_summary(feature) for feature in features.values()],
        }
        self._last_scan = scan
        self._last_scan_at = now
        return scan

    async def contracts(self, *, exchange: str | None = None, underlying: str | None = None,
                        eligible_only: bool = False, limit: int = 200, offset: int = 0) -> dict[str, Any]:
        scan = await self.refresh()
        rows = scan["features"]
        if exchange:
            rows = [row for row in rows if row["exchange"] == exchange]
        if underlying:
            rows = [row for row in rows if row["underlying"] == underlying.upper()]
        if eligible_only:
            rows = [row for row in rows if row["eligible"] and row["enriched"]]
        total = len(rows)
        return {"checked_at": scan["checked_at"], "items": rows[offset:offset + limit],
                "limit": limit, "offset": offset, "total": total}

    async def rankings(self, *, limit: int = 10) -> dict[str, Any]:
        scan = await self.refresh()
        return {"checked_at": scan["checked_at"], "limit": limit,
                "rankings": scan["rankings"], "providers": scan["providers"],
                "counts": scan["counts"], "settings": scan["settings"]}

    async def compare(self, underlying: str | None = None) -> dict[str, Any]:
        scan = await self.refresh()
        groups = scan["cross_exchange"]
        if underlying:
            groups = [group for group in groups if group["underlying"] == underlying.upper()]
        return {"checked_at": scan["checked_at"], "groups": groups,
                "note": "Only comparable groups contribute to cross-exchange divergence ranking."}

    def _find(self, contract_id: str) -> tuple[Contract, Any, ContractFeature | None]:
        contract = self._contracts.get(contract_id)
        ticker = self._tickers.get(contract_id)
        if contract is None or ticker is None:
            raise KeyError(contract_id)
        return contract, ticker, self._features.get(contract_id)

    async def _btc_candles(self, now: datetime) -> list | None:
        for contract in self._contracts.values():
            if contract.underlying.upper() == "BTC":
                provider = self.providers.get(contract.exchange)
                if provider is not None:
                    try:
                        return await provider.fetch_candles(contract.native_symbol, "1h", limit=100)
                    except Exception:
                        return None
        return None

    async def contract_detail(self, contract_id: str, *, include_explanation: bool = True) -> dict[str, Any]:
        scan = await self.refresh()
        try:
            contract, ticker, feature = self._find(contract_id)
        except KeyError:
            raise KeyError(contract_id)
        provider = self.providers.get(contract.exchange)
        if provider is None:
            raise KeyError(contract_id)
        if feature is None or not feature.enriched:
            feature = await self._enrich_one(contract, ticker, provider, datetime.now(timezone.utc))
            self._features[contract_id] = feature
            ticker = feature.ticker
        orderbook = feature.orderbook
        if orderbook is None:
            try:
                orderbook = await provider.fetch_order_book(contract.native_symbol, limit=20,
                                                           band_bps=self.settings.depth_band_bps)
            except Exception:
                orderbook = None
        candles = None
        if provider is not None:
            try:
                candles = await provider.fetch_candles(contract.native_symbol, "1h", limit=100)
            except Exception:
                candles = None
        funding_history: list = []
        if provider is not None:
            try:
                funding_history = await provider.fetch_funding_history(contract.native_symbol, limit=24)
            except Exception:
                funding_history = []
        explanation = None
        if include_explanation:
            btc = await self._btc_candles(datetime.now(timezone.utc))
            explanation = build_movement_explanation(
                contract, ticker, feature=feature, orderbook=orderbook, candles=candles,
                btc_candles=btc, now=datetime.now(timezone.utc),
            )
        return {
            "checked_at": scan["checked_at"],
            "contract": contract.model_dump(mode="json"),
            "ticker": ticker.model_dump(mode="json"),
            "orderbook": orderbook.model_dump(mode="json") if orderbook else None,
            "eligibility": feature.eligibility.model_dump(mode="json"),
            "features": feature_summary(feature),
            "derivatives": {
                "funding_rate": ticker.funding_rate,
                "funding_interval_hours": ticker.funding_interval_hours,
                "funding_rate_8h": feature.funding_rate_8h,
                "next_funding_time": ticker.next_funding_time.isoformat() if ticker.next_funding_time else None,
                "open_interest_base": ticker.open_interest_base,
                "open_interest_quote": ticker.open_interest_quote,
                "oi_change_ratio": feature.oi_change_ratio,
                "volume_expansion_ratio": feature.volume_expansion_ratio,
                "liquidation_notional_24h": feature.liquidation_notional_24h,
                "taker_buy_sell_imbalance": feature.taker_buy_sell_imbalance,
                "funding_history": [
                    {"timestamp": item["timestamp"].isoformat() if item.get("timestamp") else None,
                     "rate": item.get("rate"), "mark_price": item.get("mark_price")}
                    for item in funding_history
                ],
            },
            "explanation": explanation.model_dump(mode="json") if explanation else None,
            "capabilities": dict(getattr(provider, "capabilities", {})),
            "limitations": list(getattr(provider, "limitations", [])),
        }

    async def candidate(
        self, contract_id: str, *, equity: float | None = None, risk_percent: float | None = None,
        btc_candles: Sequence | None = None, verified_events: Sequence[dict[str, Any]] | None = None,
        liquidation_zones: Sequence[dict[str, Any]] | None = None,
    ) -> OpportunityAssessment:
        await self.refresh()
        try:
            contract, ticker, feature = self._find(contract_id)
        except KeyError:
            raise KeyError(contract_id)
        provider = self.providers.get(contract.exchange)
        if feature is None or not feature.enriched:
            feature = await self._enrich_one(contract, ticker, provider, datetime.now(timezone.utc))
            self._features[contract_id] = feature
            ticker = feature.ticker
        orderbook = feature.orderbook
        if orderbook is None and provider is not None:
            try:
                orderbook = await provider.fetch_order_book(contract.native_symbol, limit=20,
                                                           band_bps=self.settings.depth_band_bps)
            except Exception:
                orderbook = None
        if provider is None:
            raise KeyError(contract_id)
        try:
            candles = await provider.fetch_candles(contract.native_symbol, "1h", limit=200)
        except Exception as exc:
            return OpportunityAssessment(
                contract_id=contract_id, exchange=contract.exchange,
                native_symbol=contract.native_symbol, underlying=contract.underlying,
                direction="WAIT", reason="candles_unavailable_for_assessment",
                missing_data_warnings=[type(exc).__name__],
                generated_at=datetime.now(timezone.utc),
            )
        btc = list(btc_candles) if btc_candles is not None else await self._btc_candles(datetime.now(timezone.utc))
        now = datetime.now(timezone.utc)
        explanation = build_movement_explanation(
            contract, ticker, feature=feature, orderbook=orderbook, candles=candles,
            btc_candles=btc, verified_events=verified_events, now=now)
        return assess_opportunity(
            contract, candles, ticker=ticker, orderbook=orderbook, settings=self.settings,
            explanation=explanation, btc_candles=btc, verified_events=verified_events,
            liquidation_zones=liquidation_zones, equity=equity, risk_percent=risk_percent, now=now,
        )

    async def publish_candidate(
        self, contract_id: str, repository, *, equity: float | None = None,
        risk_percent: float | None = None, btc_candles: Sequence | None = None,
        verified_events: Sequence[dict[str, Any]] | None = None,
        liquidation_zones: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Publish one qualified assessment to the signal repository.

        WAIT assessments are not published. The repository's persistent active
        setup guard prevents a second live signal for the same instrument.
        """
        assessment = await self.candidate(
            contract_id, equity=equity, risk_percent=risk_percent, btc_candles=btc_candles,
            verified_events=verified_events, liquidation_zones=liquidation_zones,
        )
        if assessment.direction not in ("LONG", "SHORT"):
            return {"published": False, "direction": assessment.direction,
                    "reason": assessment.reason, "assessment": assessment}
        contract, _, _ = self._find(contract_id)
        used_equity = float(equity if equity is not None else self.settings.account_equity)
        used_risk = float(risk_percent if risk_percent is not None else self.settings.risk_percent)
        try:
            request = signal_create_from_assessment(
                assessment, contract, account_equity=used_equity, risk_percent=used_risk)
        except ValueError as exc:
            return {"published": False, "direction": assessment.direction,
                    "reason": str(exc), "assessment": assessment}
        dedupe_key = f"perp:{contract.contract_id}:{assessment.generated_at.isoformat()}"
        try:
            record = repository.create_signal(request, dedupe_key=dedupe_key, require_no_active=True)
        except ActiveSignalConflict as exc:
            return {"published": False, "direction": assessment.direction,
                    "reason": str(exc), "existing_signal_id": exc.existing_signal_id,
                    "assessment": assessment}
        return {"published": True, "signal": record, "assessment": assessment}


_PERP_PROVIDER_CACHE: dict = {}


def perp_exchange_for_source(source: str):
    from .models import PerpExchange

    for exchange in PerpExchange:
        if source == f"{exchange.value}_perp":
            return exchange
    return None


def perp_provider_for_exchange(exchange):
    from .models import PerpExchange
    from .providers import (
        BinancePerpProvider,
        BybitPerpProvider,
        HyperliquidPerpProvider,
        OkxPerpProvider,
    )

    if exchange in _PERP_PROVIDER_CACHE:
        return _PERP_PROVIDER_CACHE[exchange]
    if exchange == PerpExchange.BINANCE:
        provider = BinancePerpProvider(BinancePerpProvider.build_gateway())
    elif exchange == PerpExchange.BYBIT:
        provider = BybitPerpProvider(BybitPerpProvider.build_gateway())
    elif exchange == PerpExchange.OKX:
        provider = OkxPerpProvider(OkxPerpProvider.build_gateway())
    elif exchange == PerpExchange.HYPERLIQUID:
        provider = HyperliquidPerpProvider(HyperliquidPerpProvider.build_gateway())
    else:
        return None
    _PERP_PROVIDER_CACHE[exchange] = provider
    return provider


def perp_provider_for_source(source: str):
    exchange = perp_exchange_for_source(source)
    if exchange is None:
        return None
    return perp_provider_for_exchange(exchange)


def perp_sources() -> set[str]:
    from .models import PerpExchange

    return {f"{exchange.value}_perp" for exchange in PerpExchange}
