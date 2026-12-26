from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.main import app

from conftest import login

UTC = timezone.utc
NOW = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)


def seed(repo, rows, *, unavailable=None, discovery_skipped=0, skipped_details=()):
    scan_id = repo.record_scan_diagnostics(
        started_at=NOW, completed_at=NOW, attempted=len(rows), assets_scanned=2,
        actionable=1, rejected=1,
        unavailable=len(rows) - 2 if unavailable is None else unavailable,
        condition_stats={"trend_1h": {"label": "1H trend", "passed": 2, "failed": 0,
                                      "not_evaluated": 0}},
        discovered=100, supported=3, skipped=len(rows) - 2, failed=0,
        discovery_skipped=discovery_skipped, skipped_details=skipped_details)
    repo.replace_scan_results(scan_id=scan_id, scanned_at=NOW, rows=rows)
    return scan_id


ROWS = [
    {"symbol": "BTC/USDT", "market_type": "crypto", "asset_class": "crypto",
     "status": "generated", "direction": "LONG", "failed_condition": None, "reason": None},
    {"symbol": "ETH/USDT", "market_type": "crypto", "asset_class": "crypto",
     "status": "rejected", "direction": "WAIT", "failed_condition": "confirmation_15m",
     "reason": "15m confirmation is incomplete."},
    {"symbol": "XAUT/USDT", "market_type": "crypto", "asset_class": "metals",
     "status": "rejected", "direction": "WAIT", "failed_condition": "trend_1h",
     "reason": "1h trend is mixed."},
    {"symbol": "EUR/USD", "market_type": "forex", "asset_class": "forex",
     "status": "market_closed", "direction": None, "failed_condition": None,
     "reason": None},
    {"symbol": "LEO", "market_type": "crypto", "asset_class": "crypto",
     "status": "unavailable", "direction": None, "failed_condition": None,
     "reason": "no verified Binance Spot pair"},
]


def test_scanner_requires_authentication(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    monkeypatch.setenv("APP_ENV", "production")
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/scanner").status_code == 401


def test_scanner_reports_an_empty_scan_honestly(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        body = client.get("/scanner").json()
        assert body["items"] == [] and body["truncated"] is False
        assert body["scan"] is None
        assert set(body["coverage"]) == {"crypto", "forex", "metals"}
        assert all(bucket["instruments"] == 0 for bucket in body["coverage"].values())
        assert "not trading signals" in body["note"]


def test_scanner_returns_per_asset_rows_with_coverage_and_market_filter(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        scan_id = seed(app.state.signals, ROWS)
        body = client.get("/scanner").json()
        assert body["scan"]["completed_at"] is not None
        # Actionable first, then rejected evaluations, then unavailable assets.
        assert [item["symbol"] for item in body["items"]] == [
            "BTC/USDT", "ETH/USDT", "XAUT/USDT", "EUR/USD", "LEO"]
        coverage = body["coverage"]
        assert coverage["crypto"] == {"instruments": 3, "actionable": 1, "rejected": 1,
                                      "not_published": 0, "unavailable": 1}
        assert coverage["metals"] == {"instruments": 1, "actionable": 0, "rejected": 1,
                                      "not_published": 0, "unavailable": 0}
        assert coverage["forex"]["unavailable"] == 1
        rejected = next(item for item in body["items"] if item["symbol"] == "ETH/USDT")
        assert rejected["failed_condition"] == "confirmation_15m"
        assert rejected["reason"].startswith("15m confirmation")
        missing = next(item for item in body["items"] if item["symbol"] == "LEO")
        assert missing["status"] == "unavailable" and missing["direction"] is None

        metals = client.get("/scanner?market=metals").json()
        assert [item["symbol"] for item in metals["items"]] == ["XAUT/USDT"]
        assert metals["coverage"]["crypto"]["instruments"] == 3  # coverage stays whole-market
        assert client.get("/scanner?market=equities").status_code == 422
        assert client.get("/scanner?limit=2").json()["truncated"] is True
        assert app.state.signals.latest_scan_results()["scan_id"] == scan_id


def test_scanner_and_diagnostics_report_the_same_unavailable_assets(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        seed(app.state.signals, ROWS, unavailable=2, discovery_skipped=1,
             skipped_details=[{"symbol": "LEO", "reason": "no verified Binance Spot pair",
                               "stage": "discovery"},
                              {"symbol": "EUR/USD", "reason": "market_closed", "stage": "scan"}])
        scanner = client.get("/scanner").json()
        diagnostics = client.get("/signals/diagnostics").json()["scan"]
        coverage_total = sum(bucket["unavailable"] for bucket in scanner["coverage"].values())
        # The Scanner counts the discovery skip as an unavailable asset, and the
        # Signals diagnostics now report the same total.
        assert coverage_total == 2
        assert diagnostics["unavailable_assets"] == coverage_total
        assert diagnostics["discovery_skipped"] == 1
        reasons = {item["symbol"]: item["reason"] for item in diagnostics["skipped_details"]}
        assert reasons["LEO"] == "no verified Binance Spot pair"


def test_scanner_keeps_only_the_latest_cycle(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        seed(app.state.signals, ROWS)
        second = seed(app.state.signals, [ROWS[0]])
        retained = app.state.signals.latest_scan_results()
        assert retained["scan_id"] == second
        assert [item["symbol"] for item in retained["items"]] == ["BTC/USDT"]
