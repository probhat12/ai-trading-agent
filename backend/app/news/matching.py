"""Title-only asset matcher using CoinGecko IDs from the existing registry scheme."""
from __future__ import annotations

import re

from .models import AssetMatch

# These IDs use the existing InstrumentRegistry's provider-qualified ID format.
# No ticker-derived or ad-hoc instrument IDs are created by the matcher.
ASSET_ALIASES = (
    ("coingecko:bitcoin", "BTC", ("bitcoin",), ("BTC",)),
    ("coingecko:ethereum", "ETH", ("ethereum",), ("ETH",)),
    ("coingecko:solana", "SOL", ("solana",), ("SOL",)),
    ("coingecko:binancecoin", "BNB", ("binance coin", "bnb"), ("BNB",)),
)
_TOKEN_CONTEXT = re.compile(r"\b(crypto|cryptocurrency|token|blockchain|coin|exchange|wallet|defi|web3)\b", re.I)


def match_title(title: str) -> tuple[AssetMatch, ...]:
    """Match explicit names and safe ticker forms; uncertain short symbols stay unmatched."""
    matches: list[AssetMatch] = []
    has_context = bool(_TOKEN_CONTEXT.search(title))
    for instrument_id, symbol, names, tickers in ASSET_ALIASES:
        found = None
        for alias in names:
            match = re.search(rf"(?<![\w]){re.escape(alias)}(?![\w])", title, re.I)
            if match:
                found = (match.group(0), "exact_asset_name", 0.98)
                break
        if found is None:
            for ticker in tickers:
                # Tickers are matched uppercase only. SOL additionally needs nearby
                # crypto context because it is also a common word/name.
                match = re.search(rf"(?<![A-Za-z0-9]){ticker}(?![A-Za-z0-9])", title)
                if match and (ticker != "SOL" or has_context):
                    found = (match.group(0), "exact_ticker" if ticker != "SOL" else "ticker_with_crypto_context",
                             0.94 if ticker != "SOL" else 0.85)
                    break
        if found:
            phrase, evidence, confidence = found
            matches.append(AssetMatch(instrument_id=instrument_id, symbol=symbol,
                matched_phrase=phrase, evidence=evidence, rule_confidence=confidence))
    return tuple(matches)
