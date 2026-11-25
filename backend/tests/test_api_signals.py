from datetime import datetime, timezone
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
