"""Hyperliquid perpetuals public info-endpoint adapter (no credentials)."""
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

BASE = "https://api.hyperliquid.xyz/info"
_INTERVAL = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1h",
             "4h": "4h", "1d": "1d"}


def parse_universe(payload: Any) -> tuple[list[Contract], list[dict]]:
    if not isinstance(payload, list) or len(payload) < 2:
        return [], []
    meta, ctxs = payload[0], payload[1]
    universe = meta.get("universe", []) if isinstance(meta, dict) else []
    contexts = ctxs if isinstance(ctxs, list) else []
    contracts: list[Contract] = []
    for index, row in enumerate(universe):
        if not isinstance(row, dict) or not row.get("name"):
            continue
        name = str(row["name"])
        sz_decimals = row.get("szDecimals")
        min_qty = None
        if isinstance(sz_decimals, int) and 0 <= sz_decimals <= 12:
            min_qty = 10.0 ** (-sz_decimals)
        delisted = bool(row.get("isDelisted", False))
        missing = ["tick_size", "exchange_source_timestamp"]
        contracts.append(Contract(
            contract_id=contract_id_for(PerpExchange.HYPERLIQUID, name),
            exchange=PerpExchange.HYPERLIQUID, native_symbol=name, underlying=name.upper(),
            quote_currency="USDC", settlement_currency="USDC",
            contract_type=ContractType.PERPETUAL, margin_type=MarginType.LINEAR,
            status=ContractStatus.DELISTED if delisted else ContractStatus.ACTIVE,
            max_leverage=safe_float(row.get("maxLeverage")),
            min_quantity=min_qty, funding_interval_hours=1.0,
            source_timestamp=None,
            specs={"sz_decimals": sz_decimals, "only_isolated": bool(row.get("onlyIsolated", False)),
                   "funding_interval_source": "hyperliquid_hourly"},
            missing_fields=sorted(set(missing)),
        ))
    return contracts, contexts


def parse_tickers(contracts: list[Contract], contexts: list[dict], fetched_at: datetime) -> list[PerpTicker]:
    tickers: list[PerpTicker] = []
    for index, contract in enumerate(contracts):
        ctx = contexts[index] if index < len(contexts) and isinstance(contexts[index], dict) else {}
        mark = safe_float(ctx.get("markPx"))
        mid = safe_float(ctx.get("midPx"))
        oracle = safe_float(ctx.get("oraclePx"))
        prev = safe_float(ctx.get("prevDayPx"))
        last = mid or mark or oracle
        change = ((mark - prev) / prev * 100.0) if mark is not None and prev else None
        fields = {
            "last_price": last, "mark_price": mark, "index_price": oracle,
            "price_change_24h_percent": change,
            "quote_volume_24h": safe_float(ctx.get("dayNtlVlm")),
            "base_volume_24h": safe_float(ctx.get("dayBaseVlm")),
            "high_24h": None, "low_24h": None,
            "funding_rate": safe_float(ctx.get("funding")),
            "open_interest_base": safe_float(ctx.get("openInterest")),
            "open_interest_quote": None,
        }
        missing = [name for name, value in fields.items() if value is None]
        missing.append("exchange_source_timestamp")
        tickers.append(PerpTicker(
            exchange=PerpExchange.HYPERLIQUID, contract_id=contract.contract_id,
            native_symbol=contract.native_symbol, underlying=contract.underlying,
            funding_interval_hours=1.0, source_timestamp=None, fetched_at=fetched_at,
            missing_fields=sorted(set(missing)), **fields,
        ))
    return tickers


def parse_candles(rows: Any, native_symbol: str, timeframe: str, received_at: datetime) -> list[OHLCVCandle]:
    delta = TIMEFRAME_DELTAS[timeframe]
    candles: list[OHLCVCandle] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("t") is None:
            continue
        opened = ms_to_utc(row.get("t"))
        if opened is None:
            continue
        candles.append(build_candle(
            symbol=native_symbol, timeframe=timeframe, open_time=opened, delta=delta,
            open_=row.get("o"), high=row.get("h"), low=row.get("l"), close=row.get("c"),
            volume=row.get("v"), source="hyperliquid_perp", received_at=received_at,
        ))
    candles.sort(key=lambda item: item.open_time)
    return candles


class HyperliquidPerpProvider(PerpProvider):
    exchange = PerpExchange.HYPERLIQUID
    capabilities = {
        "contract_discovery": "supported", "contract_metadata": "partial",
        "last_price": "supported_from_mid_or_mark", "mark_price": "supported",
        "index_price": "supported_from_oracle", "price_change_24h": "supported",
        "quote_volume_24h": "supported", "candles": "supported",
        "funding_rate": "supported_hourly", "funding_history": "supported",
        "open_interest_current": "supported", "open_interest_history": "unavailable",
        "order_book": "supported", "liquidations": "websocket_only",
        "taker_buy_sell_imbalance": "unavailable",
    }
    limitations = [
        "All contracts are USDC-margined; quote_currency is USDC and native symbols are coin names.",
        "Info responses carry no exchange timestamp; freshness uses received time and marks it missing.",
        "No 24h high/low, tick size, open-interest history or liquidation REST feed is provided.",
        "Funding is paid hourly and stored as an hourly rate.",
    ]

    @classmethod
    def build_gateway(cls, client=None, **kwargs) -> ProviderGateway:
        rate = RateLimit(requests_per_minute=500, min_interval_seconds=0.05, max_retries=2)
        return ProviderGateway("hyperliquid", rate_limit=rate, client=client, **kwargs)

    async def _meta_and_ctxs(self, ttl_seconds: float, cache_key: str) -> Any:
        return await self.gateway.post_json(
            BASE, body={"type": "metaAndAssetCtxs"}, ttl_seconds=ttl_seconds, cache_key=cache_key)

    async def discover_contracts(self) -> list[Contract]:
        payload = await self._meta_and_ctxs(6 * 3600, "hl:meta")
        contracts, _ = parse_universe(payload)
        self._contracts = contracts
        return contracts

    async def fetch_tickers(self) -> list[PerpTicker]:
        payload = await self._meta_and_ctxs(15, "hl:metaAndAssetCtxs")
        contracts, contexts = parse_universe(payload)
        self._contracts = contracts
        return parse_tickers(contracts, contexts, datetime.now(timezone.utc))

    async def fetch_candles(self, native_symbol: str, timeframe: str = "1h", limit: int = 100) -> list[OHLCVCandle]:
        if timeframe not in _INTERVAL:
            raise ValueError(f"unsupported Hyperliquid timeframe: {timeframe}")
        now = datetime.now(timezone.utc)
        delta = TIMEFRAME_DELTAS[timeframe]
        start = int((now - delta * max(1, int(limit))).timestamp() * 1000)
        payload = await self.gateway.post_json(
            BASE,
            body={"type": "candleSnapshot", "req": {
                "coin": native_symbol, "interval": _INTERVAL[timeframe],
                "startTime": start, "endTime": int(now.timestamp() * 1000)}},
            ttl_seconds=60 if timeframe != "1d" else 300,
        )
        return parse_candles(payload, native_symbol, timeframe, now)

    async def fetch_order_book(self, native_symbol: str, limit: int = 20,
                               band_bps: float = 50.0) -> OrderBookSummary:
        payload = await self.gateway.post_json(
            BASE, body={"type": "l2Book", "coin": native_symbol}, ttl_seconds=5)
        levels = payload.get("levels") if isinstance(payload, dict) else None
        bid_rows = levels[0] if isinstance(levels, list) and len(levels) > 0 else []
        ask_rows = levels[1] if isinstance(levels, list) and len(levels) > 1 else []
        bids = [(safe_float(row.get("px")) or 0.0, safe_float(row.get("sz")) or 0.0)
                for row in bid_rows[:max(5, int(limit))] if isinstance(row, dict)]
        asks = [(safe_float(row.get("px")) or 0.0, safe_float(row.get("sz")) or 0.0)
                for row in ask_rows[:max(5, int(limit))] if isinstance(row, dict)]
        return summarize_orderbook(
            PerpExchange.HYPERLIQUID, contract_id_for(PerpExchange.HYPERLIQUID, native_symbol),
            native_symbol, bids, asks, band_bps=band_bps,
            source_timestamp=ms_to_utc(payload.get("time")) if isinstance(payload, dict) else None,
            fetched_at=datetime.now(timezone.utc),
        )

    async def fetch_funding_history(self, native_symbol: str, limit: int = 100) -> list[dict[str, Any]]:
        now = datetime.now(timezone.utc)
        start_ms = int((now.timestamp() - max(1, min(500, int(limit))) * 3600) * 1000)
        payload = await self.gateway.post_json(
            BASE, body={"type": "fundingHistory", "coin": native_symbol, "startTime": start_ms},
            ttl_seconds=300)
        rows = payload if isinstance(payload, list) else []
        result = [{"timestamp": ms_to_utc(row.get("time")), "rate": safe_float(row.get("fundingRate")),
                   "mark_price": None} for row in rows if isinstance(row, dict)]
        return result[-int(limit):]

    async def fetch_open_interest(self, native_symbol: str) -> dict[str, Any] | None:
        payload = await self._meta_and_ctxs(30, "hl:metaAndAssetCtxs:oi")
        contracts, contexts = parse_universe(payload)
        for index, contract in enumerate(contracts):
            if contract.native_symbol == native_symbol and index < len(contexts):
                ctx = contexts[index] if isinstance(contexts[index], dict) else {}
                return {"open_interest_base": safe_float(ctx.get("openInterest")),
                        "open_interest_quote": None, "timestamp": None}
        return None

    async def fetch_liquidations(self, native_symbol: str, limit: int = 100) -> dict[str, Any] | None:
        return None

    async def fetch_taker_buy_sell_imbalance(self, native_symbol: str, bars: int = 24) -> float | None:
        return None
