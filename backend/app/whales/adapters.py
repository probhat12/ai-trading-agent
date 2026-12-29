"""Public, read-only adapters for Hyperliquid and Lighter perpetual data."""
from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import datetime, timezone
from typing import Any

import httpx
import websockets

from app.data.http import retry_after_seconds
from .models import (TrackedWallet, WhaleEvent, WhaleEventKind, WhaleExchange,
                     WhalePosition, WhaleQuality, WhaleSettings)

HL_INFO = "https://api.hyperliquid.xyz/info"
HL_WS = "wss://api.hyperliquid.xyz/ws"
LIGHTER = "https://mainnet.zklighter.elliot.ai/api/v1"


def _number(value: Any) -> float | None:
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _time(value: Any) -> datetime | None:
    number = _number(value)
    if number is None:
        return None
    if number > 10_000_000_000:
        number /= 1000
    try:
        return datetime.fromtimestamp(number, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


async def _request_json(client: httpx.AsyncClient, method: str, url: str, *,
                        params: dict[str, Any] | None = None,
                        json_body: dict[str, Any] | None = None) -> dict[str, Any] | list[Any]:
    last: Exception | None = None
    for attempt in range(3):
        try:
            response = await client.request(method, url, params=params, json=json_body)
            if response.status_code in (418, 429):
                if attempt == 2:
                    raise RuntimeError(f"RateLimited{response.status_code}")
                delay = retry_after_seconds(response.headers.get("Retry-After"), .5 * (2 ** attempt))
                await asyncio.sleep(min(8, delay))
                continue
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, (dict, list)):
                raise ValueError("exchange returned non-object JSON")
            return payload
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            last = exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code >= 500 and attempt < 2:
                last = exc
            else:
                raise RuntimeError(f"HTTP{exc.response.status_code}") from exc
        except ValueError as exc:
            raise RuntimeError("InvalidExchangeResponse") from exc
        if attempt < 2:
            await asyncio.sleep(.4 * (2 ** attempt))
    raise RuntimeError("ExchangeRequestFailed") from last


def _event(*, event_id: str, exchange: WhaleExchange, event_kind: WhaleEventKind,
           wallet: str | None, instrument: str, direction: str | None,
           size: float | None, price: float | None, notional: float | None,
           occurred_at: datetime, observed_at: datetime, source: str,
           reference: str | None, quality: WhaleQuality,
           threshold: float, details: dict[str, str | int | float | bool | None] | None = None) -> WhaleEvent:
    alert = notional is not None and notional >= threshold
    return WhaleEvent(event_id=event_id, exchange=exchange, event_kind=event_kind,
        wallet=wallet, instrument=instrument, direction=direction,
        executed_size=size, price=price, notional_usd=notional,
        occurred_at=occurred_at, observed_at=observed_at, source=source,
        source_reference=reference, quality=quality, alert=alert,
        alert_reason=f"Executed notional is at least ${threshold:,.0f}" if alert else None,
        details=details or {})


def normalize_hyperliquid_trade(raw: dict[str, Any], *, observed_at: datetime,
                                threshold: float) -> list[WhaleEvent]:
    """Normalize one documented WsTrade into a single aggressor-side observation.

    Public messages carry both accounts. Storing both doubled row volume and kept a
    passive counterparty address we do not need, so only the taker (aggressor) is
    persisted and the other side is discarded.
    """
    coin = raw.get("coin")
    users = raw.get("users")
    price, size, occurred = _number(raw.get("px")), _number(raw.get("sz")), _time(raw.get("time"))
    if not isinstance(coin, str) or not isinstance(users, list) or len(users) != 2 or not all(isinstance(v, str) for v in users):
        return []
    if price is None or price <= 0 or size is None or size <= 0 or occurred is None:
        return []
    tid = raw.get("tid")
    block = raw.get("hash")
    if tid is None or not isinstance(block, str):
        return []
    notional = price * size
    buyer, seller = users[0].lower(), users[1].lower()
    direction = "buy" if str(raw.get("side") or "").upper() == "B" else "sell" if str(raw.get("side") or "").upper() == "A" else "buy"
    candidates = (buyer, seller) if direction == "buy" else (seller, buyer)
    account = next((candidate for candidate in candidates if candidate.startswith("0x")), None)
    if account is None:
        return []
    return [_event(event_id=f"hyperliquid:trade:{block}:{coin}:{tid}:{account}",
        exchange=WhaleExchange.HYPERLIQUID,event_kind=WhaleEventKind.TRADE,
        wallet=account,instrument=coin,direction=direction,size=size,price=price,
        notional=notional,occurred_at=occurred,observed_at=observed_at,
        source="Hyperliquid public trades WebSocket",reference=block,
        quality=WhaleQuality.EXCHANGE_REPORTED,threshold=threshold,
        details={"trade_id":str(tid),"taker_side":str(raw.get("side") or "unknown"),
                 "counterparty_stored": False})]


def normalize_lighter_trade(raw: dict[str, Any], *, observed_at: datetime,
                            threshold: float) -> list[WhaleEvent]:
    """Normalize one public Lighter trade to its bid (buyer) side only.

    The public payload has no aggressor flag, so the buyer is stored as the single
    canonical observation and the ask account is not persisted. Size and notional
    describe the whole execution; the direction is a trade side, not a position.
    """
    size, price = _number(raw.get("size")), _number(raw.get("price"))
    occurred = _time(raw.get("timestamp"))
    trade_id = raw.get("trade_id_str", raw.get("trade_id"))
    symbol = raw.get("market_symbol", raw.get("symbol"))
    ask_id, bid_id = raw.get("ask_account_id"), raw.get("bid_account_id")
    if size is None or size <= 0 or price is None or price <= 0 or occurred is None:
        return []
    if trade_id is None or not isinstance(symbol, str) or ask_id is None or bid_id is None:
        return []
    notional = _number(raw.get("usd_amount")) or size * price
    account = str(bid_id)
    return [_event(event_id=f"lighter:trade:{trade_id}:{account}",
        exchange=WhaleExchange.LIGHTER,event_kind=WhaleEventKind.TRADE,
        wallet=account,instrument=symbol,direction="buy",size=size,price=price,
        notional=notional,occurred_at=occurred,observed_at=observed_at,
        source="Lighter public trades API",reference=str(trade_id),
        quality=WhaleQuality.EXCHANGE_REPORTED,threshold=threshold,
        details={"trade_id":str(trade_id),"market_id":_number(raw.get("market_id")),
                 "block_height":_number(raw.get("block_height")),
                 "stored_side":"bid","counterparty_stored": False})]


class HyperliquidAdapter:
    def __init__(self, *, client: httpx.AsyncClient | None = None):
        self.client = client or httpx.AsyncClient(timeout=10)
        self.owns_client = client is None

    async def _info(self, body: dict[str, Any]):
        return await _request_json(self.client,"POST",HL_INFO,json_body=body)

    async def stream_public_trades(self, *, settings: WhaleSettings, stop_event: asyncio.Event,
                                   queue: asyncio.Queue, set_status):
        """Maintain a continuous public-trades subscription with bounded reconnect backoff."""
        delay = 1.0
        while not stop_event.is_set():
            try:
                meta = await self._info({"type": "meta"})
                universe = {row.get("name") for row in meta.get("universe", []) if isinstance(row, dict)} if isinstance(meta, dict) else set()
                coins = [coin for coin in settings.hyperliquid_coins if coin in universe]
                if not coins:
                    set_status("unavailable", "NoConfiguredCoinsAvailable")
                    await asyncio.wait_for(stop_event.wait(), timeout=30)
                    continue
                async with websockets.connect(HL_WS, ping_interval=20, ping_timeout=20, close_timeout=3) as ws:
                    for coin in coins:
                        await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "trades", "coin": coin}}))
                    set_status("available", None)
                    delay = 1.0
                    while not stop_event.is_set():
                        try:
                            packet = json.loads(await asyncio.wait_for(ws.recv(), timeout=1))
                        except asyncio.TimeoutError:
                            continue
                        data = packet.get("data") if isinstance(packet, dict) else None
                        if isinstance(data, list) and packet.get("channel") == "trades":
                            observed = datetime.now(timezone.utc)
                            events = [event for item in data if isinstance(item, dict)
                                      for event in normalize_hyperliquid_trade(item, observed_at=observed,
                                          threshold=settings.large_trade_usd)]
                            if events:
                                await queue.put(events)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                set_status("unavailable", type(exc).__name__)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                delay = min(30.0, delay * 2)

    async def poll(self, *, settings: WhaleSettings, wallets: list[TrackedWallet],
                   cursors: dict[str, str | None], now: datetime) -> tuple[list[WhaleEvent],list[WhalePosition],list[str],dict[str,str|None]]:
        events=[]; positions=[]; complete=[]; next_cursors={}
        for wallet in wallets:
            # Requery a short overlap to absorb indexing delays; stable fill IDs deduplicate it.
            start = max(0, int(cursors.get(wallet.address) or max(0,int((now.timestamp()-600)*1000))) - 60_000)
            raw_fills = await self._info({"type":"userFillsByTime","user":wallet.address,"startTime":start,
                                         "endTime":int(now.timestamp()*1000),"aggregateByTime":False})
            next_cursors[wallet.address]=str(max(0, int(now.timestamp()*1000) - 60_000))
            if not isinstance(raw_fills,list):
                raise RuntimeError("IncompleteHyperliquidFillResponse")
            for fill in raw_fills:
                if not isinstance(fill,dict):
                    raise RuntimeError("IncompleteHyperliquidFillRecord")
                coin=fill.get("coin"); px=_number(fill.get("px")); size=_number(fill.get("sz")); occurred=_time(fill.get("time"))
                if not isinstance(coin,str) or px is None or size is None or occurred is None or (fill.get("hash") is None and fill.get("tid") is None):
                    raise RuntimeError("IncompleteHyperliquidFillRecord")
                liquidation=fill.get("liquidation") if isinstance(fill.get("liquidation"),dict) else None
                fill_direction="buy" if fill.get("side")=="B" else "sell" if fill.get("side")=="A" else None
                kind=WhaleEventKind.LIQUIDATION if liquidation else WhaleEventKind.TRADE
                raw_direction=str(fill.get("dir") or "").casefold()
                direction=("long" if "long" in raw_direction else "short" if "short" in raw_direction else None) if liquidation else fill_direction
                notional=px*size
                stable_identity = fill.get("hash") is not None and fill.get("tid") is not None
                ref=f"{fill.get('hash','')}:{fill.get('tid','')}"
                fallback=f"{wallet.address}:{occurred.isoformat()}:{coin}:{fill.get('side')}:{px}:{size}:{fill.get('hash','')}"
                event_id=f"hyperliquid:trade:{fill.get('hash')}:{coin}:{fill.get('tid')}:{wallet.address}" if stable_identity else f"hyperliquid:uncertain-fill:{fallback}"
                events.append(_event(event_id=event_id,exchange=WhaleExchange.HYPERLIQUID,
                    event_kind=kind,wallet=wallet.address,instrument=coin,direction=direction,size=size,price=px,
                    notional=notional,occurred_at=occurred,observed_at=now,source="Hyperliquid userFillsByTime API",
                    reference=str(fill.get("hash") or fill.get("tid") or ""),quality=WhaleQuality.EXCHANGE_REPORTED if stable_identity else WhaleQuality.UNCERTAIN,
                    threshold=settings.large_trade_usd,details={"fill_direction":str(fill.get("dir") or "unknown"),
                    "identity_complete":stable_identity,
                    "liquidation_method":liquidation.get("method") if liquidation else None,
                    "liquidated_user":liquidation.get("liquidatedUser") if liquidation else None}))
            state=await self._info({"type":"clearinghouseState","user":wallet.address})
            if not isinstance(state,dict) or not isinstance(state.get("assetPositions"),list):
                raise RuntimeError("IncompleteHyperliquidPositionSnapshot")
            complete.append(wallet.address)
            for wrapped in state["assetPositions"]:
                position=wrapped.get("position") if isinstance(wrapped,dict) else None
                if not isinstance(position,dict):
                    raise RuntimeError("IncompleteHyperliquidPositionRecord")
                signed=_number(position.get("szi")); coin=position.get("coin")
                if signed is None or not isinstance(coin,str):
                    raise RuntimeError("IncompleteHyperliquidPositionRecord")
                if signed == 0: continue
                notional=abs(_number(position.get("positionValue")) or 0)
                leverage_raw = position.get("leverage")
                leverage = _number(leverage_raw.get("value") if isinstance(leverage_raw, dict) else leverage_raw)
                margin = _number(position.get("marginUsed"))
                positions.append(WhalePosition(exchange=WhaleExchange.HYPERLIQUID,wallet=wallet.address,
                    instrument=coin,direction="long" if signed>0 else "short",size=abs(signed),
                    entry_price=_number(position.get("entryPx")),mark_price=None,
                    notional_usd=notional if notional>0 else None,leverage=leverage,
                    estimated_margin_usd=margin if margin is not None and margin > 0 else None,
                    observed_at=now,source="Hyperliquid clearinghouseState API"))
        return events,positions,complete,next_cursors

    async def lookup_positions(self, *, settings: WhaleSettings, address: str, now: datetime) -> list[WhalePosition]:
        state = await self._info({"type": "clearinghouseState", "user": address})
        if not isinstance(state, dict) or not isinstance(state.get("assetPositions"), list):
            raise RuntimeError("IncompleteHyperliquidPositionSnapshot")
        positions: list[WhalePosition] = []
        for wrapped in state["assetPositions"]:
            position = wrapped.get("position") if isinstance(wrapped, dict) else None
            if not isinstance(position, dict):
                raise RuntimeError("IncompleteHyperliquidPositionRecord")
            signed = _number(position.get("szi")); coin = position.get("coin")
            if signed is None or not isinstance(coin, str):
                raise RuntimeError("IncompleteHyperliquidPositionRecord")
            if signed == 0:
                continue
            notional = abs(_number(position.get("positionValue")) or 0)
            leverage_raw = position.get("leverage")
            leverage = _number(leverage_raw.get("value") if isinstance(leverage_raw, dict) else leverage_raw)
            margin = _number(position.get("marginUsed"))
            positions.append(WhalePosition(exchange=WhaleExchange.HYPERLIQUID, wallet=address.lower(),
                instrument=coin, direction="long" if signed > 0 else "short", size=abs(signed),
                entry_price=_number(position.get("entryPx")), mark_price=None,
                notional_usd=notional if notional > 0 else None, leverage=leverage,
                estimated_margin_usd=margin if margin is not None and margin > 0 else None,
                observed_at=now, source="Hyperliquid clearinghouseState API (on-demand lookup)"))
        return positions

    fetch_positions = lookup_positions
    get_positions = lookup_positions

    async def aclose(self):
        if self.owns_client: await self.client.aclose()


class LighterAdapter:
    def __init__(self, *, client: httpx.AsyncClient | None = None):
        self.client=client or httpx.AsyncClient(timeout=10)
        self.owns_client=client is None

    async def _get(self,path:str,params:dict[str,Any]):
        return await _request_json(self.client,"GET",f"{LIGHTER}/{path}",params=params)

    async def poll(self, *, settings: WhaleSettings, wallets: list[TrackedWallet],
                   cursors: dict[str, str | None], now: datetime) -> tuple[list[WhaleEvent],list[WhalePosition],list[str],dict[str,str|None]]:
        events=[]; positions=[]; complete=[]; next_cursors={}
        market_symbols={}
        for market_id in settings.lighter_market_ids:
            details=await self._get("orderBookDetails", {"market_id":market_id})
            rows=details.get("order_book_details",[]) if isinstance(details,dict) else []
            if isinstance(rows,list):
                for item in rows:
                    if isinstance(item,dict) and item.get("market_id") is not None and isinstance(item.get("symbol"),str):
                        market_symbols[int(item["market_id"])]=item["symbol"]
            page_cursor = None
            known_trade = cursors.get(str(market_id))
            latest_trade = None
            seen_known = known_trade is None
            for page_number in range(6):
                params = {"sort_by": "timestamp", "sort_dir": "desc", "market_id": market_id, "limit": 100}
                if page_cursor:
                    params["cursor"] = page_cursor
                trades = await self._get("trades", params)
                records = trades.get("trades", []) if isinstance(trades, dict) else []
                if not isinstance(records, list):
                    raise RuntimeError("IncompleteLighterTradePage")
                if records and latest_trade is None:
                    latest_trade = str(records[0].get("trade_id_str", records[0].get("trade_id"))) if isinstance(records[0], dict) else None
                for record in records:
                    if not isinstance(record, dict):
                        raise RuntimeError("IncompleteLighterTradeRecord")
                    trade_id_value = record.get("trade_id_str", record.get("trade_id"))
                    if trade_id_value is None:
                        raise RuntimeError("IncompleteLighterTradeRecord")
                    trade_id = str(trade_id_value)
                    if known_trade is not None and trade_id == known_trade:
                        seen_known = True
                        break
                    if not seen_known:
                        record = {**record, "market_symbol": record.get("market_symbol") or record.get("symbol") or market_symbols.get(market_id)}
                        normalized = normalize_lighter_trade(record, observed_at=now, threshold=settings.large_trade_usd)
                        if len(normalized) != 1:
                            raise RuntimeError("IncompleteLighterTradeRecord")
                        events.extend(normalized)
                    elif known_trade is None:
                        record = {**record, "market_symbol": record.get("market_symbol") or record.get("symbol") or market_symbols.get(market_id)}
                        normalized = normalize_lighter_trade(record, observed_at=now, threshold=settings.large_trade_usd)
                        if len(normalized) != 1:
                            raise RuntimeError("IncompleteLighterTradeRecord")
                        events.extend(normalized)
                if seen_known or not records:
                    break
                # With no persisted cursor this is an intentional bounded seed,
                # not a request for full history. Capture the newest page and
                # persist its newest ID so subsequent polls can catch up safely.
                if known_trade is None:
                    break
                page_cursor = trades.get("next_cursor") if isinstance(trades, dict) else None
                if not page_cursor:
                    if len(records) >= 100:
                        raise RuntimeError("LighterTradeHistoryIncomplete")
                    break
                if page_number == 5:
                    raise RuntimeError("LighterTradeHistoryIncomplete")
            if not seen_known:
                raise RuntimeError("LighterTradeCursorGap")
            if latest_trade:
                next_cursors[str(market_id)] = latest_trade
        for wallet in wallets:
            index=int(wallet.address)
            account=await self._get("account",{"by":"index","value":index,"active_only":True})
            rows=account.get("accounts",[]) if isinstance(account,dict) else []
            row=next((r for r in rows if isinstance(r,dict) and int(r.get("index",r.get("account_index",-1)))==index),None) if isinstance(rows,list) else None
            if row is None or not isinstance(row.get("positions"),list):
                raise RuntimeError("IncompleteLighterPositionSnapshot")
            complete.append(wallet.address)
            for position in row["positions"]:
                if not isinstance(position,dict):
                    raise RuntimeError("IncompleteLighterPositionRecord")
                signed=_number(position.get("position")); sign=_number(position.get("sign")); symbol=position.get("symbol")
                if signed is None or sign not in (-1, 1) or not isinstance(symbol,str):
                    raise RuntimeError("IncompleteLighterPositionRecord")
                if signed==0: continue
                signed=abs(signed)*(1 if sign>=0 else -1)
                notional=abs(_number(position.get("position_value")) or 0)
                leverage_raw = position.get("leverage")
                leverage = _number(leverage_raw.get("value") if isinstance(leverage_raw, dict) else leverage_raw)
                margin = _number(position.get("initial_margin", position.get("margin")))
                positions.append(WhalePosition(exchange=WhaleExchange.LIGHTER,wallet=wallet.address,
                    instrument=symbol,direction="long" if signed>0 else "short",size=abs(signed),
                    entry_price=_number(position.get("avg_entry_price")),mark_price=None,
                    notional_usd=notional if notional>0 else None,leverage=leverage,
                    estimated_margin_usd=margin if margin is not None and margin > 0 else None,
                    observed_at=now,source="Lighter public account position API"))
        return events,positions,complete,next_cursors

    async def lookup_positions(self, *, settings: WhaleSettings, address: str, now: datetime) -> list[WhalePosition]:
        index = int(address)
        account = await self._get("account", {"by": "index", "value": index, "active_only": True})
        rows = account.get("accounts", []) if isinstance(account, dict) else []
        row = next((r for r in rows if isinstance(r, dict) and int(r.get("index", r.get("account_index", -1))) == index), None) if isinstance(rows, list) else None
        if row is None:
            return []
        if not isinstance(row.get("positions"), list):
            raise RuntimeError("IncompleteLighterPositionSnapshot")
        positions: list[WhalePosition] = []
        for position in row["positions"]:
            if not isinstance(position, dict):
                raise RuntimeError("IncompleteLighterPositionRecord")
            signed = _number(position.get("position")); sign = _number(position.get("sign")); symbol = position.get("symbol")
            if signed is None or sign not in (-1, 1) or not isinstance(symbol, str):
                raise RuntimeError("IncompleteLighterPositionRecord")
            if signed == 0:
                continue
            signed = abs(signed) * (1 if sign >= 0 else -1)
            notional = abs(_number(position.get("position_value")) or 0)
            leverage_raw = position.get("leverage")
            leverage = _number(leverage_raw.get("value") if isinstance(leverage_raw, dict) else leverage_raw)
            margin = _number(position.get("initial_margin", position.get("margin")))
            positions.append(WhalePosition(exchange=WhaleExchange.LIGHTER, wallet=address,
                instrument=symbol, direction="long" if signed > 0 else "short", size=abs(signed),
                entry_price=_number(position.get("avg_entry_price")), mark_price=None,
                notional_usd=notional if notional > 0 else None, leverage=leverage,
                estimated_margin_usd=margin if margin is not None and margin > 0 else None,
                observed_at=now, source="Lighter public account position API (on-demand lookup)"))
        return positions

    fetch_positions = lookup_positions
    get_positions = lookup_positions

    async def aclose(self):
        if self.owns_client: await self.client.aclose()
