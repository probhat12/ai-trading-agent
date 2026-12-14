from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
from app.main import app
from conftest import login


def payload(direction="LONG",symbol="BTC/USDT"):
    data={"instrument_id":"coingecko:bitcoin","symbol":symbol,"market_type":"crypto","direction":direction,"strategy_name":"test","generated_at":datetime.now(timezone.utc).isoformat(),"data_sources":{"1h":"binance_spot","15m":"binance_spot"},"data_as_of":{},"data_age_seconds":{},"indicators":{"rsi":55},"reasons":["fixture"],"invalidation_conditions":["stop close"]}
    if direction=="LONG": data.update(entry_low=100,entry_high=101,stop_loss=90,target1=110,target2=120,risk_per_unit=11,reward_risk=1.8,target2_reward_risk=2.8)
    return data

def test_signal_api_create_list_detail_settings_and_market_status(monkeypatch,tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH",str(tmp_path/"api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        created=client.post("/signals",json=payload())
        assert created.status_code==201
        signal=created.json()["signal"]
        assert signal["status"]=="active" and signal["instrument_id"]=="coingecko:bitcoin"
        latest=client.get("/signals/latest?limit=10").json()
        assert latest["total"]==1 and latest["items"][0]["signal_id"]==signal["signal_id"]
        history=client.get("/signals?direction=LONG&status=active&symbol=BTC%2FUSDT").json()
        assert history["total"]==1
        detail=client.get(f"/signals/{signal['signal_id']}").json()
        assert detail["events"][0]["event_type"]=="created"
        assert client.patch("/notifications/settings",json={"enabled":True}).json()["enabled"] is True
        assert client.get("/notifications/settings").json()["wait_enabled"] is False
        assert client.get("/market/status").json()=={"items":[]}
        assert client.get("/signals/not-a-uuid").status_code==404


def test_wait_evaluations_are_hidden_from_the_feed_and_invalid_plans_are_rejected(monkeypatch,tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH",str(tmp_path/"api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        assert client.post("/signals",json=payload("WAIT","ETH/USDT")).status_code==201
        assert client.post("/signals",json=payload("LONG","BTC/USDT")).status_code==201
        # Incomplete or invalid LONG plans never reach storage.
        incomplete=payload("LONG"); incomplete.pop("stop_loss")
        assert client.post("/signals",json=incomplete).status_code==422
        unordered=payload("LONG"); unordered.update(stop_loss=110,target1=105)
        assert client.post("/signals",json=unordered).status_code==422

        feed=client.get("/signals").json()
        assert feed["total"]==1 and feed["items"][0]["direction"]=="LONG"
        latest=client.get("/signals/latest").json()
        assert latest["total"]==1 and all(item["direction"]!="WAIT" for item in latest["items"])
        # WAIT evaluations stay queryable for internal diagnostics only.
        waits=client.get("/signals?direction=WAIT").json()
        assert waits["total"]==1 and waits["items"][0]["direction"]=="WAIT"
        assert client.get("/signals?include_wait=true").json()["total"]==2
        diagnostics=client.get("/signals/diagnostics").json()
        assert diagnostics["stored_wait_evaluations"]==1
        assert "scan" in diagnostics


def test_latest_feed_excludes_stopped_expired_and_invalidated_signals(monkeypatch,tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH",str(tmp_path/"api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        first=client.post("/signals",json=payload("LONG","BTC/USDT")).json()["signal"]
        assert client.get("/signals/latest").json()["total"]==1
        # Once a setup is invalidated it is history, never the latest feed item.
        app.state.signals.invalidate(first["signal_id"],"fixture invalidation")
        latest=client.get("/signals/latest").json()
        assert latest["total"]==0 and latest["items"]==[]
        assert client.get("/signals?status=invalidated").json()["total"]==1
        # An elapsed validity window is excluded even if the lifecycle sweeper has
        # not run (the scheduler is optional and may be stopped).
        client.post("/signals",json=payload("LONG","ETH/USDT"))
        app.state.signals.expire_due(now=datetime.now(timezone.utc)+timedelta(days=30))
        assert client.get("/signals/latest").json()["total"]==0
        assert client.get("/signals?status=expired").json()["total"]==1


def test_operational_health_is_protected_and_reports_independent_components(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("SIGNAL_SCHEDULER_ENABLED", raising=False)
    monkeypatch.delenv("NEWS_INTELLIGENCE_ENABLED", raising=False)
    monkeypatch.delenv("WHALE_INTELLIGENCE_ENABLED", raising=False)
    monkeypatch.delenv("PREDICTION_SCHEDULER_ENABLED", raising=False)
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/health").status_code == 401
        login(client)
        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["backend"]["status"] == "healthy"
        assert body["databases"]["authentication"] == "available"
        assert body["jobs"]["signals"]["availability"] == "disabled"
        assert body["jobs"]["news"]["availability"] == "disabled"
        assert body["jobs"]["whales"]["availability"] == "disabled"
        assert body["jobs"]["market_snapshots"]["mode"] == "on_demand"
        assert body["jobs"]["predictions"]["enabled"] is False
        assert body["jobs"]["predictions"]["availability"] == "disabled"
        assert body["databases"]["predictions"] == "available"
        assert "last_scan" in body["jobs"]["signals"]
        assert "path" not in str(body).lower()


def test_market_movers_endpoint_is_labeled_ranking_context(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    monkeypatch.delenv("SIGNAL_SCHEDULER_ENABLED", raising=False)
    with TestClient(app, base_url="https://testserver") as client:
        login(client)

        class FakeUniverse:
            async def refresh(self, *, now=None, force=False):
                return None

            def movers(self, limit=5):
                return {"as_of": datetime.now(timezone.utc).isoformat(), "universe_size": 100,
                        "supported_count": 42, "stale": False, "error": None,
                        "note": "Market movers are ranking context, not trade signals.",
                        "gainers": [{"symbol": "BTC/USDT", "wire_symbol": "BTCUSDT", "name": "Bitcoin",
                                     "rank": 1, "price": 65000, "change_24h_percent": 5.5,
                                     "market_cap": 1, "asset_class": "crypto", "image_url": None}],
                        "losers": []}

        app.state.crypto_universe = FakeUniverse()
        response = client.get("/market/movers?limit=5")
        assert response.status_code == 200
        body = response.json()
        assert body["gainers"][0]["symbol"] == "BTC/USDT"
        assert body["supported_count"] == 42
        assert "not trade signals" in body["note"]
