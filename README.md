# AI Trading Signal Agent

A market analysis and notification application for cryptocurrency and forex. It produces informational LONG, SHORT, or WAIT signals from completed market candles. It does not place trades, connect to exchange accounts, or access user funds.

## Project status

Stage 1 — repository foundation. No market data integration, signal generation, or Android application is implemented yet. Live data, signal quality, and performance are not claimed.

## Planned components

- `backend/`: FastAPI service, market data adapters, deterministic indicators and strategy, signal history, and optional explanations.
- `android/`: Flutter Material 3 application (Flutter SDK required to build).
- `backtesting/`: historical evaluation with no look-ahead bias.
- `deployment/`: container and service configuration.
- `.github/workflows/`: automated backend checks and Android builds.

## Safety and data principles

- Analysis and notifications only; no order execution or exchange trading credentials.
- Confirmed signals use completed candles. Missing or stale data must result in WAIT/unavailable states.
- Performance is hypothetical until supported by documented, independently reviewed testing.
- Secrets belong in environment variables or a secrets manager, never in source control or the APK.

## Development

Backend targets Python 3.11+. The initial Termux environment has Python 3.14.10 and Git 2.56.1; Flutter is not currently installed. Setup and run instructions will be added with the relevant implementation stages.

## Planned stages

1. Repository foundation.
2. Crypto and forex data adapters and parsing tests.
3. Indicators, multi-timeframe strategy, and signal calculation tests.
4. Signal persistence, Telegram notifications, and API.
5. Flutter dashboard and backend integration.
6. CI workflows and APK build.
7. Independent backend deployment and forward testing.
