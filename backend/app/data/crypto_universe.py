"""Dynamically refreshed top-100 crypto universe mapped to Binance Spot pairs.

CoinGecko supplies the market-cap ranking and 24-hour movement reference data.
Binance ``exchangeInfo`` is the authority on whether a pair can actually be
scanned: a coin without a verified trading Spot pair is skipped explicitly, never
invented. Reference prices from CoinGecko are discovery metadata only; signal
candles always come from Binance.

XAUT/USDT is exposed as a separate tokenized-metal asset so it is never confused
with the Twelve Data XAU/USD spot-metal series.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from app.data.instrument_registry import InstrumentRegistry
from app.models.instruments import AssetClass, Availability, Instrument

UTC = timezone.utc
TOP_N = 100
QUOTE_PRIORITY = ("USDT", "USDC", "FDUSD", "BTC", "ETH")
# The Binance adapter only accepts plain ASCII Spot symbols. Discovery must
# reject anything else explicitly instead of failing the same asset every cycle.
WIRE_SYMBOL_RE = re.compile(r"^[A-Z0-9]{4,20}$")


@dataclass(frozen=True)
class UniverseAsset:
    """One scan-capable asset and the reference data used to rank it."""

    instrument_id: str
    name: str
    symbol: str          # display form, e.g. BTC/USDT or XAUT/USDT
    wire_symbol: str     # Binance form, e.g. BTCUSDT
    rank: int | None
    price: float | None
    change_24h_percent: float | None
    market_cap: float | None
    asset_class: str     # "crypto" or "metals"
    image_url: str | None = None


@dataclass(frozen=True)
class UniverseSnapshot:
    as_of: datetime
    top100_count: int
    crypto: tuple[UniverseAsset, ...] = ()
    metals: tuple[UniverseAsset, ...] = ()
    skipped: tuple[dict, ...] = ()
    stale: bool = False
    error: str | None = None
    source: str = "coingecko+binance_spot"

    @property
    def supported_count(self) -> int:
        return len(self.crypto) + len(self.metals)

    def scan_targets(self) -> tuple[UniverseAsset, ...]:
        return self.crypto + self.metals

    def symbols(self) -> tuple[str, ...]:
        return tuple(asset.symbol for asset in self.scan_targets())

    def movers(self, limit: int = 5) -> dict:
        """Top gainers/losers from the mapped (supported) top-100 universe."""
        ranked = [asset for asset in self.crypto if asset.change_24h_percent is not None]
        gainers = sorted(ranked, key=lambda asset: asset.change_24h_percent, reverse=True)[:limit]
        losers = sorted(ranked, key=lambda asset: asset.change_24h_percent)[:limit]
        return {
            "as_of": self.as_of.isoformat(),
            "universe_size": self.top100_count,
            "supported_count": self.supported_count,
            "stale": self.stale,
            "error": self.error,
            "note": "Market movers are ranking context, not trade signals. Percentages come from CoinGecko.",
            "gainers": [_asset_payload(asset) for asset in gainers],
            "losers": [_asset_payload(asset) for asset in losers],
        }


def _asset_payload(asset: UniverseAsset) -> dict:
    return {
        "symbol": asset.symbol,
        "wire_symbol": asset.wire_symbol,
        "name": asset.name,
        "rank": asset.rank,
        "price": asset.price,
        "change_24h_percent": asset.change_24h_percent,
        "market_cap": asset.market_cap,
        "asset_class": asset.asset_class,
        "image_url": asset.image_url,
    }


def _map_coin(coin: Instrument, listed: set[str]) -> tuple[UniverseAsset | None, str | None]:
    ticker = str(coin.symbol or "").upper().strip()
    if not ticker:
        return None, "missing CoinGecko ticker"
    for quote in QUOTE_PRIORITY:
        wire = ticker + quote
        if wire in listed:
            if not WIRE_SYMBOL_RE.fullmatch(wire):
                return None, f"Binance pair {wire!r} uses an unsupported non-ASCII symbol"
            return UniverseAsset(
                instrument_id=coin.instrument_id,
                name=coin.name or ticker,
                symbol=f"{ticker}/{quote}",
                wire_symbol=wire,
                rank=coin.rank,
                price=coin.current_price,
                change_24h_percent=coin.change_24h_percent,
                market_cap=coin.market_cap,
                asset_class="crypto",
                image_url=coin.image_url,
            ), None
    return None, "no verified Binance Spot pair"


def _metal_asset(instrument: Instrument, listed: set[str]) -> UniverseAsset | None:
    if instrument.availability is not Availability.SUPPORTED or not instrument.provider_symbol:
        return None
    wire = instrument.provider_symbol.replace("/", "").upper()
    if wire not in listed or not WIRE_SYMBOL_RE.fullmatch(wire):
        return None
    return UniverseAsset(
        instrument_id=instrument.instrument_id,
        name=instrument.name,
        symbol=instrument.symbol,
        wire_symbol=wire,
        rank=None,
        price=instrument.current_price,
        change_24h_percent=instrument.change_24h_percent,
        market_cap=None,
        asset_class="metals",
        image_url=instrument.image_url,
    )


class CryptoUniverse:
    """Cached top-100 ranking plus explicit Binance pair resolution."""

    def __init__(self, registry: InstrumentRegistry | None = None, *,
                 refresh_interval: timedelta = timedelta(hours=6),
                 top_n: int = TOP_N):
        self.registry = registry or InstrumentRegistry()
        self.refresh_interval = refresh_interval
        self.top_n = top_n
        self._snapshot: UniverseSnapshot | None = None
        self.refresh_count = 0
        self.last_error_type: str | None = None

    @property
    def snapshot(self) -> UniverseSnapshot | None:
        return self._snapshot

    async def refresh(self, *, now: datetime | None = None, force: bool = False) -> UniverseSnapshot:
        current = (now or datetime.now(UTC)).astimezone(UTC)
        if (not force and self._snapshot is not None
                and current - self._snapshot.as_of < self.refresh_interval):
            return self._snapshot
        try:
            # The three registry reads are independent (and cache-backed), so run
            # them together. A cold first cycle previously paid three sequential
            # timeout budgets before any symbol was scanned.
            import asyncio as _asyncio
            coins, listed, metals_instruments = await _asyncio.gather(
                self.registry.crypto_top(now=current),
                self.registry.binance_spot_symbols(now=current),
                self.registry.tokenized_metals(now=current),
            )
        except Exception as exc:
            self.last_error_type = type(exc).__name__
            if self._snapshot is not None:
                # A failed refresh keeps the last good ranking but labels it stale.
                self._snapshot = replace(self._snapshot, stale=True, error=self.last_error_type)
                return self._snapshot
            raise
        crypto: list[UniverseAsset] = []
        skipped: list[dict] = []
        claimed: set[str] = set()
        for coin in sorted(coins[: self.top_n], key=lambda item: (item.rank is None, item.rank or 10**9)):
            asset, reason = _map_coin(coin, listed)
            if asset is None:
                skipped.append({"rank": coin.rank, "symbol": coin.symbol, "reason": reason})
                continue
            if asset.wire_symbol in claimed:
                skipped.append({"rank": coin.rank, "symbol": coin.symbol,
                                "reason": f"pair {asset.symbol} already claimed by a higher-ranked coin"})
                continue
            claimed.add(asset.wire_symbol)
            crypto.append(asset)
        metals: list[UniverseAsset] = []
        for instrument in metals_instruments:
            asset = _metal_asset(instrument, listed)
            if asset is None:
                skipped.append({"rank": None, "symbol": instrument.symbol,
                                "reason": instrument.availability_reason or "not a verified Binance Spot pair"})
            elif asset.wire_symbol not in claimed:
                claimed.add(asset.wire_symbol)
                metals.append(asset)
        self._snapshot = UniverseSnapshot(
            as_of=current, top100_count=len(coins), crypto=tuple(crypto),
            metals=tuple(metals), skipped=tuple(skipped), error=None)
        self.refresh_count += 1
        self.last_error_type = None
        return self._snapshot

    def movers(self, limit: int = 5) -> dict:
        if self._snapshot is None:
            return {
                "as_of": None, "universe_size": 0, "supported_count": 0,
                "stale": True, "error": self.last_error_type or "UniverseNotRefreshed",
                "note": "Market movers are ranking context, not trade signals.",
                "gainers": [], "losers": [],
            }
        return self._snapshot.movers(limit=limit)

    async def aclose(self) -> None:
        # The registry is normally owned by the application; only close our own.
        if self.registry is not None and getattr(self.registry, "owns_http", False):
            await self.registry.aclose()


__all__ = ["CryptoUniverse", "UniverseAsset", "UniverseSnapshot", "TOP_N"]
