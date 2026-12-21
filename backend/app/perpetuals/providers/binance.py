"""Binance USDⓈ-M Futures public market-data adapter (no credentials)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.models.market import OHLCVCandle

from ..gateway import ProviderGateway, RateLimit
from ..models import (
    Contract, ContractStatus, ContractType, MarginType, OrderBookSummary, PerpExchange,
    PerpTicker, contract_id_for,
)
from .base import (
    TIMEFRAME_DELTAS, PerpProvider, build_candle, ms_to_utc, safe_float,
    summarize_orderbook,
)

BASE = "https://fapi.binance.com"
_INTERVAL = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1h",
             "4h": "4h", "1d": "1d"}


def parse_contracts(payload: dict, funding_intervals: dict[str, float] | None = None) -> list[Contract]:
    funding_intervals = funding_intervals or {}
    contracts: list[Contract] = []
    for row in payload.get("symbols", []) if isinstance(payload, dict) else []:
        if row.get("contractType") != "PERPETUAL":
            continue
        symbol = str(row.get("symbol") or "")
        if not symbol:
            continue
        quote = str(row.get("quoteAsset") or "").upper()
        if quote not in {"USDT", "USDC"}:
            continue
        filters = {item.get("filterType"): item for item in row.get("filters", [])}
        price_filter = filters.get("PRICE_FILTER", {})
        lot_filter = filters.get("LOT_SIZE", {})
        min_notional_filter = filters.get("MIN_NOTIONAL", {})
        raw_status = str(row.get("status") or "UNKNOWN")
        status = (ContractStatus.ACTIVE if raw_status == "TRADING"
                  else ContractStatus.PAUSED if raw_status in {"PENDING_TRADING", "PRE_DELIVERING"}
                  else ContractStatus.DELISTED)
        missing: list[str] = []
        tick_size = safe_float(price_filter.get("tickSize"))
        min_qty = safe_float(lot_filter.get("stepSize") or lot_filter.get("minQty"))
        min_notional = safe_float(min_notional_filter.get("notional") or min_notional_filter.get("minNotional"))
        for name, value in (("tick_size", tick_size), ("min_quantity", min_qty),
                            ("min_notional", min_notional)):
            if value is None:
                missing.append(name)
        interval = safe_float(funding_intervals.get(symbol, 8.0))
        listed_at = ms_to_utc(row.get("onboardDate"))
        source_ts = ms_to_utc(row.get("time"))
        if source_ts is None:
            missing.append("exchange_source_timestamp")
        contracts.append(Contract(
            contract_id=contract_id_for(PerpExchange.BINANCE, symbol),
            exchange=PerpExchange.BINANCE, native_symbol=symbol,
            underlying=str(row.get("baseAsset") or symbol).upper(),
            quote_currency=quote,
            settlement_currency=str(row.get("marginAsset") or quote).upper(),
            contract_type=ContractType.PERPETUAL, margin_type=MarginType.LINEAR,
            status=status, listed_at=listed_at, tick_size=tick_size,
            min_quantity=min_qty, min_notional=min_notional,
            max_leverage=None, funding_interval_hours=interval,
            source_timestamp=source_ts,
            specs={
                "price_precision": row.get("pricePrecision"),
                "quantity_precision": row.get("quantityPrecision"),
                "liquidation_fee": safe_float(row.get("liquidationFee")),
                "funding_interval_source": ("fundingInfo" if symbol in funding_intervals else "default_8h_documented"),
            },
            missing_fields=sorted(set(missing)),
        ))
    return contracts


def parse_tickers(payload: list[dict], premium: list[dict] | dict, contracts: dict[str, Contract],
                  fetched_at: datetime, funding_intervals: dict[str, float]) -> list[PerpTicker]:
    premium_by_symbol: dict[str, dict] = {}
    premium_rows = premium if isinstance(premium, list) else [premium]
    for row in premium_rows:
        if isinstance(row, dict) and row.get("symbol"):
            premium_by_symbol[str(row["symbol"])] = row
    tickers: list[PerpTicker] = []
    for row in payload if isinstance(payload, list) else []:
        symbol = str(row.get("symbol") or "")
        contract = contracts.get(symbol)
        if contract is None:
            continue
        prem = premium_by_symbol.get(symbol, {})
        missing: list[str] = []
        fields = {
            "last_price": safe_float(row.get("lastPrice")),
            "mark_price": safe_float(prem.get("markPrice")),
            "index_price": safe_float(prem.get("indexPrice")),
            "price_change_24h_percent": safe_float(row.get("priceChangePercent")),
            "quote_volume_24h": safe_float(row.get("quoteVolume")),
            "base_volume_24h": safe_float(row.get("volume")),
            "high_24h": safe_float(row.get("highPrice")),
            "low_24h": safe_float(row.get("lowPrice")),
            "funding_rate": safe_float(prem.get("lastFundingRate")),
        }
        for name, value in fields.items():
            if value is None:
                missing.append(name)
        missing.extend(["open_interest_base", "open_interest_quote"])
        next_funding = ms_to_utc(prem.get("nextFundingTime"))
        source_ts = ms_to_utc(row.get("closeTime")) or ms_to_utc(prem.get("time"))
        if source_ts is None:
            missing.append("exchange_source_timestamp")
        tickers.append(PerpTicker(
            exchange=PerpExchange.BINANCE, contract_id=contract.contract_id,
            native_symbol=symbol, underlying=contract.underlying,
            funding_interval_hours=funding_intervals.get(symbol, contract.funding_interval_hours),
            next_funding_time=next_funding, source_timestamp=source_ts,
            fetched_at=fetched_at, missing_fields=sorted(set(missing)), **fields,
        ))
    return tickers


def parse_candles(rows: list, native_symbol: str, timeframe: str, received_at: datetime) -> list[OHLCVCandle]:
    delta = TIMEFRAME_DELTAS[timeframe]
    candles: list[OHLCVCandle] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        opened = ms_to_utc(row[0])
        if opened is None:
            continue
        candles.append(build_candle(
            symbol=native_symbol, timeframe=timeframe, open_time=opened, delta=delta,
            open_=row[1], high=row[2], low=row[3], close=row[4], volume=row[5],
            source="binance_perp", received_at=received_at,
        ))
    candles.sort(key=lambda item: item.open_time)
    return candles


class BinancePerpProvider(PerpProvider):
    exchange = PerpExchange.BINANCE
    capabilities = {
        "contract_discovery": "supported", "contract_metadata": "supported",
        "last_price": "supported", "mark_price": "supported", "index_price": "supported",
        "price_change_24h": "supported", "quote_volume_24h": "supported",
        "candles": "supported", "funding_rate": "supported", "funding_history": "supported",
        "open_interest_current": "supported_per_symbol", "open_interest_history": "supported",
        "order_book": "supported", "liquidations": "unavailable_public_rest",
        "taker_buy_sell_imbalance": "supported_from_klines",
    }
    limitations = [
        "Liquidation orders have no unauthenticated public REST feed in this adapter.",
        "Bulk tickers omit open interest; the scanner enriches a bounded candidate set.",
        "Funding interval defaults to 8h unless the public fundingInfo endpoint lists an adjustment.",
    ]

    @classmethod
    def build_gateway(cls, client=None, **kwargs) -> ProviderGateway:
        rate = RateLimit(requests_per_minute=600, min_interval_seconds=0.05, max_retries=2)
        return ProviderGateway("binance", rate_limit=rate, client=client, **kwargs)

    async def _contracts_map(self, now: datetime) -> dict[str, Contract]:
        info = await self.gateway.get_json(f"{BASE}/fapi/v1/exchangeInfo", ttl_seconds=6 * 3600)
        funding: dict[str, float] = {}
        try:
            funding_rows = await self.gateway.get_json(f"{BASE}/fapi/v1/fundingInfo", ttl_seconds=6 * 3600)
            for row in funding_rows if isinstance(funding_rows, list) else []:
                interval = safe_float(row.get("fundingIntervalHours"))
                if row.get("symbol") and interval:
                    funding[row["symbol"]] = interval
        except Exception:
            # Default 8h remains explicit in specs if fundingInfo is unavailable.
            pass
        contracts = parse_contracts(info, funding)
        self._funding_intervals = funding
        return {item.native_symbol: item for item in contracts}

    async def discover_contracts(self) -> list[Contract]:
        return list((await self._contracts_map(datetime.now(timezone.utc))).values())

    async def fetch_tickers(self) -> list[PerpTicker]:
        now = datetime.now(timezone.utc)
        contracts = await self._contracts_map(now)
        payload = await self.gateway.get_json(f"{BASE}/fapi/v1/ticker/24hr", ttl_seconds=15)
        premium = await self.gateway.get_json(f"{BASE}/fapi/v1/premiumIndex", ttl_seconds=30)
        return parse_tickers(payload if isinstance(payload, list) else [], premium, contracts, now,
                             getattr(self, "_funding_intervals", {}))

    async def fetch_candles(self, native_symbol: str, timeframe: str = "1h", limit: int = 100) -> list[OHLCVCandle]:
        if timeframe not in _INTERVAL:
            raise ValueError(f"unsupported Binance timeframe: {timeframe}")
        rows = await self.gateway.get_json(
            f"{BASE}/fapi/v1/klines",
            params={"symbol": native_symbol, "interval": _INTERVAL[timeframe], "limit": max(1, min(1500, int(limit)))},
            ttl_seconds=60 if timeframe != "1d" else 300,
        )
        return parse_candles(rows, native_symbol, timeframe, datetime.now(timezone.utc))

    async def fetch_order_book(self, native_symbol: str, limit: int = 20,
                               band_bps: float = 50.0) -> OrderBookSummary:
        now = datetime.now(timezone.utc)
        payload = await self.gateway.get_json(
            f"{BASE}/fapi/v1/depth",
            params={"symbol": native_symbol, "limit": max(5, min(100, int(limit)))},
            ttl_seconds=5,
        )
        bids = [(safe_float(row[0]) or 0.0, safe_float(row[1]) or 0.0) for row in payload.get("bids", [])]
        asks = [(safe_float(row[0]) or 0.0, safe_float(row[1]) or 0.0) for row in payload.get("asks", [])]
        return summarize_orderbook(
            PerpExchange.BINANCE, contract_id_for(PerpExchange.BINANCE, native_symbol), native_symbol,
            bids, asks, band_bps=band_bps, source_timestamp=ms_to_utc(payload.get("T") or payload.get("E")),
            fetched_at=now,
        )

    async def fetch_funding_history(self, native_symbol: str, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self.gateway.get_json(
            f"{BASE}/fapi/v1/fundingRate",
            params={"symbol": native_symbol, "limit": max(1, min(1000, int(limit)))}, ttl_seconds=300)
        result = []
        for row in rows if isinstance(rows, list) else []:
            result.append({"timestamp": ms_to_utc(row.get("fundingTime")),
                           "rate": safe_float(row.get("fundingRate")),
                           "mark_price": safe_float(row.get("markPrice"))})
        return result

    async def fetch_funding_rate(self, native_symbol: str) -> dict[str, Any] | None:
        payload = await self.gateway.get_json(
            f"{BASE}/fapi/v1/premiumIndex", params={"symbol": native_symbol}, ttl_seconds=30)
        if not isinstance(payload, dict):
            return None
        return {"rate": safe_float(payload.get("lastFundingRate")),
                "next_funding_time": ms_to_utc(payload.get("nextFundingTime")),
                "timestamp": ms_to_utc(payload.get("time"))}

    async def fetch_open_interest(self, native_symbol: str) -> dict[str, Any] | None:
        payload = await self.gateway.get_json(
            f"{BASE}/fapi/v1/openInterest", params={"symbol": native_symbol}, ttl_seconds=30)
        if not isinstance(payload, dict):
            return None
        return {"open_interest_base": safe_float(payload.get("openInterest")),
                "open_interest_quote": None, "timestamp": ms_to_utc(payload.get("time"))}

    async def fetch_open_interest_history(self, native_symbol: str, days: int = 8) -> list[float] | None:
        rows = await self.gateway.get_json(
            f"{BASE}/futures/data/openInterestHist",
            params={"symbol": native_symbol, "period": "1d", "limit": max(2, min(30, int(days)))},
            ttl_seconds=300)
        values: list[float] = []
        for row in rows if isinstance(rows, list) else []:
            value = safe_float(row.get("sumOpenInterest"))
            if value is not None:
                values.append(value)
        return values or None

    async def fetch_taker_buy_sell_imbalance(self, native_symbol: str, bars: int = 24) -> float | None:
        rows = await self.gateway.get_json(
            f"{BASE}/fapi/v1/klines",
            params={"symbol": native_symbol, "interval": "1h", "limit": max(2, min(100, bars))},
            ttl_seconds=60)
        total_vol = 0.0
        taker_buy = 0.0
        for row in rows if isinstance(rows, list) else []:
            if len(row) < 10:
                continue
            vol = safe_float(row[5])
            buy = safe_float(row[9])
            if vol and buy is not None:
                total_vol += vol
                taker_buy += buy
        if total_vol <= 0:
            return None
        return max(-1.0, min(1.0, (2.0 * taker_buy / total_vol) - 1.0))
