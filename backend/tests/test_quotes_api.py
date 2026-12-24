from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.main import app
from app.models.market import MarketType
from app.models.quote import Quote, QuoteStatus

from conftest import login

UTC = timezone.utc
NOW = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)


class FakeQuoteService:
    def __init__(self, *, error=None):
        self.calls = []
        self.error = error

    async def get_quotes(self, symbols, *, market=None):
        self.calls.append((symbols, market))
        if self.error:
            raise self.error
        return [Quote(
            symbol="BTC/USDT", market=MarketType.CRYPTO, price=65_000.0,
            bid=64_999.5, ask=65_000.5, change_pct=1.25, source="binance_spot",
            timestamp=NOW, received_at=NOW, is_stale=False, status=QuoteStatus.LIVE,
        )]

    async def aclose(self):
        pass


def test_quote_route_is_public_market_data(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    monkeypatch.setenv("APP_ENV", "production")
    with TestClient(app, base_url="https://testserver") as client:
        # The route is reachable anonymously; validation stays active.
        assert client.get("/market/quotes?symbols=").status_code == 422


def test_quote_route_forwards_symbols_and_market(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        service = FakeQuoteService()
        app.state.quote_service = service

        response = client.get("/market/quotes", params={
            "symbols": "BTC/USDT, EUR/USD", "market": "auto"})
        assert response.status_code == 200, response.text
        payload = response.json()
        assert len(payload["items"]) == 1
        assert payload["items"][0]["status"] == "live"
        assert payload["items"][0]["bid"] == 64_999.5
        assert datetime.fromisoformat(payload["checked_at"]).tzinfo is not None
        assert service.calls == [(["BTC/USDT", "EUR/USD"], "auto")]

        assert client.get("/market/quotes?symbols=BTC/USDT&market=invalid").status_code == 422
        assert client.post("/market/quotes?symbols=BTC/USDT", json={}).status_code == 405


def test_quote_route_rejects_empty_or_oversized_lists(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        service = FakeQuoteService()
        app.state.quote_service = service

        assert client.get("/market/quotes?symbols=").status_code == 422
        assert client.get("/market/quotes?symbols=BTC/USDT,,EUR/USD").status_code == 422
        many = ",".join(f"COIN{i}/USDT" for i in range(21))
        assert client.get("/market/quotes", params={"symbols": many}).status_code == 422
        assert service.calls == []


def test_quote_route_maps_validation_errors_to_422(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        app.state.quote_service = FakeQuoteService(error=ValueError("bad symbol"))
        response = client.get("/market/quotes?symbols=not-a-symbol")
        assert response.status_code == 422
        assert response.json()["detail"] == "bad symbol"
