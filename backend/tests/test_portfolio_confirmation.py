from datetime import date, timedelta
from decimal import Decimal
from math import exp

from harbor_bot.portfolio.confirmation import (
    evaluate_historical_confirmation,
    frozen_chronological_split,
    run_confirmation_suite,
)
from harbor_bot.portfolio.data import build_market_dataset, trading_day_boundaries
from harbor_bot.portfolio.evaluation import ConfirmationThresholds
from harbor_bot.portfolio.historical import run_historical_portfolio
from harbor_bot.portfolio.spec import (
    AlphaSpec,
    HarCoefficients,
    PortfolioModelSpec,
    RiskSpec,
)


def test_frozen_split_is_exactly_chronological_sixty_twenty_twenty() -> None:
    split = frozen_chronological_split(500)

    assert split.development_count == 300
    assert split.validation_count == 100
    assert split.confirmation_count == 100
    assert split.to_jsonable()["confirmation_start"] == 400


def test_cost_floor_run_cannot_pass_confirmation_even_with_relaxed_metrics() -> None:
    spec = _spec()
    run = run_historical_portfolio(
        _dataset(spec, count=16),
        spec=spec,
        initial_nav_home=10_000,
        financing_mode="cost_floor",
    )
    report = evaluate_historical_confirmation(
        run,
        control_confirmation_net_pnl=Decimal("-100000"),
        implementation_parity_passed=True,
        thresholds=ConfirmationThresholds(
            min_eligible_days=1,
            min_regimes=1,
            min_annualized_sharpe=0,
            max_drawdown_fraction=0.99,
            max_currency_pnl_concentration=1,
            bootstrap_repetitions=100,
            bootstrap_block_length=2,
        ),
    )

    assert report.split.decision_count == 10
    assert report.split.confirmation_count == 2
    assert report.result.eligible_days == 2
    assert report.result.passed is False
    assert "unresolved_data_or_lookahead_findings" in report.result.failures
    assert report.to_jsonable()["cost_complete"] is False


def test_confirmation_suite_runs_declared_challengers_and_controls() -> None:
    spec = _spec()
    suite = run_confirmation_suite(
        _dataset(spec, count=16),
        spec=spec,
        initial_nav_home=10_000,
        financing_mode="cost_floor",
        financing_provider=None,
        implementation_parity_passed=True,
        thresholds=ConfirmationThresholds(
            min_eligible_days=1,
            min_regimes=1,
            min_annualized_sharpe=0,
            max_drawdown_fraction=0.99,
            max_currency_pnl_concentration=1,
            bootstrap_repetitions=100,
            bootstrap_block_length=2,
        ),
    )

    assert suite.champion.target_sign == 1
    assert suite.sign_flipped_control.target_sign == -1
    assert suite.cash_control.target_sign == 0
    assert suite.residual_reversal_challenger.signal_mode == "residual_reversal"
    assert suite.pairwise_momentum_comparator.signal_mode == "pairwise_momentum"
    assert suite.equal_risk_no_alpha_control.signal_mode == "equal_risk_no_alpha"
    assert all(not decision.simulation.fills for decision in suite.cash_control.decisions)
    payload = suite.to_jsonable()
    assert payload["controls"]["sign_flipped"]["run_label"] == "sign_flipped_control"
    assert payload["controls"]["equal_risk_no_alpha"]["run_label"] == (
        "equal_risk_no_alpha_control"
    )
    assert set(payload["report"]["cost_stress_grid"]) == {"1.00", "1.25", "1.50", "2.00"}


def _spec() -> PortfolioModelSpec:
    return PortfolioModelSpec(
        model_id="confirmation-test",
        version="v1",
        pair_universe=("EUR_GBP", "EUR_USD", "GBP_USD"),
        alpha=AlphaSpec(momentum_lookbacks=(2, 3), momentum_skip=1, reversal_horizon=2),
        risk=RiskSpec(
            covariance_lookback=3,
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
    first_day = date(2026, 1, 5)
    trading_days: list[date] = []
    cursor = first_day
    while len(trading_days) < count:
        if cursor.weekday() < 5:
            trading_days.append(cursor)
        cursor += timedelta(days=1)
    rows = {instrument: [] for instrument in spec.pair_universe}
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
            rows[instrument].append(
                _row(trading_day, Decimal(str(exp(levels[base] - levels[quote]))))
            )
    return build_market_dataset(rows, spec=spec)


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
