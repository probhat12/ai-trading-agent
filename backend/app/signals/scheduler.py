"""Optional single-owner loop for completed-candle signal and lifecycle processing."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
import os
import socket
import uuid
from datetime import datetime, timedelta, timezone

from app.models.market import MarketType
from app.signals.service import evaluate_active_market_data, signal_create_from_analysis
from app.strategies.engine import CRYPTO_WATCHLIST, FOREX_WATCHLIST, StrategyConfig, _batch_problem, analyze_market

logger = logging.getLogger(__name__)


class SignalScheduler:
    def __init__(self, repository, notifier, *, interval_seconds: float = 300, lease_seconds: int = 180, news_repository=None, news_settings=None, whale_repository=None, whale_settings=None):
        if interval_seconds <= 0 or lease_seconds <= 0:
            raise ValueError("scheduler intervals must be positive")
        self.repository = repository
        self.notifier = notifier
        self.news_repository = news_repository
        self.news_settings = news_settings
        self.whale_repository = whale_repository
        self.whale_settings = whale_settings
        self.interval_seconds = interval_seconds
        self.lease_seconds = lease_seconds
        self.owner_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4()}"
        self._cycle_lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self.last_attempt_at: datetime | None = None
        self.last_success_at: datetime | None = None
        self.last_completed_at: datetime | None = None
        self.last_error_type: str | None = None
        self.cycle_count = 0
        self.failed_instrument_count = 0
        self.notification_failure_count = 0
        self.last_cycle: dict[str, int | str] | None = None

    async def start(self):
        """Run cycles until stopped; first cycle starts immediately."""
        try:
            while not self._stop.is_set():
                try:
                    await self.run_once()
                except Exception as exc:
                    self.last_error_type = type(exc).__name__
                    self.failed_instrument_count += 1
                    logger.warning("Signal scheduler cycle failed: %s", type(exc).__name__)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.interval_seconds)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.repository.release_scheduler_lease(self.owner_id)

    async def stop(self):
        self._stop.set()

    async def run_once(self):
        """Run one guarded cycle. Concurrent calls in this process are ignored."""
        if self._cycle_lock.locked():
            return {"status": "overlap_skipped"}
        async with self._cycle_lock:
            now = datetime.now(timezone.utc)
            self.last_attempt_at = now
            if not self.repository.acquire_scheduler_lease(self.owner_id, now=now, lease_seconds=self.lease_seconds):
                return {"status": "owned_elsewhere"}
            generated = skipped = failed = 0
            for market_type, symbols in ((MarketType.CRYPTO, CRYPTO_WATCHLIST), (MarketType.FOREX, FOREX_WATCHLIST)):
                for symbol in symbols:
                    # Renew ownership between provider operations. A stopped process
                    # leaves only a bounded lease, while a live slow cycle keeps it.
                    if not self.repository.acquire_scheduler_lease(self.owner_id, lease_seconds=self.lease_seconds):
                        return {"status": "lease_lost", "generated": generated, "skipped": skipped, "failed": failed}
                    try:
                        result = await self._analyze_instrument(symbol, market_type)
                        if result == "generated": generated += 1
                        elif result == "skipped": skipped += 1
                        elif result == "failed": failed += 1
                    except Exception:
                        failed += 1
            try:
                await evaluate_active_market_data(self.repository)
            except Exception:
                # Keep the next scheduler cycle moving if lifecycle storage fails.
                pass
            notification_error = None
            try:
                await self.notifier.dispatch_pending()
            except Exception as exc:
                notification_error = type(exc).__name__
                self.notification_failure_count += 1
                logger.warning("Signal notification dispatch failed: %s", notification_error)
            self.repository.expire_due()
            completed = datetime.now(timezone.utc)
            self.last_completed_at = completed
            self.cycle_count += 1
            self.failed_instrument_count += failed
            has_errors = bool(failed or notification_error)
            self.last_cycle = {"status": "completed_with_errors" if has_errors else "completed",
                               "generated": generated, "skipped": skipped, "failed": failed,
                               "notification_failed": int(notification_error is not None)}
            if failed or notification_error:
                self.last_error_type = "InstrumentUpdateFailed" if failed else notification_error
            else:
                self.last_success_at = completed
                self.last_error_type = None
            return {"status": "completed", "generated": generated, "skipped": skipped, "failed": failed}

    def monitoring_status(self) -> dict[str, object]:
        stamp = lambda value: value.isoformat() if value else None
        return {"last_attempt_at": stamp(self.last_attempt_at),
                "last_success_at": stamp(self.last_success_at),
                "last_completed_at": stamp(self.last_completed_at),
                "last_error_type": self.last_error_type,
                "cycle_count": self.cycle_count,
                "failed_instrument_count": self.failed_instrument_count,
                "notification_failure_count": self.notification_failure_count,
                "last_cycle": self.last_cycle}

    def _external_context(self, symbol: str, market_type: MarketType, now: datetime) -> tuple[str, ...]:
        """Append bounded, fresh context. This data never changes the rule decision or plan."""
        context: list[str] = []
        if market_type == MarketType.CRYPTO:
            base = symbol.split("/", 1)[0].upper()
            news_ids = {"BTC": "coingecko:bitcoin", "ETH": "coingecko:ethereum",
                        "SOL": "coingecko:solana", "BNB": "coingecko:binancecoin"}
            news_id = news_ids.get(base)
            if self.news_repository is not None and self.news_settings is not None and self.news_settings.enabled and news_id:
                try:
                    items, _ = self.news_repository.list_events(now=now,
                        stale_after_hours=self.news_settings.stale_after_hours,
                        instrument_id=news_id, freshness="fresh", since=now-timedelta(hours=6), limit=3)
                    for item in items:
                        when = item.source_published_at or item.gdelt_seen_at
                        context.append(f"NEWS CONTEXT (GDELT title match; {item.timestamp_provenance}; {item.market_risk} rule label, not sentiment): {item.title} — {item.publisher_domain}, {when.isoformat()}. Context only; does not affect signal direction.")
                except Exception as exc:
                    logger.warning("News context unavailable for %s: %s", symbol, type(exc).__name__)
            if (self.whale_repository is not None and self.whale_settings is not None
                    and self.whale_settings.enabled):
                try:
                    base_events, _ = self.whale_repository.list_events(instrument=base,
                        alerts_only=True, since=now-timedelta(hours=2), limit=100)
                    active = {(w.exchange.value, w.address.casefold()) for w in self.whale_repository.list_wallets(active_only=True)}
                    seen_executions: dict[tuple[str, str], object] = {}
                    summaries: list[str] = []
                    for event in base_events:
                        if not event.wallet or (event.exchange.value, event.wallet.casefold()) not in active:
                            continue
                        age = (now-event.observed_at).total_seconds()
                        if age < 0 or age > max(900, self.whale_settings.refresh_interval_seconds * 3):
                            continue
                        if event.quality.value not in {"exchange_reported", "derived_from_execution"}:
                            continue
                        if event.event_kind.value == "trade":
                            trade_id = str(event.details.get("trade_id") or "")
                            reference = f"{event.source_reference}:{trade_id}" if event.source_reference and trade_id else trade_id or str(event.source_reference or "")
                            if not reference:
                                continue
                            key = (event.exchange.value, reference)
                            seen_executions.setdefault(key, event)
                        elif event.event_kind.value in {"position_increase", "position_reduction", "liquidation"}:
                            summaries.append(f"tracked {event.exchange.value} {event.event_kind.value.replace('_', ' ')} ({event.direction or 'direction unavailable'}; exchange-reported position context)")
                    positions = self.whale_repository.list_positions()
                    for position in positions:
                        if position.instrument.upper() != base or (position.exchange.value, position.wallet.casefold()) not in active:
                            continue
                        age = (now-position.observed_at).total_seconds()
                        if position.verified and 0 <= age <= max(900, self.whale_settings.refresh_interval_seconds * 3):
                            summaries.append(f"verified tracked {position.exchange.value} open position: {position.direction}, ${position.notional_usd:,.0f}" if position.notional_usd is not None else f"verified tracked {position.exchange.value} open position: {position.direction}; notional unavailable")
                    totals: dict[str, tuple[int, float, bool]] = {}
                    for (exchange, _), event in seen_executions.items():
                        count, notional, complete = totals.get(exchange, (0, 0.0, True))
                        totals[exchange] = (count + 1, notional + (event.notional_usd or 0.0),
                                            complete and event.notional_usd is not None)
                    for exchange, (count, notional, complete) in totals.items():
                        amount = f"${notional:,.0f} combined reported notional" if complete else "some reported notionals unavailable"
                        summaries.append(f"{count} tracked {exchange} executed trade(s), {amount}; trade direction is separate from position state")
                    for detail in list(dict.fromkeys(summaries))[:3]:
                        context.append("WHALE CONTEXT (tracked-account scope; contextual only, not independent trade executions): " + detail)
                except Exception as exc:
                    logger.warning("Whale context unavailable for %s: %s", symbol, type(exc).__name__)
        return tuple(context)

    async def _analyze_instrument(self, symbol: str, market_type: MarketType):
        adapter = None
        source = "binance_spot" if market_type == MarketType.CRYPTO else "twelvedata_fx"
        try:
            if market_type == MarketType.CRYPTO:
                from app.data.binance import BinanceMarketData
                adapter = BinanceMarketData()
                hourly = await adapter.fetch_klines(symbol, "1h", limit=200, completed_only=True)
                fifteen = await adapter.fetch_klines(symbol, "15m", limit=200, completed_only=True)
            else:
                from app.data.twelvedata import TwelveDataForex
                adapter = TwelveDataForex()
                hourly = await adapter.fetch_candles(symbol, "1h", outputsize=200, completed_only=True)
                fifteen = await adapter.fetch_candles(symbol, "15m", outputsize=200, completed_only=True)
            current = datetime.now(timezone.utc)
            config = StrategyConfig()
            for batch, timeframe, max_age in ((hourly, "1h", config.max_age_1h),
                                              (fifteen, "15m", config.max_age_15m)):
                issue = _batch_problem(batch, symbol=symbol, market_type=market_type,
                                       timeframe=timeframe, now=current, max_age=max_age)
                if issue or len(batch.candles) < config.minimum_bars:
                    self.repository.record_market_status(source=source, symbol=symbol,
                        market_type=market_type, timeframe=timeframe,
                        availability="stale" if issue and "stale" in issue else "unavailable",
                        as_of=batch.candles[-1].close_time if batch.candles else None,
                        received_at=batch.candles[-1].received_at if batch.candles else None,
                        reason=issue or "insufficient completed candle history", now=current)
                    return "skipped"
            if hourly.candles[-1].source != fifteen.candles[-1].source:
                for timeframe, batch in (("1h", hourly), ("15m", fifteen)):
                    latest = batch.candles[-1]
                    self.repository.record_market_status(source=source, symbol=symbol,
                        market_type=market_type, timeframe=timeframe, availability="unavailable",
                        as_of=latest.close_time, received_at=latest.received_at,
                        reason="required timeframes use different providers", now=current)
                return "skipped"
            for timeframe, batch in (("1h", hourly), ("15m", fifteen)):
                latest = batch.candles[-1]
                self.repository.record_market_status(source=source, symbol=symbol,
                    market_type=market_type, timeframe=timeframe, availability="available",
                    as_of=latest.close_time, received_at=latest.received_at, now=current)
            analysis = analyze_market(hourly=hourly, fifteen_minute=fifteen, now=current)
            analysis = replace(analysis, reasons=analysis.reasons + self._external_context(symbol, market_type, current))
            key = "baseline:" + symbol + ":" + ":".join(
                analysis.data_as_of.get(tf).isoformat() if analysis.data_as_of.get(tf) else "missing"
                for tf in ("1h", "15m")
            )
            self.repository.create_signal(signal_create_from_analysis(analysis), dedupe_key=key)
            return "generated"
        except Exception as exc:
            when = datetime.now(timezone.utc)
            for timeframe in ("1h", "15m"):
                self.repository.record_market_status(source=source, symbol=symbol, market_type=market_type,
                    timeframe=timeframe, availability="unavailable", reason=type(exc).__name__, now=when)
            return "failed"
        finally:
            if adapter is not None:
                await adapter.aclose()
