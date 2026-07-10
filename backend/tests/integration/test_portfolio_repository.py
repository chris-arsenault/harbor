import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from harbor_bot.persistence.database import create_engine
from harbor_bot.persistence.portfolio_repository import (
    ConcurrentCheckpointError,
    IllegalLifecycleTransition,
    ImmutableRecordConflict,
    checkpoint_shadow_run,
    complete_research_run,
    create_research_run,
    create_shadow_run,
    finish_shadow_run,
    get_model_spec_by_identity,
    get_model_summary,
    get_rate_coverage,
    get_shadow_run_status,
    list_financing_available_as_of,
    list_rates_available_as_of,
    load_shadow_run_state,
    record_financing_observation,
    record_forecast,
    record_forecast_outcome,
    record_rate_observation,
    register_model_spec,
    start_shadow_run,
    transition_model_lifecycle,
)
from harbor_bot.persistence.schema import portfolio_paper_runs
from harbor_bot.settings import Settings


def test_portfolio_repository_enforces_immutable_evidence_and_restart_state(
    postgres_url: str,
) -> None:
    command.upgrade(_alembic_config(postgres_url), "head")
    asyncio.run(_assert_portfolio_repository(postgres_url))


async def _assert_portfolio_repository(postgres_url: str) -> None:
    engine = create_engine(Settings(DATABASE_URL=postgres_url))
    try:
        spec = await register_model_spec(
            engine,
            model_key="h117",
            version="v1",
            code_revision="abc123",
            config={"momentum_weight": 1, "carry_weight": 0},
            universe=["EUR_USD", "USD_JPY"],
            actor="test",
            created_ts=_dt(2025, 12, 31),
        )
        model_spec_id = int(spec["id"])
        assert spec["lifecycle_status"] == "research"

        replayed_spec = await register_model_spec(
            engine,
            model_key="h117",
            version="v1",
            code_revision="abc123",
            config={"carry_weight": 0, "momentum_weight": 1},
            universe=["EUR_USD", "USD_JPY"],
            actor="another-worker",
            created_ts=_dt(2025, 12, 31),
        )
        assert replayed_spec["id"] == model_spec_id
        with pytest.raises(ImmutableRecordConflict, match="config_hash"):
            await register_model_spec(
                engine,
                model_key="h117",
                version="v1",
                code_revision="abc123",
                config={"momentum_weight": 0, "carry_weight": 1},
                universe=["EUR_USD", "USD_JPY"],
                actor="test",
                created_ts=_dt(2025, 12, 31),
            )

        research = await create_research_run(
            engine,
            run_key="h117-v1-confirmation",
            model_spec_id=model_spec_id,
            data_fingerprint="candles:sha256:one",
            code_revision="abc123",
            split={"development": ["2020-01-01", "2022-12-31"]},
            assumptions={"spread_stress": "1.5"},
            started_ts=_dt(2026, 1, 1),
            singleton_for_model=True,
        )
        research_run_id = int(research["id"])
        replayed_research = await create_research_run(
            engine,
            run_key="h117-v1-confirmation",
            model_spec_id=model_spec_id,
            data_fingerprint="candles:sha256:one",
            code_revision="abc123",
            split={"development": ["2020-01-01", "2022-12-31"]},
            assumptions={"spread_stress": "1.5"},
            started_ts=_dt(2026, 1, 1),
            singleton_for_model=True,
        )
        assert replayed_research["id"] == research_run_id
        with pytest.raises(ImmutableRecordConflict, match="assumptions_json"):
            await create_research_run(
                engine,
                run_key="h117-v1-confirmation",
                model_spec_id=model_spec_id,
                data_fingerprint="candles:sha256:one",
                code_revision="abc123",
                split={"development": ["2020-01-01", "2022-12-31"]},
                assumptions={"spread_stress": "1.0"},
                started_ts=_dt(2026, 1, 1),
                singleton_for_model=True,
            )
        with pytest.raises(ImmutableRecordConflict, match="one confirmation run"):
            await create_research_run(
                engine,
                run_key="h117-v1-shifted-confirmation",
                model_spec_id=model_spec_id,
                data_fingerprint="candles:sha256:two",
                code_revision="abc123",
                split={"development": ["2021-01-01", "2023-12-31"]},
                assumptions={"spread_stress": "1.5"},
                started_ts=_dt(2026, 1, 2),
                singleton_for_model=True,
            )

        with pytest.raises(IllegalLifecycleTransition, match="passed research run"):
            await transition_model_lifecycle(
                engine,
                model_spec_id=model_spec_id,
                to_status="shadow",
                reason="too early",
                actor="test",
            )

        completed = await complete_research_run(
            engine,
            run_key="h117-v1-confirmation",
            status="passed",
            metrics={"net_sharpe": "0.81"},
            diagnostics={"lookahead_findings": 0},
            finished_ts=_dt(2026, 1, 2),
        )
        assert completed["status"] == "passed"
        completed_replay = await complete_research_run(
            engine,
            run_key="h117-v1-confirmation",
            status="passed",
            metrics={"net_sharpe": "0.81"},
            diagnostics={"lookahead_findings": 0},
        )
        assert completed_replay["finished_ts"] == _dt(2026, 1, 2)
        with pytest.raises(ImmutableRecordConflict, match="metrics_json"):
            await complete_research_run(
                engine,
                run_key="h117-v1-confirmation",
                status="passed",
                metrics={"net_sharpe": "1.25"},
                diagnostics={"lookahead_findings": 0},
            )

        with pytest.raises(IllegalLifecycleTransition, match="shadow lifecycle"):
            await create_shadow_run(
                engine,
                run_key="h117-v1-shadow",
                model_spec_id=model_spec_id,
                research_run_id=research_run_id,
                initial_nav=Decimal("100000"),
                state={"positions": {}, "pending_tranches": []},
            )

        with pytest.raises(ValueError, match="cannot be backfilled"):
            await start_shadow_run(
                engine,
                run_key="h117-v1-backdated-shadow",
                model_spec_id=model_spec_id,
                research_run_id=research_run_id,
                initial_nav=Decimal("100000"),
                state={"positions": {}, "pending_tranches": []},
                reason="should roll back",
                actor="test",
                evidence={"research_run_id": research_run_id},
                started_ts=_dt(2026, 1, 3),
                transition_ts=_dt(2026, 1, 3),
            )
        async with engine.connect() as connection:
            rolled_back_summary = await get_model_summary(
                connection,
                model_spec_id=model_spec_id,
            )
        assert rolled_back_summary is not None
        assert rolled_back_summary["model_spec"]["lifecycle_status"] == "research"
        assert rolled_back_summary["paper_run_count"] == 0

        started = await start_shadow_run(
            engine,
            run_key="h117-v1-shadow",
            model_spec_id=model_spec_id,
            research_run_id=research_run_id,
            initial_nav=Decimal("100000"),
            state={"positions": {}, "pending_tranches": []},
            reason="confirmation gates passed",
            actor="research-reviewer",
            evidence={"research_run_id": research_run_id},
            transition_ts=_dt(2026, 1, 3),
        )
        transition = started["lifecycle_event"]
        shadow = started["paper_run"]
        assert transition["from_status"] == "research"
        paper_run_id = int(shadow["id"])
        replayed_start = await start_shadow_run(
            engine,
            run_key="h117-v1-shadow",
            model_spec_id=model_spec_id,
            research_run_id=research_run_id,
            initial_nav=Decimal("100000"),
            state={"positions": {}, "pending_tranches": []},
            reason="confirmation gates passed",
            actor="research-reviewer",
            evidence={"research_run_id": research_run_id},
        )
        assert replayed_start["paper_run"]["id"] == paper_run_id
        assert replayed_start["lifecycle_event"]["id"] == transition["id"]

        with pytest.raises(ValueError, match="already has active shadow run"):
            await create_shadow_run(
                engine,
                run_key="h117-v1-second-shadow",
                model_spec_id=model_spec_id,
                research_run_id=research_run_id,
                initial_nav=Decimal("100000"),
                state={"positions": {}, "pending_tranches": []},
            )
        with pytest.raises(IntegrityError):
            async with engine.begin() as connection:
                await connection.execute(
                    portfolio_paper_runs.insert().values(
                        run_key="h117-v1-direct-second-shadow",
                        model_spec_id=model_spec_id,
                        research_run_id=research_run_id,
                        started_ts=datetime.now(UTC),
                        status="shadow",
                        initial_nav=Decimal("100000"),
                        state_version=0,
                        state_json={"positions": {}},
                    )
                )
        with pytest.raises(ValueError, match="cannot precede the shadow run start"):
            await checkpoint_shadow_run(engine, **_checkpoint_arguments(paper_run_id, 0))
        await _age_shadow_fixture(engine, paper_run_id, started_ts=_dt(2026, 1, 3))
        future_ts = datetime.now(UTC) + timedelta(days=1)
        with pytest.raises(ValueError, match="ahead of the current server clock"):
            await checkpoint_shadow_run(
                engine,
                paper_run_id=paper_run_id,
                expected_state_version=0,
                decision_key="future-decision",
                asof_ts=future_ts,
                input_hash="d" * 64,
                decision_status="skipped",
                reason="clock test",
                target={},
                diagnostics={},
                state={"positions": {}},
                snapshot={
                    "ts": future_ts,
                    "nav": Decimal("100000"),
                    "cash": Decimal("100000"),
                    "unrealized_pnl": Decimal("0"),
                    "gross_exposure": Decimal("0"),
                    "cumulative_cost": Decimal("0"),
                    "positions": {},
                },
            )

        first_checkpoint = _checkpoint_arguments(
            paper_run_id=paper_run_id,
            state_version=0,
        )
        applied = await checkpoint_shadow_run(engine, **first_checkpoint)
        assert applied["applied"] is True
        assert applied["state_version"] == 1

        replay = await checkpoint_shadow_run(engine, **first_checkpoint)
        assert replay["applied"] is False
        assert replay["decision_id"] == applied["decision_id"]
        assert replay["state_version"] == 1

        conflicting_checkpoint = {
            **first_checkpoint,
            "state": {"positions": {"EUR_USD": "999"}, "pending_tranches": []},
        }
        with pytest.raises(ImmutableRecordConflict, match="different checkpoint content"):
            await checkpoint_shadow_run(engine, **conflicting_checkpoint)

        with pytest.raises(ConcurrentCheckpointError, match="state version is 1"):
            await checkpoint_shadow_run(
                engine,
                paper_run_id=paper_run_id,
                expected_state_version=0,
                decision_key="decision-2026-01-05",
                asof_ts=_dt(2026, 1, 5),
                input_hash="b" * 64,
                decision_status="skipped",
                reason="missing connected graph",
                target={},
                diagnostics={"eligible": False},
                state=first_checkpoint["state"],
                snapshot={
                    **first_checkpoint["snapshot"],
                    "ts": _dt(2026, 1, 5, 22, 5),
                },
            )

        second_state = {
            "positions": {"EUR_USD": "10000"},
            "pending_tranches": ["tranche-2"],
            "last_candle": "2026-01-05T22:00:00Z",
        }
        await checkpoint_shadow_run(
            engine,
            paper_run_id=paper_run_id,
            expected_state_version=1,
            decision_key="decision-2026-01-05",
            asof_ts=_dt(2026, 1, 5),
            input_hash="b" * 64,
            decision_status="skipped",
            reason="missing connected graph",
            target={},
            diagnostics={"eligible": False},
            state=second_state,
            snapshot={
                "ts": _dt(2026, 1, 5, 22, 5),
                "nav": Decimal("100009"),
                "cash": Decimal("99990"),
                "unrealized_pnl": Decimal("19"),
                "gross_exposure": Decimal("11000"),
                "cumulative_cost": Decimal("1"),
                "positions": {"EUR_USD": "10000"},
            },
        )

        async with engine.connect() as connection:
            restored = await load_shadow_run_state(connection, run_key="h117-v1-shadow")
            status = await get_shadow_run_status(connection, paper_run_id=paper_run_id)
            summary = await get_model_summary(connection, model_spec_id=model_spec_id)
        assert restored is not None
        assert restored["state_version"] == 2
        assert restored["state"] == second_state
        assert restored["latest_snapshot"]["nav"] == Decimal("100009.00000000")
        assert status is not None
        assert status["decision_count"] == 2
        assert status["target_decision_count"] == 1
        assert status["fill_count"] == 1
        assert status["financing_event_count"] == 1
        assert summary is not None
        assert summary["model_spec"]["lifecycle_status"] == "shadow"
        assert summary["passed_research_run_count"] == 1
        assert summary["research_runs"][0]["id"] == research_run_id
        assert summary["paper_runs"][0]["id"] == paper_run_id
        async with engine.connect() as connection:
            identity = await get_model_spec_by_identity(
                connection,
                model_key="h117",
                version="v1",
            )
        assert identity is not None
        assert identity["id"] == model_spec_id

        await _assert_forecast_and_rate_evidence(engine, model_spec_id)

        with pytest.raises(IllegalLifecycleTransition, match="human_approved"):
            await transition_model_lifecycle(
                engine,
                model_spec_id=model_spec_id,
                to_status="practice",
                reason="missing explicit evidence",
                actor="human-reviewer",
                evidence={},
            )
        with pytest.raises(IllegalLifecycleTransition, match="forward duration is 2"):
            await transition_model_lifecycle(
                engine,
                model_spec_id=model_spec_id,
                to_status="practice",
                reason="insufficient forward evidence",
                actor="human-reviewer",
                evidence=_practice_evidence(),
            )

        next_version = 2
        for offset in range(38):
            decision_ts = _dt(2026, 1, 6) + timedelta(days=offset)
            state = {
                "positions": {"EUR_USD": "10000"},
                "pending_tranches": [],
                "last_candle": decision_ts.isoformat(),
            }
            await checkpoint_shadow_run(
                engine,
                paper_run_id=paper_run_id,
                expected_state_version=next_version,
                decision_key=f"decision-forward-{offset:02d}",
                asof_ts=decision_ts,
                input_hash=f"{offset:064x}",
                decision_status="target",
                reason=None,
                target={"EUR_USD": "10000"},
                diagnostics={"eligible": True},
                state=state,
                snapshot={
                    "ts": decision_ts + timedelta(minutes=5),
                    "nav": Decimal("100010") + offset,
                    "cash": Decimal("99990"),
                    "unrealized_pnl": Decimal("20") + offset,
                    "gross_exposure": Decimal("11000"),
                    "cumulative_cost": Decimal("1"),
                    "positions": {"EUR_USD": "10000"},
                },
            )
            next_version += 1

        final_decision_ts = _dt(2026, 3, 10)
        await checkpoint_shadow_run(
            engine,
            paper_run_id=paper_run_id,
            expected_state_version=next_version,
            decision_key="decision-forward-final",
            asof_ts=final_decision_ts,
            input_hash="f" * 64,
            decision_status="target",
            reason=None,
            target={"EUR_USD": "10000"},
            diagnostics={"eligible": True},
            state={
                "positions": {"EUR_USD": "10000"},
                "pending_tranches": [],
                "last_candle": final_decision_ts.isoformat(),
            },
            snapshot={
                "ts": final_decision_ts + timedelta(minutes=5),
                "nav": Decimal("100100"),
                "cash": Decimal("100080"),
                "unrealized_pnl": Decimal("20"),
                "gross_exposure": Decimal("11000"),
                "cumulative_cost": Decimal("2"),
                "positions": {"EUR_USD": "10000"},
            },
        )

        await transition_model_lifecycle(
            engine,
            model_spec_id=model_spec_id,
            to_status="practice",
            reason="60-day forward gates passed",
            actor="human-reviewer",
            evidence=_practice_evidence(),
            ts=_dt(2026, 3, 10),
        )
        with pytest.raises(IllegalLifecycleTransition, match="lifecycle is 'practice'"):
            await checkpoint_shadow_run(
                engine,
                paper_run_id=paper_run_id,
                expected_state_version=next_version + 1,
                decision_key="decision-after-promotion",
                asof_ts=_dt(2026, 3, 11),
                input_hash="e" * 64,
                decision_status="target",
                reason=None,
                target={"EUR_USD": "10000"},
                diagnostics={"eligible": True},
                state={"positions": {"EUR_USD": "10000"}},
                snapshot={
                    "ts": _dt(2026, 3, 11, 22, 5),
                    "nav": Decimal("100101"),
                    "cash": Decimal("100080"),
                    "unrealized_pnl": Decimal("21"),
                    "gross_exposure": Decimal("11000"),
                    "cumulative_cost": Decimal("2"),
                    "positions": {"EUR_USD": "10000"},
                },
            )
        promoted_run = await finish_shadow_run(
            engine,
            run_key="h117-v1-shadow",
            status="promoted",
            ended_ts=_dt(2026, 3, 10, 23),
        )
        assert promoted_run["status"] == "promoted"
        await transition_model_lifecycle(
            engine,
            model_spec_id=model_spec_id,
            to_status="retired",
            reason="end of test",
            actor="human-reviewer",
            ts=_dt(2026, 4, 1),
        )
        with pytest.raises(IllegalLifecycleTransition, match="cannot transition"):
            await transition_model_lifecycle(
                engine,
                model_spec_id=model_spec_id,
                to_status="shadow",
                reason="cannot reopen a frozen retired version",
                actor="test",
            )
        await _assert_rejection_and_retirement_path(engine)
    finally:
        await engine.dispose()


async def _assert_forecast_and_rate_evidence(engine, model_spec_id: int) -> None:
    forecast = await record_forecast(
        engine,
        model_spec_id=model_spec_id,
        model_name="har_range",
        target_key="EUR_USD",
        asof_ts=_dt(2026, 1, 4),
        horizon="1d",
        input_hash="c" * 64,
        prediction=Decimal("0.0075"),
        metadata={"fit_end": "2026-01-04"},
    )
    replay = await record_forecast(
        engine,
        model_spec_id=model_spec_id,
        model_name="har_range",
        target_key="EUR_USD",
        asof_ts=_dt(2026, 1, 4),
        horizon="1d",
        input_hash="c" * 64,
        prediction=Decimal("0.0075"),
        metadata={"fit_end": "2026-01-04"},
    )
    assert replay["id"] == forecast["id"]
    with pytest.raises(ImmutableRecordConflict, match="prediction"):
        await record_forecast(
            engine,
            model_spec_id=model_spec_id,
            model_name="har_range",
            target_key="EUR_USD",
            asof_ts=_dt(2026, 1, 4),
            horizon="1d",
            input_hash="c" * 64,
            prediction=Decimal("0.0099"),
        )

    outcome = await record_forecast_outcome(
        engine,
        forecast_id=int(forecast["id"]),
        realized=Decimal("0.0060"),
    )
    outcome_replay = await record_forecast_outcome(
        engine,
        forecast_id=int(forecast["id"]),
        realized=Decimal("0.0060"),
    )
    assert outcome_replay["id"] == outcome["id"]
    with pytest.raises(ImmutableRecordConflict, match="different realized"):
        await record_forecast_outcome(
            engine,
            forecast_id=int(forecast["id"]),
            realized=Decimal("0.0100"),
        )

    first_rate = await record_rate_observation(
        engine,
        currency="eur",
        observation_ts=_dt(2026, 1, 1),
        published_ts=_dt(2026, 1, 2),
        tenor="overnight",
        rate=Decimal("0.0200"),
        source="test-central-bank",
        revision_key="initial",
    )
    await record_rate_observation(
        engine,
        currency="EUR",
        observation_ts=_dt(2026, 1, 1),
        published_ts=_dt(2026, 1, 4),
        tenor="overnight",
        rate=Decimal("0.0210"),
        source="test-central-bank",
        revision_key="revision-1",
    )
    replayed_rate = await record_rate_observation(
        engine,
        currency="EUR",
        observation_ts=_dt(2026, 1, 1),
        published_ts=_dt(2026, 1, 2),
        tenor="overnight",
        rate=Decimal("0.0200"),
        source="test-central-bank",
        revision_key="initial",
    )
    assert replayed_rate["id"] == first_rate["id"]
    with pytest.raises(ImmutableRecordConflict, match="different value"):
        await record_rate_observation(
            engine,
            currency="EUR",
            observation_ts=_dt(2026, 1, 1),
            published_ts=_dt(2026, 1, 2),
            tenor="overnight",
            rate=Decimal("0.0300"),
            source="test-central-bank",
            revision_key="initial",
        )

    async with engine.connect() as connection:
        before_revision = await list_rates_available_as_of(
            connection,
            asof_ts=_dt(2026, 1, 3),
        )
        after_revision = await list_rates_available_as_of(
            connection,
            asof_ts=_dt(2026, 1, 5),
        )
        coverage = await get_rate_coverage(
            connection,
            currencies=("EUR", "JPY"),
            source="test-central-bank",
        )
    assert before_revision[0]["rate"] == Decimal("0.0200000000")
    assert after_revision[0]["rate"] == Decimal("0.0210000000")

    financing = await record_financing_observation(
        engine,
        instrument="EUR_USD",
        observation_ts=_dt(2026, 1, 1),
        published_ts=_dt(2026, 1, 2),
        long_rate=Decimal("0.031"),
        short_rate=Decimal("-0.041"),
        financing_days={"MONDAY": 1, "WEDNESDAY": 3},
        source="oanda-v20",
        revision_key="initial",
    )
    replayed_financing = await record_financing_observation(
        engine,
        instrument="EUR_USD",
        observation_ts=_dt(2026, 1, 1),
        published_ts=_dt(2026, 1, 2),
        long_rate=Decimal("0.031"),
        short_rate=Decimal("-0.041"),
        financing_days={"WEDNESDAY": 3, "MONDAY": 1},
        source="oanda-v20",
        revision_key="initial",
    )
    assert replayed_financing["id"] == financing["id"]
    async with engine.connect() as connection:
        available_financing = await list_financing_available_as_of(
            connection,
            asof_ts=_dt(2026, 1, 2),
            instruments=("EUR_USD",),
            source="oanda-v20",
        )
    assert available_financing[0]["long_rate"] == Decimal("0.0310000000")
    assert available_financing[0]["financing_days_json"] == {
        "MONDAY": 1,
        "WEDNESDAY": 3,
    }
    assert coverage[0]["currency"] == "EUR"
    assert coverage[0]["observation_count"] == 2
    assert coverage[1] == {
        "currency": "JPY",
        "observation_count": 0,
        "min_observation_ts": None,
        "min_published_ts": None,
        "max_published_ts": None,
    }


async def _assert_rejection_and_retirement_path(engine) -> None:
    rejected = await register_model_spec(
        engine,
        model_key="h117",
        version="rejected-v2",
        code_revision="def456",
        config={"momentum_weight": 1},
        universe=["EUR_USD", "USD_JPY"],
        actor="test",
        created_ts=_dt(2026, 1, 1),
    )
    model_spec_id = int(rejected["id"])
    await transition_model_lifecycle(
        engine,
        model_spec_id=model_spec_id,
        to_status="rejected",
        reason="confirmation gate failed",
        actor="research-reviewer",
        ts=_dt(2026, 1, 2),
    )
    with pytest.raises(IllegalLifecycleTransition, match="cannot transition"):
        await transition_model_lifecycle(
            engine,
            model_spec_id=model_spec_id,
            to_status="shadow",
            reason="rejected versions cannot reopen",
            actor="test",
            ts=_dt(2026, 1, 3),
        )
    retired = await transition_model_lifecycle(
        engine,
        model_spec_id=model_spec_id,
        to_status="retired",
        reason="archive rejected version",
        actor="research-reviewer",
        ts=_dt(2026, 1, 3),
    )
    assert retired["from_status"] == "rejected"


def _checkpoint_arguments(paper_run_id: int, state_version: int) -> dict:
    state = {
        "positions": {"EUR_USD": "10000"},
        "pending_tranches": ["tranche-2"],
        "last_candle": "2026-01-04T22:00:00Z",
    }
    return {
        "paper_run_id": paper_run_id,
        "expected_state_version": state_version,
        "decision_key": "decision-2026-01-04",
        "asof_ts": _dt(2026, 1, 4),
        "input_hash": "a" * 64,
        "decision_status": "target",
        "reason": None,
        "target": {"EUR_USD": "10000"},
        "diagnostics": {"connected": True},
        "state": state,
        "fills": (
            {
                "fill_key": "fill-2026-01-04-EUR_USD",
                "instrument": "EUR_USD",
                "side": "buy",
                "units": Decimal("10000"),
                "price": Decimal("1.1001"),
                "ts": _dt(2026, 1, 4, 22, 1),
                "spread_cost": Decimal("1"),
                "slippage_cost": Decimal("0"),
                "commission": Decimal("0"),
                "realized_pnl": Decimal("0"),
                "quote_home_conversion": Decimal("1"),
                "reason": "rebalance",
                "metadata": {"quote_ts": "2026-01-04T22:01:00Z"},
            },
        ),
        "financing": (
            {
                "event_key": "financing-2026-01-04-EUR_USD",
                "instrument": "EUR_USD",
                "ts": _dt(2026, 1, 4, 22, 2),
                "amount": Decimal("-0.25"),
                "quote_home_conversion": Decimal("1"),
                "source": {"rate_vintage": "initial"},
            },
        ),
        "snapshot": {
            "ts": _dt(2026, 1, 4, 22, 5),
            "nav": Decimal("99999"),
            "cash": Decimal("99990"),
            "unrealized_pnl": Decimal("9"),
            "gross_exposure": Decimal("11000"),
            "cumulative_cost": Decimal("1"),
            "positions": {"EUR_USD": "10000"},
        },
    }


def _practice_evidence() -> dict:
    return {
        "human_approved": True,
        "on_time_ratio": "0.97",
        "duplicate_count": 0,
        "unreconciled_restart_count": 0,
        "risk_limit_breach_count": 0,
        "exposure_cost_checks_passed": True,
    }


async def _age_shadow_fixture(engine, paper_run_id: int, *, started_ts: datetime) -> None:
    """Age only a disposable test row; production registration forbids this backfill."""

    async with engine.begin() as connection:
        await connection.execute(
            update(portfolio_paper_runs)
            .where(portfolio_paper_runs.c.id == paper_run_id)
            .values(started_ts=started_ts)
        )


def _dt(year: int, month: int, day: int, hour: int = 22, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def _alembic_config(database_url: str) -> Config:
    config = Config(Path("alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    return config
