"""Explainable title-only market-risk taxonomy; it does not predict direction."""
from __future__ import annotations

import re

from .models import Importance, MarketRisk, NewsAssessment, NewsCategory

# Ordered high-specificity rules take precedence over broader categories.
_RULES = (
    (NewsCategory.SECURITY_INCIDENT, ("exploit", "hacked", "hack", "breach", "drained", "stolen funds")),
    (NewsCategory.STABLECOIN_RISK, ("depeg", "loses peg", "redemptions halted", "redemption halt", "stablecoin collapse")),
    (NewsCategory.INSOLVENCY_LIQUIDITY, ("bankrupt", "bankruptcy", "insolvent", "insolvency", "withdrawals frozen", "liquidity crisis")),
    (NewsCategory.EXCHANGE_DISRUPTION, ("exchange outage", "trading halted", "withdrawals suspended", "exchange suspends withdrawals", "exchange hack")),
    (NewsCategory.NETWORK_OUTAGE, ("network outage", "chain halted", "block production halted", "blockchain outage", "consensus failure")),
    (NewsCategory.REGULATORY_LEGAL, ("sec sues", "regulator sues", "lawsuit", "court ruling", "regulatory ban", "charged by regulators", "regulatory approval")),
    (NewsCategory.TOKEN_SUPPLY_GOVERNANCE, ("token unlock", "token burn", "supply increase", "governance vote", "hard fork")),
    (NewsCategory.LISTING_DELISTING, ("listed on", "listing", "delisted", "delisting")),
    (NewsCategory.BROAD_MARKET, ("crypto market", "bitcoin market", "crypto selloff", "crypto rally", "market-wide")),
)
_NEGATIONS = ("no", "not", "denies", "denied", "false", "debunked", "unfounded", "did not", "never")
_HIGH_RISK = {NewsCategory.SECURITY_INCIDENT, NewsCategory.STABLECOIN_RISK,
              NewsCategory.INSOLVENCY_LIQUIDITY, NewsCategory.EXCHANGE_DISRUPTION,
              NewsCategory.NETWORK_OUTAGE}


def _negated_around(text: str, match: re.Match[str]) -> bool:
    before=re.findall(r"[a-z]+",text[:match.start()].casefold())[-5:]
    after=re.findall(r"[a-z]+",text[match.end():].casefold())[:4]
    nearby=set(before+after)
    return bool(nearby & set(_NEGATIONS))


def classify_title(title: str) -> NewsAssessment:
    normalized = " ".join(title.split())
    for category, phrases in _RULES:
        for phrase in phrases:
            match = re.search(rf"(?<![\w]){re.escape(phrase)}(?![\w])", normalized, re.I)
            if not match:
                continue
            if _negated_around(normalized, match):
                return NewsAssessment(category=NewsCategory.UNCLASSIFIED,
                    importance=Importance.ROUTINE, market_risk=MarketRisk.UNKNOWN,
                    rationale=f"Risk phrase '{match.group(0)}' is explicitly negated in the title; no risk warning assigned.",
                    rule_confidence=0.35)
            if category in _HIGH_RISK:
                is_confirmed = not re.search(r"\b(rumou?r(?:ed)?|unconfirmed|alleged|possible|may have)\b", normalized, re.I)
                risk = MarketRisk.HIGH if is_confirmed else MarketRisk.ELEVATED
                importance = Importance.MAJOR if is_confirmed else Importance.NOTABLE
                confidence = 0.82 if is_confirmed else 0.58
            elif category == NewsCategory.REGULATORY_LEGAL:
                risk, importance, confidence = MarketRisk.ELEVATED, Importance.NOTABLE, 0.7
            elif category in {NewsCategory.TOKEN_SUPPLY_GOVERNANCE, NewsCategory.LISTING_DELISTING}:
                risk, importance, confidence = MarketRisk.LOW, Importance.NOTABLE, 0.68
            else:
                risk, importance, confidence = MarketRisk.LOW, Importance.NOTABLE, 0.6
            return NewsAssessment(category=category, importance=importance, market_risk=risk,
                rationale=f"Title matched the '{phrase}' rule for {category.value}; this is a risk flag, not event verification or price-direction analysis.",
                rule_confidence=confidence)
    return NewsAssessment(category=NewsCategory.UNCLASSIFIED, importance=Importance.ROUTINE,
        market_risk=MarketRisk.UNKNOWN, rationale="No defined event phrase matched the title.", rule_confidence=0.2)
