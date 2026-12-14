# Baseline audit — current BANKRUPT AI strategy and available evidence

Audit date: 2026-12-07. This document records what the repository actually
contains. It does not claim results that were not produced by an artifact.

## 1. What the strategy actually is

The production strategy in code is `multi_timeframe_trend_confirmation_v1`,
registered in `app/strategies/versions.py` as the pinned canonical baseline
`stage3.baseline@1.0.0`.

- Timeframes: completed 1h trend plus completed 15m confirmation.
- 1h: EMA20, EMA50, EMA200 and close must be stacked in one direction.
- 15m: close vs EMA20, EMA20 vs EMA50, RSI14 band (50–70 long, 30–50 short),
  MACD line vs signal and histogram sign.
- Filters: ATR% ceiling (4% crypto, 1% forex), relative volume floor (0.5x,
  Binance Spot only), structural risk/reward minimum 1.5:1.
- Stops/targets: 1.5x ATR14 stop merged with the nearest confirmed swing level;
  target 1 is the nearer of 2R and the next structural level.

There is **no** strategy named `hybrid.regime_pullback@1.0.0` anywhere in the
repository (case-insensitive search returns zero matches). The brief's component
list also does not match the code: there is no ADX in the production strategy,
and although Bollinger Bands exist in `app/indicators/technical.py`, the strategy
does not use them. Those indicators should not be attributed to the baseline.

## 2. Claimed previous results

The brief cites Hybrid in-sample ≈ +22%, out-of-sample ≈ −15%, and one OOS run
of 12 losses from 12 trades. **No artifact, report, log or database row in this
repository contains those numbers.** `backtest-artifacts/` contains only
`diagnosis/condition-funnel.json` and `predictions/*`; there are no Stage 5
six-month candle snapshots or strategy reports anywhere. The claimed results are
therefore unverified and must not be treated as the baseline.

## 3. Live signal database (actual resolved outcomes)

Source: `data/signals.sqlite3`, read-only, 2026-12-05 16:29Z → 2026-12-07 10:39Z.

| Item | Count |
| --- | --- |
| Stored rows | 199 |
| WAIT diagnostics persisted | 193 |
| Actionable signals | 6 (1 LONG, 5 SHORT) |
| Resolved wins (`target_reached`) | 0 |
| Resolved losses (`stopped_out`) | 2 |
| Still `active` | 4 |

The six actionable signals: ALGO/USDT LONG (stopped out), USDC/USDT SHORT
(stopped out), USDS/USDT SHORT (active), and three USDC/USDT SHORTs (active).
All five SHORTs are stablecoin pairs quoted at ~1.0000, where the strategy's
ATR-based plan is economically meaningless relative to tick size and fees.

Baseline statistics from these resolved trades:

- Win rate: 0/2 = **0%**.
- Profit factor: **0.0** (no gross profit; two −1R losses).
- Net expectancy: **−1.0R per resolved trade** before fees and slippage, worse
  after.
- Average win / average loss: not defined / −1.0R.
- Maximum drawdown, Sharpe: **not statistically meaningful at n = 2**.

Documented exclusions: 193 WAIT rows are not trades; 4 active trades have no
outcome; the stablecoin SHORTs are recorded but are not representative of a
directional crypto strategy. A 2-trade sample cannot establish live performance
in either direction.

The stored scan diagnostic (`backtest-artifacts/diagnosis/condition-funnel.json`,
generated 2026-12-06) shows 0 evaluations and 0 actionable signals across 100
discovered symbols, with every symbol recording the error string `"short"`.
Whatever produced the reported +22%/−15% figures, the live scanner was not
producing evaluable results at that time.

## 4. The only genuine out-of-sample evidence: prediction engine

Source: `backtest-artifacts/predictions/latest.json` (generated 2026-12-06),
produced by `app/predictions/backtest.py` over 120 days of Binance Spot 15m/1h/4h
data for BTC/USDT and ETH/USDT. Each prediction uses completed candles up to `t`;
the outcome is the next completed candle. This evaluates **directional
prediction**, not the trend strategy's entry/stop/target trade plan.

| Timeframe | Samples | Accuracy | Majority baseline | Mean net after 10 bps/side |
| --- | --- | --- | --- | --- |
| 15m | 22,636 | 31.68% | 35.93% | −19.69 bps |
| 1h | 5,356 | 33.96% | 40.80% | −18.18 bps |
| 4h | 1,036 | 33.98% | 40.35% | −10.00 bps |
| overall | 22,636 | 35.46% | 35.93% | −19.20 bps |

Every timeframe is **worse than always predicting the majority class** and loses
money after fees. Pooled 15m win rate after fees is 13.68%, 1h 27.4%, 4h 41.2%.
This is a real, reproducible negative result for the directional prediction
layer. It says nothing directly about the stage 3 trade plan, but it is the only
honest performance evidence in the repository.

## 5. Confidence calibration evidence

The same artifact contains reliability buckets. High raw confidence does **not**
map to high empirical accuracy:

| Timeframe | Direction | Raw bucket | n | Empirical accuracy |
| --- | --- | --- | --- | --- |
| 15m | UP | 0.65–0.70 | 2,636 | 31.75% |
| 15m | DOWN | 0.65–0.70 | 3,784 | 32.95% |
| 1h | UP | 0.65–0.70 | 632 | 32.91% |
| overall | UP | 0.70–0.75 | 1,818 | 32.73% |

The production prediction engine already replaces raw scores with these
empirical bucket accuracies when ≥30 samples exist (`app/predictions/calibration.py`),
and labels the score uncalibrated otherwise. That is correct behavior. It also
means the current model's apparent confidence is at or below chance: its
"probability" is a measured accuracy near 30–33%, not 65–70%.

## 6. What can and cannot be concluded

Verified:

- The live strategy has produced 6 actionable signals and 2 resolved losses in
  the available database. No win rate can be estimated from this.
- The directional prediction layer is out-of-sample negative and worse than the
  majority baseline after fees.
- The claimed +22%/−15% history is absent from the repository and cannot be
  reproduced.
- An existing Stage 5 backtesting/comparison framework is present and correct in
  design, but no historical candle snapshot or strategy report is available
  offline. Network access was unavailable during this audit, so a new Stage 3
  baseline backtest could not be fetched or run.

Not established:

- Stage 3 profit factor, expectancy, drawdown, Sharpe, or regime performance on
  any historical period.
- Any comparison between stage 3 and alternative engines.

The research package added with this audit (`app/research/`) is intentionally
offline and research-only. It can run the five engines and the baseline adapter
on any trusted candle snapshot; it does not place orders, alter production
signals, or replace `stage3.baseline@1.0.0`.
