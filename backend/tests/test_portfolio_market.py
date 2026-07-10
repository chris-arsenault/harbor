from datetime import UTC, datetime

import pytest

from harbor_bot.portfolio.market import build_market_quotes, currency_to_home_rates


def test_currency_conversion_uses_connected_contemporaneous_pair_graph() -> None:
    rates = currency_to_home_rates(
        {
            "EUR_GBP": 0.80,
            "GBP_USD": 1.25,
            "USD_JPY": 150.0,
        },
        home_currency="USD",
    )

    assert rates == pytest.approx(
        {
            "USD": 1.0,
            "GBP": 1.25,
            "EUR": 1.0,
            "JPY": 1 / 150.0,
        }
    )


def test_market_quotes_attach_quote_currency_home_rates() -> None:
    quotes = build_market_quotes(
        as_of=datetime(2026, 1, 2, 22, 0, 1, tzinfo=UTC),
        bids={"EUR_GBP": 0.7999, "GBP_USD": 1.2499, "USD_JPY": 149.99},
        asks={"EUR_GBP": 0.8001, "GBP_USD": 1.2501, "USD_JPY": 150.01},
        home_currency="USD",
    )

    by_instrument = {quote.instrument: quote for quote in quotes}
    assert by_instrument["EUR_GBP"].quote_to_home == pytest.approx(1.25)
    assert by_instrument["EUR_GBP"].quote_to_home_gain == pytest.approx(1.2499)
    assert by_instrument["EUR_GBP"].quote_to_home_loss == pytest.approx(1.2501)
    assert by_instrument["GBP_USD"].quote_to_home == pytest.approx(1.0)
    assert by_instrument["USD_JPY"].quote_to_home == pytest.approx(1 / 150.0)
    assert by_instrument["USD_JPY"].quote_to_home_gain == pytest.approx(1 / 150.01)
    assert by_instrument["USD_JPY"].quote_to_home_loss == pytest.approx(1 / 149.99)


def test_conversion_rejects_disconnected_or_missing_home_graph() -> None:
    with pytest.raises(ValueError, match="home_currency"):
        currency_to_home_rates({"EUR_GBP": 0.8}, home_currency="USD")
    with pytest.raises(ValueError, match="identical"):
        build_market_quotes(
            as_of=datetime(2026, 1, 2, 22, tzinfo=UTC),
            bids={"EUR_USD": 1.1},
            asks={"GBP_USD": 1.2},
            home_currency="USD",
        )
