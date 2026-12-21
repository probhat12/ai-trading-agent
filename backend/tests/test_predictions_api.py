from __future__ import annotations

import asyncio
from datetime import timedelta

from fastapi.testclient import TestClient

from app.main import app
from app.predictions.horizon import build_horizon_predictions
from app.predictions.repository import PredictionRepository
from app.signals.scheduler import SignalScheduler
from test_predictions import BASE, build_prediction, prediction_inputs
from test_prediction_horizons import horizon_inputs
from conftest import login


def seeded_repository(tmp_path):
    repository = PredictionRepository(tmp_path / "signals.sqlite3",
                                      database_path=tmp_path / "predictions.sqlite3",
                                      retention_days=0)
    for symbol, coin_price, prediction_id in (("BTC/USDT", 123.1, "btc"),
                                              ("ETH/USDT", 45.0, "eth")):
        inputs = prediction_inputs()
        inputs["symbol"] = symbol
        batch_keys = {"fifteen_minute": "BTC/USDT", "hourly": "BTC/USDT", "four_hour": "BTC/USDT"}
        for key, value in batch_keys.items():
            inputs[key] = inputs[key].model_copy(update={
                "candles": tuple(candle.model_copy(update={"symbol": symbol}) for candle in inputs[key].candles)
            })
        prediction = build_prediction(**inputs, now=BASE + timedelta(days=30),
                                      price=coin_price, coingecko_price=coin_price)
        repository.store(prediction.model_copy(update={"prediction_id": prediction_id}))
    return repository


def test_prediction_routes_require_authentication(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite3"))
    monkeypatch.setenv("APP_ENV", "production")
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/predictions").status_code == 401


def test_prediction_overview_puts_btc_and_eth_first(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite3"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        app.state.prediction_repository = seeded_repository(tmp_path)
        response = client.get("/predictions")
        assert response.status_code == 200
        payload = response.json()
        assert [item["symbol"] for item in payload["items"]] == ["BTC/USDT", "ETH/USDT"]
        assert payload["benchmarks"] == ["BTC/USDT", "ETH/USDT", "SOL/USDT"]
        item = payload["items"][0]
        assert item["direction"] in {"UP", "DOWN", "SIDEWAYS"}
        assert 0 <= item["confidence"] <= 1
        assert item["prediction_15m"] in {"UP", "DOWN", "SIDEWAYS"}
        assert item["prediction_1h"] and item["trend_4h"]
        assert item["expires_at"] and item["candle_close"]
        assert item["cross_check"]["consistent"] is True
        assert "entry_low" not in item and "stop_loss" not in item


def test_prediction_overview_computes_benchmarks_when_store_is_empty(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite3"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        app.state.prediction_repository = PredictionRepository(
            tmp_path / "signals.sqlite3", database_path=tmp_path / "empty.sqlite3")
        calls = []

        class FakeService:
            async def refresh(self, assets, **kwargs):
                calls.append([asset.symbol for asset in assets])
                return {"updated": 0}

            async def aclose(self):
                pass

        app.state.prediction_service = FakeService()
        response = client.get("/predictions")
        assert response.status_code == 200
        assert response.json()["items"] == []
        assert calls == [["BTC/USDT", "ETH/USDT", "SOL/USDT"]]


def test_horizon_overview_computes_benchmarks_when_store_is_empty(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite3"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        app.state.prediction_repository = PredictionRepository(
            tmp_path / "signals.sqlite3", database_path=tmp_path / "empty-horizons.sqlite3")
        calls = []

        class FakeService:
            async def refresh_horizons(self, assets, **kwargs):
                calls.append([asset.symbol for asset in assets])
                return {"updated": 0}

            async def aclose(self):
                pass

        app.state.prediction_service = FakeService()
        response = client.get("/predictions/horizons")
        assert response.status_code == 200
        assert response.json()["items"] == []
        assert calls == [["BTC/USDT", "ETH/USDT", "SOL/USDT"]]


def test_prediction_history_validates_and_returns_stored_rows(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite3"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        app.state.prediction_repository = seeded_repository(tmp_path)
        ok = client.get("/predictions/BTC-USDT/history")
        assert ok.status_code == 200
        assert ok.json()["symbol"] == "BTC/USDT"
        assert ok.json()["count"] == 1
        assert client.get("/predictions/NOPE/history").status_code == 422
        assert client.get("/predictions/SOL-USDT/history").status_code == 404


def test_scheduler_refreshes_predictions_independently_of_signals():
    calls = []

    class FakePredictionService:
        async def refresh(self, assets, **kwargs):
            calls.append([asset.symbol for asset in assets])
            return {"updated": 2, "skipped": 0, "failed": 0}

        async def aclose(self):
            pass

    class FakeRepository:
        def release_scheduler_lease(self, *args, **kwargs):
            pass

    scheduler = SignalScheduler(FakeRepository(), object(),
                                prediction_service=FakePredictionService())
    asyncio.run(scheduler._refresh_predictions(None, BASE))
    assert calls and calls[0][:3] == ["BTC/USDT", "ETH/USDT", "SOL/USDT"]
    assert scheduler.last_predictions["updated"] == 2
    assert scheduler.monitoring_status()["predictions"] == scheduler.last_predictions
    # A second call inside the configured interval does not touch providers again.
    asyncio.run(scheduler._refresh_predictions(None, BASE))
    assert len(calls) == 1


def horizon_repository(tmp_path):
    repository = PredictionRepository(tmp_path / "signals.sqlite3",
                                      database_path=tmp_path / "horizons.sqlite3",
                                      retention_days=0)
    specs = (("BTC/USDT", "1h", "BULLISH", "evaluated"),
             ("BTC/USDT", "4h", "BEARISH", "pending"),
             ("BTC/USDT", "24h", "UNCERTAIN", "pending"),
             ("ETH/USDT", "1h", "SIDEWAYS", "evaluated"),
             ("SOL/USDT", "1h", "BULLISH", "pending"))
    for index, (symbol, horizon, direction, status) in enumerate(specs):
        base = next(item for item in build_horizon_predictions(horizon_inputs(symbol=symbol))
                    if item.horizon == horizon)
        update = {"prediction_id": f"h{index}", "direction": direction, "status": status}
        if status == "evaluated":
            update.update(outcome_direction=direction, correct=True,
                          evaluated_at=base.matures_at, outcome_return_pct=1.25)
        repository.store_horizon(base.model_copy(update=update))
    return repository


def test_latest_predictions_support_asset_horizon_direction_and_status_filters(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite3"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        app.state.prediction_repository = horizon_repository(tmp_path)
        everything = client.get("/predictions/latest?limit=50")
        assert everything.status_code == 200
        assert everything.json()["count"] == 5
        assert everything.json()["symbols"] == ["BTC/USDT", "ETH/USDT", "SOL/USDT"]
        pending = client.get("/predictions/latest?status=pending&limit=50").json()
        assert pending["count"] == 3 and all(item["status"] == "pending" for item in pending["items"])
        bearish = client.get("/predictions/latest?direction=BEARISH").json()
        assert bearish["count"] == 1 and bearish["items"][0]["direction"] == "BEARISH"
        one_hour = client.get("/predictions/latest?horizon=1h&status=evaluated").json()
        assert one_hour["count"] == 2
        assert all(item["horizon"] == "1h" for item in one_hour["items"])
        assert client.get("/predictions/latest?direction=MAYBE").status_code == 422
        assert client.get("/predictions/latest?status=running").status_code == 422
        assert client.get("/predictions/latest?horizon=2h").status_code == 422


def test_filtered_history_and_accuracy_alias_report_matured_rows_only(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite3"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        app.state.prediction_repository = horizon_repository(tmp_path)
        history = client.get("/predictions/history?symbol=SOL-USDT&status=pending")
        assert history.status_code == 200
        assert history.json()["count"] == 1
        assert history.json()["filters"]["symbol"] == "SOL/USDT"
        evaluated = client.get("/predictions/history?status=evaluated&limit=10").json()
        assert evaluated["count"] == 2
        assert all(item["status"] == "evaluated" for item in evaluated["items"])
        accuracy = client.get("/predictions/accuracy")
        assert accuracy.status_code == 200
        body = accuracy.json()
        assert body["overall"]["evaluated"] == 2
        assert body["overall"]["pending"] == 3
        assert body["overall"]["directional_accuracy"] == 1.0
        assert "not calibrated" in body["note"] or "not probabilities" in body["note"]
        assert client.get("/predictions/history?direction=NOPE").status_code == 422


def test_asset_endpoint_returns_the_three_horizons_and_validates_input(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite3"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        app.state.prediction_repository = horizon_repository(tmp_path)
        response = client.get("/predictions/BTC")
        assert response.status_code == 200
        body = response.json()
        assert body["symbol"] == "BTC/USDT"
        assert [item["horizon"] for item in body["items"]] == ["1h", "4h", "24h"]
        assert client.get("/predictions/BTC-USDT").json()["count"] == 3
        assert client.get("/predictions/DOGE").status_code == 404
        assert client.get("/predictions/NOPE!!").status_code == 422


def test_status_reports_counts_and_automation_flag_without_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite3"))
    monkeypatch.delenv("PREDICTION_SCHEDULER_ENABLED", raising=False)
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        app.state.prediction_repository = horizon_repository(tmp_path)
        body = client.get("/predictions/status").json()
        assert body["enabled"] is False and body["availability"] == "disabled"
        assert body["mode"] == "on_demand"
        assert body["stored"] == 5
        assert body["pending"] == 3
        assert body["evaluated_or_unavailable"] == 2
        assert body["probability_available"] is False
        assert "api_key" not in str(body).lower() and "token" not in str(body).lower()


def test_prediction_automation_flag_is_opt_in(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite3"))
    monkeypatch.setenv("PREDICTION_SCHEDULER_ENABLED", "true")
    monkeypatch.setenv("PREDICTION_REFRESH_INTERVAL_SECONDS", "120")
    monkeypatch.delenv("SIGNAL_SCHEDULER_ENABLED", raising=False)

    # The standalone prediction loop must not reach a provider during tests.
    async def fake_refresh(self, assets=None, *, now=None, force=False):
        return {"updated": 0, "skipped": 0, "failed": 0, "total": 0}

    monkeypatch.setattr("app.predictions.service.PredictionService.refresh_horizons",
                        fake_refresh)
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        assert app.state.prediction_scheduler_enabled is True
        assert app.state.prediction_refresh_interval_seconds == 120.0
        # With the signal scheduler off, the prediction-only loop hosts automation.
        assert app.state.prediction_scheduler is not None
        body = client.get("/predictions/status").json()
        assert body["enabled"] is True and body["availability"] == "running"
        assert body["mode"] == "scheduler+on_demand"
        assert body["refresh_interval_seconds"] == 120.0
        assert body["scheduler"]["cycle_count"] >= 0
