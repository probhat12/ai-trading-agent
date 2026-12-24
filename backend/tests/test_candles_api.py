from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.data.errors import ProviderError, RateLimitError
from app.data.provider_budget import BudgetExhausted
from app.data.twelvedata_runtime import MarketClosed
from app.main import app

from conftest import login

UTC = timezone.utc
NOW = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)


class FakeCandleService:
    def __init__(self, *, error=None):
        self.calls = []
        self.error = error

    async def get_candles(self, symbol, **kwargs):
        self.calls.append((symbol, kwargs))
        if self.error:
            raise self.error
        return {
            "instrument_id": "binance:BTC-USDT",
            "symbol": "BTC/USDT",
            "market_type": "crypto",
            "provider": "binance_spot",
            "timeframe": kwargs["timeframe"],
            "returned": 0,
            "candles": [],
            "signals": [],
            "indicators": None,
        }

    def timeframe_catalogue(self):
        return {"default": "15m", "timeframes": [{"id": "15m", "label": "15m", "seconds": 900}],
                "markets": {"crypto": ["15m"], "forex": ["15m"]}}

    def provider_status(self):
        return {"checked_at": NOW.isoformat(), "providers": [{"provider": "binance_spot"}]}

    async def aclose(self):
        pass


def test_candle_routes_are_public_but_admin_data_still_requires_authentication(monkeypatch, tmp_path):
    # Public browsing without login is a product rule: chart data and the
    # timeframe catalogue stay open, while accounts and premium data do not.
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    monkeypatch.setenv("APP_ENV", "production")
    with TestClient(app, base_url="https://testserver") as client:
        for path in ("/market/candles/BTC-USDT?market=crypto", "/market/timeframes",
                     "/market/data-sources"):
            assert client.get(path).status_code != 401, path
        assert client.get("/auth/users").status_code == 401
        assert client.get("/signals/latest").status_code == 401


def test_candle_api_forwards_validated_parameters(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        service = FakeCandleService()
        app.state.candle_service = service

        assert client.get("/market/timeframes").json()["default"] == "15m"
        assert client.get("/market/data-sources").json()["providers"][0]["provider"] == "binance_spot"

        response = client.get("/market/candles/BTC/USDT", params={
            "market": "crypto", "timeframe": "1h", "limit": 120,
            "start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z",
            "indicators": "false", "signals": "false"})
        assert response.status_code == 200, response.text
        assert response.json()["symbol"] == "BTC/USDT"
        symbol, kwargs = service.calls[0]
        assert symbol == "BTC/USDT"
        assert kwargs["timeframe"] == "1h" and kwargs["limit"] == 120
        assert kwargs["market"] == "crypto"
        assert kwargs["start"] == datetime(2026, 1, 1, tzinfo=UTC)
        assert kwargs["end"] == datetime(2026, 1, 2, tzinfo=UTC)
        assert kwargs["include_indicators"] is False and kwargs["include_signals"] is False

        assert client.get("/market/candles/BTCUSDT?market=invalid").status_code == 422
        assert client.get("/market/candles/BTCUSDT?limit=99999").status_code == 422
        assert client.post("/market/candles/BTCUSDT", json={}).status_code == 405


def test_candle_api_maps_provider_and_quota_failures(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    cases = [
        (BudgetExhausted("twelvedata", "daily", datetime.now(UTC) + timedelta(hours=4)), 429, True),
        (RateLimitError("limited", retry_after=45), 429, True),
        (MarketClosed(next_open_at="2026-01-04T22:00:00+00:00"), 503, False),
        (ProviderError("upstream down"), 503, False),
        (ValueError("bad range"), 422, False),
    ]
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        for error, expected, expect_retry_after in cases:
            app.state.candle_service = FakeCandleService(error=error)
            response = client.get("/market/candles/EUR-USD", params={"market": "forex"})
            assert response.status_code == expected, (error, response.text)
            if expect_retry_after:
                assert int(response.headers["Retry-After"]) >= 1
            if isinstance(error, MarketClosed):
                assert "Next open" in response.json()["detail"]
        app.state.candle_service = FakeCandleService()
