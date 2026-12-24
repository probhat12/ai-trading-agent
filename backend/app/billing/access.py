"""Pure helpers for deciding which API paths need an active premium entitlement.

This module must not import the auth or API modules: the authentication
middleware imports it, and importing anything that imports the middleware back
would make a cycle.
"""

PREMIUM_PATHS = frozenset({
    "/signals",
    "/signals/latest",
    "/signals/diagnostics",
    "/scanner",
    "/predictions",
    "/news/events",
    "/news/status",
    "/whales/events",
    "/whales/positions",
    "/whales/wallets",
    "/whales/summaries",
    "/whales/health",
    "/whales/storage",
    "/perpetuals/exchanges",
    "/perpetuals/movers",
    "/perpetuals/compare",
    "/notifications/settings",
    "/notifications/outbox",
})
PREMIUM_PREFIXES = (
    "/signals/",
    "/predictions/",
    "/perpetuals/",
    "/notifications/",
)
# Billing and account pages stay reachable without a subscription so a free
# user can see the trial state, pay, and request a payout.
PREMIUM_README = (
    "Premium features need an active 30-day trial or a $10/month subscription."
)


def is_premium_path(path: str) -> bool:
    return path in PREMIUM_PATHS or path.startswith(PREMIUM_PREFIXES)
