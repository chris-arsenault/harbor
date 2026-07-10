from datetime import date, timedelta
from decimal import Decimal
from math import exp

import pytest

from harbor_bot.portfolio.data import build_market_dataset, trading_day_boundaries
from harbor_bot.portfolio.historical import run_historical_portfolio
from harbor_bot.portfolio.spec import (
    AlphaSpec,
    HarCoefficients,
    PortfolioModelSpec,
    RiskSpec,
)


def test_historical_runner_uses_next_quotes_cost_floor_and_forced_liquidation() -> None:
    spec = _spec()
    dataset = _dataset(spec, count=10)

    result = run_historical_portfolio(
        dataset,
        spec=spec,
        initial_nav_home=10_000,
        financing_mode="cost_floor",
    )

    assert len(result.decisions) == 4
    assert len(result.performance) == 4
    assert sum(day.decision_observation for day in result.performance) == 4
    assert result.cost_complete is False
    assert result.decisions[0].simulation.state.as_of > result.decisions[0].target.as_of
    assert result.liquidation.fills
    assert {fill.reason for fill in result.liquidation.fills} == {"end_of_data"}
    assert result.final_paper_state.positions == ()
    assert result.to_manifest()["forced_liquidation_fill_count"] > 0
    assert set(result.performance[-1].currency_pnl) == set(spec.currencies)
    audit = result.to_audit_jsonable()
    assert len(audit["decisions"]) == len(result.decisions)
    assert len(audit["performance"]) == len(result.decisions)
    assert audit["liquidation"]["fills"]


def test_historical_runner_rejects_missing_point_in_time_financing_provider() -> None:
    spec = _spec()
    dataset = _dataset(spec, count=10)

    with pytest.raises(ValueError, match="financing provider"):
        run_historical_portfolio(
            dataset,
            spec=spec,
            initial_nav_home=10_000,
            financing_mode="broker_point_in_time",
        )


def test_historical_runner_rejects_data_exclusions() -> None:
    spec = _spec()
    rows = _rows(spec, count=10)
    rows["EUR_USD"][3]["bid_open"] = None
    dataset = build_market_dataset(rows, spec=spec)

    with pytest.raises(ValueError, match="quality exclusions"):
        run_historical_portfolio(
            dataset,
            spec=spec,
            initial_nav_home=10_000,
            financing_mode="cost_floor",
        )


def test_sign_flipped_control_has_equal_and_opposite_targets() -> None:
    spec = _spec()
    dataset = _dataset(spec, count=10)
    champion = run_historical_portfolio(
        dataset,
        spec=spec,
        initial_nav_home=10_000,
        financing_mode="cost_floor",
    )
    flipped = run_historical_portfolio(
        dataset,
        spec=spec,
        initial_nav_home=10_000,
        financing_mode="cost_floor",
        run_label="sign_flipped",
        target_sign=-1,
    )

    assert flipped.run_label == "sign_flipped"
    assert dict(flipped.decisions[0].target.pair_weights) == pytest.approx(
        {instrument: -weight for instrument, weight in champion.decisions[0].target.pair_weights}
    )
    assert flipped.decisions[0].target.expected_daily_volatility == pytest.approx(
        champion.decisions[0].target.expected_daily_volatility
    )


def _spec() -> PortfolioModelSpec:
    return PortfolioModelSpec(
        model_id="historical-test",
        version="v1",
        pair_universe=("EUR_GBP", "EUR_USD", "GBP_USD"),
        alpha=AlphaSpec(
            momentum_lookbacks=(2, 3),
            momentum_skip=1,
            reversal_horizon=2,
        ),
        risk=RiskSpec(
            covariance_lookback=3,
            target_annual_volatility=0.10,
            har_mode="fixed",
            har=HarCoefficients(
                intercept=1e-8,
                daily=0.2,
                weekly=0.3,
                monthly=0.4,
                weekly_window=2,
                monthly_window=3,
                variance_floor=1e-8,
                version="test",
            ),
        ),
    )


def _dataset(spec: PortfolioModelSpec, *, count: int):
    return build_market_dataset(_rows(spec, count=count), spec=spec)


def _rows(spec: PortfolioModelSpec, *, count: int):
    start = date(2026, 1, 5)
    trading_days: list[date] = []
    current = start
    while len(trading_days) < count:
        if current.weekday() < 5:
            trading_days.append(current)
        current += timedelta(days=1)
    result = {instrument: [] for instrument in spec.pair_universe}
    for index, trading_day in enumerate(trading_days):
        levels = {
            "EUR": 0.0015 * index,
            "GBP": -0.0002 * index,
            "USD": -0.0013 * index,
        }
        for instrument, base, quote in (
            ("EUR_GBP", "EUR", "GBP"),
            ("EUR_USD", "EUR", "USD"),
            ("GBP_USD", "GBP", "USD"),
        ):
            midpoint = Decimal(str(exp(levels[base] - levels[quote])))
            result[instrument].append(_row(trading_day, midpoint))
    return result


def _row(trading_day: date, midpoint: Decimal) -> dict[str, object]:
    start, end = trading_day_boundaries(trading_day)
    spread = Decimal("0.0001")
    return {
        "day": trading_day,
        "first_ts": start,
        "first_open": midpoint,
        "bid_open": midpoint - spread,
        "ask_open": midpoint + spread,
        "close_ts": end - timedelta(minutes=1),
        "close": midpoint,
        "bid_close": midpoint - spread,
        "ask_close": midpoint + spread,
        "candle_count": int((end - start) / timedelta(minutes=1)),
        "gap_count": 0,
    }
