"""Versioned strategy registrations; experimental slots remain non-executable."""
from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from enum import Enum
from hashlib import sha256
import inspect
import json
import marshal
from pathlib import Path
import sys
from typing import Any, Callable, Mapping, Sequence

import pydantic

from app.models.market import CandleBatch
from app.strategies.context import ExternalContext
from app.strategies.engine import AnalysisResult, StrategyConfig, analyze_market
from app.strategies.experiment_a import (EXPERIMENT_A_ID, EXPERIMENT_A_PARAMETERS,
                                         EXPERIMENT_A_VERSION, experiment_a_analyzer)


CANONICAL_BASELINE_ID = "stage3.baseline"
CANONICAL_BASELINE_VERSION = "1.0.0"
CANONICAL_BASELINE_KEY = f"{CANONICAL_BASELINE_ID}@{CANONICAL_BASELINE_VERSION}"
_CANONICAL_BASELINE_PARAMETERS = {"rule_set": "stage3.baseline", "rule_changes": []}
CONTEXTUAL_STRATEGY_ID = "contextual.market_analysis"
CONTEXTUAL_STRATEGY_VERSION = "1.0.0"
CONTEXTUAL_STRATEGY_KEY = f"{CONTEXTUAL_STRATEGY_ID}@{CONTEXTUAL_STRATEGY_VERSION}"
_CONTEXTUAL_STRATEGY_PARAMETERS = {"rule_set": "contextual_market_analysis_v1",
                                   "rule_changes": ["structure", "liquidity", "volume", "regime", "multi_timeframe"]}
PRECISION_STRATEGY_ID = "contextual.market_analysis"
PRECISION_STRATEGY_VERSION = "2.0.0"
PRECISION_STRATEGY_KEY = f"{PRECISION_STRATEGY_ID}@{PRECISION_STRATEGY_VERSION}"
_PRECISION_STRATEGY_PARAMETERS = {
    "rule_set": "contextual_market_analysis_v2",
    "rule_changes": ["full_htf_alignment", "fresh_15m_bos", "directional_liquidity_volume",
                     "efficiency_regime_filter", "volatility_floor_and_stop_cap", "structural_targets_only"],
}
PRECISION_V3_VERSION = "3.0.0"
PRECISION_V3_STRATEGY_KEY = f"{PRECISION_STRATEGY_ID}@{PRECISION_V3_VERSION}"
_PRECISION_V3_PARAMETERS = {
    "rule_set": "contextual_market_analysis_v3_human_trader",
    "rule_changes": ["htf_trend_with_range_allowed", "bos_or_sweep_trigger",
                     "wider_fresh_bos_window", "cost_aware_minimum_stop",
                     "three_targets_with_margin_guidance", "leverage_liquidation_check"],
}
StrategyAnalyzer = Callable[..., AnalysisResult]


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def fingerprint(value: Any) -> str:
    return sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _stable_value(value: Any) -> Any:
    """Canonicalize supported analyzer defaults/closures for implementation IDs."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return {"bytes_sha256": sha256(value).hexdigest()}
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("analyzer datetime settings must be timezone-aware")
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return _stable_value(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): _stable_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_stable_value(item) for item in value]
    if inspect.isfunction(value) or inspect.ismethod(value):
        code = getattr(value, "__code__", None)
        if code is None:
            raise ValueError("analyzer closures must reference inspectable Python functions")
        return {"module": value.__module__, "qualname": value.__qualname__,
                "code_sha256": sha256(marshal.dumps(code)).hexdigest()}
    raise ValueError(f"unsupported analyzer state for reproducible fingerprint: {type(value).__qualname__}")


def analyzer_fingerprint(analyzer: StrategyAnalyzer | None) -> str | None:
    if analyzer is None:
        return None
    target = analyzer if inspect.isfunction(analyzer) or inspect.ismethod(analyzer) else analyzer.__call__
    code = getattr(target, "__code__", None)
    if code is None:
        raise ValueError("strategy analyzers must expose inspectable Python code")
    source_file = inspect.getsourcefile(target)
    source_hash = sha256(Path(source_file).read_bytes()).hexdigest() if source_file and Path(source_file).is_file() else None
    closure = getattr(target, "__closure__", None) or ()
    closure_values = [_stable_value(cell.cell_contents) for cell in closure]
    state = vars(analyzer) if not inspect.isfunction(analyzer) and hasattr(analyzer, "__dict__") else {}
    return fingerprint({
        "module": target.__module__, "qualname": target.__qualname__,
        "code_sha256": sha256(marshal.dumps(code)).hexdigest(),
        "source_file_sha256": source_hash,
        "defaults": _stable_value(getattr(target, "__defaults__", None)),
        "keyword_defaults": _stable_value(getattr(target, "__kwdefaults__", None)),
        "closure": closure_values, "callable_state": _stable_value(state),
    })


def engine_implementation_fingerprint() -> str:
    """Fingerprint result-affecting engine, indicator, model, and context code."""
    app_root = Path(__file__).resolve().parents[1]
    files = {
        "backtesting.engine": app_root / "backtesting" / "engine.py",
        "strategies.engine": app_root / "strategies" / "engine.py",
        "strategies.validation": app_root / "strategies" / "validation.py",
        "strategies.experiment_a": app_root / "strategies" / "experiment_a.py",
        "indicators.technical": app_root / "indicators" / "technical.py",
        "models.market": app_root / "models" / "market.py",
        "strategies.context": app_root / "strategies" / "context.py",
        "strategies.versions": Path(__file__).resolve(),
        "analysis.engine": app_root / "analysis" / "engine.py",
        "analysis.structure": app_root / "analysis" / "structure.py",
        "analysis.liquidity": app_root / "analysis" / "liquidity.py",
        "analysis.volume": app_root / "analysis" / "volume.py",
        "analysis.regime": app_root / "analysis" / "regime.py",
        "analysis.multitimeframe": app_root / "analysis" / "multitimeframe.py",
        "analysis.decision": app_root / "analysis" / "decision.py",
        "analysis.precision": app_root / "analysis" / "precision.py",
        "analysis.precision_v3": app_root / "analysis" / "precision_v3.py",
    }
    digests = {name: sha256(path.read_bytes()).hexdigest() for name, path in sorted(files.items())}
    return fingerprint({"files": digests, "python_implementation": sys.implementation.name,
                        "python_version": list(sys.version_info[:3]), "pydantic_version": pydantic.__version__})


def _baseline_analyzer(*, hourly: CandleBatch, fifteen_minute: CandleBatch,
                       five_minute: CandleBatch | None, config: StrategyConfig,
                       parameters: Mapping[str, Any], now: datetime,
                       indicator_cache: dict | None,
                       external_context: Sequence[ExternalContext]) -> AnalysisResult:
    """Stateless adapter to the permanent Stage 3 baseline implementation."""
    # Context is deliberately ignored by the permanent Stage 3 baseline.
    return analyze_market(hourly=hourly, fifteen_minute=fifteen_minute,
                          five_minute=five_minute, config=config, now=now,
                          indicator_cache=indicator_cache)


def _contextual_analyzer(*, hourly: CandleBatch, fifteen_minute: CandleBatch,
                         five_minute: CandleBatch | None, config: StrategyConfig,
                         parameters: Mapping[str, Any], now: datetime,
                         indicator_cache: dict | None,
                         external_context: Sequence[ExternalContext]) -> AnalysisResult:
    """Stateless adapter to the contextual analyst used by the live scheduler."""
    # Imported lazily because analysis.decision imports the strategy engine,
    # which imports this registry module at package init time.
    from app.analysis.engine import analyze_contextual_market
    # External context objects are not the news-title list this engine reads;
    # historical runs stay deterministic and free of look-ahead context.
    return analyze_contextual_market(hourly=hourly, fifteen_minute=fifteen_minute,
                                     five_minute=five_minute, config=config, now=now,
                                     indicator_cache=indicator_cache)


def _precision_analyzer(*, hourly: CandleBatch, fifteen_minute: CandleBatch,
                        five_minute: CandleBatch | None, config: StrategyConfig,
                        parameters: Mapping[str, Any], now: datetime,
                        indicator_cache: dict | None,
                        external_context: Sequence[ExternalContext]) -> AnalysisResult:
    """Stateless adapter to the precision (v2) contextual analyst."""
    # Imported lazily to avoid the analysis <-> strategies package import cycle.
    from app.analysis.precision import analyze_precision_market
    return analyze_precision_market(hourly=hourly, fifteen_minute=fifteen_minute,
                                    five_minute=five_minute, config=config, now=now,
                                    indicator_cache=indicator_cache)


def _precision_v3_analyzer(*, hourly: CandleBatch, fifteen_minute: CandleBatch,
                           five_minute: CandleBatch | None, config: StrategyConfig,
                           parameters: Mapping[str, Any], now: datetime,
                           indicator_cache: dict | None,
                           external_context: Sequence[ExternalContext]) -> AnalysisResult:
    """Stateless adapter to the experimental human-trader precision (v3) analyst."""
    # Imported lazily to avoid the analysis <-> strategies package import cycle.
    from app.analysis.precision_v3 import analyze_precision_market_v3
    return analyze_precision_market_v3(hourly=hourly, fifteen_minute=fifteen_minute,
                                       five_minute=five_minute, config=config, now=now,
                                       indicator_cache=indicator_cache)


@dataclass(frozen=True)
class StrategyVersion:
    strategy_id: str
    version: str
    description: str
    parameters_json: str
    analyzer: StrategyAnalyzer | None
    accepts_external_context: bool = False
    registered_at: str = ""
    analyzer_sha256: str | None = None

    @classmethod
    def create(cls, *, strategy_id: str, version: str, description: str,
               parameters: Mapping[str, Any] | None = None,
               analyzer: StrategyAnalyzer | None,
               accepts_external_context: bool = False,
               registered_at: datetime | None = None) -> "StrategyVersion":
        if not strategy_id.strip() or not version.strip() or not description.strip():
            raise ValueError("strategy_id, version, and description are required")
        if accepts_external_context and analyzer is None:
            raise ValueError("a reserved strategy cannot accept context before it is executable")
        registered = registered_at or datetime.now(timezone.utc)
        if registered.tzinfo is None or registered.utcoffset() is None:
            raise ValueError("registered_at must be timezone-aware")
        params_json = canonical_json(dict(parameters or {}))
        return cls(strategy_id, version, description, params_json, analyzer,
                   accepts_external_context, registered.astimezone(timezone.utc).isoformat(),
                   analyzer_fingerprint(analyzer))

    @property
    def parameters(self) -> dict[str, Any]:
        return json.loads(self.parameters_json)

    @property
    def config_fingerprint(self) -> str:
        return fingerprint({"parameters": self.parameters, "analyzer_sha256": self.analyzer_sha256,
                            "accepts_external_context": self.accepts_external_context})

    @property
    def key(self) -> str:
        return f"{self.strategy_id}@{self.version}"

    @property
    def executable(self) -> bool:
        return self.analyzer is not None

    @property
    def canonical_baseline(self) -> bool:
        return (self.key == CANONICAL_BASELINE_KEY and self.analyzer is _baseline_analyzer
                and self.parameters_json == canonical_json(_CANONICAL_BASELINE_PARAMETERS)
                and not self.accepts_external_context)

    def analyze(self, *, hourly: CandleBatch, fifteen_minute: CandleBatch,
                five_minute: CandleBatch | None, config: StrategyConfig,
                now: datetime, indicator_cache: dict | None,
                external_context: Sequence[ExternalContext] = ()) -> AnalysisResult:
        """Analyzers must be deterministic and stateless; run-local state belongs in supplied caches."""
        if self.analyzer is None:
            raise ValueError(f"strategy {self.key} is a reserved slot and has no implementation")
        context = external_context if self.accepts_external_context else ()
        return self.analyzer(hourly=hourly, fifteen_minute=fifteen_minute,
                             five_minute=five_minute, config=config,
                             parameters=self.parameters, now=now,
                             indicator_cache=indicator_cache,
                             external_context=context)

    def metadata(self) -> dict[str, Any]:
        return {"strategy_id": self.strategy_id, "version": self.version,
                "description": self.description, "parameters": self.parameters,
                "config_fingerprint": self.config_fingerprint,
                "analyzer_sha256": self.analyzer_sha256,
                "registered_at": self.registered_at, "executable": self.executable,
                "accepts_external_context": self.accepts_external_context}


class StrategyRegistry:
    def __init__(self):
        self._versions: dict[tuple[str, str], StrategyVersion] = {}

    def register(self, strategy: StrategyVersion) -> None:
        if strategy.strategy_id == CANONICAL_BASELINE_ID and not strategy.canonical_baseline:
            raise ValueError("canonical Stage 3 baseline ID/version/implementation is pinned")
        key = (strategy.strategy_id, strategy.version)
        if key in self._versions:
            raise ValueError(f"strategy version already registered: {strategy.key}")
        self._versions[key] = strategy

    def get(self, strategy_id: str, version: str | None = None) -> StrategyVersion:
        if version is not None:
            try:
                return self._versions[(strategy_id, version)]
            except KeyError as exc:
                raise KeyError(f"unknown strategy version: {strategy_id}@{version}") from exc
        matches = [v for (sid, _), v in self._versions.items() if sid == strategy_id]
        if not matches:
            raise KeyError(f"unknown strategy id: {strategy_id}")
        if len(matches) > 1:
            raise ValueError(f"strategy_id {strategy_id} has multiple versions; specify version")
        return matches[0]

    def all(self) -> tuple[StrategyVersion, ...]:
        return tuple(self._versions.values())

    def executable(self, keys: Sequence[str] | None = None) -> tuple[StrategyVersion, ...]:
        requested = set(keys) if keys is not None else None
        selected = tuple(v for v in self._versions.values() if (v.executable if requested is None else v.key in requested))
        if requested is not None:
            missing = requested - {v.key for v in selected}
            if missing:
                raise KeyError(f"unknown strategy versions: {', '.join(sorted(missing))}")
        reserved = [v.key for v in selected if not v.executable]
        if reserved:
            raise ValueError(f"reserved strategy slots are not executable: {', '.join(reserved)}")
        return selected


def build_default_registry() -> StrategyRegistry:
    registry = StrategyRegistry()
    registry.register(StrategyVersion.create(
        strategy_id=CANONICAL_BASELINE_ID, version=CANONICAL_BASELINE_VERSION,
        description="Permanent Stage 3 EMA/RSI/MACD/ATR strategy; unchanged rules.",
        parameters=_CANONICAL_BASELINE_PARAMETERS, analyzer=_baseline_analyzer))
    registry.register(StrategyVersion.create(
        strategy_id=EXPERIMENT_A_ID, version=EXPERIMENT_A_VERSION,
        description="Stage 3 rules plus a completed-1h EMA50/EMA200 separation filter.",
        parameters=EXPERIMENT_A_PARAMETERS, analyzer=experiment_a_analyzer))
    registry.register(StrategyVersion.create(
        strategy_id=CONTEXTUAL_STRATEGY_ID, version=CONTEXTUAL_STRATEGY_VERSION,
        description="Contextual signal engine: BOS/CHOCH structure, liquidity sweeps, "
                    "volume, market regime and multi-timeframe alignment.",
        parameters=_CONTEXTUAL_STRATEGY_PARAMETERS, analyzer=_contextual_analyzer))
    registry.register(StrategyVersion.create(
        strategy_id=PRECISION_STRATEGY_ID, version=PRECISION_STRATEGY_VERSION,
        description="Precision contextual engine (v2): full 4h/1h/15m alignment, fresh 15m "
                    "BOS/CHOCH, sweep/trap and volume gates, regime/volatility filters, "
                    "structural stops and targets only.",
        parameters=_PRECISION_STRATEGY_PARAMETERS, analyzer=_precision_analyzer))
    registry.register(StrategyVersion.create(
        strategy_id=PRECISION_STRATEGY_ID, version=PRECISION_V3_VERSION,
        description="Experimental human-trader precision engine (v3): 1H/4H direction with "
                    "range allowed, fresh 15M BOS or supporting liquidity sweep trigger, "
                    "cost-aware volatility stop with 3 structural/measured targets and "
                    "leverage/liquidation guidance. Separate from v2.",
        parameters=_PRECISION_V3_PARAMETERS, analyzer=_precision_v3_analyzer))
    reserved = (
        ("experiment.b.momentum_ablation", "Reserved slot for separate RSI/MACD ablation experiments."),
        ("experiment.c.structural_risk", "Reserved slot for structural-risk eligibility."),
    )
    for strategy_id, description in reserved:
        registry.register(StrategyVersion.create(
            strategy_id=strategy_id, version="0.1.0-reserved", description=description,
            parameters={"status": "reserved", "rule_changes": []}, analyzer=None))
    return registry


DEFAULT_REGISTRY = build_default_registry()
