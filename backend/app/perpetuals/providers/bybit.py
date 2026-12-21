"""Bybit USDT linear perpetuals public market-data adapter (no credentials)."""
from __future__ import annotations

from datetime import datetime, timezone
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

BASE = "https://api.bybit.com"
_INTERVAL = {"1m": "1", "5m": "5", "15m": "15", "30m": "30", "1h": "60",
             "4h": "240", "1d": "D"}


def _bybit_status(value: Any) -> ContractStatus:
    text = str(value or "").casefold()
    if text == "trading":
        return ContractStatus.ACTIVE
    if text in {"prelaunch", "settling", "prelaunch"}:
        return ContractStatus.PAUSED
    if text in {"delivering", "delisted", "closed"}:
        return ContractStatus.DELISTED
    return ContractStatus.UNKNOWN


def parse_contracts(rows: list[dict]) -> list[Contract]:
    contracts: list[Contract] = []
    for row in rows if isinstance(rows, list) else []:
        symbol = str(row.get("symbol") or "")
        if not symbol or row.get("contractType") != "LinearPerpetual":
            continue
        if str(row.get("quoteCoin") or "").upper() != "USDT":
            continue
        price_filter = row.get("priceFilter") or {}
        lot_filter = row.get("lotSizeFilter") or {}
        leverage_filter = row.get("leverageFilter") or {}
        tick_size = safe_float(price_filter.get("tickSize"))
        min_qty = safe_float(lot_filter.get("qtyStep") or lot_filter.get("minOrderQty"))
        min_notional = safe_float(lot_filter.get("minNotionalValue"))
        max_leverage = safe_float(leverage_filter.get("maxLeverage"))
        funding_interval = safe_float(row.get("fundingInterval"))
        if funding_interval is not None:
            # Bybit reports fundingInterval in minutes when present.
            funding_interval = funding_interval / 60.0 if funding_interval > 24 else funding_interval
        missing: list[str] = []
        for name, value in (("tick_size", tick_size), ("min_quantity", min_qty),
                            ("min_notional", min_notional), ("max_leverage", max_leverage),
                            ("funding_interval_hours", funding_interval)):
            if value is None:
                missing.append(name)
        contracts.append(Contract(
            contract_id=contract_id_for(PerpExchange.BYBIT, symbol),
            exchange=PerpExchange.BYBIT, native_symbol=symbol,
            underlying=str(row.get("baseCoin") or symbol.removesuffix("USDT")).upper(),
            quote_currency="USDT", settlement_currency=str(row.get("settleCoin") or "USDT").upper(),
            contract_type=ContractType.PERPETUAL, margin_type=MarginType.LINEAR,
            status=_bybit_status(row.get("status")),
            listed_at=ms_to_utc(row.get("launchTime")),
            tick_size=tick_size, min_quantity=min_qty, min_notional=min_notional,
            max_leverage=max_leverage, funding_interval_hours=funding_interval,
            source_timestamp=None, specs={"status_raw": row.get("status")},
            missing_fields=sorted(set(missing)),
        ))
    return contracts


def parse_tickers(rows: list[dict], contracts: dict[str, Contract], fetched_at: datetime) -> list[PerpTicker]:
    tickers: list[PerpTicker] = []
    for row in rows if isinstance(rows, list) else []:
        symbol = str(row.get("symbol") or "")
        contract = contracts.get(symbol)
        if contract is None:
            continue
        missing: list[str] = []
        pct = safe_float(row.get("price24hPcnt"))
        fields = {
            "last_price": safe_float(row.get("lastPrice")),
            "mark_price": safe_float(row.get("markPrice")),
            "index_price": safe_float(row.get("indexPrice")),
            "price_change_24h_percent": pct * 100.0 if pct is not None else None,
            "quote_volume_24h": safe_float(row.get("turnover24h")),
            "base_volume_24h": safe_float(row.get("volume24h")),
            "high_24h": safe_float(row.get("highPrice24h")),
            "low_24h": safe_float(row.get("lowPrice24h")),
            "funding_rate": safe_float(row.get("fundingRate")),
            "open_interest_base": safe_float(row.get("openInterest")),
            "open_interest_quote": safe_float(row.get("openInterestValue")),
        }
        for name, value in fields.items():
            if value is None:
                missing.append(name)
        interval = contract.funding_interval_hours
        if interval is None:
            interval = safe_float(row.get("fundingInterval"))
            if interval is not None and interval > 24:
                interval = interval / 60.0
        if interval is None:
            missing.append("funding_interval_hours")
        source_ts = ms_to_utc(row.get("time"))
        if source_ts is None:
            missing.append("exchange_source_timestamp")
            source_ts = fetched_at
        tickers.append(PerpTicker(
            exchange=PerpExchange.BYBIT, contract_id=contract.contract_id,
            native_symbol=symbol, underlying=contract.underlying,
            funding_interval_hours=interval,
            next_funding_time=ms_to_utc(row.get("nextFundingTime")),
            source_timestamp=source_ts, fetched_at=fetched_at,
            missing_fields=sorted(set(missing)), **fields,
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
            source="bybit_perp", received_at=received_at,
        ))
    candles.sort(key=lambda item: item.open_time)
    return candles


class BybitPerpProvider(PerpProvider):
    exchange = PerpExchange.BYBIT
    capabilities = {
        "contract_discovery": "supported", "contract_metadata": "supported",
        "last_price": "supported", "mark_price": "supported", "index_price": "supported",
        "price_change_24h": "supported", "quote_volume_24h": "supported",
        "candles": "supported", "funding_rate": "supported", "funding_history": "supported",
        "open_interest_current": "supported", "open_interest_history": "supported",
        "order_book": "supported", "liquidations": "websocket_only",
        "taker_buy_sell_imbalance": "unavailable",
    }
    limitations = [
        "Liquidations are published on the public WebSocket, not a REST endpoint; this adapter reports none.",
        "Funding interval is reported only when the exchange includes it; otherwise it is marked missing.",
        "Only linear USDT perpetuals are discovered (the requested Bybit venue).",
    ]

    @classmethod
    def build_gateway(cls, client=None, **kwargs) -> ProviderGateway:
        rate = RateLimit(requests_per_minute=500, min_interval_seconds=0.05, max_retries=2)
        return ProviderGateway("bybit", rate_limit=rate, client=client, **kwargs)

    async def discover_contracts(self) -> list[Contract]:
        rows: list[dict] = []
        cursor: str | None = None
        for _ in range(10):
            params: dict[str, Any] = {"category": "linear", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            payload = await self.gateway.get_json(
                f"{BASE}/v5/market/instruments-info", params=params, ttl_seconds=6 * 3600)
            result = payload.get("result") or {}
            rows.extend(result.get("list") or [])
            cursor = result.get("nextPageCursor")
            if not cursor:
                break
        self._contracts = {item.native_symbol: item for item in parse_contracts(rows)}
        return list(self._contracts.values())

    async def fetch_tickers(self) -> list[PerpTicker]:
        if not hasattr(self, "_contracts"):
            await self.discover_contracts()
        payload = await self.gateway.get_json(
            f"{BASE}/v5/market/tickers", params={"category": "linear"}, ttl_seconds=15)
        rows = (payload.get("result") or {}).get("list") or []
        return parse_tickers(rows, self._contracts, datetime.now(timezone.utc))

    async def fetch_candles(self, native_symbol: str, timeframe: str = "1h", limit: int = 100) -> list[OHLCVCandle]:
        if timeframe not in _INTERVAL:
            raise ValueError(f"unsupported Bybit timeframe: {timeframe}")
        payload = await self.gateway.get_json(
            f"{BASE}/v5/market/kline",
            params={"category": "linear", "symbol": native_symbol, "interval": _INTERVAL[timeframe],
                    "limit": max(1, min(1000, int(limit)))},
            ttl_seconds=60 if timeframe != "1d" else 300,
        )
        rows = (payload.get("result") or {}).get("list") or []
        return parse_candles(rows, native_symbol, timeframe, datetime.now(timezone.utc))

    async def fetch_order_book(self, native_symbol: str, limit: int = 20,
                               band_bps: float = 50.0) -> OrderBookSummary:
        payload = await self.gateway.get_json(
            f"{BASE}/v5/market/orderbook",
            params={"category": "linear", "symbol": native_symbol, "limit": max(5, min(200, int(limit)))},
            ttl_seconds=5,
        )
        result = payload.get("result") or {}
        bids = [(safe_float(row[0]) or 0.0, safe_float(row[1]) or 0.0) for row in result.get("b") or []]
        asks = [(safe_float(row[0]) or 0.0, safe_float(row[1]) or 0.0) for row in result.get("a") or []]
        return summarize_orderbook(
            PerpExchange.BYBIT, contract_id_for(PerpExchange.BYBIT, native_symbol), native_symbol,
            bids, asks, band_bps=band_bps, source_timestamp=ms_to_utc(result.get("ts")),
            fetched_at=datetime.now(timezone.utc),
        )

    async def fetch_funding_history(self, native_symbol: str, limit: int = 100) -> list[dict[str, Any]]:
        payload = await self.gateway.get_json(
            f"{BASE}/v5/market/funding/history",
            params={"category": "linear", "symbol": native_symbol, "limit": max(1, min(200, int(limit)))},
            ttl_seconds=300)
        rows = (payload.get("result") or {}).get("list") or []
        return [{"timestamp": ms_to_utc(row.get("fundingRateTimestamp")),
                 "rate": safe_float(row.get("fundingRate")), "mark_price": None} for row in rows]

    async def fetch_open_interest_history(self, native_symbol: str, days: int = 8) -> list[float] | None:
        payload = await self.gateway.get_json(
            f"{BASE}/v5/market/open-interest",
            params={"category": "linear", "symbol": native_symbol, "intervalTime": "1d",
                    "limit": max(2, min(200, int(days)))},
            ttl_seconds=300)
        rows = (payload.get("result") or {}).get("list") or []
        # Bybit returns newest first; normalize to oldest-first so downstream
        # baseline handling (which drops the most recent overlapping point) is consistent.
        rows = list(reversed(rows))
        values = [safe_float(row.get("openInterest")) for row in rows]
        clean = [value for value in values if value is not None]
        return clean or None

    async def fetch_liquidations(self, native_symbol: str, limit: int = 100) -> dict[str, Any] | None:
        return None

    async def fetch_taker_buy_sell_imbalance(self, native_symbol: str, bars: int = 24) -> float | None:
        return None
