from app.news.classifier import classify_title
from app.news.models import Importance, MarketRisk, NewsCategory


def test_high_risk_category_precedence_and_explainable_rationale():
    assessment = classify_title("Bitcoin stablecoin exchange hack confirmed")
    assert assessment.category == NewsCategory.SECURITY_INCIDENT
    assert assessment.market_risk == MarketRisk.HIGH
    assert assessment.importance == Importance.MAJOR
    assert "security_incident" in assessment.rationale
    assert "not event verification" in assessment.rationale


def test_negated_high_risk_phrase_is_not_elevated():
    assessment = classify_title("No Bitcoin exchange hack occurred")
    assert assessment.category == NewsCategory.UNCLASSIFIED
    assert assessment.market_risk == MarketRisk.UNKNOWN
    assert assessment.importance == Importance.ROUTINE
    assert "negated" in assessment.rationale
    after_negation=classify_title("Bitcoin exchange hack denied by operator")
    assert after_negation.category == NewsCategory.UNCLASSIFIED
    assert after_negation.market_risk == MarketRisk.UNKNOWN


def test_rumored_or_alleged_incident_is_elevated_not_high():
    assessment = classify_title("Rumored Solana exploit may have affected validators")
    assert assessment.category == NewsCategory.SECURITY_INCIDENT
    assert assessment.market_risk == MarketRisk.ELEVATED
    assert assessment.importance == Importance.NOTABLE


def test_regulatory_and_listing_rules_have_lower_risk_ceiling():
    regulator = classify_title("Regulatory approval for Ethereum ETF announced")
    listing = classify_title("BNB listing announced on a new exchange")
    assert regulator.category == NewsCategory.REGULATORY_LEGAL
    assert regulator.market_risk == MarketRisk.ELEVATED
    assert listing.category == NewsCategory.LISTING_DELISTING
    assert listing.market_risk == MarketRisk.LOW


def test_unclassified_headline_does_not_get_inflated_severity():
    assessment = classify_title("Bitcoin trades quietly in afternoon session")
    assert assessment.category == NewsCategory.UNCLASSIFIED
    assert assessment.market_risk == MarketRisk.UNKNOWN
    assert assessment.importance == Importance.ROUTINE
