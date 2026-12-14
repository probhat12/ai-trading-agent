"""Chronological out-of-sample evaluation of directional predictions.

For every completed candle the engine-equivalent label is computed from data up to
that candle only, then the next candle is used as the outcome. No future candle
informs a prediction. A direction counts only when the move exceeds a noise band
of 0.25 x ATR14, so SIDEWAYS means "inside the typical short-term range" rather
than a guess.

Confidence calibration is fitted on the same chronological records and written to
``calibration.py``; the engine then reports empirical bucket accuracy instead of
an invented probability. This module is analysis tooling and never trades.
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from app.indicators.technical import atr, ema, macd, rsi
from app.models.market import CandleBatch, MarketType, OHLCVCandle
from app.predictions.engine import combine_direction, raw_confidence

UTC = timezone.utc
FEE_RATE_PER_SIDE = 0.001
MIN_WARMUP = 200
NOISE_ATR_FRACTION = 0.25
MIN_CALIBRATION_SAMPLES = 30
CALIBRATION_BUCKET = 0.05


@dataclass
class Series:
    candles: list[OHLCVCandle]
    ema20: list[float | None]
    ema50: list[float | None]
    ema200: list[float | None]
    rsi14: list[float | None]
    histogram: list[float | None]
    atr14: list[float | None]

    @property
    def closes(self) -> list[float]:
        return [float(item.close) for item in self.candles]


def build_series(batch: CandleBatch) -> Series:
    candles = [item for item in batch.candles if item.is_closed]
    if any(not item.is_closed for item in candles[:-1]):
        raise ValueError("unfinished candle before the end of the backtest series")
    closes = [float(item.close) for item in candles]
    return Series(
        candles=candles,
        ema20=ema(closes, 20),
        ema50=ema(closes, 50),
        ema200=ema(closes, 200),
        rsi14=rsi(closes, 14),
        histogram=[value.histogram if value is not None else None for value in macd(closes)],
        atr14=atr(candles, 14),
    )


def _ready(series: Series, index: int) -> bool:
    values = (series.ema20[index], series.ema50[index], series.ema200[index],
              series.rsi14[index], series.histogram[index], series.atr14[index])
    return all(value is not None and math.isfinite(float(value)) for value in values)


def trend_at(series: Series, index: int) -> str:
    ema20, ema50, ema200 = (float(series.ema20[index]), float(series.ema50[index]),
                            float(series.ema200[index]))
    close = float(series.candles[index].close)
    if ema20 > ema50 > ema200 and close > ema200:
        return "UP"
    if ema20 < ema50 < ema200 and close < ema200:
        return "DOWN"
    return "SIDEWAYS"


def momentum_at(series: Series, index: int) -> str:
    close = float(series.candles[index].close)
    ema20, ema50 = float(series.ema20[index]), float(series.ema50[index])
    rsi14, histogram = float(series.rsi14[index]), float(series.histogram[index])
    if close > ema20 > ema50 and rsi14 > 50 and histogram > 0:
        return "UP"
    if close < ema20 < ema50 and rsi14 < 50 and histogram < 0:
        return "DOWN"
    return "SIDEWAYS"


def realized_label(series: Series, index: int) -> str:
    close = float(series.candles[index].close)
    following = float(series.candles[index + 1].close)
    change = following / close - 1.0
    noise = NOISE_ATR_FRACTION * float(series.atr14[index]) / close
    if change > noise:
        return "UP"
    if change < -noise:
        return "DOWN"
    return "SIDEWAYS"


def _record(direction: str, realized: str, raw: float, reference_trend: str,
            change: float) -> dict:
    gross = change if direction == "UP" else (-change if direction == "DOWN" else 0.0)
    net = (gross - 2 * FEE_RATE_PER_SIDE) if direction != "SIDEWAYS" else 0.0
    # A reversal call is a directional call against the reference trend; a false
    # reversal is one where the counter-trend move did not materialize.
    return {
        "direction": direction,
        "realized": realized,
        "raw": raw,
        "correct": direction == realized,
        "reversal": ((direction == "UP" and reference_trend == "DOWN") or
                     (direction == "DOWN" and reference_trend == "UP")),
        "net_return": net,
    }


def _single_timeframe_raw(direction: str, trend: str, momentum: str) -> float:
    labels = (trend, momentum)
    bullish = sum(1 for label in labels if label == "UP")
    bearish = sum(1 for label in labels if label == "DOWN")
    neutral = sum(1 for label in labels if label == "SIDEWAYS")
    return raw_confidence(direction, bullish, bearish, neutral)


def evaluate_timeframe(series: Series, timeframe: str) -> list[dict]:
    """Records for a single timeframe using exactly the engine's labels."""
    records: list[dict] = []
    closes = series.closes
    for index in range(MIN_WARMUP, len(series.candles) - 1):
        if not _ready(series, index):
            continue
        trend = trend_at(series, index)
        momentum = momentum_at(series, index)
        if timeframe == "15m":
            direction = momentum if momentum != "SIDEWAYS" else trend
        else:
            direction = trend
        realized = realized_label(series, index)
        change = closes[index + 1] / closes[index] - 1.0
        records.append(_record(direction, realized,
                               _single_timeframe_raw(direction, trend, momentum),
                               trend, change))
    return records


def _aligned_trend(series: Series, times: list[datetime]) -> list[str]:
    """Trend of the most recent completed candle at or before each timestamp."""
    close_times = [item.close_time for item in series.candles]
    values: list[str] = []
    for moment in times:
        position = bisect.bisect_right(close_times, moment) - 1
        if position < MIN_WARMUP or not _ready(series, position):
            values.append("SIDEWAYS")
        else:
            values.append(trend_at(series, position))
    return values


def evaluate_overall(fifteen: Series, hourly: Series, four_hour: Series) -> list[dict]:
    """The displayed multi-timeframe direction, scored against the next 15m move."""
    times = [item.close_time for item in fifteen.candles]
    trends_1h = _aligned_trend(hourly, times)
    trends_4h = _aligned_trend(four_hour, times)
    records: list[dict] = []
    closes = fifteen.closes
    for index in range(MIN_WARMUP, len(fifteen.candles) - 1):
        if not _ready(fifteen, index):
            continue
        trend15 = trend_at(fifteen, index)
        mom15 = momentum_at(fifteen, index)
        direction, bullish, bearish, neutral = combine_direction(
            trend15, trends_1h[index], trends_4h[index], mom15)
        raw = raw_confidence(direction, bullish, bearish, neutral)
        realized = realized_label(fifteen, index)
        change = closes[index + 1] / closes[index] - 1.0
        records.append(_record(direction, realized, raw, trends_4h[index], change))
    return records


def _bucket_start(raw: float) -> float:
    return round(math.floor(raw / CALIBRATION_BUCKET) * CALIBRATION_BUCKET, 2)


def summarize(records: list[dict], *, timeframe: str) -> dict:
    total = len(records)
    if total == 0:
        return {"timeframe": timeframe, "samples": 0}
    correct = sum(1 for item in records if item["correct"])
    by_direction = {}
    for direction in ("UP", "DOWN", "SIDEWAYS"):
        subset = [item for item in records if item["direction"] == direction]
        hits = sum(1 for item in subset if item["realized"] == direction)
        by_direction[direction] = {
            "predicted": len(subset),
            "correct": hits,
            "precision": round(hits / len(subset), 4) if subset else None,
            "share_of_predictions": round(len(subset) / total, 4),
        }
    realized_counts = {label: sum(1 for item in records if item["realized"] == label)
                       for label in ("UP", "DOWN", "SIDEWAYS")}
    trades = [item for item in records if item["direction"] != "SIDEWAYS"]
    wins = sum(1 for item in trades if item["net_return"] > 0)
    equity = 1.0
    for item in trades:
        equity *= 1.0 + item["net_return"]
    reversal = [item for item in records if item["reversal"]]
    return {
        "timeframe": timeframe,
        "samples": total,
        "accuracy": round(correct / total, 4),
        "baseline_majority": round(max(realized_counts.values()) / total, 4),
        "realized_distribution": {key: round(value / total, 4)
                                  for key, value in realized_counts.items()},
        "by_direction": by_direction,
        "reversal": {
            "predictions": len(reversal),
            "false_reversals": sum(1 for item in reversal if not item["correct"]),
            "accuracy": (round(sum(1 for item in reversal if item["correct"]) / len(reversal), 4)
                         if reversal else None),
        },
        "after_fees": {
            "fee_rate_per_side": FEE_RATE_PER_SIDE,
            "trades": len(trades),
            "win_rate": round(wins / len(trades), 4) if trades else None,
            "mean_net_return_bps": (round(10000 * sum(item["net_return"] for item in trades) / len(trades), 2)
                                    if trades else None),
            "compounded_return": round(equity - 1.0, 6),
        },
    }


def calibrate_records(records: list[dict]) -> list[dict]:
    buckets: dict[tuple[str, float], dict] = {}
    for item in records:
        key = (item["direction"], _bucket_start(item["raw"]))
        entry = buckets.setdefault(key, {"direction": key[0], "raw_min": key[1],
                                         "raw_max": round(key[1] + CALIBRATION_BUCKET, 2),
                                         "n": 0, "correct": 0})
        entry["n"] += 1
        entry["correct"] += 1 if item["correct"] else 0
    result = []
    for entry in sorted(buckets.values(), key=lambda item: (item["direction"], item["raw_min"])):
        entry["accuracy"] = round(entry["correct"] / entry["n"], 4)
        result.append(entry)
    return result


def build_calibration(pooled: dict[str, list[dict]], *, symbols: list[str],
                      generated_at: str) -> dict:
    calibration: dict = {
        "generated_at": generated_at,
        "symbols": symbols,
        "label_rule": ("next completed candle close change vs a noise band of "
                       f"{NOISE_ATR_FRACTION} x ATR14"),
        "bucket_width": CALIBRATION_BUCKET,
        "minimum_bucket_samples": MIN_CALIBRATION_SAMPLES,
    }
    for timeframe, records in pooled.items():
        calibration[timeframe] = {
            "samples": len(records),
            "buckets": calibrate_records(records),
        }
    return calibration


@dataclass
class BacktestReport:
    generated_at: str
    window: dict
    symbols: dict = field(default_factory=dict)
    pooled: dict = field(default_factory=dict)
    calibration: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "generated_at": self.generated_at,
            "window": self.window,
            "label_rule": ("direction is predicted from completed candles up to and "
                           "including t; outcome is the next completed candle; noise "
                           f"band = {NOISE_ATR_FRACTION} x ATR14; fees are charged "
                           "on both sides for trading outcomes"),
            "symbols": self.symbols,
            "pooled": self.pooled,
            "calibration": self.calibration,
            "disclaimer": ("Historical out-of-sample evidence for directional analysis. "
                           "Not a profitability claim and not a trading instruction."),
        }


async def run_backtest(symbols: list[str], *, days: int = 120,
                       now: datetime | None = None, adapter=None) -> BacktestReport:
    from app.data.binance import BinanceMarketData

    current = (now or datetime.now(UTC)).astimezone(UTC)
    start = current - timedelta(days=days)
    owns_adapter = adapter is None
    adapter = adapter or BinanceMarketData()
    pooled: dict[str, list[dict]] = {"15m": [], "1h": [], "4h": [], "overall": []}
    report = BacktestReport(
        generated_at=current.date().isoformat(),
        window={"start": start.isoformat(), "end": current.isoformat(),
                "days": days, "source": "binance_spot"},
    )
    try:
        for symbol in symbols:
            batches = {}
            for timeframe in ("15m", "1h", "4h"):
                batches[timeframe] = await adapter.fetch_historical_klines(
                    symbol, timeframe, start, current, now=current)
            series = {timeframe: build_series(batch) for timeframe, batch in batches.items()}
            symbol_records = {
                "15m": evaluate_timeframe(series["15m"], "15m"),
                "1h": evaluate_timeframe(series["1h"], "1h"),
                "4h": evaluate_timeframe(series["4h"], "4h"),
                "overall": evaluate_overall(series["15m"], series["1h"], series["4h"]),
            }
            report.symbols[symbol] = {
                timeframe: summarize(records, timeframe=timeframe)
                for timeframe, records in symbol_records.items()
            }
            for timeframe, records in symbol_records.items():
                pooled[timeframe].extend(records)
    finally:
        if owns_adapter:
            await adapter.aclose()
    report.pooled = {timeframe: summarize(records, timeframe=timeframe)
                     for timeframe, records in pooled.items()}
    report.calibration = build_calibration(
        pooled, symbols=symbols, generated_at=report.generated_at)
    return report
