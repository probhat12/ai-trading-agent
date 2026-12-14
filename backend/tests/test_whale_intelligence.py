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


def test_normalizers_store_one_aggressor_observation_without_counterparty():
    hl = normalize_hyperliquid_trade({"coin": "BTC", "users": ["0x" + "a" * 40, "0x" + "b" * 40],
        "px": "100000", "sz": "3", "time": 1767225600000, "hash": "h1", "tid": 77, "side": "B"},
        observed_at=NOW, threshold=250_000)
    assert len(hl) == 1 and hl[0].event_kind == WhaleEventKind.TRADE
    assert hl[0].direction == "buy" and hl[0].wallet == "0x" + "a" * 40
    assert hl[0].executed_size == 3 and hl[0].notional_usd == 300_000 and hl[0].alert
    assert hl[0].source_reference == "h1" and hl[0].details["counterparty_stored"] is False

    # The taker on the sell side is the second account, and only it is stored.
    sell = normalize_hyperliquid_trade({"coin": "BTC", "users": ["0x" + "a" * 40, "0x" + "b" * 40],
        "px": "100000", "sz": "3", "time": 1767225600000, "hash": "h1", "tid": 78, "side": "A"},
        observed_at=NOW, threshold=250_000)
    assert [e.wallet for e in sell] == ["0x" + "b" * 40] and sell[0].direction == "sell"

    lighter = normalize_lighter_trade({"trade_id": 44, "market_id": 0, "market_symbol": "BTC",
        "size": "2", "price": "50000", "usd_amount": "100000", "timestamp": 1767225600,
        "ask_account_id": 10, "bid_account_id": 20}, observed_at=NOW, threshold=75_000)
    assert [e.wallet for e in lighter] == ["20"]
    assert [e.direction for e in lighter] == ["buy"]
    assert lighter[0].details["counterparty_stored"] is False
    assert all(e.event_kind == WhaleEventKind.TRADE and e.quality == WhaleQuality.EXCHANGE_REPORTED for e in lighter)


def test_trade_volume_never_creates_open_positions_and_invalid_data_is_dropped():
    assert normalize_hyperliquid_trade({"coin": "BTC", "users": ["a", "b"], "px": "NaN", "sz": 1,
        "time": 1767225600, "hash": "h", "tid": 1}, observed_at=NOW, threshold=1) == []
    assert normalize_lighter_trade({"trade_id": 1, "market_symbol": "BTC", "size": 50, "price": 100,
        "timestamp": 1767225600, "ask_account_id": 1, "bid_account_id": 2},
        observed_at=NOW, threshold=1)[0].event_kind == WhaleEventKind.TRADE


def test_retention_archives_rows_before_deleting_and_keeps_recent_events(tmp_path):
    import gzip
    import json
    repo = WhaleRepository(tmp_path / "whales.sqlite", retention_days=1,
                           archive_dir=tmp_path / "archive")
    def trade(event_id, at):
        return WhaleEvent(event_id=event_id, exchange=WhaleExchange.HYPERLIQUID,
            event_kind="trade", wallet="0x" + "a" * 40, instrument="BTC", direction="buy",
            executed_size=1, notional_usd=100, occurred_at=at, observed_at=at,
            source="public trades", quality=WhaleQuality.EXCHANGE_REPORTED)
    old, recent = trade("old", NOW - timedelta(days=2)), trade("recent", NOW)
    repo.save_batch(WhaleExchange.HYPERLIQUID, events=[old, recent], positions=[],
                    attempted_at=NOW, succeeded_at=NOW)
    summary = repo.archive_and_prune(now=NOW)
    assert summary["verified"] is True and summary["archived"] == 1
    rows, total = repo.list_events()
    assert total == 1 and rows[0].event_id == "recent"
    with gzip.open(summary["archive_path"], "rt", encoding="utf-8") as handle:
        archived = [json.loads(line) for line in handle]
    assert [row["event_id"] for row in archived] == ["old"]


def test_default_retention_keeps_old_events_without_archiving(tmp_path):
    repo = WhaleRepository(tmp_path / "whales.sqlite")
    old = WhaleEvent(event_id="old", exchange=WhaleExchange.HYPERLIQUID, event_kind="trade",
        wallet="0x" + "a" * 40, instrument="BTC", direction="buy", executed_size=1,
        occurred_at=NOW - timedelta(days=10),
        observed_at=NOW, source="public trades", quality=WhaleQuality.EXCHANGE_REPORTED)
    repo.save_batch(WhaleExchange.HYPERLIQUID, events=[old], positions=[],
                    attempted_at=NOW, succeeded_at=NOW)
    summary = repo.archive_and_prune(now=NOW)
    assert summary["archived"] == 0 and summary["verified"] is True
    assert repo.list_events()[1] == 1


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
    assert len(events) == 2 and positions == [] and complete == [] and cursors == {"7": "12"}
    assert adapter.calls[1][0] == "trades" and "cursor" not in adapter.calls[1][1]

    adapter = FakeLighter([{"order_book_details": []},
        {"trades": [record(12), record(11)], "next_cursor": "older"}])
    events, positions, complete, cursors = asyncio.run(adapter.poll(
        settings=WhaleSettings(lighter_market_ids=(7,)), wallets=[], cursors={}, now=NOW))
    assert len(events) == 2 and cursors == {"7": "12"}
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
    assert len(trades) == 1 and {event.wallet for event in trades} == {"31"}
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
    rows, total = repo.list_events(wallet="2")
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
    service = WhaleService(repo, WhaleSettings(enabled=True, min_trade_usd=1),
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


def test_small_trades_fold_into_hourly_summaries_instead_of_rows(tmp_path):
    repo = WhaleRepository(tmp_path / "selective.sqlite")
    base = datetime(2026, 1, 1, 10, 15, tzinfo=timezone.utc)
    def trade(event_id, notional, at=base):
        return WhaleEvent(event_id=event_id, exchange=WhaleExchange.HYPERLIQUID,
            event_kind="trade", wallet="0x" + "a" * 40, instrument="BTC", direction="buy",
            executed_size=1, notional_usd=notional, occurred_at=at, observed_at=at,
            source="public trades", quality=WhaleQuality.EXCHANGE_REPORTED)
    stored = repo.save_batch(WhaleExchange.HYPERLIQUID, attempted_at=base, succeeded_at=base,
        positions=[], min_trade_usd=25_000,
        events=[trade("big", 80_000), trade("small-1", 1_000),
                trade("small-2", 3_000, base + timedelta(minutes=20))])
    assert stored == 1
    rows, total = repo.list_events()
    assert total == 1 and rows[0].event_id == "big"
    summary = repo.list_trade_summaries()
    assert len(summary) == 1
    assert summary[0]["trade_count"] == 2 and summary[0]["notional_usd"] == 4_000
    assert summary[0]["max_notional_usd"] == 3_000
    assert summary[0]["bucket_start"].startswith("2026-01-01T10:00:00")

    # The floor is configurable: lowering it stores the same trade as a row again.
    repo.save_batch(WhaleExchange.HYPERLIQUID, attempted_at=base, succeeded_at=base,
        positions=[], min_trade_usd=500, events=[trade("small-3", 1_000)])
    assert repo.list_events()[1] == 2


def test_backup_is_verified_and_prune_requires_a_verified_backup(tmp_path, monkeypatch):
    import sqlite3
    from pathlib import Path
    repo = WhaleRepository(tmp_path / "backup.sqlite", retention_days=1,
                           archive_dir=tmp_path / "archive")
    old = WhaleEvent(event_id="old", exchange=WhaleExchange.HYPERLIQUID, event_kind="trade",
        wallet="0x" + "a" * 40, instrument="BTC", direction="buy", executed_size=1,
        notional_usd=900_000, occurred_at=NOW - timedelta(days=3), observed_at=NOW,
        source="public trades", quality=WhaleQuality.EXCHANGE_REPORTED)
    repo.save_batch(WhaleExchange.HYPERLIQUID, events=[old], positions=[], attempted_at=NOW,
                    succeeded_at=NOW)
    backup = repo.backup_database(now=NOW)
    assert backup["verified"] is True and backup["integrity"] == "ok"
    assert Path(backup["path"]).exists()
    assert Path(backup["path"] + ".sha256").read_text().startswith(backup["sha256"])
    with sqlite3.connect(backup["path"]) as copy:
        assert copy.execute("SELECT COUNT(*) FROM whale_events").fetchone()[0] == 1

    summary = repo.archive_and_prune(now=NOW)
    assert summary["verified"] is True and summary["archived"] == 1
    assert summary["backup"]["verified"] is True
    assert repo.list_events()[1] == 0

    # A failed snapshot must abort the delete, leaving rows untouched.
    again = WhaleEvent(event_id="old-2", exchange=WhaleExchange.HYPERLIQUID, event_kind="trade",
        wallet="0x" + "a" * 40, instrument="BTC", direction="buy", executed_size=1,
        notional_usd=900_000, occurred_at=NOW - timedelta(days=3), observed_at=NOW,
        source="public trades", quality=WhaleQuality.EXCHANGE_REPORTED)
    repo.save_batch(WhaleExchange.HYPERLIQUID, events=[again], positions=[], attempted_at=NOW,
                    succeeded_at=NOW)
    monkeypatch.setattr(repo, "backup_database", lambda **_: {"verified": False})
    aborted = repo.archive_and_prune(now=NOW)
    assert aborted["verified"] is False and aborted["reason"] == "backup_verification_failed"
    assert aborted["archived"] == 0 and repo.list_events()[1] == 1


def test_storage_status_and_cleanup_plan_never_delete(tmp_path):
    repo = WhaleRepository(tmp_path / "storage.sqlite", retention_days=1,
                           archive_dir=tmp_path / "archive")
    def trade(event_id, at):
        return WhaleEvent(event_id=event_id, exchange=WhaleExchange.HYPERLIQUID,
            event_kind="trade", wallet="0x" + "a" * 40, instrument="BTC", direction="buy",
            executed_size=1, notional_usd=100, occurred_at=at, observed_at=at,
            source="public trades", quality=WhaleQuality.EXCHANGE_REPORTED)
    repo.save_batch(WhaleExchange.HYPERLIQUID, attempted_at=NOW, succeeded_at=NOW, positions=[],
        events=[trade("old", NOW - timedelta(days=2)), trade("recent", NOW)])
    status = repo.storage_status(max_database_mb=1)
    assert status["event_count"] == 2 and status["database_bytes"] > 0
    assert status["total_bytes"] >= status["database_bytes"]
    assert status["over_cap"] == (status["total_bytes"] > 1024 * 1024)
    assert status["retention_days"] == 1
    plan = repo.cleanup_plan(now=NOW)
    assert plan["events_eligible"] == 1 and plan["delete_performed"] is False
    assert repo.list_events()[1] == 2


def test_selection_settings_are_configurable_and_validated(monkeypatch):
    monkeypatch.setenv("WHALE_MIN_TRADE_USD", "50000")
    monkeypatch.setenv("WHALE_RETENTION_DAYS", "7")
    monkeypatch.setenv("WHALE_MAX_DB_MB", "512")
    monkeypatch.setenv("WHALE_AUTO_PRUNE", "true")
    settings = WhaleSettings.from_env()
    assert settings.min_trade_usd == 50_000 and settings.retention_days == 7
    assert settings.max_database_mb == 512 and settings.auto_prune is True
    monkeypatch.setenv("WHALE_MIN_TRADE_USD", "300000")
    try:
        WhaleSettings.from_env()
        assert False, "a storage floor above the alert threshold must be rejected"
    except ValueError:
        pass


def test_whale_storage_and_summary_routes_keep_existing_api_shape(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "signals.sqlite"))
    monkeypatch.setenv("WHALE_DB_PATH", str(tmp_path / "whales.sqlite"))
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("WHALE_INTELLIGENCE_ENABLED", raising=False)
    monkeypatch.delenv("SIGNAL_SCHEDULER_ENABLED", raising=False)
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/whales/storage").status_code == 401
        login(client)
        storage = client.get("/whales/storage")
        assert storage.status_code == 200
        body = storage.json()
        assert {"status", "cleanup_plan", "retention"} <= set(body)
        assert body["cleanup_plan"]["delete_performed"] is False
        assert body["retention"]["auto_prune"] in (True, False)
        summaries = client.get("/whales/summaries")
        assert summaries.status_code == 200 and summaries.json()["items"] == []
        health = client.get("/whales/health").json()
        assert health["items"] and health["storage"]["event_count"] == 0
        assert health["min_trade_usd"] > 0 and health["auto_prune"] is False


def test_whale_routes_require_authentication_and_admin_for_tracking(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "signals.sqlite"))
    monkeypatch.setenv("WHALE_DB_PATH", str(tmp_path / "whales.sqlite"))
    monkeypatch.setenv("APP_ENV", "production")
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
