"""Unified OHLCV candle service for interactive charts.

Both asset classes are served through one normalized contract, but their quota
semantics differ and are preserved deliberately:

* Binance Spot is a public, unmetered provider. Latest batches use one kline
  request; explicit ranges use the adapter's bounded pagination.
* Every forex request is issued through the Stage 7F-P0 :class:`QuotaGovernedForex`
  governor. There is no raw Twelve Data path here: the per-minute/per-day budget,
  market-hours check, shared completed-batch cache and single-flight protection
  all remain in force. Ranged requests still reserve one credit each.

No historical candle is ever synthesized. Missing intervals are reported as
metadata and left absent from the series.
"""

from __future__ import annotations

import os
import re
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.data.binance import BinanceMarketData
from app.data.market_hours import forex_market_state
from app.data.provider_budget import budget_enabled
from app.data.twelvedata_runtime import QuotaGovernedForex, forex_metrics_snapshot, forex_runtime
from app.indicators.technical import ema, macd, rsi
from app.models.market import CandleBatch, MarketType, timeframe_delta

UTC = timezone.utc

CHART_TIMEFRAMES: tuple[str, ...] = ("1m", "5m", "15m", "1h", "4h", "1d")
DEFAULT_TIMEFRAME = "15m"
DEFAULT_LIMIT = 500
MAX_LIMIT = 2000
MAX_RANGE_CANDLES = 5000
CACHE_LIMIT = 64
CRYPTO_CACHE_SECONDS = 30
FOREX_CACHE_SECONDS = 300
CRYPTO_QUOTE_ASSETS = frozenset({"USDT", "USDC", "FDUSD", "BUSD", "BTC", "ETH", "BNB"})
_MARKET_ALIASES = {"crypto": MarketType.CRYPTO, "forex": MarketType.FOREX}
_PREFIX_MARKETS = {"binance": MarketType.CRYPTO, "coingecko": MarketType.CRYPTO,
                   "forex": MarketType.FOREX, "twelvedata": MarketType.FOREX}
_CRYPTO_PAIR_RE = re.compile(r"^[A-Z0-9]{4,20}$")
_FX_CODE_RE = re.compile(r"^[A-Z]{3}$")


@dataclass(frozen=True)
class ResolvedInstrument:
    instrument_id: str
    symbol: str
    wire_symbol: str
    market_type: MarketType

    @property
    def provider(self) -> str:
        return "binance_spot" if self.market_type is MarketType.CRYPTO else "twelvedata"


def _requested_market(value: str | None) -> MarketType | None:
    if value is None or value.strip().casefold() in {"", "auto"}:
        return None
    try:
        return _MARKET_ALIASES[value.strip().casefold()]
    except KeyError as exc:
        raise ValueError("market must be crypto, forex, or auto") from exc


def resolve_instrument(raw_symbol: str, market: str | None = None) -> ResolvedInstrument:
    """Normalize a user/API identifier into one canonical candle instrument.

    Accepted forms include ``BTC/USDT``, ``BTC-USDT``, ``BTCUSDT``,
    ``binance:BTC-USDT``, ``forex:EUR-USD``, ``EUR/USD`` and a verified
    watchlist identifier such as ``coingecko:bitcoin|BTC-USDT``.
    """
    explicit = _requested_market(market)
    text = str(raw_symbol or "").strip()
    if not text:
        raise ValueError("symbol is required")
    prefix_market: MarketType | None = None
    if ":" in text:
        prefix, _, remainder = text.partition(":")
        prefix = prefix.casefold()
        if prefix not in _PREFIX_MARKETS:
            raise ValueError("unsupported instrument identifier prefix")
        prefix_market = _PREFIX_MARKETS[prefix]
        if prefix == "coingecko":
            _, separator, pair = remainder.partition("|")
            if not separator or not pair.strip():
                raise ValueError(
                    "a CoinGecko instrument identifier needs a verified exchange pair, "
                    "for example coingecko:bitcoin|BTC-USDT"
                )
            text = pair
        else:
            text = remainder.strip()
    if explicit is not None and prefix_market is not None and explicit is not prefix_market:
        raise ValueError("the identifier prefix disagrees with the requested market")
    target = prefix_market or explicit

    normalized = text.upper().replace("/", "-").replace("_", "-").strip()
    if not normalized:
        raise ValueError("symbol is required")
    if normalized.count("-") == 1:
        base, quote = normalized.split("-")
    elif normalized.count("-") == 0:
        if target is MarketType.FOREX:
            raise ValueError("forex symbols must be a currency pair such as EUR/USD")
        suffix = next((asset for asset in sorted(CRYPTO_QUOTE_ASSETS, key=len, reverse=True)
                       if normalized.endswith(asset) and len(normalized) > len(asset)), None)
        if suffix is None:
            raise ValueError("crypto symbols must include a quote asset such as BTC/USDT")
        base, quote = normalized[: -len(suffix)], suffix
    else:
        raise ValueError("symbol must contain exactly one separator")

    if not base or not quote:
        raise ValueError("symbol must include a base and quote asset")
    if target is None:
        if quote in CRYPTO_QUOTE_ASSETS:
            target = MarketType.CRYPTO
        elif _FX_CODE_RE.fullmatch(base) and _FX_CODE_RE.fullmatch(quote):
            target = MarketType.FOREX
        else:
            raise ValueError("market could not be inferred; provide market=crypto or market=forex")
    symbol = f"{base}/{quote}"
    if target is MarketType.CRYPTO:
        if not _CRYPTO_PAIR_RE.fullmatch(base + quote):
            raise ValueError("crypto symbols must be a Binance Spot pair such as BTC/USDT")
        return ResolvedInstrument(f"binance:{base}-{quote}", symbol, base + quote, MarketType.CRYPTO)
    if not (_FX_CODE_RE.fullmatch(base) and _FX_CODE_RE.fullmatch(quote)):
        raise ValueError("forex symbols must be a currency pair such as EUR/USD")
    return ResolvedInstrument(f"forex:{base}-{quote}", symbol, symbol, MarketType.FOREX)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _price(value) -> float:
    return float(value)


def _candle_payload(candle) -> dict:
    return {
        "time": int(candle.open_time.timestamp()),
        "open_time": _iso(candle.open_time),
        "close_time": _iso(candle.close_time),
        "open": _price(candle.open),
        "high": _price(candle.high),
        "low": _price(candle.low),
        "close": _price(candle.close),
        "volume": None if candle.volume is None else _price(candle.volume),
        "is_closed": candle.is_closed,
    }


def _series(values) -> list[float | None]:
    return [None if value is None else float(value) for value in values]


def indicator_payload(candles) -> dict:
    """Aligned EMA/RSI/MACD series using the existing verified indicator math."""
    closes = [float(item.close) for item in candles]
    macd_values = macd(closes)
    return {
        "ema20": _series(ema(closes, 20)),
        "ema50": _series(ema(closes, 50)),
        "ema200": _series(ema(closes, 200)),
        "rsi14": _series(rsi(closes, 14)),
        "macd": {
            "line": [None if value is None else value.line for value in macd_values],
            "signal": [None if value is None else value.signal for value in macd_values],
            "histogram": [None if value is None else value.histogram for value in macd_values],
        },
        "candle_count": len(candles),
        "note": "Descriptive measurements over completed candles only; not forecasts.",
    }


class _CandleCache:
    """Small expiring cache for successful provider batches only."""

    def __init__(self, limit: int = CACHE_LIMIT):
        self._limit = limit
        self._items: OrderedDict[tuple, tuple[datetime, CandleBatch, datetime]] = OrderedDict()

    def get(self, key: tuple, now: datetime) -> tuple[CandleBatch, datetime] | None:
        item = self._items.get(key)
        if item is None:
            return None
        expires_at, batch, fetched_at = item
        if expires_at <= now:
            self._items.pop(key, None)
            return None
        self._items.move_to_end(key)
        return batch, fetched_at

    def put(self, key: tuple, batch: CandleBatch, fetched_at: datetime,
            expires_at: datetime) -> None:
        if key not in self._items and len(self._items) >= self._limit:
            self._items.popitem(last=False)
        self._items[key] = (expires_at, batch, fetched_at)
        self._items.move_to_end(key)


class CandleService:
    """Provider-neutral historical candle access with validation and caching."""

    def __init__(
        self,
        *,
        binance: BinanceMarketData | None = None,
        forex: QuotaGovernedForex | None = None,
        signal_repository=None,
        clock=None,
        cache: _CandleCache | None = None,
    ):
        self._binance = binance
        self._forex = forex
        self._signals = signal_repository
        self._clock = clock or (lambda: datetime.now(UTC))
        self._cache = cache or _CandleCache()

    @property
    def binance(self) -> BinanceMarketData:
        if self._binance is None:
            self._binance = BinanceMarketData()
        return self._binance

    @property
    def forex(self) -> QuotaGovernedForex:
        # The process-wide governor is shared with the signal scheduler, so both
        # paths draw from the same persistent budget and cache.
        if self._forex is None:
            self._forex = forex_runtime()
        return self._forex

    def timeframe_catalogue(self) -> dict:
        entries = [
            {"id": frame, "label": frame, "seconds": int(timeframe_delta(frame).total_seconds())}
            for frame in CHART_TIMEFRAMES
        ]
        return {
            "default": DEFAULT_TIMEFRAME,
            "timeframes": entries,
            "markets": {"crypto": list(CHART_TIMEFRAMES), "forex": list(CHART_TIMEFRAMES)},
            "limits": {"default": DEFAULT_LIMIT, "max": MAX_LIMIT, "max_range_candles": MAX_RANGE_CANDLES},
            "note": "Timeframes are limited to those this application can request from both providers.",
        }

    def provider_status(self, *, now: datetime | None = None) -> dict:
        current = (now or self._clock()).astimezone(UTC)
        forex_snapshot = forex_metrics_snapshot(now=current)
        return {
            "checked_at": _iso(current),
            "providers": [
                {
                    "provider": "binance_spot",
                    "market": "crypto",
                    "availability": "available",
                    "requires_api_key": False,
                    "timeframes": list(CHART_TIMEFRAMES),
                    "metered": False,
                    "note": "Public Binance Spot klines; no account or trading access.",
                },
                {
                    "provider": "twelvedata",
                    "market": "forex",
                    "availability": ("available" if os.getenv("TWELVEDATA_API_KEY") and budget_enabled()
                                     else "unconfigured"),
                    "requires_api_key": True,
                    "timeframes": list(CHART_TIMEFRAMES),
                    "metered": True,
                    "market_session": forex_snapshot.get("market"),
                    "budget": forex_snapshot.get("budget"),
                    "request_metrics": forex_snapshot.get("candles"),
                    "note": "Quota-governed Twelve Data time series; volume is not available for spot FX.",
                },
            ],
        }

    async def get_candles(
        self,
        raw_symbol: str,
        *,
        timeframe: str = DEFAULT_TIMEFRAME,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = DEFAULT_LIMIT,
        market: str | None = None,
        include_indicators: bool = True,
        include_signals: bool = True,
        now: datetime | None = None,
    ) -> dict:
        resolved = resolve_instrument(raw_symbol, market)
        if timeframe not in CHART_TIMEFRAMES:
            raise ValueError(f"unsupported timeframe; choose one of {', '.join(CHART_TIMEFRAMES)}")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
        for value, label in ((start, "start"), (end, "end")):
            if value is not None and (value.tzinfo is None or value.utcoffset() is None):
                raise ValueError(f"{label} must include a timezone, for example 2026-01-01T00:00:00Z")

        current = (now or self._clock()).astimezone(UTC)
        step = timeframe_delta(timeframe)
        explicit_range = start is not None or end is not None
        requested_start = start.astimezone(UTC) if start is not None else None
        requested_end = end.astimezone(UTC) if end is not None else None
        window_end = min(requested_end, current) if requested_end is not None else current
        if window_end <= (requested_start or datetime.min.replace(tzinfo=UTC)):
            raise ValueError("start must be before end")
        window_start = requested_start if requested_start is not None else window_end - step * limit
        if window_start >= window_end:
            raise ValueError("start must be before end")
        span = (window_end - window_start) / step
        if span > MAX_RANGE_CANDLES:
            if requested_start is not None:
                raise ValueError(f"requested range spans more than {MAX_RANGE_CANDLES} candles")
            window_start = window_end - step * MAX_RANGE_CANDLES

        cache_seconds = FOREX_CACHE_SECONDS if resolved.market_type is MarketType.FOREX else CRYPTO_CACHE_SECONDS
        cache_key = (
            resolved.instrument_id, timeframe,
            window_start.isoformat(), window_end.isoformat(),
            limit if not explicit_range else 0,
        )
        cached = self._cache.get(cache_key, current)
        if cached is not None:
            batch, fetched_at = cached
            cached_hit = True
        else:
            batch = await self._fetch(resolved, timeframe, window_start, window_end,
                                      limit, explicit_range, current)
            fetched_at = current
            self._cache.put(cache_key, batch, fetched_at,
                            current + timedelta(seconds=cache_seconds))
            cached_hit = False

        candles = [item for item in batch.candles if item.is_closed]
        total = len(candles)
        # A latest-batch request includes the currently forming interval, which is
        # then dropped, so allow for one fewer completed candle at the boundary.
        has_more = total > limit or (not explicit_range and total >= max(1, limit - 1))
        if total > limit:
            candles = candles[-limit:]
        missing = [value for value in batch.missing_intervals
                   if not candles or value >= candles[0].open_time]
        first_open = candles[0].open_time if candles else None
        last_close = candles[-1].close_time if candles else None
        payload = {
            "instrument_id": resolved.instrument_id,
            "symbol": resolved.symbol,
            "market_type": resolved.market_type.value,
            "provider": resolved.provider,
            "timeframe": timeframe,
            "timeframe_seconds": int(step.total_seconds()),
            "requested": {
                "start": _iso(requested_start) if requested_start else None,
                "end": _iso(requested_end) if requested_end else None,
                "limit": limit,
            },
            "start": _iso(first_open) if first_open else None,
            "end": _iso(last_close) if last_close else None,
            "returned": len(candles),
            "limit": limit,
            "has_more": bool(has_more and candles),
            "next_end": _iso(first_open) if has_more and first_open else None,
            "candles": [_candle_payload(item) for item in candles],
            "missing_intervals": [_iso(value) for value in missing[:200]],
            "missing_count": len(missing),
            "complete": not missing,
            "gap_detection": ("interval_gaps" if resolved.market_type is MarketType.CRYPTO
                              else "disabled_for_fx_sessions"),
            "cached": cached_hit,
            "fetched_at": _iso(fetched_at),
            "data_age_seconds": max(0.0, (current - last_close).total_seconds()) if last_close else None,
            "signals": [],
            "indicators": None,
        }
        if resolved.market_type is MarketType.FOREX:
            payload["market_session"] = forex_market_state(current)
        if include_indicators and candles:
            payload["indicators"] = indicator_payload(candles)
        if include_signals and candles and first_open is not None and last_close is not None:
            payload["signals"] = self._matching_signals(resolved, first_open, last_close)
        return payload

    async def _fetch(self, resolved: ResolvedInstrument, timeframe: str,
                     window_start: datetime, window_end: datetime, limit: int,
                     explicit_range: bool, now: datetime) -> CandleBatch:
        if resolved.market_type is MarketType.CRYPTO:
            if explicit_range or limit > 1000:
                return await self.binance.fetch_historical_klines(
                    resolved.symbol, timeframe, window_start, window_end, now=now)
            return await self.binance.fetch_klines(
                resolved.symbol, timeframe, limit=limit, completed_only=True, now=now)
        # Forex: the governed adapter is the only path. Ranged calls still pass
        # through its market-hours gate and credit reservation.
        if explicit_range:
            return await self.forex.fetch_candles(
                resolved.symbol, timeframe, outputsize=MAX_RANGE_CANDLES,
                completed_only=True, now=now,
                start_at=window_start, end_at=window_end)
        return await self.forex.fetch_candles(
            resolved.symbol, timeframe, outputsize=min(limit, 5000),
            completed_only=True, now=now)

    def _matching_signals(self, resolved: ResolvedInstrument,
                          first_open: datetime, last_close: datetime) -> list[dict]:
        if self._signals is None:
            return []
        try:
            records, _ = self._signals.list_signals(
                limit=100, symbol=resolved.symbol, market_type=resolved.market_type.value)
        except Exception:
            # Signal markers are optional chart metadata; never fail candle data
            # because the signal store is temporarily unavailable.
            return []
        markers = []
        for record in records:
            if record.direction.value not in {"LONG", "SHORT"}:
                continue
            if not first_open <= record.generated_at <= last_close:
                continue
            markers.append({
                "signal_id": record.signal_id,
                "direction": record.direction.value,
                "status": record.status.value,
                "time": int(record.generated_at.timestamp()),
                "generated_at": _iso(record.generated_at),
                "entry_low": record.entry_low,
                "entry_high": record.entry_high,
                "stop_loss": record.stop_loss,
                "target1": record.target1,
                "target2": record.target2,
                "reason": record.reasons[0] if record.reasons else None,
            })
        markers.sort(key=lambda item: item["time"])
        return markers[:50]

    async def aclose(self) -> None:
        if self._binance is not None:
            await self._binance.aclose()
        # A shared forex governor belongs to the application; do not close it here.
