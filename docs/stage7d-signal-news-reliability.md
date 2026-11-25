# Stage 7D — Signal and News Reliability

Stage 7D reuses the existing rule-based signal pipeline, Binance Spot completed candles, Twelve Data forex candles, and the free GDELT DOC 2.0 news collector. It adds a read-only news event browser, makes news provider freshness explicit, and can append bounded fresh news and tracked-account context to crypto signal explanations.

## Signal inputs and context

Signal decisions still come only from validated completed market candles and the existing technical rules. Context is appended to the stored reason list and never changes the direction, risk plan, or creates a calibrated confidence or win-rate claim. News context requires an explicit title-based asset match and a fresh source timestamp within the last six hours. Its risk category is a deterministic title rule, not sentiment or factual verification. The context preserves headline, publisher, timestamp, and timestamp provenance.

Whale context is limited to configured active tracked accounts and recently observed alert events / verified positions. Counterpart account-side records sharing an execution reference are collapsed for explanation. Trade side is explicitly labeled as an executed trade and never treated as an open position. Unreferenced trade records and uncertain quality are excluded. Exchange-wide coverage is not implied. Provider/storage failures are isolated from signal generation.

## News browser and freshness

The authenticated `/news` page reads `/news/events` and `/news/status`. It shows original publisher links, provider attribution, publication time when provided, GDELT observation time, title-rule rationale, evidence status, and instrument-match evidence. If a publisher timestamp is absent, the UI reports that fact and shows the GDELT observation time separately. A stale status means no successful collection has occurred within `NEWS_STALE_AFTER_HOURS` (or none has succeeded); it is separate from provider availability. Cached events remain queryable and carry their own freshness status.

GDELT is a free headline discovery feed, not a guaranteed complete or real-time newswire. The title rules do not measure sentiment, verify factual claims, or forecast instrument direction. Headlines without confident supported instrument matches remain unmatched. Analysts should follow the preserved publisher link.

## Operations and limits

The news collector remains independently scheduled, opt-in, bounded, and read-only. Existing per-provider retry/backoff, request spacing, lease fencing, URL validation, deduplication, and retained-cache behavior remain in force. The signal scheduler isolates context lookup failures from market analysis. No new paid source, API key, trading credential, or exchange write operation is introduced.

Confidence is not a probability: no calibrated confidence score or win-rate is exposed. Binance and Twelve Data availability, account-tracking coverage, and GDELT publication timing remain external limitations.
