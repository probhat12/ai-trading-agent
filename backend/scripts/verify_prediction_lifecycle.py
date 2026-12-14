"""Verify the multi-horizon prediction lifecycle against real market data.

This is a verification tool, not part of the trading path. It uses public
Binance Spot candles and an isolated scratch database; it never places an order,
never touches the operator's databases and never fabricates candles.

Checks performed:

* live generation of 15m and 1h/4h/24h predictions for BTC, ETH and SOL;
* duplicate prevention on repeated refreshes;
* immutability of stored predictions;
* refusal to score predictions before ``matures_at``;
* maturation of predictions built from *earlier real candles* (historical
  replay, clearly labelled below) using the exact maturity candle;
* failure isolation for an unsupported symbol;
* restart recovery on the same database.

The historical replay is a real-market replay, not a 24-hour wait. It is
distinguished from live observations in the printed report.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("BANKRUPT_SKIP_LOCAL_ENV", "1")

from app.data.binance import BinanceMarketData  # noqa: E402
from app.models.market import normalize_candles  # noqa: E402
from app.predictions.horizon import (  # noqa: E402
    HORIZONS, HORIZON_HOURS, HorizonInputs, build_horizon_predictions,
)
from app.predictions.repository import PredictionRepository  # noqa: E402
from app.predictions.service import (  # noqa: E402
    BENCHMARKS, PredictionAsset, PredictionService,
)

UTC = timezone.utc
REPLAY_LOOKBACK = timedelta(hours=30)
HORIZON_CANDLE_LIMIT = 300
HORIZON_4H_LIMIT = 260


def _payloads(repository: PredictionRepository) -> dict[str, str]:
    rows = repository.query_horizons(limit=5000)
    return {item.prediction_id: item.model_dump_json() for item in rows}


def _check(name: str, passed: bool, detail) -> dict:
    return {"check": name, "passed": bool(passed), "detail": detail}


async def _fetch_completed(binance, symbol: str, timeframe: str, limit: int,
                           until: datetime):
    batch = await binance.fetch_klines(symbol, timeframe, limit=limit)
    candles = [candle for candle in batch.candles
               if candle.is_closed and candle.close_time <= until]
    return normalize_candles(candles, detect_gaps=False)


async def verify(scratch_dir: Path) -> dict:
    report: dict = {"database": str(scratch_dir / "predictions.sqlite3"),
                    "live_checks": [], "replay_checks": []}
    db_path = str(scratch_dir / "predictions.sqlite3")
    now = datetime.now(UTC).replace(microsecond=0)
    binance = BinanceMarketData()
    repository = PredictionRepository(":memory:", database_path=db_path)
    service = PredictionService(repository, binance=binance, max_concurrency=3)

    try:
        # --- A1: live 15m generation -----------------------------------
        summary = await service.refresh(BENCHMARKS, now=now)
        report["live_checks"].append(_check(
            "15m predictions generated for BTC/ETH/SOL",
            summary["updated"] == 3 and summary["failed"] == 0, summary))

        # --- A2: live horizon generation --------------------------------
        decision = now.replace(minute=0, second=0, microsecond=0)
        horizon_summary = await service.refresh_horizons(BENCHMARKS, now=now)
        live_rows = repository.query_horizons(limit=5000)
        live_symbols = sorted({row.symbol for row in live_rows})
        live_horizons = sorted({row.horizon for row in live_rows})
        report["live_checks"].append(_check(
            "1h/4h/24h horizons generated for all benchmarks",
            horizon_summary["updated"] == 3 and live_symbols == sorted(
                asset.symbol for asset in BENCHMARKS)
            and live_horizons == sorted(HORIZONS),
            {**horizon_summary, "symbols": live_symbols, "horizons": live_horizons}))
        report["live_observation"] = {
            "decision_time": decision.isoformat(),
            "calls": [{"symbol": row.symbol, "horizon": row.horizon,
                       "direction": row.direction,
                       "structural_score": row.structural_score,
                       "price_at_prediction": row.price_at_prediction,
                       "matures_at": row.matures_at.isoformat()}
                      for row in live_rows],
        }
        report["live_checks"].append(_check(
            "live horizon rows are pending and carry no fabricated outcome",
            all(row.status == "pending" and row.outcome_direction is None
                and row.correct is None for row in live_rows)
            and len(live_rows) == 9, {"rows": len(live_rows),
                                      "statuses": sorted({row.status for row in live_rows})}))

        # --- A3: duplicate prevention -----------------------------------
        before = _payloads(repository)
        repeat = await service.refresh(BENCHMARKS, now=now)
        repeat_horizons = await service.refresh_horizons(BENCHMARKS, now=now)
        after = _payloads(repository)
        report["live_checks"].append(_check(
            "repeated refresh stores no duplicates or rewrites",
            repeat["skipped"] == 3 and repeat_horizons["skipped"] == 3
            and before == after and len(after) == 9,
            {"15m_skipped": repeat["skipped"], "horizon_skipped": repeat_horizons["skipped"],
             "rows": len(after), "payloads_unchanged": before == after}))

        # --- A4: immutability under a forced re-store -------------------
        sample = repository.query_horizons(limit=1)[0]
        stored_again = repository.store_horizon(sample.model_copy(
            update={"prediction_id": "forced-second-id"}))
        report["live_checks"].append(_check(
            "identity key prevents a second row for the same candle",
            stored_again is False and _payloads(repository) == before,
            {"second_insert": stored_again}))

        # --- A5: no premature evaluation --------------------------------
        early = await service.evaluate_horizons(now=now)
        report["live_checks"].append(_check(
            "unmatured predictions are not evaluated",
            early["evaluated"] == 0 and early["still_pending"] == 9
            and repository.evaluated_horizons() == [], early))

        # --- A6: failure isolation --------------------------------------
        bad = await service.refresh_horizons(
            [PredictionAsset("NOTREAL/USDT")], now=now)
        report["live_checks"].append(_check(
            "provider/validation failure is isolated and history is intact",
            bad["failed"] == 1 and _payloads(repository) == before,
            {"failure": bad, "history_unchanged": _payloads(repository) == before}))

        # --- B1: historical replay maturation ---------------------------
        replay_decision = (now - REPLAY_LOOKBACK).replace(minute=0, second=0, microsecond=0)
        replay_rows = 0
        for asset in BENCHMARKS:
            hourly = await _fetch_completed(binance, asset.symbol, "1h",
                                            HORIZON_CANDLE_LIMIT, replay_decision)
            four_hour = await _fetch_completed(binance, asset.symbol, "4h",
                                              HORIZON_4H_LIMIT, replay_decision)
            if len(hourly.candles) < 220 or len(four_hour.candles) < 200:
                raise RuntimeError(f"not enough real history to replay {asset.symbol}")
            if hourly.candles[-1].close_time != replay_decision:
                raise RuntimeError("replay decision time is not a closed hour")
            predictions = build_horizon_predictions(HorizonInputs(
                symbol=asset.symbol, hourly=hourly, four_hour=four_hour,
                decision_time=replay_decision, now=replay_decision,
                price=float(hourly.candles[-1].close)))
            for prediction in predictions:
                replay_rows += 1 if repository.store_horizon(
                    prediction.model_copy(update={"prediction_id": f"replay-{asset.symbol.replace('/', '-')}-{prediction.horizon}"})) else 0

        premature = await service.evaluate_horizons(now=replay_decision + timedelta(minutes=30))
        rows_at_decision = [row for row in repository.query_horizons(limit=5000)
                            if row.decision_time == replay_decision]
        report["replay_checks"].append(_check(
            "replayed predictions stay pending until maturity",
            replay_rows == 9 and premature["evaluated"] == 0
            and all(row.status == "pending" for row in rows_at_decision),
            {"stored": replay_rows, "evaluation": premature}))

        matured = await service.evaluate_horizons(now=now)
        replayed = [row for row in repository.query_horizons(limit=5000)
                    if row.decision_time == replay_decision]
        report["replay_checks"].append(_check(
            "matured replayed predictions receive real outcomes",
            matured["evaluated"] == 9 and len(replayed) == 9
            and all(row.status == "evaluated" for row in replayed),
            {"evaluation": matured, "statuses": sorted({row.status for row in replayed})}))

        # Independently confirm exit prices against the real candles.
        mismatches = []
        for asset_symbol in sorted({row.symbol for row in replayed}):
            batch = await binance.fetch_klines(asset_symbol, "1h", limit=1000)
            closes = {candle.close_time: float(candle.close) for candle in batch.candles}
            for row in (item for item in replayed if item.symbol == asset_symbol):
                expected = closes.get(row.matures_at)
                if expected is None or row.outcome_price is None:
                    mismatches.append({"symbol": asset_symbol, "horizon": row.horizon,
                                       "reason": "missing maturity candle"})
                    continue
                drift = abs(expected - row.outcome_price)
                expected_return = round((expected / row.price_at_prediction - 1.0) * 100.0, 6)
                if drift > 1e-9 or abs(expected_return - (row.outcome_return_pct or 0.0)) > 1e-6:
                    mismatches.append({"symbol": asset_symbol, "horizon": row.horizon,
                                       "expected_price": expected,
                                       "stored_price": row.outcome_price})
                if row.evaluated_at is None:
                    mismatches.append({"symbol": asset_symbol, "horizon": row.horizon,
                                       "reason": "evaluated_at missing"})
                if row.direction != "UNCERTAIN" and row.correct is not (
                        row.direction == row.outcome_direction):
                    mismatches.append({"symbol": asset_symbol, "horizon": row.horizon,
                                       "reason": "correct flag inconsistent"})
        report["replay_checks"].append(_check(
            "outcome prices, returns and timestamps match the real candle closes",
            not mismatches, {"mismatches": mismatches,
                             "horizons": sorted({row.horizon for row in replayed})}))
        report["replay_outcomes"] = [
            {"symbol": row.symbol, "horizon": row.horizon, "direction": row.direction,
             "outcome_direction": row.outcome_direction,
             "outcome_return_pct": row.outcome_return_pct,
             "price_at_prediction": row.price_at_prediction,
             "outcome_price": row.outcome_price, "correct": row.correct,
             "decision_time": row.decision_time.isoformat(),
             "matures_at": row.matures_at.isoformat()}
            for row in replayed]

        # --- B2: restart recovery ---------------------------------------
        restarted_repository = PredictionRepository(":memory:", database_path=db_path)
        restarted = PredictionService(restarted_repository, binance=binance,
                                      max_concurrency=3)
        replay_rows_before = _payloads(restarted_repository)
        again = await restarted.refresh_horizons(BENCHMARKS, now=now)
        rescored = await restarted.evaluate_horizons(now=now)
        report["live_checks"].append(_check(
            "restart on the same database resumes without duplicates or rescoring",
            again["skipped"] == 3 and rescored["evaluated"] == 0
            and _payloads(restarted_repository) == replay_rows_before
            and len(replay_rows_before) == 18,
            {"skipped": again["skipped"], "rescored": rescored["evaluated"],
             "rows": len(replay_rows_before),
             "unchanged": _payloads(restarted_repository) == replay_rows_before}))
    finally:
        await service.aclose()
        await binance.aclose()

    report["scoring_note"] = (
        "Live rows above were generated at the current hour and remain pending. "
        "The maturation checks use the historical replay block, which is real "
        "Binance data from an earlier window chosen so all three horizons had "
        "already matured; no future candle was visible when the call was built."
    )
    report["passed"] = all(item["passed"] for item in
                           report["live_checks"] + report["replay_checks"])
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-dir", help="scratch directory for the isolated database")
    parser.add_argument("--json-out", help="write the full report to this path")
    args = parser.parse_args()

    if args.db_dir:
        scratch = Path(args.db_dir)
        scratch.mkdir(parents=True, exist_ok=True)
        report = asyncio.run(verify(scratch))
    else:
        with tempfile.TemporaryDirectory(prefix="bankrupt-prediction-verify-") as tmp:
            report = asyncio.run(verify(Path(tmp)))

    text = json.dumps(report, indent=2, default=str)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    print("VERDICT:", "PASS" if report["passed"] else "FAIL")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
