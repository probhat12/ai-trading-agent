# Phase 3 research review

Review of the completed Phase 3 artifacts in `research-artifacts/phase3/`
(`phase3-report.json`, `phase3-analysis.md`, checkpoints and run logs). The
artifacts were read only; nothing in `research-artifacts/` was modified and the
production strategy was not changed.

## 1. What was evaluated

The frozen Phase 2 adaptive policy was applied, without refitting, to an earlier
untouched window: **2022-12-11 → 2023-12-01**, BTC/ETH/SOL on Binance Spot. The
window is backward out-of-sample: it precedes both the Phase 1 and Phase 2
windows, so it was not used to fit anything, but it is not a forward paper-trade
and its regime mix may differ from the fit era.

| Arm | Trades | Win % | Profit factor | Expectancy (R) | 95% CI on expectancy | Net R | Max DD (R) |
| --- | ---: | ---: | ---: | ---: | --- | ---: | ---: |
| Production baseline (`stage3.baseline@1.0.0`) | 383 | 42.30 | 0.967 | -0.025 | [-0.181, +0.131] | -9.5 | n/a |
| Current adaptive (no policy) | 553 | 39.42 | 0.759 | -0.185 | [-0.299, -0.071] | -102.3 | 125.0 |
| Improved adaptive (frozen policy) | 154 | 52.60 | 1.382 | +0.222 | [-0.000, +0.444] | +34.1 | 13.5 |
| Standalone 1H trend following | 154 | 52.60 | 1.382 | +0.222 | [-0.000, +0.444] | +34.1 | 13.5 |

## 2. Why the improved strategy performed better

The gain comes mostly from **removing loss-making engines**, not from regime
timing:

- The frozen policy allows only `trend_following` at engine level and only the
  `trend_following / strong_bull` and `trend_following / strong_bear` cells.
- `momentum_continuation` (342 trades, -0.217R), `liquidity_sweep_reversal`
  (35 trades, -1.275R, 0% win rate) and `breakout_retest` (38 trades, -0.469R)
  are suppressed. `trend_following` alone is +0.248R (n=138).
- The policy cuts 399 of 553 trades (~72%), raising win rate from 39.4% to
  52.6% and cutting max drawdown from 125R to 13.5R.
- The average win (+1.525R) against average loss (-1.225R) shows a real
  win-rate edge with controlled risk, not a few outsized winners.

## 3. Consistency across BTC, ETH and SOL

Every symbol is positive but only SOL's interval excludes zero:

| Symbol | Trades | Win % | PF | Expectancy (R) | 95% CI |
| --- | ---: | ---: | ---: | ---: | --- |
| BTC/USDT | 49 | 53.06 | 1.247 | +0.147 | [-0.241, +0.536] |
| ETH/USDT | 42 | 52.38 | 1.156 | +0.099 | [-0.325, +0.523] |
| SOL/USDT | 63 | 52.38 | 1.678 | +0.361 | [+0.007, +0.715] |

The three assets are highly correlated and traded in the same window, so this is
not three independent confirmations. The result is directionally consistent but
statistically fragile outside SOL.

## 4. Generalization across regimes

The improved arm trades only `strong_bear` (75 trades, +0.244R) and `strong_bull`
(79 trades, +0.201R), with intervals that cross zero. Phase 2's fitted means for
the same cells were +0.400R and +0.560R, so out-of-sample expectancy shrank by
roughly half — the expected pattern for a selected cell and a warning against
reading the fitted magnitudes literally.

The production baseline's edge was concentrated in `high_volatility` (+0.160R),
while its strong-trend buckets were negative. The improved arm therefore did not
simply copy the baseline's best regime. No evidence covers high/low volatility,
ranging or reversal regimes because the policy refuses to trade them.

**Generalization is not established.** One window, three correlated assets and
no forward sample remain the core limitation.

## 5. Fees and slippage

Costs are explicit and identical for all arms: **10 bps fee per side, 5 bps
slippage per side, 2 bps round-trip spread** (17 bps round trip), plus a
decision-at-bar-close / fill-at-next-open rule, stop-before-target and gap
handling. The production baseline uses its own simulator with matched costs but
different entry/exit mechanics, so cross-arm differences are not a clean
single-parameter A/B test. Funding, borrow, variable spread and liquidity impact
are not modelled, and no cost-sensitivity table exists. At 1% risk per trade a
higher-cost regime could erase the edge.

## 6. Identical-output and strategy-selection issues

The improved adaptive arm and the standalone 1H trend arm have **identical**
trades and statistics. This is structural: the policy allows only
`trend_following`, so the selector collapses exactly onto the standalone trend
engine, which uses the same bars, simulator, execution rule and costs. They are
one strategy reported twice, not two independent confirmations, and must not be
double-counted.

`automatic_winner_selection` is `false` and `identical_dataset` is `true` in the
report, so there is no hidden picking of the best arm after the fact. Remaining
selection concerns: the policy was chosen from an engine × regime grid without
multiple-testing correction, and the baseline/adaptive arms use different
execution models.

## 7. Confidence interval

The improved arm's expectancy CI is **[-0.0005R, +0.4436R]**: it touches zero and
does not establish a positive edge. The win-rate CI is [44.7%, 60.3%],
consistent with a modest edge but not decisive. The normal-approximation
interval also ignores trade clustering and regime correlation, so the effective
sample size is smaller than 154.

## 8. Data-integrity caveat

`phase3-analysis.md` records that `app/research/features.py` had an ADX
alignment defect that leaked up to 14 future bars into regime labels. The defect
is fixed in the current code, but the expensive Phase 2/3 backtests were not
re-run. Any regime-conditional result above should therefore be treated as an
upper bound rather than an unbiased estimate.

## 9. Conclusion

Supported: the trend-following engine was the only research engine positive in
both independent periods; suppressing momentum/liquidity-reversal removed a
large, repeated loss source; fewer trades, higher win rate, higher expectancy
and much lower drawdown replicated in direction; long and short sides are both
positive.

Not supported: that the strategy is proven or that +0.222R is a reliable forward
estimate; that the regime filter adds anything beyond "trend-following only"
(in this window the policy collapses to exactly that); that the result survives
higher costs or a different cycle; that any structural score is a probability.

**Recommendation: do not promote the improved strategy.** Keep
`stage3.baseline@1.0.0` unchanged. Treat "trend-following only in strong
bull/bear" as a research candidate requiring a pre-registered forward
paper-trade, trade-clustered confidence intervals, explicit cost sensitivity and
comparison against the standalone trend baseline.
