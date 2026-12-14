# Adaptive strategy evaluation — independent engines vs adaptive selector

Run date: 2026-12-07. This document reports what one reproducible simulation
produced. It is not a claim of profitability and it does not replace
`stage3.baseline@1.0.0`.

Reproduce (from `backend/`):

```
python -m scripts.research_compare \
  --symbols BTC/USDT ETH/USDT SOL/USDT \
  --start 2024-12-01T00:00:00Z --end 2026-12-01T00:00:00Z \
  --warmup-bars 240 \
  --output ../research-artifacts/adaptive-strategy/comparison.json
```

The JSON report is written to `research-artifacts/` (git-ignored, never
overwritten). This document contains the numbers from that run.

## 1. Method and fairness guarantees

Both modes run through the same simulator (`app/research/simulator.py`) over the
same feature series (`app/research/features.py`):

- a decision at bar `i` uses completed candles up to and including `i` and
  fills at the **open of bar `i + 1`**;
- confirmed swing pivots require two later candles, so a pivot is only visible
  after confirmation — a delay, never look-ahead;
- stop is checked before target when both are touched in one candle;
- a gap fills at the candle open when it is worse than the level;
- fees (10 bps/side), half-spread (2 bps round trip) and slippage (5 bps/side)
  are charged on both sides;
- at most one position at a time;
- cost model, warmup, start, end and engine set are identical across modes.

The run recorded `identical_inputs: true` with **52,557 decision bars in both
modes**, a shared dataset digest `a6f2e7109f2e0920…`, and a 2-year window
`2024-12-01T00:00:00Z → 2026-12-01T00:00:00Z`.

The only difference between modes:

| | independent engines | adaptive selector |
| --- | --- | --- |
| Arbitration | each engine takes its own best setup, in its own pass | one `select()` call over all candidates |
| Regime eligibility | engine-internal precondition only | explicit regime → engine allow-list |
| Quality floor | engine's own `_finish` rules | additional 0.60 / 0.70 floors |
| HTF conflict | not checked | counter-trend engines rejected |
| Duplicates | none suppressed | lower-ranked correlated setups suppressed |
| Concurrent positions | one per engine (may overlap) | one total |

Dataset: 3 symbols × 17,761 completed 1h bars (53,283 bars), 4h higher timeframe
derived by causal resampling, 240-bar warmup. Source: Binance Spot.

## 2. Headline result

| Metric | Independent engines | Adaptive selector | Adaptive − independent |
| --- | --- | --- | --- |
| Closed trades | 1,448 | 1,156 | −292 |
| Win rate | 38.6% | 39.6% | +1.0 pp |
| Profit factor | 0.776 | 0.822 | +0.046 |
| Expectancy | −0.172R | −0.133R | +0.038R |
| Net R | −248.4R | −154.3R | +94.1R |
| Average win / loss | 1.54R / −1.24R | 1.56R / −1.24R | — |
| Maximum drawdown | 272.2R (94.2% at 1% risk) | 181.6R (85.3%) | −90.6R |
| Sharpe per trade | −0.124 | −0.096 | +0.028 |
| Max consecutive losses | 25 | 22 | −3 |
| Average bars held | 7.6 | 7.6 | — |

**Both modes lose money after costs.** The selector is measurably less bad —
higher profit factor, better expectancy, ~37% less drawdown — almost entirely by
declining trades. It is still negative, with a profit factor below 1.0 and a
drawdown that would be unacceptable in production.

## 3. Chronological in-sample / validation / out-of-sample

Time-based, not trade-based: 0–60% train, 60–80% validation, 80–100% test.

| Segment | Independent n / expectancy / PF | Selector n / expectancy / PF |
| --- | --- | --- |
| In-sample | 854 / −0.122R / 0.836 | 681 / −0.087R / 0.881 |
| Validation | 294 / −0.158R / 0.792 | 239 / −0.099R / 0.864 |
| Out-of-sample | 300 / −0.326R / 0.611 | 236 / −0.302R / 0.636 |

The out-of-sample segment is the **worst** segment for both modes, and the
selector does not rescue it: −0.302R per trade over 236 trades, net −71.3R. The
in-sample → out-of-sample degradation (expectancy falls by 0.22R, profit factor
from 0.88 to 0.64) is the opposite of a robust edge.

## 4. Performance by market regime (selector)

| Regime | Trades | Win rate | Profit factor | Expectancy | Net R |
| --- | --- | --- | --- | --- | --- |
| strong_bull | 178 | 50.6% | 1.214 | +0.138R | +24.5R |
| strong_bear | 227 | 50.2% | 1.259 | +0.160R | +36.3R |
| high_volatility | 705 | 35.2% | 0.691 | −0.246R | −173.6R |
| ranging | 35 | 14.3% | 0.257 | −0.810R | −28.3R |
| low_volatility | 6 | 16.7% | 0.112 | −1.119R | −6.7R |
| reversal_risk | 5 | 0.0% | 0.000 | −1.284R | −6.4R |

Same pattern for independent engines (strong_bull +0.137R, strong_bear +0.117R,
high_volatility −0.256R over 813 trades).

The trend regimes are net positive in both modes. **All of the damage is in
high_volatility**, which supplies 61% of selector trades (705/1,156) and
−173.6R, plus small but consistently bad samples in ranging, low_volatility and
reversal_risk. Regime detection is not the failure: `strong_bull`/`strong_bear`
trade selection works. The failure is that the selector still admits
trend-continuation engines 1,200 times in `high_volatility` and 38 times in
`ranging`, where they do not work.

## 5. Performance by engine

| Engine | Standalone n / expectancy / PF | Under selector n / expectancy / PF |
| --- | --- | --- |
| trend_following | 321 / **+0.403R** / 1.789 | 295 / **+0.372R** / 1.708 |
| range_trading | 2 / +1.150R / 2.856 | 2 / +1.150R / 2.856 |
| momentum_continuation | 849 / −0.231R / 0.710 | 731 / −0.244R / 0.696 |
| breakout_retest | 179 / −0.440R / 0.489 | 60 / −0.297R / 0.617 |
| liquidity_sweep_reversal | 97 / **−1.087R** / 0.081 | 68 / **−1.035R** / 0.099 |

Only `trend_following` has a positive expectancy with a meaningful sample, and
it survives the selector's filters nearly intact (+0.372R). The other three
high-frequency engines are negative in both modes.

`liquidity_sweep_reversal` is the clearest defect: 97 trades, **6.2% win rate**,
profit factor 0.08. A mean-reversion engine entering on a wick below a prior
swing is stopped out almost every time in this data. The selector reduces its
exposure from 97 to 68 trades but does not exclude it, because the regime
allow-list still lets it fire in `high_volatility` and `reversal_risk`.

Direction split for the selector: LONG 548 trades / 35.8% win / −0.272R; SHORT
608 / 43.1% / −0.008R. Neither side has an edge.

## 6. Selection behaviour

52,557 decision bars produced 2,100 selector trade decisions (4.0% of bars);
1,156 were executed and 944 were dropped because a position was already open.
46 correlated duplicates were suppressed. Every executed trade was labelled
`uncalibrated`; no bucket reached the 30-sample calibration minimum at decision
time.

Most common refusals:

| Count | Reason |
| --- | --- |
| 103 | breakout_retest is not suitable in ranging |
| 54 | high-volatility conditions require stronger evidence |
| 28 + 14 | direction conflicts with the higher-timeframe trend |
| 27 + 16 + 2 + 1 | duplicate correlated signal; a higher-scoring engine was chosen |
| 18 + 2 | liquidity_sweep_reversal is not suitable in strong_bear / strong_bull |

The filters do fire, but they are aimed at the wrong problem: only 54 refusals
came from the high-volatility quality floor, while 1,200 high-volatility trades
were admitted.

## 7. Confidence calibration

Raw engine `quality` is a ranking score, not a probability. Measured against
outcomes:

| Mode | Samples | Empirical win rate | Brier score of raw quality |
| --- | --- | --- | --- |
| Adaptive selector | 1,156 | 39.62% | 0.4575 |
| Independent engines | 1,448 | 38.60% | 0.4520 |

A Brier score of ~0.46 against a 39–40% win rate shows the raw score is nearly
uninformative as a probability — a constant predictor at the base rate would
score ~0.238. This is why every decision is reported as `uncalibrated` and why
`trade_confidence` stays `null` unless a bucket has ≥30 closed trades. No
number in this report is described as a probability.

## 8. Limitations

- **Signal-level study, not a portfolio.** Independent engines may hold
  overlapping positions; pooled R sums assume every engine traded concurrently
  at 1% risk. Compare expectancy and profit factor across modes, not
  compounded equity.
- Compounded return at 1% risk (−80.9% selector, −92.7% independent) is floored
  at zero equity per trade and is an illustration, not a track record.
- Engine thresholds were fixed a priori but were **not** cross-validated; the
  out-of-sample segment is used once, as a holdout.
- Costs are one flat assumption. No funding, borrow, or variable liquidity cost.
- 3 symbols, 2 years, 1h execution. Results do not generalise to other markets,
  symbols or timeframes.
- 236–300 out-of-sample trades is enough to show the absence of a robust edge
  but not enough to estimate tail behaviour precisely.
- The production signal path, freshness checks and risk controls were not
  modified and were not exercised by this run.

## 9. Verdict

**Not ready to challenge the production strategy.** Specifically:

1. The challenger is unprofitable in every segment, including out-of-sample
   (−0.302R per trade, profit factor 0.64 over 236 trades).
2. Its out-of-sample result is worse than its in-sample result, so the
   in-sample improvement cannot be trusted as an edge.
3. Its drawdown (181.6R, 85.3% at 1% risk) is far outside any acceptable
   production risk envelope.
4. The adaptive layer's gain (+0.038R expectancy, +0.046 profit factor) is a
   modest reduction in losses, not a demonstrated edge, and it comes from
   refusing trades rather than from superior selection.
5. `liquidity_sweep_reversal` (6.2% win rate) and `momentum_continuation`
   (−0.231R over 849 trades) should not be published as trade sources.

The honest next step is not to tune thresholds against this holdout — that
would consume the only out-of-sample evidence available. It is to fix the
identified defects on a **new**, untouched period: restrict or disable the two
broken engines, gate trend-continuation engines out of `high_volatility`, and
re-run against a fresh window (2026-12-01 onward) with the same cost model
before considering any challenge to `stage3.baseline@1.0.0`.
