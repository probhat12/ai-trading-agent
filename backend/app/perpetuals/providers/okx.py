"""OKX USDT perpetual swaps public market-data adapter (no credentials)."""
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

BASE = "https://www.okx.com"
_BAR = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1H", "4h": "4H", "1d": "1D"}


def _okx_status(value: Any) -> ContractStatus:
    text = str(value or "").casefold()
    if text == "live":
        return ContractStatus.ACTIVE
    if text in {"preopen", "suspend"}:
        return ContractStatus.PAUSED
    if text in {"delisted", "delivered", "expired"}:
        return ContractStatus.DELISTED
    return ContractStatus.UNKNOWN


def parse_contracts(rows: list[dict]) -> list[Contract]:
    contracts: list[Contract] = []
    for row in rows if isinstance(rows, list) else []:
        inst_id = str(row.get("instId") or "")
        if not inst_id or not inst_id.endswith("-SWAP"):
            continue
        if str(row.get("settleCcy") or "").upper() != "USDT":
            continue
        parts = inst_id.split("-")
        underlying = str(row.get("ctValCcy") or (parts[0] if parts else inst_id)).upper()
        quote = str(parts[1] if len(parts) > 1 else "USDT").upper()
        raw_ct_type = str(row.get("ctType") or "linear").casefold()
        margin = MarginType.INVERSE if raw_ct_type == "inverse" else MarginType.LINEAR
        tick_size = safe_float(row.get("tickSz"))
        min_qty = safe_float(row.get("minSz"))
        min_notional = None
        max_leverage = safe_float(row.get("lever"))
        missing: list[str] = []
        for name, value in (("tick_size", tick_size), ("min_quantity", min_qty),
                            ("min_notional", min_notional), ("max_leverage", max_leverage),
                            ("funding_interval_hours", None)):
            if value is None:
                missing.append(name)
        contracts.append(Contract(
            contract_id=contract_id_for(PerpExchange.OKX, inst_id),
            exchange=PerpExchange.OKX, native_symbol=inst_id, underlying=underlying,
            quote_currency=quote,
            settlement_currency=str(row.get("settleCcy") or quote).upper(),
            contract_type=ContractType.PERPETUAL, margin_type=margin,
            status=_okx_status(row.get("state")), listed_at=ms_to_utc(row.get("listTime")),
            tick_size=tick_size, min_quantity=min_qty, min_notional=min_notional,
            max_leverage=max_leverage, funding_interval_hours=None, source_timestamp=None,
            specs={
                "ct_val": safe_float(row.get("ctVal")),
                "ct_val_ccy": row.get("ctValCcy"),
                "ct_mult": safe_float(row.get("ctMult")) or 1.0,
                "lot_size": safe_float(row.get("lotSz")),
                "state_raw": row.get("state"),
            },
            missing_fields=sorted(set(missing)),
        ))
    return contracts


def parse_tickers(rows: list[dict], contracts: dict[str, Contract], fetched_at: datetime) -> list[PerpTicker]:
    tickers: list[PerpTicker] = []
    for row in rows if isinstance(rows, list) else []:
        symbol = str(row.get("instId") or "")
        contract = contracts.get(symbol)
        if contract is None:
            continue
        last = safe_float(row.get("last"))
        open24 = safe_float(row.get("open24h"))
        base_vol = safe_float(row.get("volCcy24h"))
        quote_vol = base_vol * last if base_vol is not None and last is not None else None
        change = ((last - open24) / open24 * 100.0) if last is not None and open24 else None
        fields = {
            "last_price": last, "mark_price": None, "index_price": None,
            "price_change_24h_percent": change, "quote_volume_24h": quote_vol,
            "base_volume_24h": base_vol, "high_24h": safe_float(row.get("high24h")),
            "low_24h": safe_float(row.get("low24h")), "funding_rate": None,
            "open_interest_base": None, "open_interest_quote": None,
        }
        missing = [name for name, value in fields.items() if value is None]
        missing.extend(["funding_interval_hours"])
        source_ts = ms_to_utc(row.get("ts"))
        if source_ts is None:
            missing.append("exchange_source_timestamp")
            source_ts = fetched_at
        tickers.append(PerpTicker(
            exchange=PerpExchange.OKX, contract_id=contract.contract_id,
            native_symbol=symbol, underlying=contract.underlying,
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
        closed = bool(row[8] == "1") if len(row) > 8 else None
        candles.append(build_candle(
            symbol=native_symbol, timeframe=timeframe, open_time=opened, delta=delta,
            open_=row[1], high=row[2], low=row[3], close=row[4], volume=row[5],
            source="okx_perp", received_at=received_at, is_closed=closed,
        ))
    candles.sort(key=lambda item: item.open_time)
    return candles


class OkxPerpProvider(PerpProvider):
    exchange = PerpExchange.OKX
    capabilities = {
        "contract_discovery": "supported", "contract_metadata": "supported",
        "last_price": "supported", "mark_price": "supported_per_symbol",
        "index_price": "unavailable_in_used_endpoints", "price_change_24h": "supported",
        "quote_volume_24h": "derived_from_base_volume",
        "candles": "supported", "funding_rate": "supported_per_symbol",
        "funding_history": "supported", "open_interest_current": "supported_per_symbol",
        "open_interest_history": "unavailable", "order_book": "supported",
        "liquidations": "supported_recent_public", "taker_buy_sell_imbalance": "unavailable",
    }
    limitations = [
        "Bulk tickers omit funding, open interest and mark price; enrichment fetches funding, open interest and mark price per candidate.",
        "Index price is not read from the used public endpoints and is reported missing.",
        "Open-interest history is not exposed by the used public REST endpoints, so OI expansion is marked unavailable.",
        "Funding interval is not included in instruments-info; it is taken from the funding-rate response when present.",
        "Quote volume is derived as base volume x last price (approximation marked in specs).",
    ]

    @classmethod
    def build_gateway(cls, client=None, **kwargs) -> ProviderGateway:
        rate = RateLimit(requests_per_minute=500, min_interval_seconds=0.06, max_retries=2)
        return ProviderGateway("okx", rate_limit=rate, client=client, **kwargs)

    async def discover_contracts(self) -> list[Contract]:
        payload = await self.gateway.get_json(
            f"{BASE}/api/v5/public/instruments", params={"instType": "SWAP"}, ttl_seconds=6 * 3600)
        rows = payload.get("data") if isinstance(payload, dict) else []
        self._contracts = {item.native_symbol: item for item in parse_contracts(rows or [])}
        return list(self._contracts.values())

    async def fetch_tickers(self) -> list[PerpTicker]:
        if not hasattr(self, "_contracts"):
            await self.discover_contracts()
        payload = await self.gateway.get_json(
            f"{BASE}/api/v5/market/tickers", params={"instType": "SWAP"}, ttl_seconds=15)
        rows = payload.get("data") if isinstance(payload, dict) else []
        return parse_tickers(rows or [], self._contracts, datetime.now(timezone.utc))

    async def fetch_candles(self, native_symbol: str, timeframe: str = "1h", limit: int = 100) -> list[OHLCVCandle]:
        if timeframe not in _BAR:
            raise ValueError(f"unsupported OKX timeframe: {timeframe}")
        payload = await self.gateway.get_json(
            f"{BASE}/api/v5/market/candles",
            params={"instId": native_symbol, "bar": _BAR[timeframe],
                    "limit": max(1, min(300, int(limit)))},
            ttl_seconds=60 if timeframe != "1d" else 300,
        )
        rows = payload.get("data") if isinstance(payload, dict) else []
        return parse_candles(rows or [], native_symbol, timeframe, datetime.now(timezone.utc))

    async def fetch_order_book(self, native_symbol: str, limit: int = 20,
                               band_bps: float = 50.0) -> OrderBookSummary:
        payload = await self.gateway.get_json(
            f"{BASE}/api/v5/market/books",
            params={"instId": native_symbol, "sz": max(5, min(400, int(limit)))}, ttl_seconds=5)
        data = (payload.get("data") or [{}])[0] if isinstance(payload, dict) else {}
        bids = [(safe_float(row[0]) or 0.0, safe_float(row[1]) or 0.0) for row in data.get("bids") or []]
        asks = [(safe_float(row[0]) or 0.0, safe_float(row[1]) or 0.0) for row in data.get("asks") or []]
        return summarize_orderbook(
            PerpExchange.OKX, contract_id_for(PerpExchange.OKX, native_symbol), native_symbol,
            bids, asks, band_bps=band_bps, source_timestamp=ms_to_utc(data.get("ts")),
            fetched_at=datetime.now(timezone.utc),
        )

    async def fetch_funding_history(self, native_symbol: str, limit: int = 100) -> list[dict[str, Any]]:
        payload = await self.gateway.get_json(
            f"{BASE}/api/v5/public/funding-rate-history",
            params={"instId": native_symbol, "limit": max(1, min(100, int(limit)))}, ttl_seconds=300)
        rows = payload.get("data") if isinstance(payload, dict) else []
        return [{"timestamp": ms_to_utc(row.get("fundingTime")),
                 "rate": safe_float(row.get("fundingRate")), "mark_price": None}
                for row in rows or []]

    async def fetch_funding_rate(self, native_symbol: str) -> dict[str, Any] | None:
        payload = await self.gateway.get_json(
            f"{BASE}/api/v5/public/funding-rate", params={"instId": native_symbol}, ttl_seconds=30)
        rows = payload.get("data") if isinstance(payload, dict) else []
        if not rows:
            return None
        row = rows[0]
        interval = safe_float(row.get("fundingIntervalHours"))
        if interval is None:
            # OKX does not publish the interval directly; derive it from the
            # funding timestamps when both are present.
            funding_time = safe_float(row.get("fundingTime"))
            prev_time = safe_float(row.get("prevFundingTime"))
            if funding_time and prev_time and funding_time > prev_time:
                derived = (funding_time - prev_time) / 3_600_000.0
                if derived > 0:
                    interval = derived
            if interval is None:
                next_time = safe_float(row.get("nextFundingTime"))
                if funding_time and next_time and next_time > funding_time:
                    derived = (next_time - funding_time) / 3_600_000.0
                    if derived > 0:
                        interval = derived
        return {"rate": safe_float(row.get("fundingRate")),
                "funding_interval_hours": interval,
                "next_funding_time": ms_to_utc(row.get("nextFundingTime")),
                "timestamp": ms_to_utc(row.get("fundingTime"))}

    async def fetch_mark_price(self, native_symbol: str) -> dict[str, Any] | None:
        payload = await self.gateway.get_json(
            f"{BASE}/api/v5/public/mark-price",
            params={"instType": "SWAP", "instId": native_symbol}, ttl_seconds=15)
        rows = payload.get("data") if isinstance(payload, dict) else []
        if not rows:
            return None
        row = rows[0]
        return {"mark_price": safe_float(row.get("markPx")),
                "timestamp": ms_to_utc(row.get("ts"))}

    async def fetch_open_interest(self, native_symbol: str) -> dict[str, Any] | None:
        payload = await self.gateway.get_json(
            f"{BASE}/api/v5/public/open-interest",
            params={"instType": "SWAP", "instId": native_symbol}, ttl_seconds=30)
        rows = payload.get("data") if isinstance(payload, dict) else []
        if not rows:
            return None
        row = rows[0]
        base = safe_float(row.get("oiCcy")) or safe_float(row.get("oi"))
        return {"open_interest_base": base, "open_interest_quote": None,
                "timestamp": ms_to_utc(row.get("ts"))}

    async def fetch_liquidations(self, native_symbol: str, limit: int = 100) -> dict[str, Any] | None:
        if not hasattr(self, "_contracts"):
            await self.discover_contracts()
        contract = getattr(self, "_contracts", {}).get(native_symbol)
        # OKX requires the underlying index ("BTC-USDT") rather than the swap instId.
        uly = native_symbol[:-5] if native_symbol.endswith("-SWAP") else native_symbol
        payload = await self.gateway.get_json(
            f"{BASE}/api/v5/public/liquidation-orders",
            params={"instType": "SWAP", "uly": uly, "state": "filled",
                    "limit": max(1, min(100, int(limit)))}, ttl_seconds=30)
        rows = payload.get("data") if isinstance(payload, dict) else []
        notional = 0.0
        count = 0
        ct_val = (contract.specs.get("ct_val") if contract else None) or 1.0
        ct_mult = (contract.specs.get("ct_mult") if contract else None) or 1.0
        for item in rows or []:
            for detail in item.get("details") or []:
                size = safe_float(detail.get("sz"))
                price = safe_float(detail.get("bkPx"))
                if size is None or price is None:
                    continue
                notional += size * ct_val * ct_mult * price
                count += 1
        return {"notional_usd": notional, "count": count, "window": "recent_reported_liquidations"}
