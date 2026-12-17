import json
from pathlib import Path
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.backtesting.comparison import run_comparison, summarize_run, write_comparison_artifacts
from app.backtesting.engine import BacktestConfig, BacktestDataset, evaluate_backtest, _analyze_at
from app.backtesting.snapshots import dataset_from_snapshot
from app.strategies.context import ContextFeed, ExternalContext
from app.strategies.versions import (CANONICAL_BASELINE_ID, DEFAULT_REGISTRY, StrategyRegistry,
                                     StrategyVersion, engine_implementation_fingerprint, fingerprint)
from test_backtesting import ANCHOR, dataset


def _recording_version(registry, strategy_id, seen, *, accepts_context=False):
    baseline = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0").analyzer

    def recording_analyzer(**kwargs):
        seen.append({
            "hourly": tuple(c.close_time for c in kwargs["hourly"].candles),
            "fifteen_minute": tuple(c.close_time for c in kwargs["fifteen_minute"].candles),
            "context": tuple(item.context_id for item in kwargs["external_context"]),
        })
        return baseline(**kwargs)

    version = StrategyVersion.create(
        strategy_id=strategy_id, version="1.0.0", description="Test-only baseline adapter",
        parameters={"test_slot": strategy_id}, analyzer=recording_analyzer,
        accepts_external_context=accepts_context)
    registry.register(version)
    return version


def test_registered_baseline_matches_existing_backtest_output_exactly():
    data = dataset()
    config = BacktestConfig(walk_forward_folds=2)
    kwargs = {"start": ANCHOR, "end": ANCHOR + timedelta(hours=1)}
    existing = evaluate_backtest(data, config, **kwargs)
    versioned = evaluate_backtest(
        data, config, strategy_version=DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0"), **kwargs)
    assert versioned.to_dict() == existing.to_dict()


def test_contextual_engine_is_registered_beside_the_canonical_baseline():
    from app.strategies.versions import CONTEXTUAL_STRATEGY_ID, CONTEXTUAL_STRATEGY_VERSION
    baseline = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0")
    contextual = DEFAULT_REGISTRY.get(CONTEXTUAL_STRATEGY_ID, CONTEXTUAL_STRATEGY_VERSION)
    assert baseline.canonical_baseline and baseline.executable
    assert contextual.executable and contextual.analyzer is not baseline.analyzer
    assert baseline.key in {version.key for version in DEFAULT_REGISTRY.executable()}
    assert contextual.key in {version.key for version in DEFAULT_REGISTRY.executable()}
    report = evaluate_backtest(dataset(), BacktestConfig(walk_forward_folds=1),
                               start=ANCHOR, end=ANCHOR + timedelta(hours=1),
                               strategy_version=contextual)
    assert report.strategy_name == contextual.key
    assert report.overall.metrics["total_signals"] > 0


def test_registry_separates_versions_and_reserves_slots():
    registry = StrategyRegistry()
    v1 = StrategyVersion.create(strategy_id="test.strategy", version="1.0", description="one", parameters={"x": 1}, analyzer=lambda **kwargs: None)
    v2 = StrategyVersion.create(strategy_id="test.strategy", version="2.0", description="two", parameters={"x": 2}, analyzer=lambda **kwargs: None)
    registry.register(v1)
    registry.register(v2)
    assert registry.get("test.strategy", "1.0") is v1
    assert registry.get("test.strategy", "2.0") is v2
    with pytest.raises(ValueError, match="multiple versions"):
        registry.get("test.strategy")
    with pytest.raises(ValueError, match="already registered"):
        registry.register(v1)
    reserved = DEFAULT_REGISTRY.get("experiment.b.momentum_ablation", "0.1.0-reserved")
    assert not reserved.executable
    with pytest.raises(ValueError, match="reserved strategy slots"):
        DEFAULT_REGISTRY.executable([reserved.key])


def test_configuration_fingerprint_is_canonical_and_sensitive_to_parameters():
    def analyzer(**kwargs): return None
    left = StrategyVersion.create(strategy_id="test", version="1", description="test", parameters={"b": 2, "a": 1}, analyzer=analyzer)
    same = StrategyVersion.create(strategy_id="test", version="1", description="test", parameters={"a": 1, "b": 2}, analyzer=analyzer)
    changed = StrategyVersion.create(strategy_id="test", version="1", description="test", parameters={"a": 2, "b": 2}, analyzer=analyzer)
    assert left.config_fingerprint == same.config_fingerprint
    assert left.config_fingerprint != changed.config_fingerprint
    assert fingerprint({"b": 2, "a": 1}) == fingerprint({"a": 1, "b": 2})


def test_comparison_uses_identical_candles_and_independent_histories():
    data = dataset()
    seen_a, seen_b = [], []
    registry = StrategyRegistry()
    registry.register(DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0"))
    a = _recording_version(registry, "experiment.test.a", seen_a)
    b = _recording_version(registry, "experiment.test.b", seen_b)
    result = run_comparison(data, BacktestConfig(walk_forward_folds=2),
                            start=ANCHOR, end=ANCHOR + timedelta(hours=1),
                            strategy_keys=["stage3.baseline@1.0.0", a.key, b.key], registry=registry)
    assert result.dataset_sha256 == data.digest()
    assert seen_a == seen_b
    baseline, report_a, report_b = [run.report for run in result.strategy_runs]
    assert [s.signal_id for s in report_a.overall.signals] == [s.signal_id for s in report_b.overall.signals]
    assert [t.trade_id for t in report_a.overall.trades] == [t.trade_id for t in report_b.overall.trades]
    assert report_a.strategy_name == a.key and report_b.strategy_name == b.key
    assert report_a.overall.signals is not report_b.overall.signals
    assert report_a.overall.trades is not report_b.overall.trades
    before = report_b.overall.signals[0].decision
    report_a.overall.signals[0].decision = "MUTATED_TEST_COPY"
    assert report_b.overall.signals[0].decision == before
    assert baseline.source_data_sha256 == report_a.source_data_sha256 == report_b.source_data_sha256


def test_comparison_summaries_differences_and_walk_forward_boundaries():
    data = dataset()
    registry = StrategyRegistry()
    baseline = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0")
    registry.register(baseline)
    variant = _recording_version(registry, "experiment.test.same", [])
    config = BacktestConfig(walk_forward_folds=2)
    result = run_comparison(data, config, start=ANCHOR, end=ANCHOR + timedelta(hours=1),
                            strategy_keys=[baseline.key, variant.key], registry=registry)
    base_run, variant_run = result.strategy_runs
    report = base_run.report
    summary = summarize_run(report.overall)
    assert summary["total_signals"] == report.overall.metrics["total_signals"]
    assert summary["win_rate_pct"] == report.overall.metrics["win_rate_pct"]
    assert summary["average_net_r"] == report.overall.metrics["average_reward_risk"]
    assert summary["target_exits"] == sum(t.status == "target_reached" for t in report.overall.trades)
    assert summary["stop_exits"] == sum(t.status == "stopped_out" for t in report.overall.trades)
    assert len(report.walk_forward) == 2
    assert report.in_sample.end == report.out_of_sample.start
    assert report.walk_forward[0].start == report.out_of_sample.start
    assert report.walk_forward[-1].end == report.out_of_sample.end
    assert sum(len(fold.signals) for fold in report.walk_forward) == len(report.out_of_sample.signals)
    assert result.to_dict()["strategies"][variant.key]["sections"]["overall"]["difference_vs_baseline"]["summed_hypothetical_return_pct"] == pytest.approx(0)
    variant_run.report.overall.metrics["wait_signals"] += 1
    variant_run.report.overall.metrics["win_rate_pct"] = 45.0
    base_run.report.overall.metrics["win_rate_pct"] = 40.0
    variant_run.report.overall.metrics["net_hypothetical_return_pct"] = -5.0
    base_run.report.overall.metrics["net_hypothetical_return_pct"] = -10.0
    variant_run.report.overall.metrics["average_reward_risk"] = 0.1
    base_run.report.overall.metrics["average_reward_risk"] = -0.2
    diffs = result.to_dict()["strategies"][variant.key]["sections"]["overall"]["difference_vs_baseline"]
    assert diffs["wait_signals"] == pytest.approx(1)
    assert diffs["win_rate_pct"] == pytest.approx(5)
    assert diffs["summed_hypothetical_return_pct"] == pytest.approx(5)
    assert diffs["average_net_r"] == pytest.approx(0.3)
    assert result.to_dict()["comparison_interpretation"]["automatic_winner_selection"] is False


def test_context_is_point_in_time_instrument_scoped_and_baseline_ignores_it():
    data = dataset()
    start = ANCHOR
    feed = ContextFeed([
        ExternalContext("known", "fixture", "news", ANCHOR + timedelta(minutes=30), ("BTC/USDT",), sentiment=0.3),
        ExternalContext("future", "fixture", "calendar", ANCHOR + timedelta(hours=2), ("BTC/USDT",)),
        ExternalContext("other", "fixture", "news", ANCHOR, ("ETH/USDT",)),
    ])
    assert [e.context_id for e in feed.at(ANCHOR + timedelta(minutes=15), "BTC/USDT")] == []
    assert [e.context_id for e in feed.at(ANCHOR + timedelta(minutes=30), "BTC/USDT")] == ["known"]
    isolated = ContextFeed([ExternalContext("nested", "fixture", "news", ANCHOR, ("BTC/USDT",), attributes=(("nested", {"value": 1}),))])
    dict(isolated.at(ANCHOR, "BTC/USDT")[0].attributes)["nested"]["value"] = 2
    assert isolated.at(ANCHOR, "BTC/USDT")[0].to_dict()["attributes"]["nested"]["value"] == 1
    seen = []
    registry = StrategyRegistry()
    baseline = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0")
    registry.register(baseline)
    challenger = _recording_version(registry, "experiment.test.context", seen, accepts_context=True)
    config = BacktestConfig(walk_forward_folds=1)
    args = dict(start=start, end=start + timedelta(hours=1), registry=registry,
                strategy_keys=[baseline.key, challenger.key])
    with_context = run_comparison(data, config, context_feed=feed, **args)
    without_context = run_comparison(data, config, **args)
    assert with_context.strategy_runs[0].report.to_dict() == without_context.strategy_runs[0].report.to_dict()
    assert seen[0]["context"] == ()
    assert any("known" in item["context"] for item in seen)
    assert all("future" not in item["context"] for item in seen)
    assert with_context.context_sha256 == feed.digest()


def test_snapshot_hash_and_written_reports_are_traceable_and_non_overwriting(tmp_path):
    data = dataset()
    snapshot_path = tmp_path / "input.candles.json"
    snapshot_path.write_text(json.dumps(data.snapshot_dict(), sort_keys=True), encoding="utf-8")
    loaded = dataset_from_snapshot(snapshot_path, expected_sha256=data.digest())
    assert loaded.digest() == data.digest()
    feed = ContextFeed([ExternalContext("event", "fixture", "calendar", ANCHOR,
                                        ("BTC/USDT",), event_at=ANCHOR + timedelta(hours=1))])
    comparison = run_comparison(loaded, BacktestConfig(walk_forward_folds=1),
                               start=ANCHOR, end=ANCHOR + timedelta(hours=1),
                               snapshot_path=snapshot_path, context_feed=feed)
    out = tmp_path / "runs"
    run_dir = write_comparison_artifacts(comparison, out)
    manifest = json.loads((run_dir / "comparison.json").read_text())
    assert manifest["dataset_sha256"] == data.digest()
    assert manifest["snapshot_path"] == str(snapshot_path)
    baseline = comparison.strategy_runs[0]
    assert manifest["strategies"][baseline.strategy.key]["configuration_fingerprint"] == baseline.configuration_fingerprint
    envelope = json.loads((out / baseline.report_path).read_text())
    assert envelope["dataset_sha256"] == data.digest()
    assert envelope["configuration_fingerprint"] == baseline.configuration_fingerprint
    assert envelope["strategy"]["strategy_id"] == "stage3.baseline"
    assert envelope["backtest_report"]["source_data_sha256"] == data.digest()
    context_path = out / manifest["external_context"]["snapshot_path"]
    assert json.loads(context_path.read_text())[0]["context_id"] == "event"
    assert manifest["external_context"]["sha256"] == feed.digest()
    with pytest.raises(FileExistsError):
        write_comparison_artifacts(comparison, out)
    assert (run_dir / "comparison.json").exists()


def test_canonical_baseline_registration_is_pinned():
    registry = StrategyRegistry()
    alternate = StrategyVersion.create(
        strategy_id=CANONICAL_BASELINE_ID, version="1.0.0", description="substitute",
        parameters={"rule_set": "stage3.baseline", "rule_changes": []},
        analyzer=lambda **kwargs: None)
    with pytest.raises(ValueError, match="pinned"):
        registry.register(alternate)
    wrong_version = StrategyVersion.create(
        strategy_id=CANONICAL_BASELINE_ID, version="2.0.0", description="substitute",
        parameters={"rule_set": "stage3.baseline", "rule_changes": []},
        analyzer=DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0").analyzer)
    with pytest.raises(ValueError, match="pinned"):
        registry.register(wrong_version)


def test_custom_analyzer_cannot_bypass_shared_quality_gates():
    data = dataset()
    called = []
    registry = StrategyRegistry()
    original = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0")
    registry.register(original)
    def custom(**kwargs):
        called.append(True)
        return original.analyzer(**kwargs)
    version = StrategyVersion.create(strategy_id="experiment.gated", version="1", description="gated",
                                     analyzer=custom)
    # A missing 15m interval remains invalid even when a custom analyzer is registered.
    candles = list(data.fifteen_minute.candles)
    del candles[100]
    bad = BacktestDataset(data.symbol, data.market_type, data.hourly,
                          type(data.fifteen_minute)(candles=tuple(candles)), instrument_id=data.instrument_id)
    assert bad.fifteen_minute.candles[99].open_time + timedelta(minutes=15) < bad.fifteen_minute.candles[100].open_time
    from app.backtesting.engine import _BacktestHistory
    gap_now = bad.fifteen_minute.candles[100].close_time
    gap_history = _BacktestHistory(bad)
    gap_result = _analyze_at(bad, BacktestConfig(), gap_now, gap_history,
                             strategy_version=version)
    assert gap_result.direction.value == "WAIT"
    assert not called
    # Provider consistency is cross-timeframe and dataset.validate intentionally leaves this gate
    # to the shared pre-analyzer validator.
    cross_provider = BacktestDataset(data.symbol, data.market_type, data.hourly,
        type(data.fifteen_minute)(candles=tuple(c.model_copy(update={"source": "other"}) for c in data.fifteen_minute.candles)),
        instrument_id=data.instrument_id)
    from app.strategies.validation import validate_shared_inputs
    from app.backtesting.engine import _BacktestHistory
    now = ANCHOR + timedelta(hours=1)
    history = _BacktestHistory(cross_provider)
    h1, m15 = history.window("1h", now, 500), history.window("15m", now, 500)
    assert validate_shared_inputs(symbol=data.symbol, market_type=data.market_type, hourly=h1,
                                  fifteen_minute=m15, five_minute=None,
                                  config=BacktestConfig().strategy, now=now)
    # run_backtest/evaluate use a fresh copy and the common gate emits WAIT without calling custom.
    result = _analyze_at(cross_provider, BacktestConfig(), ANCHOR + timedelta(hours=1),
                         strategy_version=version)
    assert result.direction.value == "WAIT"
    assert not called


def test_effective_fingerprints_cover_code_flags_and_engine_identity():
    def one(**kwargs): return kwargs["parameters"]
    def two(**kwargs): return kwargs["parameters"]
    a = StrategyVersion.create(strategy_id="same", version="1", description="same", analyzer=one)
    b = StrategyVersion.create(strategy_id="same", version="1", description="same", analyzer=two)
    contextual = StrategyVersion.create(strategy_id="same", version="1", description="same", analyzer=one,
                                        accepts_external_context=True)
    repeat = StrategyVersion.create(strategy_id="same", version="1", description="same", analyzer=one)
    assert a.analyzer_sha256 != b.analyzer_sha256
    assert a.config_fingerprint != contextual.config_fingerprint
    assert a.config_fingerprint == repeat.config_fingerprint
    assert engine_implementation_fingerprint() == engine_implementation_fingerprint()



@pytest.mark.parametrize("invalid_kind", ["stale", "empty", "unfinished"])
def test_custom_challenger_is_not_called_for_stale_empty_or_unfinished_inputs(invalid_kind):
    data = dataset()
    called = []
    baseline = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0").analyzer

    def custom(**kwargs):
        called.append(True)
        return baseline(**kwargs)

    version = StrategyVersion.create(strategy_id=f"experiment.invalid.{invalid_kind}", version="1",
                                     description="invalid input gate", analyzer=custom)
    config = BacktestConfig()
    now = ANCHOR + timedelta(hours=1)
    if invalid_kind == "stale":
        now += timedelta(days=2)
    elif invalid_kind == "empty":
        data = BacktestDataset(data.symbol, data.market_type, type(data.hourly)(candles=()),
                               data.fifteen_minute, instrument_id=data.instrument_id)
    else:
        candles = list(data.fifteen_minute.candles)
        candles[-1] = candles[-1].model_copy(update={"is_closed": False})
        data = BacktestDataset(data.symbol, data.market_type, data.hourly,
                               type(data.fifteen_minute)(candles=tuple(candles)),
                               instrument_id=data.instrument_id)

    result = _analyze_at(data, config, now, strategy_version=version)
    assert result.direction.value == "WAIT"
    assert not called


def test_effective_comparison_fingerprint_changes_with_engine_identity_and_is_deterministic(monkeypatch):
    import app.backtesting.comparison as comparison_module

    registry = StrategyRegistry()
    baseline = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0")
    registry.register(baseline)
    config = BacktestConfig(walk_forward_folds=1)
    args = dict(dataset=dataset(), config=config, start=ANCHOR,
                end=ANCHOR + timedelta(minutes=1), registry=registry,
                strategy_keys=[baseline.key])

    monkeypatch.setattr(comparison_module, "engine_implementation_fingerprint", lambda: "engine-id-A")
    first = run_comparison(**args).strategy_runs[0].configuration_fingerprint
    same_identity = run_comparison(**args).strategy_runs[0].configuration_fingerprint
    monkeypatch.setattr(comparison_module, "engine_implementation_fingerprint", lambda: "engine-id-B")
    changed_identity = run_comparison(**args).strategy_runs[0].configuration_fingerprint

    assert first == same_identity
    assert first != changed_identity


@pytest.mark.parametrize("timeframe", ["1h", "15m"])
def test_snapshot_loader_rejects_empty_mandatory_timeframe_series(tmp_path, timeframe):
    data = dataset()
    snapshot = data.snapshot_dict()
    snapshot["series"][timeframe] = []
    path = tmp_path / f"empty-{timeframe}.candles.json"
    path.write_text(json.dumps(snapshot, sort_keys=True))

    with pytest.raises(ValueError, match="at least"):
        dataset_from_snapshot(path, new_dataset=True)

def test_analyzers_receive_separate_run_local_mutable_caches():
    caches = []
    base = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0").analyzer
    def capture(**kwargs):
        caches.append(kwargs["indicator_cache"])
        return base(**kwargs)
    registry = StrategyRegistry()
    baseline = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0")
    registry.register(baseline)
    extra = StrategyVersion.create(strategy_id="experiment.cache", version="1", description="cache", analyzer=capture)
    registry.register(extra)
    run_comparison(dataset(), BacktestConfig(walk_forward_folds=1), start=ANCHOR,
                   end=ANCHOR + timedelta(minutes=1), registry=registry,
                   strategy_keys=[baseline.key, extra.key])
    assert caches
    assert len({id(cache) for cache in caches}) == len(caches)


def test_snapshot_loader_requires_trusted_identity_and_rejects_tampering(tmp_path):
    data = dataset()
    path = tmp_path / "snapshot.json"
    original = json.dumps(data.snapshot_dict(), sort_keys=True)
    path.write_text(original)
    with pytest.raises(ValueError, match="trusted"):
        dataset_from_snapshot(path)
    assert dataset_from_snapshot(path, expected_sha256=data.digest()).digest() == data.digest()
    altered = json.loads(original)
    altered["series"]["1h"].pop()
    path.write_text(json.dumps(altered))
    with pytest.raises(ValueError, match="hash"):
        dataset_from_snapshot(path, expected_sha256=data.digest())
    with pytest.raises(ValueError, match="at least"):
        dataset_from_snapshot(path, new_dataset=True, minimum_candles=241)


def test_snapshot_manifest_and_explicit_new_dataset_route(tmp_path):
    data = dataset()
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(data.snapshot_dict(), sort_keys=True))
    manifest = {
        "snapshot_file": path.name, "source_data_sha256": data.digest(),
        "symbol": data.symbol, "market": data.market_type.value,
        "provider_by_timeframe": data.providers, "available_data": data.metadata(),
    }
    manifest_path = tmp_path / "trusted.json"
    manifest_path.write_text(json.dumps(manifest, default=lambda value: value.isoformat() if hasattr(value, "isoformat") else value))
    assert dataset_from_snapshot(path, manifest_path=manifest_path).digest() == data.digest()
    manifest["available_data"]["1h"]["candles"] -= 1
    manifest_path.write_text(json.dumps(manifest, default=lambda value: value.isoformat() if hasattr(value, "isoformat") else value))
    with pytest.raises(ValueError, match="manifest"):
        dataset_from_snapshot(path, manifest_path=manifest_path)
    assert dataset_from_snapshot(path, new_dataset=True).digest() == data.digest()


def test_report_filenames_distinguish_sanitization_collisions_and_writers_are_exclusive(tmp_path):
    data = dataset()
    registry = StrategyRegistry()
    baseline = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0")
    registry.register(baseline)
    versions = []
    for sid in ("experiment/name", "experiment_name"):
        versions.append(StrategyVersion.create(strategy_id=sid, version="1", description="collision",
                                               analyzer=baseline.analyzer))
        registry.register(versions[-1])
    comparison = run_comparison(data, BacktestConfig(walk_forward_folds=1), start=ANCHOR,
                                end=ANCHOR + timedelta(minutes=1), registry=registry,
                                strategy_keys=[baseline.key, *(v.key for v in versions)])
    root = tmp_path / "out"
    def write(): return write_comparison_artifacts(comparison, root)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: _write_result(write), range(2)))
    assert sum(ok for ok, _ in outcomes) == 1
    assert sum(not ok for ok, _ in outcomes) == 1
    successful = next(value for ok, value in outcomes if ok)
    names = [Path(x).name for x in (successful / "strategy-reports").glob("*.json")]
    assert len(names) == 3 and len(set(names)) == 3
    assert all(len(name.removesuffix(".json").rsplit("__", 1)[-1]) == 16 for name in names)


def _write_result(function):
    try:
        return True, function()
    except FileExistsError as error:
        return False, error
