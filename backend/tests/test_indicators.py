import math
from datetime import datetime, timedelta, timezone

import pytest

from app.indicators.technical import (
    analyze_candles, atr, bollinger_bands, ema, macd, rsi,
    support_resistance, volume_analysis,
)
from app.models.market import MarketType, OHLCVCandle

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def make_candles(closes, *, timeframe="1m", source="binance_spot", volumes=None, start=BASE):
    minutes = {"1m": 1, "5m": 5, "15m": 15, "1h": 60}[timeframe]
    candles = []
    for i, close in enumerate(closes):
        center = float(close)
        opened = start + timedelta(minutes=i * minutes)
        candles.append(OHLCVCandle(
            symbol="BTC/USDT", market_type=MarketType.CRYPTO, timeframe=timeframe,
            open_time=opened, close_time=opened + timedelta(minutes=minutes), received_at=opened,
            source=source, open=center, high=center + 1, low=center - 1, close=center,
            volume=(volumes[i] if volumes is not None else 10), is_closed=True,
        ))
    return candles


def test_ema_sma_seed_and_recursive_values():
    assert ema([1, 2, 3, 4, 5], 3) == [None, None, 2.0, 3.0, 4.0]


def test_rsi_wilder_initial_value_and_flat_market():
    result = rsi([1, 2, 3, 2], 3)
    assert result[:3] == [None, None, None]
    assert result[3] == pytest.approx(66.6666667)
    assert rsi([4, 4, 4, 4], 3)[3] == 50


def test_macd_warmup_and_histogram_identity():
    result = macd([float(i) for i in range(60)])
    assert all(item is None for item in result[:33])
    assert result[33] is not None
    assert result[41] is not None
    assert result[-1].histogram == pytest.approx(result[-1].line - result[-1].signal)


def test_atr_uses_previous_close_and_wilder_smoothing():
    candles = make_candles([10, 12, 13])
    # Replace the helper's +/-1 ranges to create the explicit TR sequence [4, 4, 3].
    ranges = [(10, 12, 8), (10, 13, 9), (12, 14, 11)]
    custom = []
    for i, (opn, high, low) in enumerate(ranges):
        opened = BASE + timedelta(minutes=i)
        custom.append(OHLCVCandle(
            symbol="BTC/USDT", market_type="crypto", timeframe="1m",
            open_time=opened, close_time=opened + timedelta(minutes=1), received_at=opened,
            source="binance_spot", open=opn, high=high, low=low, close=[10, 12, 13][i],
            volume=1, is_closed=True,
        ))
    result = atr(custom, 2)
    assert result == [None, 4.0, 3.5]


def test_bollinger_uses_population_standard_deviation():
    result = bollinger_bands([float(x) for x in range(1, 21)], period=20)[-1]
    assert result.middle == pytest.approx(10.5)
    assert result.upper == pytest.approx(10.5 + 2 * math.sqrt(33.25))
    assert result.lower == pytest.approx(10.5 - 2 * math.sqrt(33.25))


def test_volume_only_reported_for_reliable_crypto_provider_volume():
    crypto = make_candles([100] * 22, volumes=[10] * 21 + [20] + [10])
    assert volume_analysis(crypto, lookback=20).reliable
    assert volume_analysis(crypto, lookback=20).relative_volume == pytest.approx(2.0)
    forex = [c.model_copy(update={"market_type": MarketType.FOREX, "symbol": "EUR/USD", "source": "twelvedata_fx", "volume": None}) for c in crypto]
    assert volume_analysis(forex, lookback=20) is None


def test_support_resistance_uses_confirmed_swing_levels():
    prices = [10, 11, 12, 11, 10, 9, 10, 11, 10]
    candles = make_candles(prices)
    levels = support_resistance(candles, left_bars=1, right_bars=1)
    assert 12.0 in levels.resistances
    assert 8.0 in levels.supports
    assert levels.nearest_resistance == 12.0
    assert levels.nearest_support == 8.0


def test_indicator_engine_requires_completed_sufficient_consistent_candles():
    data = make_candles([100 + i * 0.1 for i in range(200)])
    snapshot = analyze_candles(data)
    assert snapshot.ema200 == pytest.approx(sum(100 + i * 0.1 for i in range(200)) / 200)
    with pytest.raises(ValueError, match="insufficient"):
        analyze_candles(data[:-1])
    extended = make_candles([100 + i * 0.1 for i in range(201)])
    partial = extended[:-1] + [extended[-1].model_copy(update={"is_closed": False})]
    snapshot = analyze_candles(partial)
    assert snapshot.latest_close_time == extended[-2].close_time
    with pytest.raises(ValueError, match="completed"):
        analyze_candles(partial[-1:])
    interior_partial = partial[:10] + [partial[10].model_copy(update={"is_closed": False})] + partial[11:]
    with pytest.raises(ValueError, match="before the end"):
        analyze_candles(interior_partial)
