from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from harbor_bot.feed.candles import ClosedCandle
from harbor_bot.oanda.types import PriceBucket, PriceFrame
from harbor_bot.portfolio.simulator import MarketQuote, PaperPortfolioState, PaperPosition
from harbor_bot.portfolio.spec import h117_v1_spec
from harbor_bot.portfolio.tranches import initial_tranche_state
from harbor_bot.portfolio.workflow_service import (
    FinancingPolicy,
    ImplementationEvidence,
    PortfolioWorkflowService,
    _financing_input_from_broker,
    _financing_input_from_rates,
    _restore_shadow_state,
    _shadow_state,
)


def test_financing_policy_is_explicit_and_json_stable() -> None:
    policy = FinancingPolicy(
        source="verified-rates-v1",
        tenor="overnight",
        admin_spread_bps=Decimal("25"),
    )

    assert policy.to_jsonable() == {
        "source": "verified-rates-v1",
        "tenor": "overnight",
        "admin_spread_bps": "25",
        "mode": "rate_proxy",
        "max_staleness_days": 7,
    }
    with pytest.raises(ValueError, match="source"):
        FinancingPolicy(source="", tenor="overnight", admin_spread_bps=0)
    with pytest.raises(ValueError, match="cannot be negative"):
        FinancingPolicy(source="rates", tenor="overnight", admin_spread_bps=-1)
    with pytest.raises(ValueError, match="admin spread must be zero"):
        FinancingPolicy(
            source="oanda-v20",
            tenor="broker",
            admin_spread_bps=1,
            mode="broker_point_in_time",
        )


def test_implementation_evidence_is_revision_bound_and_json_stable() -> None:
    recorded_at = datetime(2026, 7, 10, tzinfo=UTC)
    evidence = ImplementationEvidence(
        code_revision="abc123",
        verification_command="make ci",
        passed=True,
        recorded_at=recorded_at,
        unresolved_findings=(" z ", "a", "a"),
    )

    assert evidence.to_jsonable() == {
        "code_revision": "abc123",
        "verification_command": "make ci",
        "passed": True,
        "recorded_at": recorded_at.isoformat(),
        "unresolved_findings": ["a", "z"],
    }
    with pytest.raises(ValueError, match="known code revision"):
        ImplementationEvidence(
            code_revision="unknown",
            verification_command="make ci",
            passed=True,
            recorded_at=recorded_at,
        )


def test_currency_rates_become_side_specific_pair_financing_with_admin_spread() -> None:
    start = datetime(2026, 1, 5, 22, tzinfo=UTC)
    end = start + timedelta(days=1)
    state = PaperPortfolioState(
        model_version="h117@v1",
        model_fingerprint="f" * 64,
        nav_home=100_000,
        positions=(
            PaperPosition(
                instrument="EUR_USD",
                units=10_000,
                mark_mid=1.1,
                quote_to_home=1,
            ),
        ),
        as_of=start,
    )
    quotes = (
        MarketQuote(
            instrument="EUR_USD",
            as_of=end,
            bid=1.1000,
            ask=1.1002,
            quote_to_home=1,
        ),
    )
    policy = FinancingPolicy("rates", "overnight", Decimal("20"))

    financing = _financing_input_from_rates(
        state,
        quotes,
        rates={"EUR": Decimal("0.04"), "USD": Decimal("0.01")},
        policy=policy,
    )

    assert financing is not None
    rate = financing.rates[0]
    assert rate.long_annualized == pytest.approx(0.028)
    assert rate.short_annualized == pytest.approx(-0.032)
    assert financing.from_as_of == start
    assert financing.to_as_of == end


def test_broker_financing_uses_instrument_rates_and_days_charged() -> None:
    start = datetime(2026, 1, 6, 22, 5, tzinfo=UTC)
    end = datetime(2026, 1, 7, 22, 5, tzinfo=UTC)
    state = PaperPortfolioState(
        model_version="h117@v1",
        model_fingerprint="f" * 64,
        nav_home=100_000,
        positions=(
            PaperPosition(
                instrument="EUR_USD",
                units=10_000,
                mark_mid=1.1,
                quote_to_home=1,
            ),
        ),
        as_of=start,
    )
    quotes = (MarketQuote("EUR_USD", end, bid=1.1, ask=1.1002, quote_to_home=1),)

    financing = _financing_input_from_broker(
        state,
        quotes,
        observations={
            "EUR_USD": {
                "long_rate": Decimal("0.04"),
                "short_rate": Decimal("-0.05"),
                "financing_days_json": {"WEDNESDAY": 3},
            }
        },
    )

    assert financing is not None
    assert financing.rates[0].long_annualized == pytest.approx(0.04)
    assert financing.rates[0].short_annualized == pytest.approx(-0.05)
    assert financing.rates[0].year_fraction == pytest.approx(3 / 365)


def test_shadow_state_round_trip_binds_paper_and_tranches_to_frozen_fingerprint() -> None:
    spec = h117_v1_spec()
    paper = PaperPortfolioState(
        model_version=spec.model_version,
        model_fingerprint=spec.fingerprint(),
        nav_home=100_000,
    )
    tranches = initial_tranche_state(spec)
    policy = FinancingPolicy("rates", "overnight", Decimal("20"))
    history_start = datetime(2015, 1, 1, tzinfo=UTC)
    payload = _shadow_state(
        paper_state=paper,
        tranche_state=tranches,
        previous_full_target=tuple((pair, 0.0) for pair in spec.pair_universe),
        cumulative_cost_home=12.5,
        history_start=history_start,
        financing_policy=policy,
    )

    restored = _restore_shadow_state(payload, spec=spec)

    assert restored["paper_state"] == paper
    assert restored["tranche_state"] == tranches
    assert dict(restored["previous_full_target"]) == {pair: 0.0 for pair in spec.pair_universe}
    assert restored["cumulative_cost_home"] == 12.5
    assert restored["financing_policy"] == policy


@pytest.mark.asyncio
async def test_shadow_coordinator_ignores_non_rollover_candles_without_database_io() -> None:
    service = PortfolioWorkflowService(engine=object(), code_revision="abc123")
    candle = ClosedCandle(
        instrument="EUR_USD",
        ts=datetime(2026, 1, 5, 20, 0, tzinfo=UTC),
        o=Decimal("1.1"),
        h=Decimal("1.1"),
        low=Decimal("1.1"),
        c=Decimal("1.1"),
        volume=1,
    )

    frame = PriceFrame(
        time=datetime(2026, 1, 5, 20, 1, tzinfo=UTC),
        instrument="EUR_USD",
        bids=(PriceBucket(price=Decimal("1.0999"), liquidity=1_000_000),),
        asks=(PriceBucket(price=Decimal("1.1001"), liquidity=1_000_000),),
        closeout_bid=None,
        closeout_ask=None,
        tradeable=True,
        status="tradeable",
    )

    result = await service.process_market_transition(candle, frame)

    assert result == {"applied": False, "reason": "not_daily_market_close"}


@pytest.mark.asyncio
async def test_shadow_coordinator_collects_close_transitions_before_target_preparation() -> None:
    service = _CapturingWorkflow(engine=object(), code_revision="abc123")
    spec = h117_v1_spec()
    close_candle_ts = datetime(2026, 1, 5, 21, 58, tzinfo=UTC)
    results = []
    for offset, instrument in enumerate(spec.pair_universe):
        observed = datetime(2026, 1, 5, 22, 5, offset, tzinfo=UTC)
        candle = ClosedCandle(
            instrument=instrument,
            ts=close_candle_ts,
            o=Decimal("1"),
            h=Decimal("1"),
            low=Decimal("1"),
            c=Decimal("1"),
            volume=1,
        )
        frame = PriceFrame(
            time=observed,
            instrument=instrument,
            bids=(PriceBucket(price=Decimal("0.9999"), liquidity=1_000_000),),
            asks=(PriceBucket(price=Decimal("1.0001"), liquidity=1_000_000),),
            closeout_bid=None,
            closeout_ask=None,
            tradeable=True,
            status="tradeable",
        )
        results.append(await service.process_market_transition(candle, frame))

    assert all(
        result["reason"] == "waiting_for_synchronized_next_quotes" for result in results[:-1]
    )
    assert results[-1] == {
        "applied": False,
        "reason": "target_prepared_waiting_for_fresh_quotes",
    }
    assert service.captured is not None
    decision_as_of, observations = service.captured
    assert decision_as_of == datetime(2026, 1, 5, 21, 59, tzinfo=UTC)
    assert set(observations) == set(spec.pair_universe)
    assert max(item[0] for item in observations.values()) == datetime(
        2026, 1, 5, 22, 5, 7, tzinfo=UTC
    )


@pytest.mark.asyncio
async def test_shadow_execution_uses_only_quotes_after_target_preparation() -> None:
    service = _CapturingWorkflow(engine=object(), code_revision="abc123")
    spec = h117_v1_spec()
    prepared_at = datetime(2026, 1, 5, 22, 5, 7, tzinfo=UTC)
    service._prepared_decision = object()  # type: ignore[assignment]
    service._prepared_at = prepared_at
    results = []
    for offset, instrument in enumerate(spec.pair_universe):
        frame = PriceFrame(
            time=datetime(2026, 1, 5, 22, 6, offset, tzinfo=UTC),
            instrument=instrument,
            bids=(PriceBucket(price=Decimal("0.9999"), liquidity=1_000_000),),
            asks=(PriceBucket(price=Decimal("1.0001"), liquidity=1_000_000),),
            closeout_bid=None,
            closeout_ask=None,
            tradeable=True,
            status="tradeable",
        )
        results.append(await service.process_price_frame(frame))

    assert all(result["reason"] == "waiting_for_fresh_execution_quotes" for result in results[:-1])
    assert results[-1] == {"applied": True}
    assert service.execution_observations is not None
    assert all(value > prepared_at for value in service.execution_observations.values())


class _CapturingWorkflow(PortfolioWorkflowService):
    captured: (
        tuple[
            datetime,
            dict[str, tuple[datetime, Decimal, Decimal]],
        ]
        | None
    ) = None
    execution_observations: dict[str, datetime] | None = None

    async def _checkpoint_observed_boundary(self, **kwargs):  # type: ignore[no-untyped-def]
        self.captured = (kwargs["decision_as_of"], dict(kwargs["observations"]))
        return {
            "applied": False,
            "reason": "target_prepared_waiting_for_fresh_quotes",
        }

    async def _execute_prepared_shadow_day(self, prepared, **kwargs):  # type: ignore[no-untyped-def]
        self.execution_observations = dict(kwargs["quote_observed_as_of"])
        return {"applied": True}
