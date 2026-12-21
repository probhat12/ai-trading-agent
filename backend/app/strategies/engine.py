"""Rule-based 1h trend / 15m confirmation strategy. Never places orders."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from math import isfinite
from typing import Any, Collection, Mapping, MutableMapping

from app.indicators.technical import IndicatorSnapshot, _CandleWindowKey, analyze_candles
from app.models.market import CandleBatch, MarketType, OHLCVCandle, timeframe_delta


CRYPTO_WATCHLIST = ("BTC/USDT", "ETH/USDT", "SOL/USDT", "BNB/USDT")
# XAU/USD and XAG/USD are Twelve Data spot-metal references, distinct from
# tokenized gold XAUT/USDT. They share the forex adapter and are classified as metals.
FOREX_WATCHLIST = ("EUR/USD", "GBP/USD", "USD/JPY", "AUD/USD", "USD/CAD", "USD/CHF", "XAU/USD", "XAG/USD")
METAL_BASES = frozenset({"XAG", "XAU", "XAUT", "XPT", "XPD"})


class DecisionDirection(StrEnum):
    LONG = "LONG"
    SHORT = "SHORT"
    WAIT = "WAIT"


@dataclass(frozen=True)
class StrategyConfig:
    min_risk_reward: float = 1.5
    stop_atr_multiple: float = 1.5
    entry_zone_atr: float = 0.1
    structure_buffer_atr: float = 0.1
    max_atr_percent_crypto: float = 0.04
    max_atr_percent_forex: float = 0.01
    weak_relative_volume_threshold: float = 0.5
    minimum_bars: int = 200
    use_5m_entry_refinement: bool = False
    max_age_1h: timedelta = timedelta(hours=3)
    max_age_15m: timedelta = timedelta(minutes=45)
    max_age_5m: timedelta = timedelta(minutes=15)

    def __post_init__(self) -> None:
        if not isfinite(self.min_risk_reward) or self.min_risk_reward <= 0:
            raise ValueError("min_risk_reward must be finite and positive")
        if self.stop_atr_multiple <= 0 or self.entry_zone_atr < 0 or self.structure_buffer_atr < 0:
            raise ValueError("ATR multipliers must be nonnegative and stop distance positive")
        if not all(isfinite(x) and x > 0 for x in (self.stop_atr_multiple, self.max_atr_percent_crypto, self.max_atr_percent_forex)):
            raise ValueError("stop and maximum ATR multipliers must be finite and positive")
        if not isfinite(self.entry_zone_atr) or not isfinite(self.structure_buffer_atr) or self.entry_zone_atr < 0 or self.structure_buffer_atr < 0:
            raise ValueError("entry and structure buffers must be finite and nonnegative")
        if not isfinite(self.weak_relative_volume_threshold) or self.weak_relative_volume_threshold < 0:
            raise ValueError("weak volume threshold must be finite and nonnegative")
        if any(age.total_seconds() <= 0 for age in (self.max_age_1h, self.max_age_15m, self.max_age_5m)):
            raise ValueError("freshness limits must be positive")
        if self.minimum_bars < 200:
            raise ValueError("minimum_bars cannot be less than the EMA 200 warmup")


@dataclass(frozen=True)
class SignalPlan:
    entry_low: float
    entry_high: float
    stop_loss: float
    target1: float
    target2: float
    risk_per_unit: float
    reward_risk: float
    target2_reward_risk: float
    # Optional risk-management fields added for the production signal pipeline.
    # Defaults keep existing positional construction compatible.
    target3: float | None = None
    target3_reward_risk: float | None = None
    stop_explanation: str = ""
    stop_source: str = ""
    stop_distance_percent: float | None = None
    stop_atr_multiple: float | None = None
    net_reward_risk: float | None = None
    net_target2_reward_risk: float | None = None
    net_target3_reward_risk: float | None = None
    target1_source: str = ""
    target2_source: str = ""
    target3_source: str = ""
    round_trip_cost_rate: float | None = None
    risk_profile: dict[str, Any] | None = None


# Entry conditions reported per asset so the scanner can publish pass/fail
# diagnostics without persisting WAIT decisions as trading signals.
DIAGNOSTIC_CONDITIONS: tuple[tuple[str, str], ...] = (
    ("trend_1h", "1H trend"),
    ("confirmation_15m", "15M confirmation"),
    ("ema20_ema50_alignment", "15M EMA20/EMA50 alignment"),
    ("rsi_range", "15M RSI range"),
    ("macd_direction", "15M MACD direction"),
    ("volatility", "15M volatility"),
    ("volume", "15M relative volume"),
    ("risk_reward", "Risk/reward"),
)
_CONDITION_LABELS = dict(DIAGNOSTIC_CONDITIONS)


def _diagnostics(**statuses: tuple[str, str]) -> tuple["ConditionCheck", ...]:
    """Build the ordered condition list; omitted conditions are not evaluated."""
    return tuple(
        ConditionCheck(key=key, label=label, status=statuses.get(key, ("not_evaluated", ""))[0],
                       detail=statuses.get(key, ("not_evaluated", ""))[1])
        for key, label in DIAGNOSTIC_CONDITIONS
    )


@dataclass(frozen=True)
class ConditionCheck:
    key: str
    label: str
    status: str
    detail: str = ""


@dataclass(frozen=True)
class AnalysisResult:
    symbol: str
    market_type: MarketType
    direction: DecisionDirection
    strategy_name: str
    generated_at: datetime
    trend_1h: str | None
    indicators: Mapping[str, IndicatorSnapshot]
    data_sources: Mapping[str, str]
    data_as_of: Mapping[str, datetime]
    data_age_seconds: Mapping[str, float]
    reasons: tuple[str, ...]
    invalidation_conditions: tuple[str, ...]
    plan: SignalPlan | None = None
    diagnostics: tuple[ConditionCheck, ...] = ()
    failed_condition: str | None = None
    # Full contextual assessment when the contextual analyst produced this result.
    contextual: object | None = None


def _wait(
    symbol: str,
    market_type: MarketType,
    now: datetime,
    reason: str,
    *,
    indicators: Mapping[str, IndicatorSnapshot] | None = None,
    sources: Mapping[str, str] | None = None,
    as_of: Mapping[str, datetime] | None = None,
    ages: Mapping[str, float] | None = None,
    trend: str | None = None,
    diagnostics: tuple[ConditionCheck, ...] | None = None,
) -> AnalysisResult:
    checks = diagnostics if diagnostics is not None else _diagnostics()
    failed = next((check.key for check in checks if check.status == "failed"), None)
    return AnalysisResult(
        symbol=symbol,
        market_type=market_type,
        direction=DecisionDirection.WAIT,
        strategy_name="multi_timeframe_trend_confirmation_v1",
        generated_at=now,
        trend_1h=trend,
        indicators=indicators or {},
        data_sources=sources or {},
        data_as_of=as_of or {},
        data_age_seconds=ages or {},
        reasons=(reason,),
        invalidation_conditions=("No trade plan exists while the decision is WAIT.",),
        diagnostics=checks,
        failed_condition=failed,
    )


def _market_for_symbol(symbol: str, universe: Collection[str] | None = None) -> MarketType | None:
    if symbol in CRYPTO_WATCHLIST or (universe is not None and symbol in universe):
        return MarketType.CRYPTO
    if symbol in FOREX_WATCHLIST:
        return MarketType.FOREX
    return None


_BATCH_PROBLEM_CACHE: dict[tuple, tuple[CandleBatch, str | None]] = {}
_CANDLE_SCAN_CACHE: dict[int, tuple] = {}
_CANDLE_SCAN_CACHE_LIMIT = 8192


def _batch_problem(
    batch: CandleBatch,
    *,
    symbol: str,
    market_type: MarketType,
    timeframe: str,
    now: datetime,
    max_age: timedelta,
) -> str | None:
    # CandleBatch and its candles are immutable, so a result for the exact same
    # object and inputs can be reused within a run. Keep a strong reference to
    # the batch in the small bounded cache to prevent object-id reuse.
    cache_key = (id(batch), symbol, market_type, timeframe, now, max_age)
    cached = _BATCH_PROBLEM_CACHE.get(cache_key)
    if cached is not None and cached[0] is batch:
        return cached[1]
    problem = _batch_problem_uncached(batch, symbol=symbol, market_type=market_type,
                                      timeframe=timeframe, now=now, max_age=max_age)
    if len(_BATCH_PROBLEM_CACHE) >= 8:
        _BATCH_PROBLEM_CACHE.clear()
    _BATCH_PROBLEM_CACHE[cache_key] = (batch, problem)
    return problem


def _batch_problem_uncached(
    batch: CandleBatch,
    *,
    symbol: str,
    market_type: MarketType,
    timeframe: str,
    now: datetime,
    max_age: timedelta,
) -> str | None:
    if not batch.candles:
        return f"{timeframe} data is unavailable."
    if batch.duplicate_count:
        return f"{timeframe} data contains duplicate intervals."
    items = batch.candles
    step = timeframe_delta(timeframe)
    step_seconds = int(step.total_seconds())
    isfinite_ = isfinite
    inconsistent = expected_timeframe = unfinished = missing_source = False
    future_receipt = nonfinite = unsorted = unaligned = mixed_sources = False
    previous_open = None
    first_source = items[0].source
    scan_cache = _CANDLE_SCAN_CACHE
    for candle in items:
        entry = scan_cache.get(id(candle))
        if entry is None or entry[0] is not candle:
            open_time = candle.open_time
            entry = (
                candle, candle.symbol, candle.market_type, candle.timeframe,
                open_time, candle.received_at, candle.is_closed, candle.source,
                int(open_time.timestamp()),
                not (isfinite_(float(candle.open)) and isfinite_(float(candle.high))
                     and isfinite_(float(candle.low)) and isfinite_(float(candle.close))),
            )
            if len(scan_cache) >= _CANDLE_SCAN_CACHE_LIMIT:
                scan_cache.clear()
            scan_cache[id(candle)] = entry
        (_, c_symbol, c_market, c_timeframe, open_time, received_at,
         is_closed, source, open_seconds, candle_nonfinite) = entry
        if c_symbol != symbol or c_market != market_type:
            inconsistent = True
        if c_timeframe != timeframe:
            expected_timeframe = True
        if not is_closed:
            unfinished = True
        if not source:
            missing_source = True
        if received_at > now:
            future_receipt = True
        if source != first_source:
            mixed_sources = True
        if candle_nonfinite:
            nonfinite = True
        if previous_open is not None and previous_open >= open_time:
            unsorted = True
        previous_open = open_time
        if open_seconds % step_seconds:
            unaligned = True
    if inconsistent:
        return f"{timeframe} data has an inconsistent instrument or market type."
    if expected_timeframe:
        return f"Expected {timeframe} candles."
    if unfinished:
        return f"{timeframe} data includes an unfinished candle."
    if missing_source:
        return f"{timeframe} data source is missing."
    if future_receipt:
        return f"{timeframe} receipt timestamp is in the future."
    if mixed_sources:
        return f"{timeframe} candles mix data providers."
    if nonfinite:
        return f"{timeframe} data contains a non-finite value."
    if unsorted:
        return f"{timeframe} candles are unsorted or duplicated."
    if unaligned:
        return f"{timeframe} candle boundaries are not aligned to UTC intervals."
    if batch.missing_intervals:
        return f"{timeframe} data has missing intervals."

    # Check cadence ourselves as a guard for callers constructing CandleBatch
    # without normalize_candles(). Crypto trades continuously. FX closes over
    # weekends, so only a bounded gap spanning Saturday/Sunday is allowed.
    for previous, current in zip(items, items[1:]):
        gap = current.open_time - previous.open_time
        if gap == step:
            continue
        if gap < step:
            return f"{timeframe} data has overlapping intervals."
        if market_type == MarketType.CRYPTO:
            return f"{timeframe} data has missing intervals."
        crosses_weekend = any(
            (previous.open_time + step * offset).weekday() in (5, 6)
            for offset in range(1, int(gap / step))
        )
        if gap > timedelta(hours=12) and gap <= timedelta(hours=60) and crosses_weekend:
            continue
        return f"{timeframe} data has an unexpected gap."

    latest = items[-1]
    if latest.close_time > now:
        return f"{timeframe} candle end is in the future."
    if latest.received_at > now:
        return f"{timeframe} receipt timestamp is in the future."
    if now - latest.close_time > max_age:
        return f"{timeframe} data is stale based on its candle timestamp."
    if now - latest.received_at > max_age:
        return f"{timeframe} data is stale based on its receipt timestamp."
    return None


def _make_plan(
    direction: DecisionDirection,
    entry: float,
    atr: float,
    indicators: IndicatorSnapshot,
    config: StrategyConfig,
) -> SignalPlan:
    zone = atr * config.entry_zone_atr
    entry_low, entry_high = entry - zone, entry + zone
    buffer = atr * config.structure_buffer_atr
    if direction == DecisionDirection.LONG:
        support = indicators.support_resistance.nearest_support
        stop = min(entry - atr * config.stop_atr_multiple, (support - buffer) if support is not None else float("inf"))
        risk = entry_high - stop  # worst-case fill at the upper edge of a LONG zone
        nearest_resistance = indicators.support_resistance.resistances
        candidates = [level - buffer for level in nearest_resistance if level - buffer > entry_high]
        default1, default2 = entry_high + 2 * risk, entry_high + 3 * risk
        target1 = min(default1, candidates[0]) if candidates else default1
        further = [level for level in candidates if level > target1]
        target2 = min(default2, further[0]) if further else default2
        rr1, rr2 = (target1 - entry_high) / risk, (target2 - entry_high) / risk
    else:
        resistance = indicators.support_resistance.nearest_resistance
        stop = max(entry + atr * config.stop_atr_multiple, (resistance + buffer) if resistance is not None else float("-inf"))
        risk = stop - entry_low  # worst-case fill at the lower edge of a SHORT zone
        nearest_support = indicators.support_resistance.supports
        candidates = [level + buffer for level in nearest_support if level + buffer < entry_low]
        default1, default2 = entry_low - 2 * risk, entry_low - 3 * risk
        target1 = max(default1, candidates[0]) if candidates else default1
        further = [level for level in candidates if level < target1]
        target2 = max(default2, further[0]) if further else default2
        rr1, rr2 = (entry_low - target1) / risk, (entry_low - target2) / risk
    if risk <= 0 or not all(isfinite(value) for value in (entry_low, entry_high, stop, target1, target2, risk, rr1, rr2)):
        raise ValueError("calculated trade levels are invalid")
    if direction == DecisionDirection.LONG and not (stop < entry_low <= entry_high < target1 < target2):
        raise ValueError("calculated LONG levels are not ordered")
    if direction == DecisionDirection.SHORT and not (target2 < target1 < entry_low <= entry_high < stop):
        raise ValueError("calculated SHORT levels are not ordered")
    return SignalPlan(entry_low, entry_high, stop, target1, target2, risk, rr1, rr2)


def analyze_market(
    *,
    hourly: CandleBatch,
    fifteen_minute: CandleBatch,
    five_minute: CandleBatch | None = None,
    config: StrategyConfig | None = None,
    now: datetime | None = None,
    indicator_cache: MutableMapping[tuple, IndicatorSnapshot] | None = None,
    universe: Collection[str] | None = None,
) -> AnalysisResult:
    """Return a reproducible LONG/SHORT/WAIT analysis from validated candle batches.

    ``universe`` is the dynamically discovered set of verified symbols. The fixed
    watchlist remains valid on its own so callers without discovery (tests,
    backtests) keep the previous behaviour.
    """
    cfg = config or StrategyConfig()
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    current = current.astimezone(timezone.utc)
    symbol = hourly.candles[-1].symbol if hourly.candles else (fifteen_minute.candles[-1].symbol if fifteen_minute.candles else "UNKNOWN")
    market_type = hourly.candles[-1].market_type if hourly.candles else (fifteen_minute.candles[-1].market_type if fifteen_minute.candles else MarketType.CRYPTO)
    sources: dict[str, str] = {}
    as_of: dict[str, datetime] = {}
    ages: dict[str, float] = {}
    for label, batch in (("1h", hourly), ("15m", fifteen_minute), ("5m", five_minute)):
        if batch is not None and batch.candles:
            latest = batch.candles[-1]
            sources[label] = latest.source
            as_of[label] = latest.close_time
            ages[label] = (current - latest.received_at).total_seconds()

    def waiting(reason: str, *, indicators=None, trend=None, diagnostics=None) -> AnalysisResult:
        return _wait(symbol, market_type, current, reason, indicators=indicators, sources=sources, as_of=as_of, ages=ages, trend=trend, diagnostics=diagnostics)

    expected_market = _market_for_symbol(symbol, universe)
    if expected_market is None:
        return waiting("Instrument is not in the configured watchlist or the refreshed supported universe.")
    if market_type != expected_market:
        return waiting("Instrument market type does not match the configured watchlist.")

    for batch, timeframe, max_age in (
        (hourly, "1h", cfg.max_age_1h),
        (fifteen_minute, "15m", cfg.max_age_15m),
    ):
        problem = _batch_problem(batch, symbol=symbol, market_type=market_type, timeframe=timeframe, now=current, max_age=max_age)
        if problem:
            return waiting(problem)
        if len(batch.candles) < cfg.minimum_bars:
            return waiting(f"Insufficient {timeframe} history for EMA 200; need {cfg.minimum_bars} completed candles.")

    h1_last = hourly.candles[-1]
    m15_last = fifteen_minute.candles[-1]
    if h1_last.source != m15_last.source:
        return waiting("1h and 15m data come from different providers and cannot be treated as one market series.")
    if abs((h1_last.close_time - m15_last.close_time).total_seconds()) > 3600:
        return waiting("1h and 15m data windows are inconsistent.")

    indicators: dict[str, IndicatorSnapshot] = {}

    def snapshot(batch: CandleBatch) -> IndicatorSnapshot:
        # Cache only exact immutable candle windows; validation above still runs
        # on every call before a cached indicator snapshot can be reused.
        key=("snapshot",cfg.minimum_bars,_CandleWindowKey(batch.candles))
        if indicator_cache is not None and key in indicator_cache:
            return indicator_cache[key]
        result=analyze_candles(batch,minimum_bars=cfg.minimum_bars)
        if indicator_cache is not None:
            # Keep rolling-history keys bounded; recent hourly windows remain
            # available for reuse while memory stays independent of run length.
            if len(indicator_cache)>=64:
                oldest=next(iter(indicator_cache))
                del indicator_cache[oldest]
            indicator_cache[key]=result
        return result

    try:
        indicators["1h"] = snapshot(hourly)
        indicators["15m"] = snapshot(fifteen_minute)
    except ValueError as exc:
        return waiting(f"Indicator input is invalid: {exc}")

    hourly_ind = indicators["1h"]
    signal_ind = indicators["15m"]
    if cfg.use_5m_entry_refinement:
        if five_minute is None:
            return waiting("5m entry refinement is enabled but 5m data is unavailable.", indicators=indicators)
        problem = _batch_problem(five_minute, symbol=symbol, market_type=market_type, timeframe="5m", now=current, max_age=cfg.max_age_5m)
        if problem:
            return waiting(problem, indicators=indicators)
        try:
            indicators["5m"] = snapshot(five_minute)
        except ValueError as exc:
            return waiting(f"5m indicator input is invalid: {exc}", indicators=indicators)
        if m15_last.source != five_minute.candles[-1].source:
            return waiting("15m and 5m data come from different providers and cannot be treated as one market series.", indicators=indicators)
        if abs((m15_last.close_time - five_minute.candles[-1].close_time).total_seconds()) > 900:
            return waiting("15m and 5m data windows are inconsistent.", indicators=indicators)

    if hourly_ind.ema20 > hourly_ind.ema50 > hourly_ind.ema200 and hourly_ind.latest_close > hourly_ind.ema200:
        trend = "BULLISH"
        direction = DecisionDirection.LONG
    elif hourly_ind.ema20 < hourly_ind.ema50 < hourly_ind.ema200 and hourly_ind.latest_close < hourly_ind.ema200:
        trend = "BEARISH"
        direction = DecisionDirection.SHORT
    else:
        return waiting("1h trend is mixed; EMA 20/50/200 and price do not align.", indicators=indicators, trend="MIXED",
                       diagnostics=_diagnostics(trend_1h=("failed", "1h EMA20/50/200 and close are not aligned")))

    trend_detail = f"1h EMA20, EMA50, EMA200 and close are aligned {trend.lower()}"
    reasons: list[str] = [f"1h trend is {trend}: EMA20, EMA50, EMA200 and close are aligned."]
    if direction == DecisionDirection.LONG:
        confirmations = (
            ("close_vs_ema20", signal_ind.latest_close > signal_ind.ema20, "15m close is above EMA20"),
            ("ema20_ema50_alignment", signal_ind.ema20 > signal_ind.ema50, "15m EMA20 is above EMA50"),
            ("rsi_range", 50.0 < signal_ind.rsi14 < 70.0, "15m RSI14 is above neutral and below 70"),
            ("macd_direction", signal_ind.macd.line > signal_ind.macd.signal and signal_ind.macd.histogram > 0, "15m MACD confirms bullish momentum"),
        )
    else:
        confirmations = (
            ("close_vs_ema20", signal_ind.latest_close < signal_ind.ema20, "15m close is below EMA20"),
            ("ema20_ema50_alignment", signal_ind.ema20 < signal_ind.ema50, "15m EMA20 is below EMA50"),
            ("rsi_range", 30.0 < signal_ind.rsi14 < 50.0, "15m RSI14 is below neutral and above 30"),
            ("macd_direction", signal_ind.macd.line < signal_ind.macd.signal and signal_ind.macd.histogram < 0, "15m MACD confirms bearish momentum"),
        )
    passed_descriptions = [description for _, passed, description in confirmations if passed]
    failed = [description for _, passed, description in confirmations if not passed]
    reasons.extend(passed_descriptions)
    confirmation_status = {
        key: ("passed" if passed else "failed", description)
        for key, passed, description in confirmations
        if key != "close_vs_ema20"
    }
    if failed:
        satisfied = ", ".join(passed_descriptions) if passed_descriptions else "none"
        unsatisfied = ", ".join(failed)
        checks = {
            "trend_1h": ("passed", trend_detail),
            "confirmation_15m": ("failed", "not satisfied: " + unsatisfied),
            **confirmation_status,
        }
        return waiting(
            "15m confirmation is incomplete: not satisfied — " + unsatisfied
            + "; satisfied — " + satisfied + ".",
            indicators=indicators, trend=trend, diagnostics=_diagnostics(**checks))

    confirmations_passed = {
        "trend_1h": ("passed", trend_detail),
        "confirmation_15m": ("passed", "all 15m confirmation checks passed"),
        **confirmation_status,
    }

    max_atr_pct = cfg.max_atr_percent_crypto if market_type == MarketType.CRYPTO else cfg.max_atr_percent_forex
    if signal_ind.atr_percent > max_atr_pct:
        detail = f"ATR is {signal_ind.atr_percent:.4%} of price (limit {max_atr_pct:.4%})"
        return waiting(f"15m volatility is excessive: {detail}.", indicators=indicators, trend=trend,
                       diagnostics=_diagnostics(volatility=("failed", detail), **confirmations_passed))
    volume_status: tuple[str, str] = ("not_evaluated", "relative volume unavailable for this provider")
    if signal_ind.volume is not None:
        reasons.append(f"Reliable Binance Spot relative volume is {signal_ind.volume.relative_volume:.2f}x its prior 20-candle average.")
        if signal_ind.volume.relative_volume < cfg.weak_relative_volume_threshold:
            detail = f"relative volume {signal_ind.volume.relative_volume:.2f}x is below {cfg.weak_relative_volume_threshold:.2f}x"
            return waiting("15m traded volume is unusually low for the configured threshold.", indicators=indicators, trend=trend,
                           diagnostics=_diagnostics(volatility=("passed", "ATR within limit"),
                                                    volume=("failed", detail), **confirmations_passed))
        volume_status = ("passed", f"relative volume {signal_ind.volume.relative_volume:.2f}x")
    else:
        reasons.append("Volume confirmation is unavailable or not reliable for this provider and is not treated as traded volume.")
    condition_status = {**confirmations_passed, "volatility": ("passed", "ATR within limit"), "volume": volume_status}

    entry = signal_ind.latest_close
    if cfg.use_5m_entry_refinement:
        refinement = indicators["5m"]
        refinement_ok = (refinement.latest_close > refinement.ema20) if direction == DecisionDirection.LONG else (refinement.latest_close < refinement.ema20)
        if not refinement_ok:
            return waiting("5m entry refinement does not confirm the 15m direction.", indicators=indicators, trend=trend)
        entry = refinement.latest_close
        reasons.append("5m completed-candle close confirms direction and refines the reference entry.")

    try:
        plan = _make_plan(direction, entry, signal_ind.atr14, signal_ind, cfg)
    except ValueError as exc:
        return waiting(f"Could not form safe entry, stop, and target levels: {exc}.", indicators=indicators, trend=trend,
                       diagnostics=_diagnostics(risk_reward=("failed", f"invalid trade levels: {exc}"), **condition_status))
    if plan.reward_risk < cfg.min_risk_reward:
        return waiting(f"Nearest structural target provides {plan.reward_risk:.2f}:1 reward/risk, below the configured {cfg.min_risk_reward:.2f}:1 minimum.", indicators=indicators, trend=trend,
                       diagnostics=_diagnostics(risk_reward=("failed", f"{plan.reward_risk:.2f}:1 below {cfg.min_risk_reward:.2f}:1 minimum"), **condition_status))
    condition_status["risk_reward"] = ("passed", f"{plan.reward_risk:.2f}:1 meets the {cfg.min_risk_reward:.2f}:1 minimum")
    reasons.append(f"ATR14 and confirmed 15m swing structure define the trade levels; target 1 reward/risk is {plan.reward_risk:.2f}:1 (minimum {cfg.min_risk_reward:.2f}:1).")
    reasons.append("This rule-based setup is not a calibrated probability or a performance claim.")
    invalidation = (
        f"A completed 15m candle trades {'at or below' if direction == DecisionDirection.LONG else 'at or above'} the stop at {plan.stop_loss:.8g} (touch rule; the candle does not need to close beyond it).",
        "The 1h EMA20/EMA50/EMA200 trend alignment is lost.",
        "Provider data becomes stale or incomplete.",
    )
    return AnalysisResult(
        symbol=symbol,
        market_type=market_type,
        direction=direction,
        strategy_name="multi_timeframe_trend_confirmation_v1",
        generated_at=current,
        trend_1h=trend,
        indicators=indicators,
        data_sources=sources,
        data_as_of=as_of,
        data_age_seconds=ages,
        reasons=tuple(reasons),
        invalidation_conditions=invalidation,
        plan=plan,
        diagnostics=_diagnostics(**condition_status),
        failed_condition=None,
    )
