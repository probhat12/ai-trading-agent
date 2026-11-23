from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.models.market import MarketType, OHLCVCandle, normalize_candles


BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def candle(minute: int = 0, *, close: str = "10") -> OHLCVCandle:
    opened = BASE + timedelta(minutes=minute)
    return OHLCVCandle(
        symbol="BTC/USDT", market_type=MarketType.CRYPTO, timeframe="1m",
        open_time=opened, close_time=opened + timedelta(minutes=1), received_at=opened,
        source="test_fixture", open=close, high="11", low="9", close=close,
        volume="1", is_closed=True,
    )


def test_normalizes_order_detects_gaps_and_deduplicates_last_value():
    batch = normalize_candles([candle(2), candle(0), candle(0, close="10.5")])
    assert [x.open_time for x in batch.candles] == [BASE, BASE + timedelta(minutes=2)]
    assert batch.candles[0].close == Decimal("10.5")
    assert batch.duplicate_count == 1
    assert batch.missing_intervals == (BASE + timedelta(minutes=1),)


def test_no_gap_detection_for_closed_market():
    batch = normalize_candles([candle(0), candle(60)], detect_gaps=False)
    assert batch.missing_intervals == ()


def test_rejects_naive_timestamp_and_inconsistent_ohlc():
    with pytest.raises(ValidationError):
        OHLCVCandle.model_validate({**candle().model_dump(), "open_time": datetime(2026, 1, 1)})
    with pytest.raises(ValidationError):
        OHLCVCandle(
            symbol="BTC/USDT", market_type="crypto", timeframe="1m", open_time=BASE,
            close_time=BASE + timedelta(minutes=1), received_at=BASE, source="test",
            open="10", high="9", low="8", close="10", volume="1", is_closed=True,
        )


def test_stale_detection_uses_interval_end():
    assert candle().is_stale(now=BASE + timedelta(minutes=5), max_age=timedelta(minutes=2))
    assert not candle().is_stale(now=BASE + timedelta(minutes=2), max_age=timedelta(minutes=2))
