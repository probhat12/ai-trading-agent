"""Load and integrity-check persisted candle snapshots without provider access."""
from __future__ import annotations

import json
from pathlib import Path
import re
from datetime import datetime
from typing import Any

from app.backtesting.engine import BacktestDataset
from app.models.market import CandleBatch, MarketType, OHLCVCandle, timeframe_delta


def _parse_manifest_time(value: Any) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def dataset_from_snapshot(path: str | Path, *, expected_sha256: str | None = None,
                          manifest_path: str | Path | None = None,
                          new_dataset: bool = False,
                          minimum_candles: int = 200) -> BacktestDataset:
    """Load a snapshot only against a trusted hash/manifest or explicit new-dataset declaration.

    `expected_sha256` is the canonical BacktestDataset digest recorded by a trusted
    Stage 5 report/metadata file. `manifest_path` accepts that metadata JSON and
    also checks its symbol, market, provider, coverage counts and endpoints.
    `new_dataset=True` is the explicit import route for intentionally introducing
    a different dataset; it still enforces structural checks and minimum history.
    """
    path = Path(path)
    if minimum_candles < 1:
        raise ValueError("minimum_candles must be positive")
    if expected_sha256 is None and manifest_path is None and not new_dataset:
        raise ValueError("provide a trusted expected_sha256/manifest_path or explicitly set new_dataset=True")
    if expected_sha256 is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256):
        raise ValueError("expected_sha256 must be a 64-character SHA-256 hex digest")

    manifest = None
    if manifest_path is not None:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        if manifest.get("snapshot_file") != path.name:
            raise ValueError("snapshot filename does not match the trusted manifest")
        manifest_hash = manifest.get("source_data_sha256")
        if not isinstance(manifest_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", manifest_hash):
            raise ValueError("trusted manifest does not contain a valid source_data_sha256")
        if expected_sha256 is not None and manifest_hash.lower() != expected_sha256.lower():
            raise ValueError("expected hash disagrees with the trusted manifest")
        expected_sha256 = manifest_hash

    snapshot = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("series"), dict):
        raise ValueError("snapshot must contain a series object")

    def load_batch(timeframe: str) -> CandleBatch | None:
        rows = snapshot["series"].get(timeframe)
        if rows is None:
            return None
        if not isinstance(rows, list):
            raise ValueError(f"snapshot {timeframe} series must be a list")
        candles = tuple(OHLCVCandle.model_validate(row) for row in rows)
        missing = tuple(snapshot.get("missing_intervals", {}).get(timeframe, ()))
        return CandleBatch(candles=candles, missing_intervals=missing)

    hourly = load_batch("1h")
    fifteen = load_batch("15m")
    if hourly is None or fifteen is None:
        raise ValueError("snapshot must include 1h and 15m series")
    if len(hourly.candles) < minimum_candles or len(fifteen.candles) < minimum_candles:
        raise ValueError(f"snapshot requires at least {minimum_candles} candles in both 1h and 15m series")
    dataset = BacktestDataset(
        symbol=snapshot["symbol"], market_type=MarketType(snapshot["market_type"]),
        hourly=hourly, fifteen_minute=fifteen, five_minute=load_batch("5m"),
        instrument_id=snapshot.get("instrument_id"))
    dataset.validate()
    providers = dataset.providers
    if providers.get("1h") != providers.get("15m"):
        raise ValueError("snapshot 1h and 15m series must use the same provider")

    # Catch omitted gap annotations in new imports. A trusted digest catches any
    # other candle deletion/reordering relative to the referenced original.
    if dataset.market_type == MarketType.CRYPTO:
        for timeframe, batch in (("1h", hourly), ("15m", fifteen), ("5m", dataset.five_minute)):
            if batch is None:
                continue
            inferred = set()
            step = timeframe_delta(timeframe)
            for left, right in zip(batch.candles, batch.candles[1:]):
                missing = left.open_time + step
                while missing < right.open_time:
                    inferred.add(missing)
                    missing += step
            declared = set(batch.missing_intervals)
            if inferred != declared:
                raise ValueError(f"snapshot {timeframe} missing-interval annotations do not match candle cadence")

    if manifest is not None:
        if manifest.get("symbol") != dataset.symbol or manifest.get("market") != dataset.market_type.value:
            raise ValueError("snapshot instrument or market does not match the trusted manifest")
        if manifest.get("provider_by_timeframe") != providers:
            raise ValueError("snapshot providers do not match the trusted manifest")
        manifest_data = manifest.get("available_data", {})
        actual_data = dataset.metadata()
        for timeframe in ("1h", "15m", "5m"):
            expected = manifest_data.get(timeframe)
            actual = actual_data[timeframe]
            if not isinstance(expected, dict):
                raise ValueError(f"trusted manifest is missing {timeframe} coverage")
            if expected.get("candles") != actual["candles"] or expected.get("provider") != actual["provider"]:
                raise ValueError(f"snapshot {timeframe} candle count/provider does not match manifest")
            if _parse_manifest_time(expected.get("first_open_time")) != (actual["first_open_time"]):
                raise ValueError(f"snapshot {timeframe} first candle does not match manifest")
            if _parse_manifest_time(expected.get("last_close_time")) != actual["last_close_time"]:
                raise ValueError(f"snapshot {timeframe} last candle does not match manifest")

    if expected_sha256 is not None and dataset.digest().lower() != expected_sha256.lower():
        raise ValueError("snapshot content hash does not match the trusted expected hash")
    return dataset
