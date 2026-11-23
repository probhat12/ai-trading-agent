"""Provider errors used by market-data adapters."""


class MarketDataError(Exception):
    """Base class for an expected market-data failure."""


class ProviderError(MarketDataError):
    """Provider returned an invalid or unsuccessful response."""


class RateLimitError(MarketDataError):
    """Provider rate limit remained active after the retry budget."""


class StaleDataError(MarketDataError):
    """Latest returned data is older than the configured freshness bound."""
