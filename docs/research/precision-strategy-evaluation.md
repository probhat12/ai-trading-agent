# Precision strategy (v2) evaluation — chronological backtest and walk-forward

Run date: 2026-12-19 (three-symbol update). This document reports one
reproducible comparison. It is not a profitability claim and it does not change
the production strategy. The earlier two-symbol run (2026-12-18) used the same
methods; its BTC/USDT and ETH/USDT artifacts were kept and SOL/USDT was added.

## 1. Strategy identity

| Key | Rule set | Status |
| --- | --- | --- |
| `stage3.baseline@1.0.0` | Existing Stage 3 EMA/RSI/MACD/ATR baseline | Pinned baseline, unchanged |
| `contextual.market_analysis@1.0.0` | Contextual analyst v1 (`app/analysis/engine.py`) | Previous version, unchanged |
| `contextual.market_analysis@2.0.0` | Precision contextual analyst v2 (`app/analysis/precision.py`) | New registered version |

The precision engine keeps the v1 feature layer and adds stricter causal gates:
4h/1h/15m structure must agree, a fresh 15m BOS/CHOCH is required, opposing
sweeps/false breakouts/volume divergence block the setup, volume must be
reliable and participate, only directional efficient regimes qualify, 15m and
1h ATR floors apply, the stop is structural with a volatility floor and cap, and
target 1 must be a real structure/liquidity level at 2:1 or better. No target is
invented. The precision thresholds were fixed before any evaluation run.

## 2. Dataset and method

- Symbols: BTC/USDT, ETH/USDT and SOL/USDT, Binance Spot public historical candles.
- Window: 2026-08-01T00:00:00Z to 2026-10-01T00:00:00Z (61 days).
- Bars: 5,856 completed 15m bars and 1,464 completed 1h bars per symbol.
- Decisions: one decision per completed 15m bar; 17,565 pooled decision bars.
- Split: chronological 70% in-sample / 30% out-of-sample, then three
  walk-forward folds that partition the out-of-sample segment.
- Execution (existing backtest engine): limit entry at the adverse edge of the
  entry zone; stop takes precedence when stop and target are touched in one
  candle; target 1 touch exit; 7-day signal lifetime; fee 10 bps/side, spread
  2 bps round trip, slippage 5 bps/side. All values are hypothetical.
- No parameter was fitted on this window. The precision thresholds were fixed
  in advance.

Artifacts: per-symbol results, pooled metrics and the gate diagnostics are under
the git-ignored `research-artifacts/precision-strategy/` directory.

## 3. Pooled results (3 symbols, 61 days)

| Period | Strategy | Decision bars | Actionable signals | Signal rate | Signals/day | Closed trades | Win rate | Profit factor | Expectancy (R) | Avg win (R) | Avg loss (R) | Max consecutive losses | Max drawdown (summed %) | Net R |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Overall | `stage3.baseline@1.0.0` | 17,565 | 63 | 0.36% | 1.03 | 62 | 35.48% | 0.675 | −0.295 | 1.727 | −1.407 | 19 | 30.49 | −18.28 |
| Overall | `contextual.market_analysis@1.0.0` | 17,565 | 1,126 | 6.41% | 18.46 | 1,079 | 24.75% | 0.182 | −1.582 | 1.419 | −2.569 | 54 | 334.26 | −1,707.40 |
| Overall | `contextual.market_analysis@2.0.0` | 17,565 | 6 | 0.034% | 0.098 | 6 | 33.33% | 0.375 | −0.796 | 1.435 | −1.911 | 4 | 2.76 | −4.77 |
| In-sample | `stage3.baseline@1.0.0` | 12,297 | 50 | 0.41% | 0.82 | 49 | 44.90% | 0.979 | −0.016 | 1.727 | −1.437 | 9 | 10.77 | −0.80 |
| In-sample | `contextual.market_analysis@1.0.0` | 12,297 | 752 | 6.12% | 12.33 | 710 | 25.77% | 0.192 | −1.619 | 1.494 | −2.700 | 54 | 194.65 | −1,149.65 |
| In-sample | `contextual.market_analysis@2.0.0` | 12,297 | 2 | 0.016% | 0.033 | 2 | 50.00% | 0.484 | −0.410 | 0.771 | −1.591 | 1 | 0.86 | −0.82 |
| Out-of-sample | `stage3.baseline@1.0.0` | 5,268 | 13 | 0.25% | 0.21 | 12 | 0.00% | 0.000 | −1.269 | n/a | −1.269 | 12 | 19.14 | −15.23 |
| Out-of-sample | `contextual.market_analysis@1.0.0` | 5,268 | 374 | 7.10% | 6.13 | 363 | 23.14% | 0.163 | −1.491 | 1.256 | −2.318 | 39 | 134.41 | −541.18 |
| Out-of-sample | `contextual.market_analysis@2.0.0` | 5,268 | 4 | 0.076% | 0.066 | 4 | 25.00% | 0.347 | −0.989 | 2.100 | −2.018 | 3 | 1.90 | −3.95 |

Per symbol, precision v2 overall: BTC/USDT 1 signal, 1 closed trade, +0.771R;
ETH/USDT 1 signal, 1 closed trade, −1.591R; SOL/USDT 4 signals, 4 closed trades,
25.00% win rate, profit factor 0.347, expectancy −0.989R, net −3.95R.

Walk-forward folds (each fold is one third of the out-of-sample segment):

| Fold | Strategy | Actionable signals | Closed trades | Win rate | Profit factor | Expectancy (R) | Max drawdown (%) | Net R |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | `stage3.baseline@1.0.0` | 2 | 2 | 0.00% | 0.000 | −1.242 | 3.34 | −2.48 |
| 1 | `contextual.market_analysis@1.0.0` | 127 | 123 | 26.83% | 0.155 | −1.556 | 48.16 | −191.34 |
| 1 | `contextual.market_analysis@2.0.0` | 4 | 4 | 25.00% | 0.347 | −0.989 | 1.90 | −3.95 |
| 2 | `stage3.baseline@1.0.0` | 10 | 9 | 0.00% | 0.000 | −1.272 | 14.41 | −11.45 |
| 2 | `contextual.market_analysis@1.0.0` | 163 | 157 | 26.75% | 0.266 | −1.112 | 54.99 | −174.55 |
| 2 | `contextual.market_analysis@2.0.0` | 0 | 0 | n/a | n/a | n/a | 0.00 | 0.00 |
| 3 | `stage3.baseline@1.0.0` | 1 | 1 | 0.00% | 0.000 | −1.297 | 1.39 | −1.30 |
| 3 | `contextual.market_analysis@1.0.0` | 84 | 81 | 8.64% | 0.035 | −2.171 | 48.37 | −175.81 |
| 3 | `contextual.market_analysis@2.0.0` | 0 | 0 | n/a | n/a | n/a | 0.00 | 0.00 |

Precision v2 trades (6 total): BTC/USDT SHORT 2026-08-14 reached target 1
(+0.771R, in-sample); ETH/USDT SHORT 2026-09-01 stopped out (−1.591R, in-sample);
SOL/USDT LONG on 2026-09-17 (10:00 entry, stopped −2.007R), 2026-09-17 (10:00
entry, stopped −1.998R), 2026-09-18 (00:15 entry, stopped −2.049R) and
2026-09-18 (03:00 entry, reached target +2.100R). The four SOL trades are the
whole out-of-sample sample, all in walk-forward fold 1.

## 4. Signal-frequency diagnostics

A one-off gate diagnostic counted the first failing gate for BTC/USDT and
ETH/USDT over the same 5,056 eligible decision bars per symbol (candles are
split at each decision time and receipt time is set to candle close, matching
the backtest engine). Scripts: `research-artifacts/precision-strategy/diagnose_gates.py`
and `diagnose_variants.py`.

BTC/USDT first failing gate: multi_timeframe 4,374; confirmation_15m 459;
liquidity 145; volume 42; chase_risk 16; volatility 9; market_context 6;
risk_reward 4; signal 1.

ETH/USDT first failing gate: multi_timeframe 4,267; confirmation_15m 570;
liquidity 156; volume 39; chase_risk 11; volatility 7; market_context 3;
risk_reward 2; signal 1.

Sequential gate funnel for BTC/USDT (eligible bars that passed all earlier
gates): 4h/1h/15m alignment 682, fresh 15m BOS 223, liquidity not blocked 78,
volume/participation gates 65–102, regime and efficiency 110, and 1 final
signal. A variant that also accepts a 4h EMA trend direction when 4h structure
bias is still "range" raised pre-plan candidates from 5 to 8 on BTC/USDT. The
low frequency comes from the conjunction of many strict gates, not from one
threshold error. Relaxing enough gates to reach 3–4 signals/day would require
weakening several quality guards at once; that was not done here.

## 5. Performance by market regime (overall, regime measured at trade entry)

Regime is recomputed at each trade's entry bar from the cached 15m candles with
the same analysis functions used by the engine. Saved trade records do not hold
the original signal time, so this is the regime at entry, not at signal time.
For v2 the entry can occur later than the signal (a pending limit order), so
one SOL trade is labelled `distribution` at entry although the entry gate was
`trending_up` at signal time.

| Regime | Baseline trades / win% / PF / expect. (R) | Contextual v1 trades / win% / PF / expect. (R) | Precision v2 trades / win% / PF / expect. (R) |
| --- | --- | --- | --- |
| trending_up | 28 / 42.86% / 0.936 / −0.050 | 230 / 38.26% / 0.518 / −0.617 | 3 / 33.33% / 0.518 / −0.652 |
| trending_down | 1 / 0.00% / 0.000 / −1.266 | 97 / 22.68% / 0.153 / −1.558 | 2 / 50.00% / 0.484 / −0.410 |
| ranging | 28 / 32.14% / 0.589 / −0.390 | 534 / 20.97% / 0.121 / −1.859 | 0 / n/a / n/a / n/a |
| accumulation | 3 / 0.00% / 0.000 / −1.540 | 139 / 16.55% / 0.086 / −2.215 | 0 / n/a / n/a / n/a |
| distribution | 2 / 50.00% / 0.965 / −0.031 | 79 / 27.85% / 0.226 / −1.444 | 1 / 0.00% / 0.000 / −1.998 |

Every regime cell has too few v2 trades to estimate an edge. Contextual v1 lost
in every regime. The baseline was closest to break-even in trending_up and
distribution, and lost in every out-of-sample fold.

## 6. What this shows and does not show

What is observed:

- Precision v2 rejected almost all bars: 6 actionable signals and 6 closed
  trades in 17,565 decision bars (0.034%, about 0.1 signal per day across the
  three symbols). Its overall win rate (33.33%), profit factor (0.375),
  expectancy (−0.796R), average win (1.435R), average loss (−1.911R), maximum
  consecutive losses (4) and drawdown (2.76 summed %) are not statistically
  meaningful estimates.
- Out-of-sample, v2 produced 4 trades (all SOL, all in fold 1): 1 win and 3
  losses, 25.00% win rate, profit factor 0.347, expectancy −0.989R and net
  −3.95R after modelled costs. Walk-forward folds 2 and 3 had zero v2 trades.
- The preferred frequency of about 3–4 qualified signals per day across
  supported markets is not reached: v2 averaged about 0.1 signals/day across
  three crypto symbols. With 8 forex instruments also failing the reliable
  volume gate, the live rate would stay far below the preference.
- Contextual v1 traded much more often (6.41% of bars) and lost money in every
  segment and fold, with profit factor 0.182 overall and 0.163 out-of-sample.
  Its maximum losing streak was 54 trades.
- The Stage 3 baseline also lost on this window (profit factor 0.675 overall;
  0 wins from 12 closed out-of-sample trades).

What is not established:

- **The 80–90% win-rate target has no supporting evidence.** Precision v2's
  out-of-sample win rate was 25.00% on 4 trades (1 win), and its overall win
  rate was 33.33% on 6 trades. Nothing in this evaluation supports a claim near
  80–90%. The earlier two-symbol run had zero out-of-sample v2 trades.
- Whether precision v2 has any edge. No segment has a sample size that supports
  an estimate, and the observed out-of-sample trades lost after costs.
- Whether v2's near-zero signal frequency is acceptable in live trading.
- Behaviour on other symbols, markets, regimes, or longer histories.
- The effect of the volume gate on forex: v2 requires reliable volume, so
  instruments without exchange-reported volume return WAIT.

## 7. Limitations

- Three symbols and 61 days only; one market regime segment.
- Signal-level simulation with flat costs; no funding, borrow, or variable
  liquidity costs.
- Regime breakdown is measured at trade entry, not at signal time, because the
  saved artifact does not include the signal timestamp.
- Denominator for win rate excludes breakeven trades; profit factor is net
  reward/risk multiples.
- Win rate and expectancy are separated by the existing engine; metrics here
  are hypothetical and include the modelled costs.
- The precision thresholds were fixed before this run and were not tuned on it.
- Gate diagnostics ran on BTC/USDT and ETH/USDT only; SOL/USDT was not
  diagnosed gate by gate.
- Historical receipt times are assumed to be candle close times by the existing
  backtesting engine.
- The local repository has root-owned default SQLite files under
  `backend/data/`; tests that do not override `SIGNAL_DB_PATH` / `WHALE_DB_PATH`
  fail with a read-only database error. With temporary DB paths the full
  backend suite passes (508 passed, 3 skipped).
