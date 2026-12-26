"""Optional single-owner loop for completed-candle signal and lifecycle processing."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
import os
import socket
import uuid
from datetime import datetime, timedelta, timezone

from app.analysis.precision import CONTEXTUAL_CONDITIONS, analyze_precision_market
from app.analysis.risk import (
    DEFAULT_RISK_PERCENT,
    PortfolioLimits,
    evaluate_portfolio,
    open_exposure_from_signals,
)
from app.data.crypto_universe import CryptoUniverse
from app.data.http import AsyncJSONClient
from app.data.market_collection import asset_class_for, derive_metrics
from app.data.market_hours import forex_market_state
from app.data.provider_budget import BudgetExhausted
from app.data.twelvedata_runtime import MarketClosed, forex_runtime
from app.models.market import MarketType
from app.predictions.service import assets_from_universe
from app.signals.models import SignalStatus
from app.signals.publication import PublicationCheck, assess_publication
from app.signals.repository import ActiveSignalConflict
from app.signals.service import evaluate_active_market_data, signal_create_from_analysis
from app.strategies.engine import (
    CRYPTO_WATCHLIST, FOREX_WATCHLIST, StrategyConfig, _batch_problem,
)

logger = logging.getLogger(__name__)


class SignalScheduler:
    def __init__(self, repository, notifier, *, interval_seconds: float = 300, lease_seconds: int = 180, forex_refresh_seconds: float | None = None, forex_symbol_interval_seconds: float | None = None, forex_session=None, news_repository=None, news_settings=None, whale_repository=None, whale_settings=None, universe: CryptoUniverse | None = None, collection=None, max_concurrency: int = 5, signal_cooldown_seconds: float = 0.0, prediction_service=None, prediction_interval_seconds: float = 300.0, quote_service=None, portfolio_limits: PortfolioLimits | None = None):
        if interval_seconds <= 0 or lease_seconds <= 0:
            raise ValueError("scheduler intervals must be positive")
        raw_forex_interval = (forex_refresh_seconds if forex_refresh_seconds is not None
                              else os.getenv("FOREX_REFRESH_SECONDS", "1800"))
        try:
            self.forex_refresh_seconds = float(raw_forex_interval)
        except (TypeError, ValueError) as exc:
            raise ValueError("forex refresh interval must be a number of seconds") from exc
        if self.forex_refresh_seconds <= 0:
            raise ValueError("forex refresh interval must be positive")
        raw_symbol_interval = (forex_symbol_interval_seconds if forex_symbol_interval_seconds is not None
                               else os.getenv("FOREX_SYMBOL_INTERVAL_SECONDS", "0"))
        try:
            self.forex_symbol_interval_seconds = float(raw_symbol_interval)
        except (TypeError, ValueError) as exc:
            raise ValueError("forex symbol interval must be a number of seconds") from exc
        if self.forex_symbol_interval_seconds < 0:
            raise ValueError("forex symbol interval must be nonnegative")
        # Injected so tests can pin the session; production uses the weekly FX rule.
        self.forex_session = forex_session or forex_market_state
        self.last_forex_refresh_at: datetime | None = None
        self.last_forex_status: str | None = None
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be positive")
        if signal_cooldown_seconds < 0:
            raise ValueError("signal cooldown must be nonnegative")
        self.repository = repository
        self.notifier = notifier
        # Every actionable signal must be confirmed against a live quote before
        # it is stored. Without a configured service the scheduler refuses to
        # publish rather than implying a stale setup is currently executable.
        self.quote_service = quote_service
        # Discovery is injected by the application. Without it the scheduler keeps
        # the historical fixed watchlist, so offline tests never touch a provider.
        self.universe = universe
        # Continuous market-data collection reuses the same candle requests and
        # never creates a separate scheduler or extra provider calls.
        self.collection = collection
        self._instrument_by_symbol: dict[str, str] = {}
        self._asset_class_by_symbol: dict[str, str] = {}
        self._collection_error_type: str | None = None
        self.last_collection: dict[str, object] | None = None
        # Predictions run after the signal scan and are independent of whether a
        # trade qualifies. They never create, loosen, or alter a signal.
        self.prediction_service = prediction_service
        if prediction_interval_seconds <= 0:
            raise ValueError("prediction refresh interval must be positive")
        self.prediction_interval_seconds = float(prediction_interval_seconds)
        # One shared BinanceSpot snapshot client per cycle step is not enough:
        # every symbol used to build (and close) a fresh HTTP client, so each
        # symbol paid a new TLS handshake on both candle requests. The client is
        # held on the scheduler and reused for every asset in a cycle.
        self._binance_http: AsyncJSONClient | None = None
        self._prediction_timeout_seconds = float(os.getenv("PREDICTION_REFRESH_TIMEOUT_SECONDS", "90"))
        self._last_prediction_refresh_at: datetime | None = None
        self.last_predictions: dict[str, object] | None = None
        self.last_horizons: dict[str, object] | None = None
        self.max_concurrency = int(max_concurrency)
        self.signal_cooldown_seconds = float(signal_cooldown_seconds)
        # Compile-time transparent portfolio limits (override with environment
        # variables or by passing PortfolioLimits in tests).
        self.portfolio_limits = portfolio_limits or PortfolioLimits.from_env()
        self._universe_symbols: set[str] = set()
        # Asset class per discovered symbol so tokenized metals are never
        # reported as plain crypto in the scanner output.
        self._last_signal_at: dict[str, datetime] = {}
        self.last_universe: dict[str, object] | None = None
        self.last_scan: dict[str, object] | None = None
        # Populated only inside run_once(). Each entry is the structured
        # condition evidence for one asset; WAIT entries stay here instead of
        # becoming permanent signal records.
        self._cycle_diagnostics: list[dict[str, object]] | None = None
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
            scan_started = now
            self._cycle_diagnostics = []
            universe = await self._refresh_universe(now)
            crypto_symbols = list(universe.symbols()) if universe is not None else list(CRYPTO_WATCHLIST)
            crypto_results = await self._scan_symbols(crypto_symbols, MarketType.CRYPTO,
                                                      concurrency=self.max_concurrency)
            if crypto_results is None:
                return {"status": "lease_lost"}
            forex_status = "not_attempted"
            forex_results: list[tuple[str, str]] = []
            market_closed = 0
            # Crypto always runs first and independently. The forex block is skipped
            # only after its own checks: either the weekly session is closed (data
            # cannot change) or the refresh cadence has not elapsed. Neither case
            # spends a metered provider credit.
            session = self.forex_session(now)
            if not session.get("open"):
                forex_status = "market_closed"
                market_closed = 1
            elif not self._forex_refresh_due(now):
                forex_status = "deferred"
            else:
                self.last_forex_refresh_at = now
                if self.forex_symbol_interval_seconds > 0:
                    scanned = await self._scan_symbols(
                        FOREX_WATCHLIST, MarketType.FOREX,
                        concurrency=min(2, self.max_concurrency),
                        interval_seconds=self.forex_symbol_interval_seconds)
                else:
                    scanned = await self._scan_symbols(
                        FOREX_WATCHLIST, MarketType.FOREX,
                        concurrency=min(2, self.max_concurrency))
                if scanned is None:
                    return {"status": "lease_lost"}
                forex_results = scanned
                statuses = {status for _, status in forex_results}
                if "budget_denied" in statuses:
                    forex_status = "budget_exhausted"
                elif "market_closed" in statuses:
                    forex_status = "market_closed"
                else:
                    forex_status = "scanned"
            results = crypto_results + forex_results
            counts = self._count_results(results)
            generated, skipped, failed = counts["generated"], counts["skipped"], counts["failed"]
            rejected, unavailable = counts["rejected"], counts["unavailable"]
            budget_denied = counts["budget_denied"]
            quote_unavailable = counts["quote_unavailable"]
            entry_invalidated = counts["entry_invalidated"]
            condition_stats = self._aggregate_conditions(self._cycle_diagnostics or [])
            # "Unavailable" assets never produced a trustworthy evaluation, so
            # they are excluded from the per-condition denominators. Discovery
            # skips count here too: those assets were found but never scanned,
            # so the cycle summary must not report them as zero.
            discovery_skipped = len(universe.skipped) if universe is not None else 0
            unavailable_total = (unavailable + skipped + failed + counts["market_closed"]
                                 + budget_denied + quote_unavailable + entry_invalidated
                                 + discovery_skipped)
            supported = universe.supported_count if universe is not None else len(crypto_symbols)
            discovered = universe.top100_count if universe is not None else len(crypto_symbols)
            skipped_details = [
                {"symbol": item.get("symbol"), "reason": item.get("reason"), "stage": "discovery"}
                for item in (universe.skipped if universe is not None else ())
            ][:500]
            try:
                status_rows = self.repository.market_status()
            except Exception:
                status_rows = []
            reason_by_symbol = {row["symbol"]: row.get("reason") for row in status_rows if row.get("reason")}
            for symbol, status in results:
                if status in {"skipped", "cooldown", "unavailable", "quote_unavailable", "entry_invalidated"}:
                    skipped_details.append({"symbol": symbol,
                                            "reason": reason_by_symbol.get(symbol) or status,
                                            "stage": "scan"})
            self.last_scan = {
                "started_at": scan_started.isoformat(),
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "universe_size": len(crypto_symbols) + len(FOREX_WATCHLIST),
                "crypto_targets": len(crypto_symbols),
                "forex_targets": len(FOREX_WATCHLIST),
                "discovered": discovered,
                "supported": supported,
                "universe_supported": supported,
                "universe_stale": bool(universe.stale) if universe is not None else bool(
                    self.last_universe and self.last_universe.get("stale")),
                "discovery_error": universe.error if universe is not None else (
                    self.last_universe or {}).get("error"),
                "attempted": len(results),
                # Only assets that actually reached an evaluation count as scanned;
                # skipped assets had stale/incomplete data and were never evaluated.
                "successfully_scanned": generated + rejected,
                "generated": generated, "rejected": rejected, "skipped": skipped, "failed": failed,
                "market_closed": market_closed, "budget_denied": budget_denied,
                "quote_unavailable": quote_unavailable, "entry_invalidated": entry_invalidated,
                "cooldown": counts["cooldown"],
                "assets_scanned": generated + rejected,
                "failed_assets": failed,
                "skipped_assets": skipped + counts["cooldown"],
                "actionable": generated,
                "rejected_candidates": rejected,
                "unavailable_assets": unavailable_total,
                "discovery_skipped": discovery_skipped,
                "condition_stats": condition_stats,
                "failed_symbols": [symbol for symbol, status in results if status == "failed"][:100],
                "skipped_symbols": [symbol for symbol, status in results
                                    if status in {"skipped", "cooldown", "unavailable",
                                                 "quote_unavailable", "entry_invalidated"}][:100],
                "skipped_details": skipped_details,
            }
            try:
                scan_id = self.repository.record_scan_diagnostics(
                    started_at=scan_started, completed_at=datetime.now(timezone.utc),
                    attempted=len(results), assets_scanned=generated + rejected,
                    actionable=generated, rejected=rejected, unavailable=unavailable_total,
                    condition_stats=condition_stats, discovered=discovered, supported=supported,
                    skipped=skipped + counts["cooldown"], failed=failed,
                    discovery_skipped=discovery_skipped, skipped_details=skipped_details)
                # Per-asset view of the same cycle. Without it the scanner can
                # only report counts, not which market failed which condition.
                self.repository.replace_scan_results(
                    scan_id=scan_id, scanned_at=datetime.now(timezone.utc),
                    rows=self._scan_rows(crypto_results, forex_results, universe,
                                         reason_by_symbol))
            except Exception as exc:
                logger.warning("Scan diagnostics could not be stored: %s", type(exc).__name__)
            await self._record_collection_cycle(scan_started, results, universe)
            if self.prediction_service is not None:
                await self._refresh_predictions(universe, datetime.now(timezone.utc))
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
                               "generated": generated, "rejected": rejected,
                               "skipped": skipped, "failed": failed,
                               "market_closed": market_closed, "budget_denied": budget_denied,
                               "notification_failed": int(notification_error is not None)}
            self.last_forex_status = forex_status
            if failed or notification_error:
                self.last_error_type = "InstrumentUpdateFailed" if failed else notification_error
            else:
                self.last_success_at = completed
                self.last_error_type = None
            return {"status": "completed", "generated": generated, "skipped": skipped, "failed": failed}

    async def _refresh_universe(self, now: datetime):
        """Refresh the dynamic ranking. Failure falls back to the fixed watchlist."""
        if self.universe is None:
            self._universe_symbols = set(CRYPTO_WATCHLIST)
            self.last_universe = {"source": "static_watchlist", "as_of": now.isoformat(),
                                 "supported_count": len(CRYPTO_WATCHLIST), "stale": False,
                                 "error": None}
            return None
        try:
            snapshot = await self.universe.refresh(now=now)
        except Exception as exc:
            # Discovery is a ranking input, not a trading entitlement. Keep the
            # cycle alive on the fixed watchlist and record why discovery failed.
            self._universe_symbols = set(CRYPTO_WATCHLIST)
            self.last_universe = {"source": "coingecko+binance_spot", "as_of": None,
                                 "supported_count": 0, "stale": True,
                                 "error": type(exc).__name__}
            logger.warning("Crypto universe refresh failed: %s", type(exc).__name__)
            return None
        # Include tokenized metals such as XAUT/USDT: they are scanned through the
        # same crypto adapter and must pass the strategy's universe validation.
        self._universe_symbols = {asset.symbol for asset in snapshot.scan_targets()}
        self._asset_class_by_symbol = {asset.symbol: asset.asset_class
                                       for asset in snapshot.scan_targets()}
        self._instrument_by_symbol = {asset.symbol: asset.instrument_id
                                      for asset in snapshot.scan_targets()}
        self.last_universe = {"source": snapshot.source, "as_of": snapshot.as_of.isoformat(),
                             "discovered_count": snapshot.top100_count,
                             "supported_count": snapshot.supported_count,
                             "stale": snapshot.stale, "error": snapshot.error}
        return snapshot

    async def _scan_symbols(self, symbols, market_type: MarketType, *, concurrency: int,
                            interval_seconds: float = 0.0):
        """Scan instruments with bounded concurrency and per-symbol isolation."""
        semaphore = asyncio.Semaphore(max(1, concurrency))
        lease_lost = False

        async def one(symbol: str) -> tuple[str, str]:
            nonlocal lease_lost
            async with semaphore:
                # Renew ownership between provider operations. A stopped process
                # leaves only a bounded lease, while a live slow cycle keeps it.
                if not self.repository.acquire_scheduler_lease(
                        self.owner_id, lease_seconds=self.lease_seconds):
                    lease_lost = True
                    return symbol, "lease_lost"
                try:
                    return symbol, await self._analyze_instrument(symbol, market_type)
                except Exception as exc:
                    logger.warning("Instrument scan failed for %s: %s", symbol, type(exc).__name__)
                    await self._record_collection_status(
                        symbol, market_type, "failed", reason=type(exc).__name__,
                        error_type=type(exc).__name__,
                        provider=("binance_spot" if market_type == MarketType.CRYPTO
                                  else "twelvedata_fx"),
                        now=datetime.now(timezone.utc))
                    return symbol, "failed"

        if interval_seconds > 0:
            results: list[tuple[str, str]] = []
            for index, symbol in enumerate(symbols):
                if index:
                    await asyncio.sleep(interval_seconds)
                results.append(await one(symbol))
                if lease_lost:
                    break
        else:
            results = await asyncio.gather(*(one(symbol) for symbol in symbols))
        return None if lease_lost else list(results)

    def _scan_rows(self, crypto_results, forex_results, universe, reason_by_symbol) -> list[dict]:
        """One honest row per discovered instrument for the retained scan view.

        Rows carry the decision status, the failed entry condition, and the
        recorded reason. Anything the cycle could not evaluate is labelled
        unavailable with the provider reason instead of being inferred.
        """
        diagnostics = {entry.get("symbol"): entry for entry in (self._cycle_diagnostics or [])}
        # Derive the class from the snapshot in hand rather than from state set
        # by another method, so the labelling survives any call order.
        asset_class_by_symbol = dict(self._asset_class_by_symbol)
        try:
            asset_class_by_symbol.update({asset.symbol: asset.asset_class
                                          for asset in universe.scan_targets()})
        except AttributeError:
            pass
        rows: list[dict] = []
        if universe is not None:
            for item in universe.skipped:
                rows.append({"symbol": item.get("symbol") or "unknown", "market_type": "crypto",
                             "asset_class": "crypto", "status": "unavailable",
                             "reason": item.get("reason") or "no verified Binance Spot pair"})
        for results, market in ((crypto_results, MarketType.CRYPTO), (forex_results, MarketType.FOREX)):
            for symbol, status in results:
                entry = diagnostics.get(symbol) or {}
                rows.append({
                    "symbol": symbol, "market_type": market.value,
                    "asset_class": asset_class_by_symbol.get(symbol, market.value),
                    "status": status,
                    "direction": entry.get("direction"),
                    "failed_condition": entry.get("failed_condition"),
                    "reason": (entry.get("reason") if status == "rejected"
                               else reason_by_symbol.get(symbol)) if status != "generated" else None,
                })
        return rows

    @staticmethod
    def _count_results(results) -> dict[str, int]:
        counts = {"generated": 0, "rejected": 0, "skipped": 0, "failed": 0,
                  "unavailable": 0, "market_closed": 0, "budget_denied": 0, "cooldown": 0,
                  "quote_unavailable": 0, "entry_invalidated": 0}
        for _, status in results:
            if status in counts:
                counts[status] += 1
        return counts

    @staticmethod
    def _aggregate_conditions(entries) -> dict[str, dict[str, object]]:
        """Aggregate per-condition pass/fail counts from one scan cycle."""
        stats = {key: {"label": label, "passed": 0, "failed": 0, "not_evaluated": 0}
                 for key, label in CONTEXTUAL_CONDITIONS}
        for entry in entries:
            conditions = entry.get("conditions") or {}
            for key in stats:
                status = conditions.get(key, "not_evaluated")
                if status not in ("passed", "failed", "not_evaluated"):
                    status = "not_evaluated"
                stats[key][status] += 1
        return stats

    async def _publication_check(self, analysis, now: datetime) -> PublicationCheck:
        """Confirm the plan against the latest quote; never assume it is live."""
        plan = analysis.plan
        if plan is None:
            return PublicationCheck(actionable=False, entry_status="entry_invalidated",
                                    reason="The analysis produced no risk plan to validate.")
        if self.quote_service is None:
            return PublicationCheck(actionable=False, entry_status="quote_unavailable",
                                    reason="No quote service is configured, so live price and freshness could not be verified.")
        try:
            quote = await self.quote_service.get_quote(analysis.symbol, market=analysis.market_type.value, now=now)
        except Exception as exc:
            # Provider details can carry request context; keep only the type.
            return PublicationCheck(actionable=False, entry_status="quote_unavailable",
                                    reason=f"The live quote request failed ({type(exc).__name__}).")
        return assess_publication(
            direction=analysis.direction.value, entry_low=plan.entry_low, entry_high=plan.entry_high,
            stop_loss=plan.stop_loss, target1=plan.target1, quote=quote, now=now,
            market_type=analysis.market_type,
        )

    def _record_publication(self, record, publication: PublicationCheck) -> None:
        """Persist the authorising quote once per signal (dedupe replays keep the first)."""
        try:
            if self.repository.publication(record.signal_id) is not None:
                return
            self.repository.record_publication(
                record.signal_id, provider=publication.provider or record.provider,
                quote_price=publication.quote_price, quote_timestamp=publication.quote_timestamp,
                quote_received_at=publication.quote_received_at,
                quote_age_seconds=publication.quote_age_seconds,
                entry_status=publication.entry_status, actionable=publication.actionable,
                reason=publication.reason, checked_at=datetime.now(timezone.utc),
            )
        except Exception as exc:
            logger.warning("Publication check could not be stored: %s", type(exc).__name__)

    async def _refresh_predictions(self, universe, now: datetime) -> None:
        """Best-effort prediction refresh; never fails the signal cycle."""
        if (self._last_prediction_refresh_at is not None
                and (now - self._last_prediction_refresh_at).total_seconds()
                < self.prediction_interval_seconds):
            return
        self._last_prediction_refresh_at = now
        try:
            assets = assets_from_universe(universe)
            # A slow prediction provider must not delay the whole cycle. The
            # deadline stops the refresh; stored predictions stay valid.
            self.last_predictions = await asyncio.wait_for(
                self.prediction_service.refresh(assets, now=now),
                timeout=self._prediction_timeout_seconds)
            refresh_horizons = getattr(self.prediction_service, "refresh_horizons", None)
            if callable(refresh_horizons):
                try:
                    self.last_horizons = await asyncio.wait_for(
                        refresh_horizons(assets, now=now),
                        timeout=self._prediction_timeout_seconds)
                except Exception as exc:
                    self.last_horizons = {"checked_at": now.isoformat(),
                                          "error": type(exc).__name__}
                    logger.warning("Horizon prediction refresh failed: %s",
                                   type(exc).__name__)
        except asyncio.TimeoutError:
            self.last_predictions = {"checked_at": now.isoformat(), "error": "Timeout"}
            logger.warning("Prediction refresh timed out after %ss", self._prediction_timeout_seconds)
        except Exception as exc:
            self.last_predictions = {"checked_at": now.isoformat(),
                                     "error": type(exc).__name__}
            logger.warning("Prediction refresh failed: %s", type(exc).__name__)

    def _asset_class(self, symbol: str, market_type: MarketType) -> str:
        """Same category for metrics and cycle counts, including spot metals."""
        return asset_class_for(symbol, market_type,
                               self._asset_class_by_symbol.get(symbol))

    async def _record_asset_metrics(self, symbol: str, market_type: MarketType,
                                    hourly, fifteen, now: datetime) -> None:
        """Store derived market metrics from candles already fetched for the scan."""
        if self.collection is None:
            return
        try:
            metrics = derive_metrics(
                symbol, market_type, asset_class=self._asset_class(symbol, market_type),
                instrument_id=self._instrument_by_symbol.get(symbol),
                hourly=hourly, fifteen=fifteen, now=now,
                stale_after_seconds=getattr(self.collection, "stale_after_seconds", None))
        except Exception as exc:
            self._collection_error_type = "MetricsDerivationFailed"
            logger.warning("Market metrics could not be derived for %s: %s",
                           symbol, type(exc).__name__)
            return
        try:
            writer = getattr(self.collection, "record_metrics_async", None)
            if callable(writer):
                await writer(metrics)
            else:
                await asyncio.to_thread(self.collection.record_metrics, metrics)
        except Exception as exc:
            self._collection_error_type = "MetricsStorageFailed"
            # Metrics are supplementary; a storage issue must not fail the scan.
            logger.warning("Market metrics could not be recorded for %s: %s",
                           symbol, type(exc).__name__)

    async def _record_collection_status(self, symbol: str, market_type: MarketType,
                                        status: str, *, reason: str | None,
                                        error_type: str | None, provider: str,
                                        now: datetime) -> None:
        """Record failed/stale/unavailable state so old data is never shown as fresh."""
        if self.collection is None:
            return
        writer = getattr(self.collection, "record_status_async", None)
        sync_writer = getattr(self.collection, "record_status", None)
        if not callable(writer) and not callable(sync_writer):
            return
        kwargs = dict(
            market_type=market_type.value, symbol=symbol,
            asset_class=self._asset_class(symbol, market_type),
            instrument_id=self._instrument_by_symbol.get(symbol), provider=provider,
            status=status, reason=reason, error_type=error_type, now=now,
        )
        try:
            if callable(writer):
                await writer(**kwargs)
            else:
                await asyncio.to_thread(sync_writer, **kwargs)
            if status == "failed" and error_type:
                # Keep the real provider error for the cycle summary instead of a
                # generic failure label.
                self._collection_error_type = error_type
        except Exception as exc:
            self._collection_error_type = "StatusStorageFailed"
            logger.warning("Market collection status could not be recorded for %s: %s",
                           symbol, type(exc).__name__)

    async def _record_collection_cycle(self, started: datetime, results, universe) -> None:
        if self.collection is None:
            return
        try:
            counts = self._count_results(results)
            by_class: dict[str, int] = {}
            # These statuses all ran on fresh candles, so metrics were recorded.
            collected_statuses = {"generated", "rejected", "unavailable",
                                  "quote_unavailable", "entry_invalidated"}
            for symbol, status in results:
                if status not in collected_statuses:
                    continue
                market_type = (MarketType.FOREX if symbol in FOREX_WATCHLIST
                               else MarketType.CRYPTO)
                asset_class = self._asset_class(symbol, market_type)
                by_class[asset_class] = by_class.get(asset_class, 0) + 1
            collected = sum(by_class.values())
            unavailable = len(results) - collected
            cycle_error = self._collection_error_type
            if cycle_error is None and counts["failed"] > 0:
                cycle_error = "ProviderRequestFailed"
            self._collection_error_type = None
            kwargs = dict(
                started_at=started, completed_at=datetime.now(timezone.utc),
                attempted=len(results), collected=collected,
                unavailable=unavailable - counts["failed"] - counts["market_closed"] - counts["budget_denied"],
                failed=counts["failed"],
                skipped=counts["market_closed"] + counts["budget_denied"],
                crypto_collected=by_class.get("crypto", 0),
                forex_collected=by_class.get("forex", 0),
                metals_collected=by_class.get("metals", 0),
                universe_discovered=(universe.top100_count if universe is not None else 0),
                universe_supported=(universe.supported_count if universe is not None else 0),
                error_type=cycle_error,
            )
            writer = getattr(self.collection, "record_cycle_async", None)
            if callable(writer):
                cycle_id = await writer(**kwargs)
            else:
                cycle_id = await asyncio.to_thread(self.collection.record_cycle, **kwargs)
            self.last_collection = {"cycle_id": cycle_id, "collected": collected,
                                    "attempted": len(results), "error_type": cycle_error}
        except Exception as exc:
            logger.warning("Market collection cycle could not be recorded: %s", type(exc).__name__)

    def _forex_refresh_due(self, now: datetime) -> bool:
        if self.last_forex_refresh_at is None:
            return True
        return (now - self.last_forex_refresh_at).total_seconds() >= self.forex_refresh_seconds

    def monitoring_status(self) -> dict[str, object]:
        stamp = lambda value: value.isoformat() if value else None
        return {"last_attempt_at": stamp(self.last_attempt_at),
                "last_success_at": stamp(self.last_success_at),
                "last_completed_at": stamp(self.last_completed_at),
                "last_error_type": self.last_error_type,
                "cycle_count": self.cycle_count,
                "failed_instrument_count": self.failed_instrument_count,
                "notification_failure_count": self.notification_failure_count,
                "last_cycle": self.last_cycle,
                "forex_refresh_interval_seconds": self.forex_refresh_seconds,
                "forex_symbol_interval_seconds": self.forex_symbol_interval_seconds,
                "last_forex_refresh_at": stamp(self.last_forex_refresh_at),
                "forex_status": self.last_forex_status,
                "last_scan": self.last_scan,
                "last_universe": self.last_universe,
                "last_collection": (self.collection.status() if self.collection is not None
                                    else self.last_collection),
                "predictions": self.last_predictions,
                "horizon_predictions": self.last_horizons}

    def _fresh_news_headlines(self, symbol: str, market_type: MarketType, now: datetime) -> tuple[str, ...]:
        """Return fresh instrument-matched titles for the contextual analyst."""
        if market_type != MarketType.CRYPTO:
            return ()
        base = symbol.split("/", 1)[0].upper()
        news_ids = {"BTC": "coingecko:bitcoin", "ETH": "coingecko:ethereum",
                    "SOL": "coingecko:solana", "BNB": "coingecko:binancecoin"}
        news_id = news_ids.get(base)
        if not (self.news_repository is not None and self.news_settings is not None
                and self.news_settings.enabled and news_id):
            return ()
        try:
            items, _ = self.news_repository.list_events(now=now,
                stale_after_hours=self.news_settings.stale_after_hours,
                instrument_id=news_id, freshness="fresh", since=now-timedelta(hours=6), limit=3)
            return tuple(item.title for item in items)
        except Exception as exc:
            logger.warning("News headlines unavailable for %s: %s", symbol, type(exc).__name__)
            return ()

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

    @staticmethod
    async def _fetch_pair(first, second):
        """Await two independent candle reads; surface the first failure in order."""
        results = await asyncio.gather(first, second, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return results[0], results[1]

    async def _shared_binance_http(self) -> AsyncJSONClient:
        if self._binance_http is None:
            self._binance_http = AsyncJSONClient(timeout=10.0, max_retries=1, backoff_cap=2.0, deadline_seconds=25.0)
        return self._binance_http

    async def _analyze_instrument(self, symbol: str, market_type: MarketType):
        # A per-symbol cooldown avoids re-downloading the same candles every cycle.
        # The durable per-candle dedupe key remains the final idempotency guard.
        started = datetime.now(timezone.utc)
        if self.signal_cooldown_seconds > 0:
            previous = self._last_signal_at.get(symbol)
            if previous is not None and 0 <= (started - previous).total_seconds() < self.signal_cooldown_seconds:
                return "cooldown"
        adapter = None
        source = "binance_spot" if market_type == MarketType.CRYPTO else "twelvedata_fx"
        config = StrategyConfig()
        # Both providers include the still-forming interval in the requested size.
        # Ask for one extra bar so dropping it still leaves the EMA 200 warmup.
        size = config.minimum_bars + 1
        try:
            if market_type == MarketType.CRYPTO:
                from app.data.binance import BinanceMarketData
                try:
                    adapter = BinanceMarketData(http_client=await self._shared_binance_http())
                except TypeError:
                    adapter = BinanceMarketData()
                # Both timeframes are independent reads of the same symbol, so
                # fetch them together. Same request count, half the wait.
                hourly, fifteen = await self._fetch_pair(
                    adapter.fetch_klines(symbol, "1h", limit=size, completed_only=True),
                    adapter.fetch_klines(symbol, "15m", limit=size, completed_only=True))
            else:
                # Shared governor: market-hours gate, completed-window cache and the
                # centralized Twelve Data budget all apply before any HTTP request.
                adapter = forex_runtime()
                hourly, fifteen = await self._fetch_pair(
                    adapter.fetch_candles(symbol, "1h", outputsize=size, completed_only=True),
                    adapter.fetch_candles(symbol, "15m", outputsize=size, completed_only=True))
            current = datetime.now(timezone.utc)
            for batch, timeframe, max_age in ((hourly, "1h", config.max_age_1h),
                                              (fifteen, "15m", config.max_age_15m)):
                issue = _batch_problem(batch, symbol=symbol, market_type=market_type,
                                       timeframe=timeframe, now=current, max_age=max_age)
                if issue or len(batch.candles) < config.minimum_bars:
                    problem = issue or "insufficient completed candle history"
                    stale = bool(issue and "stale" in issue)
                    self.repository.record_market_status(source=source, symbol=symbol,
                        market_type=market_type, timeframe=timeframe,
                        availability="stale" if stale else "unavailable",
                        as_of=batch.candles[-1].close_time if batch.candles else None,
                        received_at=batch.candles[-1].received_at if batch.candles else None,
                        reason=problem, now=current)
                    await self._record_collection_status(
                        symbol, market_type, "stale" if stale else "unavailable",
                        reason=problem,
                        error_type=("StaleMarketData" if stale else
                                    "InsufficientCandleHistory" if not issue else
                                    "MarketDataUnavailable"),
                        provider=source, now=current)
                    return "skipped"
            if hourly.candles[-1].source != fifteen.candles[-1].source:
                for timeframe, batch in (("1h", hourly), ("15m", fifteen)):
                    latest = batch.candles[-1]
                    self.repository.record_market_status(source=source, symbol=symbol,
                        market_type=market_type, timeframe=timeframe, availability="unavailable",
                        as_of=latest.close_time, received_at=latest.received_at,
                        reason="required timeframes use different providers", now=current)
                await self._record_collection_status(
                    symbol, market_type, "unavailable",
                    reason="required timeframes use different providers",
                    error_type="ProviderMismatch", provider=source, now=current)
                return "skipped"
            for timeframe, batch in (("1h", hourly), ("15m", fifteen)):
                latest = batch.candles[-1]
                self.repository.record_market_status(source=source, symbol=symbol,
                    market_type=market_type, timeframe=timeframe, availability="available",
                    as_of=latest.close_time, received_at=latest.received_at, now=current)
            await self._record_asset_metrics(symbol, market_type, hourly, fifteen, current)
            analysis_kwargs = {"hourly": hourly, "fifteen_minute": fifteen, "now": current}
            if market_type == MarketType.CRYPTO and symbol not in CRYPTO_WATCHLIST:
                # Dynamically discovered symbols are validated against the last
                # refreshed supported universe instead of a hard-coded list.
                analysis_kwargs["universe"] = self._universe_symbols
            headlines = self._fresh_news_headlines(symbol, market_type, current)
            if headlines:
                analysis_kwargs["news_context"] = headlines
            analysis = analyze_precision_market(**analysis_kwargs)
            analysis = replace(analysis, reasons=analysis.reasons + self._external_context(symbol, market_type, current))
            if self._cycle_diagnostics is not None:
                # Show the decision reason, not the generic first trace line.
                contextual = getattr(analysis, "contextual", None)
                reason_text = (getattr(contextual, "decision_reason", None)
                               or (analysis.reasons[0] if analysis.reasons else None))
                self._cycle_diagnostics.append({
                    "symbol": symbol,
                    "market_type": market_type.value,
                    "direction": analysis.direction.value,
                    "reason": reason_text,
                    "failed_condition": analysis.failed_condition or next(
                        (check.key for check in analysis.diagnostics if check.status == "failed"), None),
                    "conditions": {check.key: check.status for check in analysis.diagnostics},
                })
            if analysis.direction.value == "WAIT":
                # WAIT evaluations are diagnostics, not trading signals. Keep the
                # evidence in the scan aggregate and never create a signal record
                # (or notify) for a setup that has no valid entry/risk plan.
                evaluated = any(check.status != "not_evaluated" for check in analysis.diagnostics)
                return "rejected" if evaluated else "unavailable"
            # A replay of the exact same completed candles is idempotent: return
            # the already-stored signal instead of rejecting it as a duplicate.
            key = "baseline:" + symbol + ":" + ":".join(
                analysis.data_as_of.get(tf).isoformat() if analysis.data_as_of.get(tf) else "missing"
                for tf in ("1h", "15m")
            )
            try:
                replayed = self.repository.signal_for_dedupe_key(key)
            except Exception:
                replayed = None
            if replayed is not None:
                return "generated"
            # Portfolio-level safeguards: block a new position when open exposure
            # would exceed the configured transparent limits.
            open_signals = []
            try:
                open_signals = self.repository.active_signals()
            except Exception:
                open_signals = []
            # One active, unexpired setup per symbol and market. This blocks a new
            # signal on the next 15m candle while the previous setup is still live.
            active_same = next((
                signal for signal in open_signals
                if signal.symbol == symbol
                and str(getattr(signal.market_type, "value", signal.market_type)) == market_type.value
                and str(getattr(signal.status, "value", signal.status)) == SignalStatus.ACTIVE.value
                and getattr(signal, "expires_at", current) > current
                and str(getattr(signal.direction, "value", signal.direction)) in ("LONG", "SHORT")
            ), None)
            if active_same is not None:
                if self._cycle_diagnostics:
                    for entry in reversed(self._cycle_diagnostics):
                        if entry.get("symbol") == symbol:
                            entry["reason"] = f"An active setup already exists for {symbol} ({active_same.signal_id})."
                            entry["failed_condition"] = "duplicate_active"
                            break
                return "rejected"
            if True:
                profile = analysis.plan.risk_profile if analysis.plan is not None else None
                defaults = (profile or {}).get("account_defaults") if isinstance(profile, dict) else None
                proposed_risk = float(defaults.get("risk_percent", DEFAULT_RISK_PERCENT)) if isinstance(defaults, dict) else DEFAULT_RISK_PERCENT
                portfolio = evaluate_portfolio(
                    proposed_symbol=symbol,
                    proposed_direction=analysis.direction.value,
                    open_positions=open_exposure_from_signals(open_signals),
                    limits=self.portfolio_limits,
                    proposed_risk_percent=proposed_risk,
                    market_type=market_type.value,
                )
                if not portfolio.allowed:
                    reason = "Portfolio exposure limit: " + "; ".join(portfolio.reasons)
                    if self._cycle_diagnostics:
                        for entry in reversed(self._cycle_diagnostics):
                            if entry.get("symbol") == symbol:
                                entry["reason"] = reason
                                entry["failed_condition"] = "portfolio_limit"
                                break
                    return "rejected"
            # The plan was built from a closed candle, which may already be up to
            # a minute and a half old by the time the scan reaches this symbol.
            # Confirm the setup against the live quote before persisting it.
            publication = await self._publication_check(analysis, current)
            if not publication.actionable:
                return "entry_invalidated" if publication.entry_status == "entry_invalidated" else "quote_unavailable"
            try:
                record = self.repository.create_signal(
                    signal_create_from_analysis(analysis), dedupe_key=key, require_no_active=True)
            except ActiveSignalConflict:
                if self._cycle_diagnostics:
                    for entry in reversed(self._cycle_diagnostics):
                        if entry.get("symbol") == symbol:
                            entry["reason"] = f"An active setup already exists for {symbol}."
                            entry["failed_condition"] = "duplicate_active"
                            break
                return "rejected"
            self._record_publication(record, publication)
            self._last_signal_at[symbol] = current
            return "generated"
        except MarketClosed:
            # Expected weekend outcome: no stored status churn and not a failure, so
            # health reports "closed" rather than a persistent provider error.
            return "market_closed"
        except BudgetExhausted:
            # The governor refused the request before any HTTP call was made.
            return "budget_denied"
        except Exception as exc:
            when = datetime.now(timezone.utc)
            for timeframe in ("1h", "15m"):
                self.repository.record_market_status(source=source, symbol=symbol, market_type=market_type,
                    timeframe=timeframe, availability="unavailable", reason=type(exc).__name__, now=when)
            await self._record_collection_status(
                symbol, market_type, "failed", reason=type(exc).__name__,
                error_type=type(exc).__name__, provider=source, now=when)
            return "failed"
        finally:
            if adapter is not None:
                await adapter.aclose()
