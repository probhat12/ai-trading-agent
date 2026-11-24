from app.news.matching import match_title


def test_matches_canonical_registry_ids_from_names_and_tickers():
    assert [(x.instrument_id, x.matched_phrase) for x in match_title("Bitcoin and ETH exchange update")] == [
        ("coingecko:bitcoin", "Bitcoin"), ("coingecko:ethereum", "ETH")]
    sol = match_title("Solana validators report a network issue")
    assert sol[0].instrument_id == "coingecko:solana"
    assert match_title("BNB listing announcement")[0].instrument_id == "coingecko:binancecoin"


def test_ambiguous_sol_ticker_requires_crypto_context():
    assert match_title("SOL rises after afternoon trading") == ()
    match = match_title("SOL token outage reported by exchange")
    assert len(match) == 1
    assert match[0].instrument_id == "coingecko:solana"
    assert match[0].evidence == "ticker_with_crypto_context"


def test_ordinary_word_and_partial_symbol_false_positives_are_rejected():
    assert match_title("The solution solves a common software problem") == ()
    assert match_title("Ethics panel discusses a policy change") == ()
    assert match_title("Ether shortage affects industrial demand") == ()
    assert match_title("bnbx price rises") == ()
