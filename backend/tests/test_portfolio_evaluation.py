from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from harbor_bot.portfolio.evaluation import (
    ConfirmationThresholds,
    PortfolioDay,
    currency_pnl_concentration,
    evaluate_confirmation,
    moving_block_mean_ci,
    newey_west_t_stat,
)


def test_confirmation_passes_only_when_every_gate_passes() -> None:
    days = _days(count=80, gross_pnl=Decimal("12"), cost=Decimal("1"))
    result = evaluate_confirmation(
        days,
        control_net_pnl=Decimal("100"),
        implementation_parity_passed=True,
        thresholds=ConfirmationThresholds(
            min_eligible_days=60,
            bootstrap_repetitions=300,
            bootstrap_block_length=5,
        ),
    )

    assert result.passed is True
    assert result.failures == ()
    assert result.eligible_days == 80
    assert result.regime_count == 2
    assert result.total_net_pnl == Decimal("880")
    assert result.stressed_net_pnl == Decimal("840.0")
    assert result.bootstrap_mean_return_ci[0] > 0


def test_confirmation_reports_all_failed_gates_without_tuning() -> None:
    days = _days(
        count=8,
        gross_pnl=Decimal("-2"),
        cost=Decimal("1"),
        regimes=("single",),
        concentrated=True,
    )
    result = evaluate_confirmation(
        days,
        control_net_pnl=Decimal("0"),
        implementation_parity_passed=False,
        unresolved_findings=("lookahead",),
        thresholds=ConfirmationThresholds(
            min_eligible_days=10,
            bootstrap_repetitions=100,
            bootstrap_block_length=3,
        ),
    )

    assert result.passed is False
    assert {
        "insufficient_eligible_days",
        "insufficient_regimes",
        "non_positive_net_pnl",
        "sharpe_below_threshold",
        "bootstrap_mean_not_positive",
        "cost_stress_not_positive",
        "currency_pnl_too_concentrated",
        "implementation_parity_failed",
        "unresolved_data_or_lookahead_findings",
        "did_not_beat_control",
    }.issubset(result.failures)


def test_ineligible_days_are_not_counted_or_scored() -> None:
    days = list(_days(count=4, gross_pnl=Decimal("10"), cost=Decimal("1")))
    days.append(
        _day(
            index=5,
            gross_pnl=Decimal("-10000"),
            cost=Decimal("0"),
            regime="bad_data",
            eligible=False,
        )
    )
    result = evaluate_confirmation(
        days,
        control_net_pnl=Decimal("0"),
        implementation_parity_passed=True,
        thresholds=ConfirmationThresholds(
            min_eligible_days=4,
            bootstrap_repetitions=100,
            bootstrap_block_length=2,
        ),
    )

    assert result.eligible_days == 4
    assert result.total_net_pnl == Decimal("36")


def test_currency_concentration_uses_absolute_attribution() -> None:
    days = (
        _day(
            index=0,
            gross_pnl=Decimal("1"),
            cost=Decimal("0"),
            regime="calm",
            currency_pnl={"USD": Decimal("5"), "EUR": Decimal("-5")},
        ),
        _day(
            index=1,
            gross_pnl=Decimal("1"),
            cost=Decimal("0"),
            regime="calm",
            currency_pnl={"USD": Decimal("-5"), "EUR": Decimal("5")},
        ),
    )

    assert currency_pnl_concentration(days) == pytest.approx(0.5)


def test_hac_and_block_bootstrap_are_deterministic() -> None:
    returns = tuple(0.001 + (index % 3) * 0.0001 for index in range(40))

    first = moving_block_mean_ci(
        returns,
        confidence=0.95,
        repetitions=200,
        block_length=4,
        seed=7,
    )
    second = moving_block_mean_ci(
        returns,
        confidence=0.95,
        repetitions=200,
        block_length=4,
        seed=7,
    )

    assert first == second
    assert first[0] > 0
    assert newey_west_t_stat(returns) > 0


def test_portfolio_day_rejects_implicit_negative_costs() -> None:
    with pytest.raises(ValueError, match="cost"):
        _day(
            index=0,
            gross_pnl=Decimal("1"),
            cost=Decimal("-1"),
            regime="calm",
        )


def _days(
    *,
    count: int,
    gross_pnl: Decimal,
    cost: Decimal,
    regimes: tuple[str, ...] = ("calm", "volatile"),
    concentrated: bool = False,
) -> tuple[PortfolioDay, ...]:
    return tuple(
        _day(
            index=index,
            gross_pnl=gross_pnl,
            cost=cost,
            regime=regimes[index % len(regimes)],
            currency_pnl=(
                {"USD": gross_pnl}
                if concentrated
                else {
                    "AUD": gross_pnl / 5,
                    "EUR": gross_pnl / 5,
                    "GBP": gross_pnl / 5,
                    "JPY": gross_pnl / 5,
                    "USD": gross_pnl / 5,
                }
            ),
        )
        for index in range(count)
    )


def _day(
    *,
    index: int,
    gross_pnl: Decimal,
    cost: Decimal,
    regime: str,
    eligible: bool = True,
    currency_pnl: dict[str, Decimal] | None = None,
) -> PortfolioDay:
    return PortfolioDay(
        ts=datetime(2020, 1, 1, tzinfo=UTC) + timedelta(days=index),
        opening_nav=Decimal("10000"),
        gross_pnl=gross_pnl,
        spread_slippage_cost=cost,
        financing_pnl=Decimal("0"),
        currency_pnl=currency_pnl or {"USD": gross_pnl},
        regime=regime,
        eligible=eligible,
    )
