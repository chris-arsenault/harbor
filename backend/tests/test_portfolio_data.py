from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from harbor_bot.portfolio.data import build_market_dataset, trading_day_boundaries
from harbor_bot.portfolio.spec import PortfolioModelSpec


def test_trading_day_boundaries_exclude_oanda_daily_fx_break() -> None:
    start, end = trading_day_boundaries(date(2026, 1, 5))

    assert start == datetime(2026, 1, 4, 22, 5, tzinfo=UTC)
    assert end == datetime(2026, 1, 5, 21, 59, tzinfo=UTC)
    assert int((end - start) / timedelta(minutes=1)) == 1_434


def test_market_dataset_requires_synchronized_complete_bid_ask_days() -> None:
    spec = _spec()
    first = date(2026, 1, 5)
    second = date(2026, 1, 6)
    rows = {
        instrument: [_row(first, instrument), _row(second, instrument)]
        for instrument in spec.pair_universe
    }

    dataset = build_market_dataset(rows, spec=spec)

    assert dataset.confirmation_ready is True
    assert len(dataset.days) == 2
    assert dataset.days[0].panel.as_of == trading_day_boundaries(first)[1]
    assert dataset.days[1].opening_quotes[0].as_of == (
        trading_day_boundaries(second)[0] + timedelta(microseconds=1)
    )
    assert dataset.days[0].panel.instruments == spec.pair_universe
    assert len(dataset.data_fingerprint) == 64


def test_market_dataset_excludes_missing_partial_and_midpoint_only_days() -> None:
    spec = _spec()
    trading_day = date(2026, 1, 5)
    rows = {instrument: [_row(trading_day, instrument)] for instrument in spec.pair_universe}
    rows["EUR_GBP"][0]["gap_count"] = 1
    rows["EUR_USD"][0]["bid_open"] = None
    rows["GBP_USD"] = []

    dataset = build_market_dataset(rows, spec=spec)

    assert dataset.confirmation_ready is False
    assert dataset.days == ()
    assert len(dataset.exclusions) == 1
    assert {
        "internal_m1_gap",
        "missing_bid_ask_ohlc",
        "missing_instrument",
    }.issubset(dataset.exclusions[0].reasons)


def test_market_dataset_reports_full_universe_closure_without_forward_fill() -> None:
    spec = _spec()
    monday = date(2026, 1, 5)
    wednesday = date(2026, 1, 7)
    rows = {
        instrument: [_row(monday, instrument), _row(wednesday, instrument)]
        for instrument in spec.pair_universe
    }

    dataset = build_market_dataset(rows, spec=spec)

    assert [item.trading_day for item in dataset.days] == [monday, wednesday]
    assert len(dataset.exclusions) == 1
    assert dataset.exclusions[0].trading_day == date(2026, 1, 6)
    assert dataset.exclusions[0].reasons == ("full_universe_missing",)
    assert dataset.confirmation_ready is True


def test_market_dataset_fingerprint_changes_with_executable_quote() -> None:
    spec = _spec()
    trading_day = date(2026, 1, 5)
    first_rows = {instrument: [_row(trading_day, instrument)] for instrument in spec.pair_universe}
    second_rows = {
        instrument: [dict(row) for row in rows] for instrument, rows in first_rows.items()
    }
    second_rows["EUR_USD"][0]["ask_open"] = Decimal("1.1003")

    first = build_market_dataset(first_rows, spec=spec)
    second = build_market_dataset(second_rows, spec=spec)

    assert first.data_fingerprint != second.data_fingerprint


def test_market_dataset_rejects_duplicate_instrument_days() -> None:
    spec = _spec()
    trading_day = date(2026, 1, 5)
    rows = {instrument: [_row(trading_day, instrument)] for instrument in spec.pair_universe}
    rows["EUR_USD"].append(_row(trading_day, "EUR_USD"))

    with pytest.raises(ValueError, match="duplicate daily aggregate"):
        build_market_dataset(rows, spec=spec)


def _spec() -> PortfolioModelSpec:
    return PortfolioModelSpec(
        model_id="test",
        version="v1",
        pair_universe=("EUR_GBP", "EUR_USD", "GBP_USD"),
        home_currency="USD",
    )


def _row(trading_day: date, instrument: str) -> dict[str, object]:
    start, end = trading_day_boundaries(trading_day)
    midpoint = {
        "EUR_GBP": Decimal("0.8000"),
        "EUR_USD": Decimal("1.1000"),
        "GBP_USD": Decimal("1.2500"),
    }[instrument]
    return {
        "day": trading_day,
        "first_ts": start,
        "first_open": midpoint,
        "bid_open": midpoint - Decimal("0.0001"),
        "ask_open": midpoint + Decimal("0.0001"),
        "close_ts": end - timedelta(minutes=1),
        "close": midpoint,
        "bid_close": midpoint - Decimal("0.0001"),
        "ask_close": midpoint + Decimal("0.0001"),
        "candle_count": int((end - start) / timedelta(minutes=1)),
        "gap_count": 0,
    }
