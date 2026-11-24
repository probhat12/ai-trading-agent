# Versioned strategy comparisons

Stage 3 remains the permanent baseline. Its analysis function, indicator code, rules, levels and lifecycle simulation are unchanged. The comparison layer selects a registered strategy adapter while reusing `evaluate_backtest()` and the existing chronological engine.

## Registry

`app.strategies.versions.DEFAULT_REGISTRY` initially contains:

- `stage3.baseline@1.0.0`: executable Stage 3 strategy.
- `experiment.a.trend_quality@1.0.0`: Stage 3 rules plus the 1h EMA50/EMA200 separation filter, executable as an independent challenger.
- `experiment.b.momentum_ablation@0.1.0-reserved`: reserved, not executable.
- `experiment.c.structural_risk@0.1.0-reserved`: reserved, not executable.

Experiments B and C remain reserved and contain no rule changes. Experiment A requires `(1h EMA50 - 1h EMA200) / 1h ATR14 >= +0.25` for LONG and `<= -0.25` for SHORT, using only the validated completed-candle window; missing or invalid values produce WAIT. Its analyzer calls the unchanged Stage 3 analysis first and adds only this eligibility filter. Its parameter set and implementation fingerprint are separate from the canonical baseline. Register future implementations as new strategy versions with their own JSON-serializable `parameters` and analyzer. Do not replace the baseline registration. Strategy analyzers are expected to be stateless functions of their supplied candles, configuration and optional point-in-time context. The engine creates a fresh history, analysis cache, signal list and trade list for each strategy run. Analyzer implementations must be deterministic and stateless; mutable per-run state belongs only in supplied run-local caches.

Each comparison uses the same `BacktestDataset`, date bounds, `BacktestConfig`, costs and shared engine. The evaluator advances over the same completed 15m decision candles for each strategy; its existing close-time filtering, warmup, data validation, fill, gap, stop and target behavior remains in force. Analyzer caches are local to each strategy evaluation, never shared between strategies.

## Saved snapshots and reports

Load a saved `.candles.json` file with `dataset_from_snapshot()` only with a trusted `expected_sha256`, a trusted metadata `manifest_path`, or the explicit `new_dataset=True` import route. The first two verify the content against an existing trusted identity; `new_dataset=True` intentionally establishes a new dataset and cannot prove historical provenance. Every route validates the rehydrated dataset. `run_comparison()` requires the Stage 3 baseline in every comparison and refuses reserved versions. `write_comparison_artifacts()` creates a new timestamped run directory and refuses path collisions; it never replaces prior results.

Example from `backend/`:

```sh
python -m app.backtesting.compare_cli \
  --snapshot ../backtest-artifacts/stage5-six-month-2026-05-01_to_2026-11-01/BTC-USDT.candles.json \
  --manifest ../backtest-artifacts/stage5-six-month-2026-05-01_to_2026-11-01/BTC-USDT.metadata.json \
  --start 2026-05-01T00:00:00Z \
  --end 2026-11-01T00:00:00Z \
  --output-root ../backtest-comparisons
```

By default the CLI compares all executable versions (the canonical baseline and Experiment A); `--strategy strategy_id@version` selects specific versions. It does not fetch data. Cost and split defaults match Stage 5; all strategies in one run receive the same settings. This command was added as infrastructure and was not run on the six-month historical period as part of this change.

Each output run contains a `comparison.json` and one envelope under `strategy-reports/` per strategy. Envelopes include the full backtest report plus strategy ID/version, registration time, parameters, effective configuration fingerprint, dataset hash, snapshot filename and runtime. The comparison manifest includes overall, in-sample, out-of-sample and every walk-forward section, and numeric differences versus baseline. It reports win rate separately from summed return, average net R, profit factor and drawdown; it never chooses a winner automatically.

The effective configuration fingerprint covers strategy ID/version, parameters, analyzer implementation identity, engine/indicator/model implementation identity, behavior-affecting flags, the complete `BacktestConfig`, and (only for context-enabled experiments) the context feed hash. The baseline report's dataset hash points to the normalized candle snapshot hash. Snapshot loading verifies that hash or a trusted manifest before accepting the content.

## Optional future context

`ExternalContext` and `ContextFeed` define a local, offline interface for structured news, calendar or event information. A context item records source, kind, affected instruments, event time and `available_at`; the feed only returns matching items available by the decision timestamp. There is no network client, live news integration or sentiment rule. The baseline adapter always ignores external context, even if a feed is supplied. Context-enabled experimental adapters receive only point-in-time filtered events, and the context snapshot/hash is saved with comparison artifacts.

## Research integrity

Treat the existing six-month reports as already observed. Do not use them to repeatedly select challenger rules or tune thresholds. Compare every challenger with the baseline using identical inputs and assumptions, preserve all tested variants, and reserve untouched chronological data for final evaluation. In-sample, out-of-sample, and each walk-forward fold are independent simulations: open positions are not carried across phase boundaries. Walk-forward folds share the same boundaries across strategies. Results are descriptive; the framework does not account for multiple testing automatically and does not infer a winner.
