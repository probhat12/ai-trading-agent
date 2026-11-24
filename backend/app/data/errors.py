"""Provider errors used by market-data adapters."""


class MarketDataError(Exception):
    """Base class for an expected market-data failure."""


class ProviderError(MarketDataError):
    """Provider returned an invalid or unsuccessful response."""


class RateLimitError(MarketDataError):
    """Provider rate limit remained active after the retry budget."""

    def __init__(self, message: str, *, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class StaleDataError(MarketDataError):
    """Latest returned data is older than the configured freshness bound."""
