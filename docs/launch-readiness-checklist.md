# BANKRUPT AI launch-readiness checklist

Status: implementation complete in the working tree. No commit, push, deploy or
production change has been made. Apply only after approval.

## Completed functionality

- Persistent duplicate active-signal guard per symbol and market, stored in
  SQLite and safe across restarts. Same-candle replays are idempotent.
- Perpetual assessments are blocked from publishing when another active
  unexpired signal exists for the same symbol and market.
- Live Signals and Historical Signals views separated in the Signals page and
  in `GET /signals?view=live|history`.
- Precision v2 (`contextual_market_analysis_v2`) is the scanner strategy and
  includes the risk-management plan.
- Precision perpetual-futures assessment strategy with liquidity-first
  structural stop-loss, TP1/TP2/TP3, and a minimum 2:1 net reward/risk gate at
  TP2 after estimated costs. WAIT when evidence is insufficient.
- Risk sizing from stop distance and account risk, independent of leverage;
  leverage, margin, fees, funding estimate, slippage and liquidation buffer are
  reported. Supported leverage labels: 5x, 10x, 20x.
- Qualified perpetual assessments can publish to signals through
  `POST /perpetuals/candidates/{contract_id}/publish`, gated by
  `PERP_SIGNAL_PUBLISHING_ENABLED=true`. Keep this flag `false` on staging. WAIT results and active duplicates
  return 409/422 and are not stored.
- Frontend risk calculator and perpetuals page included.

## Not changed (by safety rule)

- No production config, database data, admin branch, deployment, commit or push.
- No exchange credentials or automated trading.

## Environment variables to review on staging

- `SIGNAL_SCHEDULER_ENABLED`: keep `false` until one manual scan is verified;
  then set `true` after approval. Precision v2 runs when enabled.
- `PERP_SIGNAL_PUBLISHING_ENABLED=false` on staging and production.
- `PERP_MIN_NET_REWARD_RISK=2.0`, `PERP_ACCOUNT_EQUITY`, `PERP_RISK_PERCENT`.
- Twelve Data budget values already in the staging template
  (`TWELVEDATA_DAILY_BUDGET`, `TWELVEDATA_MINUTE_BUDGET`,
  `FOREX_REFRESH_SECONDS`, `FOREX_SYMBOL_INTERVAL_SECONDS`).
- Keep `AUTH_DEV_BYPASS` unset and `APP_ENV=staging` or `production`.

## Verification to run before launch (local)

```bash
cd backend && .venv/bin/python -m pytest -q
cd frontend && npm run typecheck && npm run test && npm run build
```

## Deployment order (after approval)

1. Review the working tree diff and apply the staging environment template
   changes to the server env file.
2. Restart the staging backend unit.
3. Sign in and run one manual scan with the scheduler off. Confirm signals are
   created only for qualified setups and diagnostics show WAIT reasons.
4. Confirm a second scan on the same candle does not create a duplicate.
5. Test `GET /signals?view=live` and `view=history` in the UI.
6. Publish one qualified perpetual candidate and confirm a duplicate publish is
   rejected with 409.
7. Enable `SIGNAL_SCHEDULER_ENABLED=true` only after steps 3-6 pass.
8. Keep production unchanged until a separate production approval.

## Known limitations (do not block launch)

- Funding and slippage are estimates. Actual fills and funding can differ.
- Historical liquidity levels do not prove open positions remain there.
- Perpetual signals use `market_type=crypto` and share one active-signal guard
  per symbol with spot signals; the quote shown on detail is the spot provider
  quote, not the perpetual mark price.
- Precision v2 and perpetual strategies do not guarantee 2-4 trades daily or
  50-100% margin ROI. Zero trades is the correct outcome when no setup passes.
- No automated order execution or exchange account access exists.
