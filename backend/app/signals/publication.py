"""Publication-time entry validation against the latest provider quote.

A rules-based setup is only published as an actionable signal when the live
price still supports the recorded plan. This module answers one question for
the scheduler: given the plan an analysis produced and the quote fetched *now*,
may this signal be offered as actionable?

Freshness is enforced here even though :class:`~app.data.quotes.QuoteService`
already marks cached values as ``live`` only inside its short window, because a
quote that arrived just before publication can still be older than the bar the
plan was built from. An unavailable or stale quote is never treated as proof
that a setup is executable.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.models.market import MarketType
from app.models.quote import Quote, QuoteStatus

UTC = timezone.utc

# Binance tickers are near real time. Twelve Data free-plan FX quotes can trail
# by a couple of minutes, so their window is wider rather than silently stale.
MAX_PUBLICATION_QUOTE_AGE: dict[MarketType, timedelta] = {
    MarketType.CRYPTO: timedelta(seconds=90),
    MarketType.FOREX: timedelta(minutes=3),
}

# Provider clocks can legitimately run a few seconds ahead of the local clock.
# Beyond that the timestamp cannot be trusted as evidence of freshness, so a
# future-dated quote must never authorise publication.
MAX_QUOTE_CLOCK_SKEW = timedelta(seconds=5)

ENTRY_STATUSES = (
    "within_zone",      # price inside the published entry band
    "above_zone",       # LONG price above the band (or SHORT below it)
    "below_zone",       # LONG price below the band (or SHORT above it)
    "quote_unavailable",
    "quote_stale",
    "entry_invalidated",
)


@dataclass(frozen=True)
class PublicationCheck:
    """Outcome of the live-quote gate applied before a signal is stored."""

    actionable: bool
    entry_status: str
    reason: str | None = None
    provider: str | None = None
    quote_price: float | None = None
    quote_timestamp: datetime | None = None
    quote_received_at: datetime | None = None
    quote_age_seconds: float | None = None


def quote_age(quote: Quote, now: datetime) -> float | None:
    """Age of the quote, using the older of provider and receipt timestamps."""
    ages = []
    for value in (quote.timestamp, quote.received_at):
        if value is None:
            continue
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        ages.append((now - value.astimezone(UTC)).total_seconds())
    if not ages:
        return None
    # A future timestamp yields a negative age. Report it as 0 here and let
    # ``assess_publication`` reject it via ``quote_future_skew``; clamping alone
    # would make a future-dated quote look perfectly fresh.
    return max(0.0, max(ages))


def quote_future_skew(quote: Quote, now: datetime) -> float | None:
    """Seconds by which the newest quote timestamp runs ahead of local time.

    Returns ``None`` when the quote carries no timestamp at all. Either the
    provider timestamp or the local receipt time running ahead is suspicious:
    a future value cannot prove that the price is current.
    """
    current = now.astimezone(UTC)
    skews = []
    for value in (quote.timestamp, quote.received_at):
        if value is None:
            continue
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        skews.append((value.astimezone(UTC) - current).total_seconds())
    if not skews:
        return None
    return max(skews)


def _unavailable(quote: Quote | None, status: str, reason: str) -> PublicationCheck:
    return PublicationCheck(
        actionable=False,
        entry_status=status,
        reason=reason,
        provider=getattr(quote, "source", None),
        quote_price=getattr(quote, "price", None),
        quote_timestamp=getattr(quote, "timestamp", None),
        quote_received_at=getattr(quote, "received_at", None),
        quote_age_seconds=None,
    )


def assess_publication(
    *,
    direction: str,
    entry_low: float,
    entry_high: float,
    stop_loss: float,
    target1: float,
    quote: Quote | None,
    now: datetime,
    market_type: MarketType = MarketType.CRYPTO,
    max_age: timedelta | None = None,
) -> PublicationCheck:
    """Return whether the plan is still executable at the latest quote."""
    if quote is None:
        return _unavailable(None, "quote_unavailable",
                            "No live quote was available, so the setup was not published as actionable.")
    current = now.astimezone(UTC)
    age = quote_age(quote, current)
    limit = max_age or MAX_PUBLICATION_QUOTE_AGE[market_type]
    if quote.status is QuoteStatus.UNAVAILABLE or quote.price is None:
        return PublicationCheck(
            actionable=False,
            entry_status="quote_unavailable",
            reason=quote.reason or "The provider returned no usable price, so the setup was not published as actionable.",
            provider=quote.source,
            quote_price=quote.price,
            quote_timestamp=quote.timestamp,
            quote_received_at=quote.received_at,
            quote_age_seconds=age,
        )
    if quote.status is not QuoteStatus.LIVE or quote.is_stale:
        return PublicationCheck(
            actionable=False,
            entry_status="quote_stale",
            reason=(quote.reason or "The latest quote is stale and does not confirm this setup."),
            provider=quote.source,
            quote_price=quote.price,
            quote_timestamp=quote.timestamp,
            quote_received_at=quote.received_at,
            quote_age_seconds=age,
        )
    if not math.isfinite(float(quote.price)):
        return PublicationCheck(
            actionable=False, entry_status="quote_unavailable",
            reason=quote.reason or "The provider returned a non-finite price.",
            provider=quote.source, quote_price=quote.price, quote_timestamp=quote.timestamp,
            quote_received_at=quote.received_at, quote_age_seconds=age,
        )
    if age is None:
        return PublicationCheck(
            actionable=False,
            entry_status="quote_stale",
            reason="The quote carries no timestamp, so its freshness cannot be verified.",
            provider=quote.source,
            quote_price=quote.price,
            quote_timestamp=quote.timestamp,
            quote_received_at=quote.received_at,
            quote_age_seconds=None,
        )
    skew = quote_future_skew(quote, current)
    if skew is not None and skew > MAX_QUOTE_CLOCK_SKEW.total_seconds():
        return PublicationCheck(
            actionable=False,
            entry_status="quote_stale",
            reason=(f"The quote timestamp is {int(skew)}s in the future, so its "
                    "freshness cannot be verified; the setup was not published as actionable."),
            provider=quote.source,
            quote_price=quote.price,
            quote_timestamp=quote.timestamp,
            quote_received_at=quote.received_at,
            quote_age_seconds=age,
        )
    if age > limit.total_seconds():
        return PublicationCheck(
            actionable=False,
            entry_status="quote_stale",
            reason=f"The latest quote is {int(age)}s old (limit {int(limit.total_seconds())}s); the setup was not published as actionable.",
            provider=quote.source,
            quote_price=quote.price,
            quote_timestamp=quote.timestamp,
            quote_received_at=quote.received_at,
            quote_age_seconds=age,
        )

    price = float(quote.price)
    long_side = direction.upper() == "LONG"
    # The setup is already gone if price is beyond the stop or has travelled past
    # the first target. Both cases would misrepresent a fresh entry opportunity.
    if (long_side and price <= stop_loss) or (not long_side and price >= stop_loss):
        return PublicationCheck(
            actionable=False, entry_status="entry_invalidated",
            reason=f"The live price {price:g} is already at or beyond the stop {stop_loss:g}.",
            provider=quote.source, quote_price=price, quote_timestamp=quote.timestamp,
            quote_received_at=quote.received_at, quote_age_seconds=age,
        )
    if (long_side and price >= target1) or (not long_side and price <= target1):
        return PublicationCheck(
            actionable=False, entry_status="entry_invalidated",
            reason=f"The live price {price:g} has already reached the first target {target1:g}.",
            provider=quote.source, quote_price=price, quote_timestamp=quote.timestamp,
            quote_received_at=quote.received_at, quote_age_seconds=age,
        )

    if entry_low <= price <= entry_high:
        entry_status = "within_zone"
    elif (long_side and price > entry_high) or (not long_side and price < entry_low):
        entry_status = "above_zone"
    else:
        entry_status = "below_zone"
    return PublicationCheck(
        actionable=True, entry_status=entry_status, reason=None,
        provider=quote.source, quote_price=price, quote_timestamp=quote.timestamp,
        quote_received_at=quote.received_at, quote_age_seconds=age,
    )


__all__ = ["MAX_PUBLICATION_QUOTE_AGE", "MAX_QUOTE_CLOCK_SKEW", "PublicationCheck",
           "assess_publication", "quote_age", "quote_future_skew"]
