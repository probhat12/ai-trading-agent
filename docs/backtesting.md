# Stage 5 historical backtesting

## Run a backtest

Run from `backend/` with the existing dependencies:

```sh
python -m app.backtesting.cli \
  --market crypto \
  --symbol BTC/USDT \
  --start 2025-01-01T00:00:00Z \
  --end 2025-02-01T00:00:00Z \
  --output reports/btc-2025-01.json
```

`--end` is exclusive. `--start` and `--end` must include a UTC offset. The CLI fetches strategy warmup history before `--start`, writes a machine-readable report and a sibling `.candles.json` snapshot, and prints a short summary. Crypto uses Binance public Spot data without credentials. Forex uses `TWELVEDATA_API_KEY`; the account must be entitled to the requested forex candle intervals. Use `--use-5m` to enable the existing optional Stage 3 refinement. Costs can be set independently with `--crypto-fee-bps`, `--crypto-spread-bps`, `--crypto-slippage-bps`, and their forex equivalents.

The JSON report contains the exact StrategyConfig and cost values, input SHA-256, snapshot filename, instrument/provider by timeframe, requested range, available first/last candle timestamps and download times, decisions/reasons/indicator readings/plans, simulated trades, signal-level outcomes, data gaps, insufficient-history periods, metrics, in-sample/out-of-sample sections, and expanding-history walk-forward folds. Save the report together with its `.candles.json` snapshot to reproduce the exact input. `BacktestDataset.digest()` hashes normalized source candles and their provider/timestamps. A `.metadata.json` diagnostic file and candle snapshot are written before evaluation begins; if evaluation is interrupted, the metadata remains marked `evaluation_pending`. The CLI reports phase, decision-candle progress, and walk-forward fold number to stderr. Exact decision results are reused across report partitions, and identical validated indicator windows are memoized with a bounded cache; no strategy rules or indicator formulas are changed.

## Historical source limits

- **Binance crypto:** the existing public Spot data host is used with `/api/v3/klines` and `startTime`/`endTime` paging, up to 1,000 rows per request. Pages are fetched sequentially. Binance's request weights and IP rate limits apply; 429/418 responses are handled by the shared bounded retry client. This is one exchange's Spot series, not a consolidated or executable price for other venues. A symbol's available history begins with its listing. Missing intervals are preserved and block strategy decisions or make active backtest trades unresolved; no candles are filled.
- **Twelve Data forex:** the range adapter uses the documented `start_date` and `end_date` selector, omitting `outputsize` so it does not truncate the requested date range. Twelve Data support currently documents up to 5,000 records per call and intraday data from 2020; exact pair, account, interval, and historical depth availability must be confirmed by the real response. Basic is currently documented as 8 API credits/minute and 800/day. The CLI requests 1h and 15m, plus 5m when selected, per symbol. A long response can be limited to 5,000 records; inspect `available_data` and the snapshot before interpreting results. No higher plan is required or configured.
- Forex OHLC is provider-aggregated rather than a particular broker's executable bid/ask. The dataset does not include historical spread/receipt publication times. The simulator assumes each completed bar becomes available at its actual close. It labels costs separately as explicit assumptions; it does not claim these are Twelve Data's historical spreads.
- Weekend FX gaps spanning the strategy's bounded closure window are reported as expected market closures. Other gaps are reported as unavailable data. There is no authoritative holiday calendar here, so a holiday closure and a provider outage may both appear as unavailable unless the provider supplies additional metadata. No unavailable series is converted into synthetic prices.

Provider documentation: [Binance Spot REST market data](https://developers.binance.com/en/docs/products/spot/rest-api), [Binance REST timing, paging and IP rate limits](https://developers.binance.com/en/docs/products/spot/rest-api), [Twelve Data historical date ranges](https://support.twelvedata.com/en/articles/5214728-getting-historical-data), [Twelve Data data depth and record limit](https://support.twelvedata.com/en/articles/5549842-twelve-data-quality-standards), [Twelve Data current Basic quotas](https://twelvedata.com/pricing).

## Method and execution assumptions

The backtester calls the existing `analyze_market()` and indicator implementation without altering formulas or strategy rules. It advances on each actual completed 15m close. For every decision, only 1h/15m/optional 5m bars whose `close_time` is at or before that decision are passed to the engine; the strategy's input copy marks receipt at candle close because providers do not give historical publication timestamps. Candle open/close times, prices and source are retained unchanged in the data snapshot and report. Warmup uses history before each requested evaluation window; it does not generate pre-window signals. Stage 3's 200-bar requirement, timestamp alignment, freshness/cadence rules, provider consistency and optional 5m requirement remain in force.

Signals are generated on each eligible 15m decision and may overlap; there is no new cooldown, position sizing, leverage, portfolio netting or automated trading. A simulated entry is a limit at the adverse edge of the strategy's entry zone and is filled only if a later candle reaches it. A favorable opening gap uses the available open. A target touched in the same candle as a still-pending entry is not credited. After entry, stop and target gaps use the candle open if that is worse than the level. When a completed candle touches both stop and target 1, the stop wins, matching Stage 4's conservative lifecycle rule. A trade that crosses a missing-data gap is marked unresolved and excluded from wins/losses rather than assumed to survive.

Default costs are illustrative, configurable basis points: crypto 10 bps fee per side, 2 bps full round-trip spread and 5 bps slippage per side; forex 0 fee, 1 bp full spread and 0.5 bps slippage per side. They are not current exchange account fees, quoted instrument spreads or calibration to a particular broker. Change them to match a documented account/instrument assumption. Financing/swap, borrow, tax, market impact beyond configured slippage, latency and cross-currency conversion are not modeled. Quote-currency PnL is per one base unit; the report therefore also gives normalized R metrics. Net percentage is a sum of per-trade returns without compounding, and drawdown is measured in percentage points on that un-compounded curve. It is a hypothetical comparison, not a funded portfolio return.

The report uses the first configured portion for in-sample description and the remainder for out-of-sample results. Walk-forward folds divide that out-of-sample range while reusing only preceding price history for warmup. No thresholds are automatically fitted or selected against the full history. Small samples, unfilled entries, open trades, unresolved gaps and insufficient periods remain visible. Results are hypothetical and do not establish profitability or future performance.

Offline tests use synthetic candles. Provider integration tests are optional; running the CLI makes public/provider requests and consumes applicable quotas.
