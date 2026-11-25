import asyncio
from datetime import datetime, timedelta, timezone

import httpx
from fastapi.testclient import TestClient

from app.main import app
from app.whales.adapters import LighterAdapter, _request_json, normalize_hyperliquid_trade, normalize_lighter_trade
from app.whales.models import (WhaleEvent, WhaleEventKind, WhaleExchange, WhalePosition,
                               WhaleQuality, WhaleSettings, normalize_wallet)
from app.whales.repository import WhaleRepository
from app.whales.service import WhaleService, coverage_notes
from conftest import login

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_normalizers_preserve_execution_and_counterparty_details():
    hl = normalize_hyperliquid_trade({"coin": "BTC", "users": ["0x" + "a" * 40, "0x" + "b" * 40],
        "px": "100000", "sz": "3", "time": 1767225600000, "hash": "h1", "tid": 77, "side": "B"},
        observed_at=NOW, threshold=250_000)
    assert len(hl) == 2 and all(e.event_kind == WhaleEventKind.TRADE for e in hl)
    assert hl[0].direction == "buy" and hl[1].direction == "sell"
    assert hl[0].executed_size == 3 and hl[0].notional_usd == 300_000 and hl[0].alert
    assert hl[0].wallet != hl[1].wallet and hl[0].source_reference == "h1"

    lighter = normalize_lighter_trade({"trade_id": 44, "market_id": 0, "market_symbol": "BTC",
        "size": "2", "price": "50000", "usd_amount": "100000", "timestamp": 1767225600,
        "ask_account_id": 10, "bid_account_id": 20}, observed_at=NOW, threshold=75_000)
    assert [e.wallet for e in lighter] == ["20", "10"]
    assert [e.direction for e in lighter] == ["buy", "sell"]
    assert all(e.event_kind == WhaleEventKind.TRADE and e.quality == WhaleQuality.EXCHANGE_REPORTED for e in lighter)


def test_trade_volume_never_creates_open_positions_and_invalid_data_is_dropped():
    assert normalize_hyperliquid_trade({"coin": "BTC", "users": ["a", "b"], "px": "NaN", "sz": 1,
        "time": 1767225600, "hash": "h", "tid": 1}, observed_at=NOW, threshold=1) == []
    assert normalize_lighter_trade({"trade_id": 1, "market_symbol": "BTC", "size": 50, "price": 100,
        "timestamp": 1767225600, "ask_account_id": 1, "bid_account_id": 2},
        observed_at=NOW, threshold=1)[0].event_kind == WhaleEventKind.TRADE


def test_snapshot_deltas_and_closures_are_only_from_verified_complete_snapshots(tmp_path):
    repo = WhaleRepository(tmp_path / "whales.sqlite")
    exchange, wallet = WhaleExchange.HYPERLIQUID, "0x" + "a" * 40
    def position(size, at):
        return WhalePosition(exchange=exchange, wallet=wallet, instrument="BTC", direction="long", size=size,
            entry_price=100, notional_usd=size * 100, observed_at=at, source="exchange positions endpoint")
    trade = WhaleEvent(event_id="trade-1", exchange=exchange, event_kind="trade", wallet=wallet,
        instrument="BTC", direction="buy", executed_size=100, notional_usd=10000, occurred_at=NOW,
        observed_at=NOW, source="public trades", quality=WhaleQuality.EXCHANGE_REPORTED)
    repo.save_batch(exchange, events=[trade], positions=[], attempted_at=NOW, succeeded_at=NOW)
    assert repo.list_positions() == []
    repo.save_batch(exchange, events=[], positions=[position(4, NOW)], attempted_at=NOW, succeeded_at=NOW)
    repo.save_batch(exchange, events=[], positions=[position(3, NOW + timedelta(minutes=1))],
        attempted_at=NOW + timedelta(minutes=1), complete_wallets=[wallet], succeeded_at=NOW + timedelta(minutes=1))
    rows, total = repo.list_events(event_kind="position_reduction")
    assert total == 1 and rows[0].position_change == -1
    repo.save_batch(exchange, events=[], positions=[], attempted_at=NOW + timedelta(minutes=2),
        complete_wallets=[wallet], succeeded_at=NOW + timedelta(minutes=2))
    rows, total = repo.list_events(event_kind="position_reduction")
    assert total == 2 and rows[0].details["position_closed"] is True
    assert repo.list_positions() == []


def test_position_sign_flip_is_a_close_and_new_open_not_one_mislabeled_change(tmp_path):
    repo = WhaleRepository(tmp_path / "flip.sqlite")
    wallet = "0x" + "b" * 40
    def p(direction, size, at):
        return WhalePosition(exchange=WhaleExchange.HYPERLIQUID, wallet=wallet, instrument="ETH",
            direction=direction, size=size, notional_usd=size * 100, observed_at=at, source="clearinghouseState")
    repo.save_batch(WhaleExchange.HYPERLIQUID, events=[], positions=[p("long", 3, NOW)], attempted_at=NOW, succeeded_at=NOW)
    repo.save_batch(WhaleExchange.HYPERLIQUID, events=[], positions=[p("short", 1, NOW + timedelta(minutes=1))],
        attempted_at=NOW + timedelta(minutes=1), succeeded_at=NOW + timedelta(minutes=1))
    reductions, _ = repo.list_events(event_kind="position_reduction")
    increases, _ = repo.list_events(event_kind="position_increase")
    assert len(reductions) == len(increases) == 1
    assert reductions[0].position_change == -3 and reductions[0].position_size == 0
    assert increases[0].position_change == -1 and increases[0].position_size == 1


def test_lighter_pagination_uses_last_seen_trade_and_reports_gaps():
    class FakeLighter(LighterAdapter):
        def __init__(self, pages): self.pages, self.calls = list(pages), []
        async def _get(self, path, params): self.calls.append((path, params)); return self.pages.pop(0)
        async def aclose(self): pass
    def record(i):
        return {"trade_id": i, "market_id": 7, "market_symbol": "BTC", "size": "1", "price": "10",
            "timestamp": 1767225600, "ask_account_id": 1, "bid_account_id": 2}
    adapter = FakeLighter([{"order_book_details": []}, {"trades": [record(12), record(11), record(10)], "next_cursor": "older"}])
    events, positions, complete, cursors = asyncio.run(adapter.poll(
        settings=WhaleSettings(lighter_market_ids=(7,)), wallets=[], cursors={"7": "10"}, now=NOW))
    assert len(events) == 4 and positions == [] and complete == [] and cursors == {"7": "12"}
    assert adapter.calls[1][0] == "trades" and "cursor" not in adapter.calls[1][1]

    adapter = FakeLighter([{"order_book_details": []},
        {"trades": [record(12), record(11)], "next_cursor": "older"}])
    events, positions, complete, cursors = asyncio.run(adapter.poll(
        settings=WhaleSettings(lighter_market_ids=(7,)), wallets=[], cursors={}, now=NOW))
    assert len(events) == 4 and cursors == {"7": "12"}
    assert len(adapter.calls) == 2  # Initial seed is bounded; no historical backfill.

    adapter = FakeLighter([{"order_book_details": []}] + [{"trades": [record(i) for i in range(600, 500, -1)], "next_cursor": "page2"} for _ in range(6)])
    try:
        asyncio.run(adapter.poll(settings=WhaleSettings(lighter_market_ids=(7,)), wallets=[], cursors={"7": "1"}, now=NOW))
        assert False, "unresolved cursor gap should be reported"
    except RuntimeError as exc:
        assert "Incomplete" in str(exc) or "CursorGap" in str(exc)


def test_lighter_live_public_poll_maps_account_positions_without_private_liquidation_auth():
    class FakeLighter(LighterAdapter):
        def __init__(self):
            self.calls = []
            self.responses = [
                {"order_book_details": [{"market_id": 7, "symbol": "ETH"}]},
                {"trades": [{"trade_id": 99, "market_id": 7, "market_symbol": "ETH",
                    "size": "2", "price": "50000", "timestamp": 1767225600000,
                    "ask_account_id": 32, "bid_account_id": 31}], "next_cursor": "older"},
                {"accounts": [{"index": 31, "positions": [{"market_id": 7, "symbol": "ETH",
                    "sign": -1, "position": "2", "position_value": "100000",
                    "avg_entry_price": "50000"}]}]},
            ]
        async def _get(self, path, params):
            self.calls.append(path)
            return self.responses.pop(0)
        async def aclose(self): pass
    from app.whales.models import TrackedWallet
    tracked = TrackedWallet(wallet_id="w31", exchange=WhaleExchange.LIGHTER, address="31", label=None,
        active=True, first_seen_at=NOW, last_seen_at=NOW)
    adapter = FakeLighter()
    events, positions, complete, cursors = asyncio.run(adapter.poll(
        settings=WhaleSettings(lighter_market_ids=(7,)), wallets=[tracked], cursors={}, now=NOW))
    trades = [event for event in events if event.event_kind == WhaleEventKind.TRADE]
    assert len(trades) == 2 and {event.wallet for event in trades} == {"31", "32"}
    assert {event.instrument for event in trades} == {"ETH"}
    assert len(positions) == 1 and positions[0].direction == "short"
    assert positions[0].size == 2 and positions[0].notional_usd == 100000
    assert positions[0].verified is True and complete == ["31"]
    assert cursors == {"7": "99"}
    assert adapter.calls == ["orderBookDetails", "trades", "account"]

def test_scheduler_poll_and_websocket_leases_are_independent_and_fenced(tmp_path):
    repo = WhaleRepository(tmp_path / "leases.sqlite")
    now = datetime.now(timezone.utc)
    token_a = repo.acquire_lease("worker-a", now=now, seconds=90)
    stream_a = repo.acquire_lease("worker-a", now=now, seconds=90, lease_name="stream")
    assert token_a == stream_a == 1
    assert repo.acquire_lease("worker-b", now=now, seconds=90) is None
    assert repo.acquire_lease("worker-b", now=now, seconds=90, lease_name="stream") is None
    assert repo.renew_lease("worker-a", stream_a, now=now + timedelta(seconds=20), seconds=90, lease_name="stream")
    repo.release_lease("worker-a", stream_a, lease_name="stream")
    assert repo.acquire_lease("worker-b", now=now + timedelta(seconds=21), seconds=90) is None
    assert repo.acquire_lease("worker-b", now=now + timedelta(seconds=21), seconds=90, lease_name="stream") == 2


def test_market_cursor_survives_repository_restart(tmp_path):
    path = tmp_path / "cursor.sqlite"
    now = datetime.now(timezone.utc)
    first = WhaleRepository(path)
    first.set_cursor(WhaleExchange.LIGHTER, "0", "43006557017", now)
    reopened = WhaleRepository(path)
    assert reopened.get_cursor(WhaleExchange.LIGHTER, "0") == "43006557017"


def test_event_history_reports_repeated_wallet_activity(tmp_path):
    repo = WhaleRepository(tmp_path / "repeat.sqlite")
    events = normalize_lighter_trade({"trade_id": 14, "market_symbol": "BTC", "size": 1, "price": 10,
        "timestamp": 1767225600, "ask_account_id": 1, "bid_account_id": 2}, observed_at=NOW, threshold=1000)
    other = normalize_lighter_trade({"trade_id": 15, "market_symbol": "BTC", "size": 1, "price": 10,
        "timestamp": 1767225601, "ask_account_id": 1, "bid_account_id": 2}, observed_at=NOW, threshold=1000)
    repo.save_batch(WhaleExchange.LIGHTER, events=events+other, positions=[], attempted_at=NOW, succeeded_at=NOW)
    rows, total = repo.list_events(wallet="1")
    assert total == 2 and all(row.repeat_count == 2 for row in rows)


def test_trade_event_deduplication_and_wallet_normalization(tmp_path):
    repo = WhaleRepository(tmp_path / "whales.sqlite")
    event = normalize_lighter_trade({"trade_id": 7, "market_symbol": "ETH", "size": 1, "price": 10,
        "timestamp": 1767225600, "ask_account_id": 1, "bid_account_id": 2}, observed_at=NOW, threshold=1)[0]
    assert repo.save_batch(WhaleExchange.LIGHTER, events=[event], positions=[], attempted_at=NOW, succeeded_at=NOW) == 1
    assert repo.save_batch(WhaleExchange.LIGHTER, events=[event], positions=[], attempted_at=NOW, succeeded_at=NOW) == 0
    assert normalize_wallet(WhaleExchange.HYPERLIQUID, "0x" + "A" * 40) == "0x" + "a" * 40
    assert normalize_wallet(WhaleExchange.LIGHTER, "00042") == "42"
    try:
        normalize_wallet(WhaleExchange.HYPERLIQUID, "0x123")
        assert False, "invalid address should be rejected"
    except ValueError:
        pass


def test_retry_after_and_retry_budget_on_rate_limit(monkeypatch):
    calls = 0
    async def no_sleep(_): pass
    monkeypatch.setattr("app.whales.adapters.asyncio.sleep", no_sleep)
    def handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(429 if calls == 1 else 200, headers={"Retry-After": "0"}, json={"ok": True})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert asyncio.run(_request_json(client, "GET", "https://exchange.test", params={})) == {"ok": True}
    assert calls == 2
    asyncio.run(client.aclose())


def test_collection_recovers_after_provider_downtime_without_losing_cursor(tmp_path):
    observed = datetime.now(timezone.utc)
    event = normalize_lighter_trade({"trade_id": 73, "market_symbol": "ETH", "size": 1, "price": 100,
        "timestamp": int(observed.timestamp()), "ask_account_id": 1, "bid_account_id": 2},
        observed_at=observed, threshold=1000)[0]
    class HealthyHyperliquid:
        async def poll(self, **kwargs): return [], [], [], {}
        async def aclose(self): pass
    class RecoveringLighter:
        def __init__(self): self.attempts = 0
        async def poll(self, **kwargs):
            self.attempts += 1
            if self.attempts == 1: raise RuntimeError("provider unavailable")
            return [event], [], [], {"0": "73"}
        async def aclose(self): pass
    repo = WhaleRepository(tmp_path / "recovery.sqlite")
    lighter = RecoveringLighter()
    service = WhaleService(repo, WhaleSettings(enabled=True),
        hyperliquid=HealthyHyperliquid(), lighter=lighter)
    asyncio.run(service.collect_once())
    failed = {row.exchange: row for row in repo.health(enabled=True, notes=coverage_notes(WhaleSettings()))}
    assert failed[WhaleExchange.LIGHTER].availability == "unavailable"
    asyncio.run(service.collect_once())
    recovered = {row.exchange: row for row in repo.health(enabled=True, notes=coverage_notes(WhaleSettings()))}
    assert recovered[WhaleExchange.LIGHTER].availability == "available"
    assert recovered[WhaleExchange.LIGHTER].last_success_at is not None
    assert repo.get_cursor(WhaleExchange.LIGHTER, "0") == "73"
    assert repo.list_events(exchange="lighter")[1] == 1


def test_retry_after_timeout_retries_then_parses_provider_json(monkeypatch):
    calls = 0
    async def no_sleep(_): pass
    monkeypatch.setattr("app.whales.adapters.asyncio.sleep", no_sleep)
    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("simulated timeout")
        return httpx.Response(200, json={"ok": True})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert asyncio.run(_request_json(client, "GET", "https://exchange.test", params={})) == {"ok": True}
    assert calls == 2
    asyncio.run(client.aclose())


def test_service_isolates_provider_failures_and_reports_limitations(tmp_path):
    class Adapter:
        def __init__(self, fail=False): self.fail, self.closed = fail, False
        async def poll(self, **kwargs):
            if self.fail: raise RuntimeError("network details not exposed")
            return [], [], [], {}
        async def aclose(self): self.closed = True
    repo = WhaleRepository(tmp_path / "whales.sqlite")
    hl, lighter = Adapter(True), Adapter()
    service = WhaleService(repo, WhaleSettings(enabled=True), hyperliquid=hl, lighter=lighter)
    asyncio.run(service.collect_once())
    health = {row.exchange: row for row in repo.health(enabled=True, notes=coverage_notes(WhaleSettings()))}
    assert health[WhaleExchange.HYPERLIQUID].availability == "unavailable"
    assert health[WhaleExchange.HYPERLIQUID].last_error_type == "RuntimeError"
    assert health[WhaleExchange.LIGHTER].availability == "available"
    assert "tracked" in health[WhaleExchange.LIGHTER].coverage_note


def test_whale_routes_require_authentication_and_admin_for_tracking(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "signals.sqlite"))
    monkeypatch.setenv("WHALE_DB_PATH", str(tmp_path / "whales.sqlite"))
    monkeypatch.delenv("WHALE_INTELLIGENCE_ENABLED", raising=False)
    monkeypatch.delenv("SIGNAL_SCHEDULER_ENABLED", raising=False)
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/whales/events").status_code == 401
        login(client)
        health = client.get("/whales/health")
        assert health.status_code == 200
        assert all(item["is_stale"] is False for item in health.json()["items"])
        client.app.state.whale_settings = WhaleSettings(enabled=True)
        enabled_health = client.get("/whales/health").json()
        assert all(item["is_stale"] is True for item in enabled_health["items"])
        assert client.get("/whales/events").json()["items"] == []
        token = client.get("/auth/session").json()["csrf_token"]
        response = client.post("/whales/wallets", json={"exchange": "lighter", "address": "23"},
                               headers={"X-CSRF-Token": token, "Origin": "https://testserver"})
        assert response.status_code == 201
        assert response.json()["address"] == "23"
        assert client.post("/whales/wallets", json={"exchange": "lighter", "address": "23"},
                           headers={"X-CSRF-Token": token, "Origin": "https://testserver"}).status_code == 409
        assert client.get("/whales/wallets").json()["items"][0]["address"] == "23"
        created = client.post("/auth/users", json={"username": "reader", "password": "a strong password 42", "role": "viewer"})
        assert created.status_code == 201
        login(client, username="reader", password="a strong password 42")
        csrf = client.get("/auth/session").json()["csrf_token"]
        denied = client.post("/whales/wallets", json={"exchange": "lighter", "address": "24"},
                             headers={"X-CSRF-Token": csrf, "Origin": "https://testserver"})
        assert denied.status_code == 403
