# Multi-horizon market predictions — architecture, method and limits

This document describes the read-only 1h / 4h / 24h directional prediction
feature. It is directional **analysis**, not a trading strategy:

- a prediction has no entry, stop, target or size and cannot be turned into a
  signal or order implicitly;
- the market-prediction path is separate from the production signal path, which
  was not modified (`stage3.baseline@1.0.0` is unchanged);
- `structural_score` is a bounded conviction heuristic, **not** a win
  probability. No calibrated probability is published.

## 1. Architecture

Prediction code lives in `backend/app/predictions/`:

| Module | Responsibility |
| --- | --- |
| `horizon.py` | Build 1h / 4h / 24h predictions from completed candles, classify direction, label realized outcomes. |
| `models.py` | Frozen Pydantic models (`HorizonPrediction`, `MarketPrediction`). |
| `repository.py` | Dedicated SQLite sidecar for predictions and outcomes. |
| `service.py` | Live refresh and evaluation orchestration (Binance Spot candles, optional CoinGecko cross-check). |
| `evaluation.py` | Maturity rules, directional metrics, confusion matrix, calibration gate. |
| `api.py` | Read-only FastAPI endpoints. |
| `engine.py` / `backtest.py` / `calibration.py` | Pre-existing 15m directional analysis and its offline calibration. |

Data flow:

```
Binance Spot completed candles (1h, 4h)
        │
        ├─ build_features()  (causal indicators, warm-up respected)
        ├─ classify_regime() (regime stored for breakdowns)
        └─ structural_score() per horizon → BULLISH/BEARISH/SIDEWAYS/UNCERTAIN
                │
                ├─ horizon_predictions   (one row per symbol × horizon × decision_time)
                │
        scheduler cycle (default 300 s, once per closed hour)
                │
                └─ evaluate_horizons() → horizon_outcomes (only after matures_at)
                        │
                        └─ GET /predictions/performance (aggregate metrics)
```

The scheduler refreshes predictions on every signal cycle but stores at most
one set per symbol per completed 1h candle; retries are idempotent. Evaluation
runs in the same cycle and only touches predictions whose horizon has matured.

Storage is a sidecar database (`<signal db>.predictions.sqlite3`, or
`PREDICTION_DB_PATH`). Existing signal, news, whale and auth tables are never
migrated or rewritten. Tables:

- `horizon_predictions` — one row per `(symbol, horizon, decision_time)`, plus
  the full JSON payload (features, regime, model/strategy version, score
  method, probability method).
- `horizon_outcomes` — one row per evaluated prediction (`evaluated` or
  `unavailable`), linked by `prediction_id`.

Retention pruning never deletes `pending` rows, because they still need an
outcome.

## 2. Method

### Completed candles only

A prediction is built only from candles with `is_closed=True` and
`close_time <= decision_time`. The decision timestamp is the close of the
latest completed 1h candle, and the builder raises if `decision_time` is not
that exact close. The 4h series is trimmed by the same rule. There is no
look-ahead: future candles are never consulted when producing a prediction.

### Four classes

- `BULLISH` / `BEARISH` — conviction exceeds the horizon's uncertain band.
- `SIDEWAYS` — expected to stay inside the typical range (low conviction).
- `UNCERTAIN` — explicit refusal: mixed, weak or incomplete evidence. It is not
  a hidden third direction and it is excluded from directional accuracy.

Bands are horizon-specific (24h requires stronger evidence than 1h). Weights
also differ by horizon: short horizons lean on trend and momentum, longer
horizons lean on price position relative to EMA200 and aligned 4h structure.

### Factors evaluated

The structural score combines causal, completed-candle features:

- multi-timeframe EMA alignment (20/50/200 on 1h plus the aligned 4h trend);
- RSI14 momentum;
- MACD histogram momentum;
- ADX14 trend strength (applied as a conviction multiplier: weak ADX compresses
  the score toward `SIDEWAYS`);
- ATR14 volatility (stored in features and used for the descriptive expected
  move and the outcome noise band);
- Bollinger channel position (upper breakout positive, lower negative);
- pivot-based market structure (confirmed higher highs/lows vs lower highs/lows);
- relative-volume confirmation (only counts when volume is above its trailing
  average, in the direction of price versus EMA20);
- the research regime label (`classify_regime`, stored for breakdowns).

Each prediction also stores `supporting_factors` and `conflicting_factors`
(human-readable labels with the component value) and an
`expected_move_percent` equal to `ATR14% × sqrt(horizon hours)`. The expected
move is descriptive volatility context, never a forecast or a trade target.

### Persisted fields

Each row stores `symbol`, `decision_time`, `generated_at`, `matures_at`,
`horizon`, `direction`, `structural_score`, `score_method`,
`probability_method`, `regime`, `features` (EMA/RSI/MACD/ADX/ATR, returns,
trend labels, higher-timeframe readiness), `model_version`,
`strategy_version`, and `price_at_prediction`.

### Structural score vs probability

`structural_score ∈ [0, 1]` is `0.5 + 0.5·tanh(weighted structural agreement)`.
It ranks conviction; it does **not** estimate the chance of a correct call.
`calibrated_probability` and `win_probability` stay `null` until a forward,
out-of-sample calibration exists. The Phase 2 prediction audit found the raw
score was essentially uncorrelated with outcome (about 33% directional accuracy
against a 34.4% majority baseline, Brier ≈ 0.306), so treating it as a
probability would be misleading.

## 3. Evaluation

Evaluation is deliberately conservative:

- A prediction is **never** scored before `matures_at`.
- The outcome uses the close of the completed candle whose `close_time` is
  exactly `matures_at`. A different candle is never substituted.
- If that candle is missing, the record stays `pending`; after a 24 h grace
  period it becomes `unavailable` instead of being scored on a substitute.
- `realized_direction` labels the outcome `BULLISH`/`BEARISH` only when the move
  exceeds a noise band of `0.25 × ATR% × horizon_hours` (minimum 0.10%);
  otherwise `SIDEWAYS`.
- `UNCERTAIN` predictions are counted and reported but excluded from directional
  accuracy, precision and recall, because they are a refusal.

Reported metrics (`GET /predictions/performance`):

- total / pending / unavailable counts and `coverage`;
- directional accuracy and accuracy-including-uncertain;
- `UNCERTAIN` frequency;
- a 4×4 confusion matrix;
- per-class precision/recall, reported only when a class has at least 20
  samples (`minimum_class_samples`); otherwise `null` and flagged;
- breakdowns by horizon, symbol and regime;
- calibration only when genuine `calibrated_probability` values exist. With the
  current data it reports `available: false` rather than inventing a number.

Identification and warmth matter more than headline accuracy: the feature will
report `null`/pending rather than a flattering but meaningless number. Do not
evaluate performance on a short window or before the horizon completes.

## 4. Endpoints

All endpoints are read-only `GET`s and inherit the application's global
authentication and rate-limit middleware; there are no new unauthenticated
routes.

| Endpoint | Purpose |
| --- | --- |
| `GET /predictions` | Latest 15m-oriented prediction per symbol (pre-existing). |
| `GET /predictions/horizons?symbol=&limit=` | Latest 1h/4h/24h prediction per symbol; benchmarks first. |
| `GET /predictions/performance?symbol=&horizon=&limit=` | Aggregate metrics for matured predictions. |
| `GET /predictions/accuracy?symbol=&horizon=&limit=` | Alias of `/performance`. |
| `GET /predictions/latest?symbol=&horizon=&direction=&status=&limit=` | Newest matching row per symbol × horizon; filters by asset, horizon, direction and evaluation status. |
| `GET /predictions/history?symbol=&horizon=&direction=&status=&limit=` | Filtered prediction history across assets. |
| `GET /predictions/status` | Automation flag, storage counts (pending vs evaluated/unavailable), last refresh/evaluation. |
| `GET /predictions/{asset}` | Latest 1h/4h/24h rows for one asset; `BTC` maps to `BTC/USDT`. |
| `GET /predictions/horizons/{symbol}/history?horizon=&limit=` | Stored horizon history for one symbol. |
| `GET /predictions/{symbol}/history?limit=` | Pre-existing 15m history. |

Symbols use pairs such as `BTC/USDT` (hyphens are normalized; the asset endpoint
also accepts `BTC`). `direction` is one of `BULLISH|BEARISH|SIDEWAYS|UNCERTAIN`
and `status` is one of `pending|evaluated|unavailable`; anything else returns
`422`. Storage failures return `503`; empty history or unknown assets return
`404`. `/status` exposes no credentials, only flags and counts. Response bodies
carry a standing note that predictions are not signals and that structural
scores are not probabilities.

## 5. Frontend

The `/predictions` workspace shows the existing 15m cards plus a 1h/4h/24h
panel, an evidence panel for BTC/ETH/SOL (supporting and conflicting factors and
the descriptive expected move), a performance panel (evaluated count,
directional accuracy, coverage, `UNCERTAIN` frequency, pending, unavailable,
per-horizon and per-asset accuracy with sample sizes, per-class precision) and a
historical prediction log showing predicted vs realized outcomes and whether
unresolved rows are pending or unavailable. Prediction content is visually
separate from the signal feed. The page degrades to an error state if the
endpoints are unavailable; it never blocks the signal UI.

## 6. Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `PREDICTION_DB_PATH` | `<signal db>.predictions.sqlite3` | Sidecar database path. |
| `PREDICTION_SCAN_CONCURRENCY` | `4` | Per-cycle concurrent symbol fetches. |
| `PREDICTION_SCHEDULER_ENABLED` | `false` | Opt-in background automation. Runs as a prediction-only loop when the signal scheduler is off, or inside the signal scheduler cycle when it is on; reads still work on demand when disabled. |
| `PREDICTION_REFRESH_INTERVAL_SECONDS` | `300` | Minimum seconds between automated prediction refreshes. |
| `PREDICTION_BANDS_1H` | `0.10,0.24` | `sideways,uncertain` conviction bands for 1h. |
| `PREDICTION_BANDS_4H` | `0.12,0.28` | Same for 4h. |
| `PREDICTION_BANDS_24H` | `0.15,0.32` | Same for 24h. |
| `PREDICTION_NOISE_ATR_FRACTION` | `0.25` | Outcome band = this × ATR% × horizon hours. |
| `PREDICTION_NOISE_MIN_PERCENT` | `0.10` | Minimum outcome noise band in percent. |

Band variables accept `sideways,uncertain` with
`0 <= sideways < uncertain <= 1`; an invalid value raises a configuration
error. Fresh installations keep automation disabled by default. The cadence is
gated by `PREDICTION_REFRESH_INTERVAL_SECONDS` inside the signal scheduler
cycle, and horizon storage is skipped until a new completed 1h candle exists.
The signal, news and whale scheduler defaults are unchanged. Prediction-only
operation is selected automatically: with `PREDICTION_SCHEDULER_ENABLED=true`
and `SIGNAL_SCHEDULER_ENABLED=false`, the application runs the dedicated
prediction loop and leaves signal/news/whale scheduling disabled.

## 7. Limitations

- **Not a proven edge.** Directional accuracy on a small, recent sample is not a
  profitability claim. The accompanying Phase 3 strategy analysis recommends
  keeping production unchanged.
- **No probability.** Structural scores are not calibrated; the calibration
  block reports `available: false` until a forward calibration exists.
- **Few symbols, correlated assets.** BTC, ETH and SOL are always included as
  benchmarks (even when absent from the refreshed universe), and other supported
  assets follow in rank order. They move through the same market cycle, so per-symbol counts are not independent.
- **One data source for indicators.** Indicators use Binance Spot candles only.
  CoinGecko is a cross-check for display and is never substituted into
  calculations; provider outages degrade metadata, not analysis.
- **Outcome noise band is a heuristic.** A flat `0.25 × ATR% × horizon` band
  (configurable) is a simple directional filter, not an economic cost model.
- **Bollinger and structure factors are directional hints.** They are bounded
  components of a heuristic score, not independently validated predictors.
- **Automation has two hosts.** Prediction refresh runs inside the signal
  scheduler cycle when that scheduler is enabled; otherwise the application runs
  a prediction-only loop. Both share the same service, storage and guards, so
  enabling the signal scheduler is not required for collection.
- **Regime labels come from research features.** A fixed ADX-alignment defect in
  `app/research/features.py` was corrected so the most recent bars are no longer
  `None` and no longer shifted; historical research artifacts produced before
  that fix are not retroactively re-validated here.
- **Evaluation depends on candle availability.** Missing hourly candles delay or
  mark predictions `unavailable`; they are never guessed.

## 8. Tests

`backend/tests/test_prediction_horizons.py`, `test_predictions.py` and
`test_predictions_api.py` cover horizon construction, the four classes,
persistence/idempotency, no-scoring-before-maturity, missing candles,
`UNCERTAIN` handling, metric aggregation, noise-band labelling, scheduler
warm-up, and API validation.

`backend/tests/test_prediction_automation.py` adds end-to-end coverage of the
automation lifecycle using a deterministic fake Binance provider (no network,
no exchange access):

- scheduler → prediction service generation, including interval gating;
- BTC, ETH and SOL each persisted for 1h, 4h and 24h horizons;
- duplicate prevention on the `(symbol, horizon, decision_time)` constraint and
  restart recovery from an existing scratch database;
- exact-candle maturation, idempotent re-evaluation, and refusal to score before
  `matures_at`;
- stale and missing provider data leaving stored history untouched, and invalid
  provider symbols failing per asset without polluting other rows;
- isolated SQLite sidecars per test (no shared or production database);
- accuracy statistics: correct/incorrect counts, conviction buckets and the
  high-confidence block.

The fake provider prices each candle as a function of its absolute timestamp, so
a maturity candle has the same close regardless of the fetch window. Tests add
CoinGecko metadata only through an injected fake client and never substitute it
into indicators. Because the candles are synthetic, these runs validate the
**mechanism** (generation, persistence, maturity, scoring, idempotency), not
live directional accuracy; no accuracy figure from these tests is a performance
claim.

Run the prediction suites from `backend/`:

```
python -m pytest tests/test_prediction_horizons.py tests/test_predictions.py \
                 tests/test_predictions_api.py tests/test_prediction_automation.py -q
```

### Verification record (Phase 5)

`backend/scripts/verify_prediction_lifecycle.py` is the accompanying real-market
check. It reads public Binance Spot candles, writes to a temporary scratch
database, never places an order and never touches operator databases:

```
PYTHONPATH=. python scripts/verify_prediction_lifecycle.py --json-out /tmp/lifecycle_report.json
```

It verifies live generation for BTC/ETH/SOL across all three horizons, duplicate
prevention and row immutability, refusal to evaluate before maturity, per-asset
failure isolation, restart recovery on the same database, and maturation against
the exact real candle close. The maturation section is labelled a **historical
replay** (real candles from an earlier window whose horizons have already
closed), not a forward live observation. Passing this tool confirms the
lifecycle mechanism on real data; it does not establish live prediction
accuracy, and no accuracy figure from a single replay window should be read as
an edge.

## 9. Paper collection operations (Phase 5B)

Continuous collection records genuine predictions from real completed candles.
It never places an order, never calls a trading endpoint, and never rewrites an
existing row.

### Enable

Set these in the local (gitignored) environment and restart the backend:

```
PREDICTION_SCHEDULER_ENABLED=true
PREDICTION_REFRESH_INTERVAL_SECONDS=300
SIGNAL_SCHEDULER_ENABLED=false      # prediction-only collection
NEWS_INTELLIGENCE_ENABLED=false     # keep unrelated jobs off
WHALE_INTELLIGENCE_ENABLED=false
```

Use an isolated storage set so no operator database is opened or migrated:

```
SIGNAL_DB_PATH=<scratch>/signals.sqlite3
AUTH_DB_PATH=<scratch>/auth.sqlite3
PREDICTION_DB_PATH=<scratch>/predictions.sqlite3
```

Fresh installations are unaffected: every flag above defaults to disabled
(`PREDICTION_SCHEDULER_ENABLED` and `SIGNAL_SCHEDULER_ENABLED` default to
`false`), and reads still work on demand.

### Stop

Set `PREDICTION_SCHEDULER_ENABLED=false` and restart the backend, or stop the
process. Stored predictions and outcomes are preserved for the next start.

### Database location

`PREDICTION_DB_PATH` controls the sidecar file. In the Phase 5B local run it is
`backend/data/paper/predictions.sqlite3`, separate from the signal, auth, news,
whale and market-snapshot databases. Two tables are authoritative:
`horizon_predictions` (one row per symbol × horizon × decision hour) and
`horizon_outcomes` (matured outcomes only). Retention pruning never deletes
`pending` rows.

### Scheduler and quota protection

- The loop runs every `PREDICTION_REFRESH_INTERVAL_SECONDS` (default 300 s).
- A new prediction set is stored only when a new completed 1h candle exists;
  otherwise the symbol is skipped before any provider call. An hour therefore
  costs at most two candle requests per symbol, not one per interval.
- The unique `(symbol, horizon, decision_time)` key prevents duplicates across
  cycles, restarts and multiple processes.
- Per-asset failures are isolated and counted; one bad symbol cannot abort the
  cycle.
- Benchmarks are BTC, ETH and SOL, so collection does not need the ranked
  universe and does not spend CoinGecko discovery credits.

### Monitoring

Authenticated read-only endpoints:

- `GET /predictions/status` — enabled/running, interval, scheduler cycle status,
  stored/pending/resolved counts, last refresh and evaluation.
- `GET /health` (job `predictions`) — availability, mode and scheduler counters,
  alongside the independently reported signal/news/whale jobs.
- `GET /predictions/horizons` — latest stored call per symbol × horizon.
- `GET /predictions/performance` (or `/accuracy`) — matured-only metrics with
  sample sizes, per-symbol/per-horizon breakdowns, conviction buckets,
  high-confidence block and calibration availability.

Unresolved predictions are reported as `pending` and are never counted as
correct. Directional accuracy stays `null` until at least one prediction has
matured; `coverage` is the evaluated share of stored rows.

### Evaluation

Evaluation runs inside the same cycle. A row is scored only at or after
`matures_at`, using the close of the candle that ends exactly at maturity. A
missing candle keeps it `pending` until the grace period, then marks it
`unavailable`. `UNCERTAIN` is excluded from directional accuracy. Structural
scores are not probabilities, so `calibration.available` stays `false` until a
forward calibration exists.

### Known limitations

- Collection is real data but the sample is small at first; early accuracy is
  not evidence of edge and must not be presented as such.
- 24h rows need a full day to mature, and 4h rows need four hours.
- If Binance is unavailable, the cycle records failures rather than inventing
  data; the next cycle retries safely.
- The prediction-only loop uses benchmarks only. Adding other assets requires a
  refreshed universe snapshot rather than the live discovery object.

`frontend/src/tests/predictions.test.tsx` covers the workspace rendering:
benchmark prominence and required fields, non-benchmark table rows,
honest empty/short-history states, the evidence/performance/history panels,
and the API-failure retry state. Run the frontend checks from `frontend/`:

```
npm test
npm run typecheck
npm run build
```
