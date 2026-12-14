# BANKRUPT AI — production readiness status

Last reviewed: 2026-12-07. This matrix records what is implemented and tested in
the repository. It is not a claim that a production deployment exists: no AWS
resources were created and no deployment was performed.

| # | Capability | Status | Evidence / notes |
|---|---|---|---|
| 1 | Market prediction engine | COMPLETE | `backend/app/predictions/`; 13 dedicated tests; predictions stored idempotently per completed 15m candle in a sidecar DB |
| 2 | BTC/ETH 15m/1H/4H predictions | COMPLETE | `GET /predictions`, featured cards on `/predictions` |
| 3 | Top-100 crypto coverage | COMPLETE | CoinGecko ranking mapped to Binance Spot pairs; unsupported pairs are reported, never assumed |
| 4 | Actionable LONG/SHORT signals | COMPLETE | Strategy engine + lifecycle tests; currently produces WAIT in live conditions by design |
| 5 | Signal lifecycle management | COMPLETE | Append-only events, expiry, invalidation, target/stop evaluation, no update/delete of immutable fields |
| 6 | Binance market data | COMPLETE | Spot candles/24h stats, freshness and gap validation; single-source labeling |
| 7 | Twelve Data forex/metals | COMPLETE | Metered adapter, quota budget, market-hours handling, per-symbol degradation |
| 8 | CoinGecko market universe | COMPLETE | Cached ranking, pair resolution, explicit availability reasons |
| 9 | News integration | COMPLETE | GDELT DOC 2.0 collector, persistence, freshness, attribution, rule-based risk |
| 10 | Hyperliquid and Lighter whale tracking | COMPLETE | Public wallet-scoped REST + Hyperliquid trade stream; bounded retention; no order access |
| 11 | Authentication and user management | COMPLETE | bcrypt, opaque hashed sessions, CSRF, login throttling, roles, revocation, audit log, `/admin` UI |
| 12 | Frontend dashboard and analytics | COMPLETE | Dashboard, charts, predictions, signals, news, whales, analytics; loading/empty/error states |
| 13 | PWA installation | COMPLETE (basic) | Web manifest, maskable icons, theme color, iOS meta. No offline cache/service worker is provided |
| 14 | Database persistence | COMPLETE | Separate SQLite stores for auth, signals, predictions, whales, snapshots, budget; WAL |
| 15 | Scheduler and background jobs | COMPLETE | Single-owner lease, overlap skip, restart loop, monitoring in `/health`; independent news/whale loops |
| 16 | API rate limiting | COMPLETE | Per-client sliding window; production requires a positive limit |
| 17 | Audit logging | COMPLETE | Authentication and account events; admin-only read API and UI |
| 18 | Backups / restore / integrity | COMPLETE (tooling) | `db_admin.py`, daily systemd timer, verified manifests, guarded restore. Off-instance copy is an operator step |
| 19 | Deployment configuration | COMPLETE (prepared) | systemd unit, nginx TLS proxy, env template, logrotate, smoke/health scripts, runbook. Not deployed |
| 20 | Admin dashboard (accounts) | COMPLETE | `/admin`: create accounts, role changes, enable/disable, audit view |
| 21 | Subscriptions / billing | NOT IMPLEMENTED | No plans, entitlements, invoices, or payment provider. Must be designed and built before charging users |
| 22 | Referral tracking / commissions | NOT IMPLEMENTED | No referral codes, attribution, or commission ledger |
| 23 | Advertisement management | NOT IMPLEMENTED | No ad slots, creatives, or placement configuration |
| 24 | Feature flags | NOT IMPLEMENTED | Behaviour is controlled by environment variables; no runtime flag service |

## Deliberate exclusions

- No automated trading, exchange order execution, or custody.
- No fabricated market data, predictions, users, subscriptions, or referral
  transactions.
- `backtest-artifacts/` remains untracked and untouched.
- The prediction backtest shows no demonstrated edge (out-of-sample accuracy at
  or below the majority-class baseline), so confidence remains calibrated or is
  explicitly labelled uncalibrated.

## Known operational limits

- One backend worker is required; in-process rate limiting and the scheduler
  lease model do not support horizontal API scaling as-is. A shared store
  (Redis) is the recommended multi-worker fix; see
  docs/stage7g-deployment-rehearsal.md.
- The frontend bundle is split (chart route lazy-loaded, vendor chunks) so the
  initial JavaScript is ~428 kB instead of one 624 kB chunk.
- SQLite is suitable for this single-instance workload, not for multi-region
  writes. Move to a server database before multi-instance deployment.
- Whale coverage is wallet-scoped and exchange-public; it is not market-wide.
- No browser-based visual QA is possible in this environment; responsive CSS
  and component tests exist, but mobile rendering was not visually verified.
