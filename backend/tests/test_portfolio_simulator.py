from datetime import UTC, datetime, timedelta

import pytest

from harbor_bot.portfolio import (
    AlphaSpec,
    ExecutionCostSpec,
    FinancingInput,
    FinancingRate,
    MarketQuote,
    PortfolioModelSpec,
    PortfolioTarget,
    advance_tranches,
    currency_exposures_from_pairs,
    execute_next_quote,
    initial_paper_state,
    initial_tranche_state,
    liquidate_next_quote,
)
from harbor_bot.portfolio.simulator import PaperPortfolioState
from harbor_bot.portfolio.tranches import TrancheState


def test_next_quote_execution_uses_ask_slippage_commission_and_home_conversion() -> None:
    spec = _spec()
    tranche = initial_tranche_state(spec)
    decision = advance_tranches(tranche, _target(spec, 0, 0.50))
    state = initial_paper_state(spec, initial_nav_home=1_000.0)
    quote = MarketQuote("EUR_USD", _quote_ts(0), bid=1.0, ask=1.2, quote_to_home=1.0)
    costs = ExecutionCostSpec(slippage_bps=1.0, commission_bps=2.0)

    step = execute_next_quote(state, decision, (quote,), costs=costs)

    expected_units = 0.10 * 1_000.0 / 1.1
    fill = step.fills[0]
    assert fill.side == "buy"
    assert fill.units == pytest.approx(expected_units)
    assert fill.fill_price == pytest.approx(1.2 + 1.1 / 10_000)
    assert fill.spread_cost_home == pytest.approx(expected_units * 0.1)
    assert fill.slippage_cost_home == pytest.approx(expected_units * 1.1 / 10_000)
    assert fill.commission_home == pytest.approx(expected_units * 1.1 * 2 / 10_000)
    assert step.market_pnl_by_instrument == ()
    assert step.financing_pnl_by_instrument == ()
    assert step.ending_nav_home == pytest.approx(1_000.0 - fill.total_cost_home)
    assert step.state.positions[0].units == pytest.approx(expected_units)


def test_mark_to_market_and_financing_are_attributed_per_instrument() -> None:
    spec = _spec()
    tranche = initial_tranche_state(spec)
    first_decision = advance_tranches(tranche, _target(spec, 0, 0.50))
    first = execute_next_quote(
        initial_paper_state(spec, initial_nav_home=1_000.0),
        first_decision,
        (MarketQuote("EUR_USD", _quote_ts(0), bid=1.09, ask=1.11, quote_to_home=1.0),),
        costs=ExecutionCostSpec(),
    )
    second_decision = advance_tranches(first_decision.next_state, _target(spec, 1, 0.50))
    second_quote = MarketQuote(
        "EUR_USD",
        _quote_ts(1),
        bid=1.29,
        ask=1.31,
        quote_to_home=0.5,
        quote_to_home_gain=0.4,
        quote_to_home_loss=0.6,
    )
    financing = FinancingInput(
        from_as_of=first.state.as_of,
        to_as_of=second_quote.as_of,
        year_fraction=1 / 365,
        rates=(FinancingRate("EUR_USD", long_annualized=0.05, short_annualized=-0.03),),
    )

    second = execute_next_quote(
        first.state,
        second_decision,
        (second_quote,),
        costs=ExecutionCostSpec(),
        financing=financing,
    )

    units = first.state.positions[0].units
    expected_market = units * (1.30 - 1.10) * 0.4
    expected_financing = abs(units) * 1.30 * 0.5 * 0.05 / 365
    assert second.market_pnl_home == pytest.approx(expected_market)
    assert dict(second.market_pnl_by_instrument) == pytest.approx({"EUR_USD": expected_market})
    assert second.financing_pnl_home == pytest.approx(expected_financing)
    assert dict(second.financing_pnl_by_instrument) == pytest.approx(
        {"EUR_USD": expected_financing}
    )
    assert second.ending_nav_home == pytest.approx(
        first.ending_nav_home + expected_market + expected_financing - second.execution_cost_home
    )


def test_held_positions_require_explicit_financing_and_exact_period() -> None:
    spec = _spec()
    tranche = initial_tranche_state(spec)
    first_decision = advance_tranches(tranche, _target(spec, 0, 0.50))
    first = execute_next_quote(
        initial_paper_state(spec, initial_nav_home=1_000.0),
        first_decision,
        (MarketQuote("EUR_USD", _quote_ts(0), bid=1.09, ask=1.11, quote_to_home=1.0),),
        costs=ExecutionCostSpec(),
    )
    second_decision = advance_tranches(first_decision.next_state, _target(spec, 1, 0.50))
    quote = MarketQuote("EUR_USD", _quote_ts(1), bid=1.09, ask=1.11, quote_to_home=1.0)

    with pytest.raises(ValueError, match="explicit financing"):
        execute_next_quote(
            first.state,
            second_decision,
            (quote,),
            costs=ExecutionCostSpec(),
        )
    with pytest.raises(ValueError, match="exactly span"):
        execute_next_quote(
            first.state,
            second_decision,
            (quote,),
            costs=ExecutionCostSpec(),
            financing=FinancingInput(
                from_as_of=first.state.as_of,
                to_as_of=quote.as_of + timedelta(seconds=1),
                year_fraction=1 / 365,
                rates=(FinancingRate("EUR_USD", 0.0, 0.0),),
            ),
        )


def test_short_target_executes_at_bid_and_quote_must_follow_closed_decision() -> None:
    spec = _spec()
    decision = advance_tranches(initial_tranche_state(spec), _target(spec, 0, -0.50))
    state = initial_paper_state(spec, initial_nav_home=1_000.0)

    with pytest.raises(ValueError, match="strictly after"):
        execute_next_quote(
            state,
            decision,
            (MarketQuote("EUR_USD", _decision_ts(0), 1.0, 1.2, 1.0),),
            costs=ExecutionCostSpec(),
        )
    step = execute_next_quote(
        state,
        decision,
        (MarketQuote("EUR_USD", _quote_ts(0), 1.0, 1.2, 1.0),),
        costs=ExecutionCostSpec(slippage_bps=1.0),
    )
    assert step.fills[0].side == "sell"
    assert step.fills[0].fill_price == pytest.approx(1.0 - 1.1 / 10_000)


def test_paper_and_tranche_state_json_round_trip_bit_for_bit() -> None:
    spec = _spec()
    decision = advance_tranches(initial_tranche_state(spec), _target(spec, 0, 0.50))
    step = execute_next_quote(
        initial_paper_state(spec, initial_nav_home=1_000.0),
        decision,
        (MarketQuote("EUR_USD", _quote_ts(0), 1.09, 1.11, 1.0),),
        costs=ExecutionCostSpec(),
    )

    restored_paper = PaperPortfolioState.from_jsonable(step.state.to_jsonable())
    restored_tranches = TrancheState.from_jsonable(decision.next_state.to_jsonable())

    assert restored_paper == step.state
    assert restored_tranches == decision.next_state


def test_forced_liquidation_uses_same_cost_path_and_tags_fills() -> None:
    spec = _spec()
    decision = advance_tranches(initial_tranche_state(spec), _target(spec, 0, 0.50))
    opened = execute_next_quote(
        initial_paper_state(spec, initial_nav_home=1_000.0),
        decision,
        (MarketQuote("EUR_USD", _quote_ts(0), 1.09, 1.11, 1.0),),
        costs=ExecutionCostSpec(slippage_bps=0.5),
    )
    exit_quote = MarketQuote("EUR_USD", _quote_ts(1), 1.19, 1.21, 1.0)
    financing = FinancingInput(
        from_as_of=opened.state.as_of,
        to_as_of=exit_quote.as_of,
        year_fraction=1 / 365,
        rates=(FinancingRate("EUR_USD", 0.0, 0.0),),
    )

    closed = liquidate_next_quote(
        opened.state,
        (exit_quote,),
        costs=ExecutionCostSpec(slippage_bps=0.5),
        financing=financing,
    )

    assert closed.state.positions == ()
    assert len(closed.fills) == 1
    assert closed.fills[0].side == "sell"
    assert closed.fills[0].fill_price == pytest.approx(1.19 - 1.20 * 0.5 / 10_000)
    assert closed.fills[0].reason == "end_of_data"


def _spec() -> PortfolioModelSpec:
    return PortfolioModelSpec(
        model_id="simulator-test",
        version="1",
        pair_universe=("EUR_USD",),
        alpha=AlphaSpec(
            momentum_lookbacks=(2,),
            momentum_skip=0,
            reversal_horizon=1,
            momentum_weight=1.0,
            reversal_weight=0.0,
            carry_weight=0.0,
        ),
    )


def _decision_ts(day: int) -> datetime:
    return datetime(2026, 1, 1, 22, tzinfo=UTC) + timedelta(days=day)


def _quote_ts(day: int) -> datetime:
    return _decision_ts(day) + timedelta(minutes=1)


def _target(spec: PortfolioModelSpec, day: int, pair_weight: float) -> PortfolioTarget:
    pair_weights = (("EUR_USD", pair_weight),)
    exposures = currency_exposures_from_pairs(pair_weights)
    return PortfolioTarget(
        as_of=_decision_ts(day),
        model_version=spec.model_version,
        model_fingerprint=spec.fingerprint(),
        currency_exposures=tuple(exposures.items()),
        pair_weights=pair_weights,
        expected_daily_volatility=0.01,
        gross_exposure=sum(abs(value) for value in exposures.values()),
        turnover=0.0,
    )
