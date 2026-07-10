import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from harbor_bot.config.defaults import load_default_config
from harbor_bot.feed.candles import ClosedCandle
from harbor_bot.paper_engine.engine import ShadowPaperEngine
from harbor_bot.paper_engine.models import PaperEngineConfig, PaperVariant
from harbor_bot.strategy.core import StrategyResult
from harbor_bot.strategy.models import (
    InstrumentRules,
    LevelName,
    MarketEntrySetup,
    StrategyDecision,
    strategy_config_from_defaults,
)


def test_shadow_engine_runs_active_variants_independently_on_same_closed_stream() -> None:
    seen_fvg_windows: list[int] = []

    def evaluator(day_state, candle, *, config, candle_history, risk_context, **kwargs):
        assert candle_history[-1] == candle
        assert risk_context.spread_pips == Decimal("0.8")
        seen_fvg_windows.append(config.fvg_window)
        if candle.ts == datetime(2026, 1, 15, 14, 0, tzinfo=UTC):
            setup = MarketEntrySetup(
                ts=candle.ts,
                instrument="EUR_USD",
                side="long",
                level_name=LevelName.ASIA_LOW,
                entry_reference=candle.c,
                stop=Decimal("1.0990"),
                target=Decimal("1.1020"),
                risk=Decimal("0.0010"),
                units=Decimal("10000"),
            )
            return StrategyResult(
                state=replace(
                    day_state,
                    has_open_position=True,
                    trades_taken=day_state.trades_taken + 1,
                ),
                decisions=[
                    StrategyDecision(
                        kind="market_entry",
                        ts=candle.ts,
                        payload={"setup": setup},
                    )
                ],
            )
        return StrategyResult(state=day_state, decisions=[])

    engine = ShadowPaperEngine(
        variants=(
            PaperVariant(id=1, label="trial-1", params={"fvg_window": 7}, source_trial_id=1),
            PaperVariant(id=2, label="trial-2", params={"fvg_window": 11}, source_trial_id=2),
        ),
        base_strategy_config=strategy_config_from_defaults(load_default_config()),
        instrument_rules=_rules(),
        paper_config=PaperEngineConfig(),
        strategy_evaluator=evaluator,
    )

    trades = engine.run(_trade_candles())

    assert {trade.variant_id for trade in trades} == {1, 2}
    assert {trade.exit_reason for trade in trades} == {"take_profit"}
    assert all(trade.entry_price == Decimal("1.10005") for trade in trades)
    assert all(trade.pnl == Decimal("19.50000") for trade in trades)
    assert 7 in seen_fvg_windows
    assert 11 in seen_fvg_windows


def test_shadow_engine_rejects_incomplete_candles() -> None:
    engine = ShadowPaperEngine(
        variants=(PaperVariant(id=1, label="trial-1", params={}, source_trial_id=1),),
        base_strategy_config=strategy_config_from_defaults(load_default_config()),
        instrument_rules=_rules(),
        paper_config=PaperEngineConfig(),
    )

    with pytest.raises(ValueError, match="closed candles only"):
        engine.process_candle(_candle("2026-01-15T14:30:00+00:00", complete=False))


def test_shadow_engine_ignores_retired_variants() -> None:
    retired = PaperVariant(id=1, label="trial-1", params={}, source_trial_id=1)
    object.__setattr__(retired, "status", "retired")
    calls = 0

    def evaluator(day_state, candle, **kwargs):
        nonlocal calls
        calls += 1
        return StrategyResult(state=day_state, decisions=[])

    engine = ShadowPaperEngine(
        variants=(retired,),
        base_strategy_config=strategy_config_from_defaults(load_default_config()),
        instrument_rules=_rules(),
        paper_config=PaperEngineConfig(),
        strategy_evaluator=evaluator,
    )

    assert engine.run(_trade_candles()) == ()
    assert calls == 0


def test_shadow_engine_dispatches_configured_time_stop_exit() -> None:
    engine = ShadowPaperEngine(
        variants=(
            PaperVariant(
                id=1,
                label="time-stop",
                params={"exit_mode": "time_stop", "time_stop_minutes": 1},
                source_trial_id=1,
            ),
        ),
        base_strategy_config=strategy_config_from_defaults(load_default_config()),
        instrument_rules=_rules(),
        paper_config=PaperEngineConfig(),
        strategy_evaluator=_far_entry_evaluator,
    )
    candles = (
        _candle("2026-01-15T14:00:00+00:00"),
        _candle("2026-01-15T14:01:00+00:00"),
        _candle("2026-01-15T14:02:00+00:00"),
    )

    trades = engine.run(candles)

    assert len(trades) == 1
    assert trades[0].exit_reason == "time_stop"
    assert trades[0].exit_ts == candles[-1].ts


def test_shadow_engine_books_open_position_at_day_rollover() -> None:
    day_one = datetime(2026, 1, 15, 13, 30, tzinfo=UTC)
    day_two = datetime(2026, 1, 16, 13, 30, tzinfo=UTC)
    entered = False

    def evaluator(day_state, candle, **kwargs):
        nonlocal entered
        if not entered:
            entered = True
            setup = _far_setup(candle.ts)
            return StrategyResult(
                state=replace(day_state, has_open_position=True, trades_taken=1),
                decisions=[
                    StrategyDecision(kind="market_entry", ts=candle.ts, payload={"setup": setup})
                ],
            )
        return StrategyResult(state=day_state, decisions=[])

    engine = _engine(evaluator)
    candles = (
        _candle(day_one.isoformat()),
        _candle((day_one + timedelta(minutes=1)).isoformat()),
        _candle(day_two.isoformat()),
    )

    trades = engine.run(candles)

    assert len(trades) == 1
    assert trades[0].exit_reason == "day_rollover"
    assert trades[0].exit_ts == candles[1].ts


def test_shadow_engine_carries_previous_day_high_low_into_session_levels() -> None:
    seen: list[tuple[date, object]] = []

    def evaluator(day_state, candle, *, session_levels, **kwargs):
        if candle.ts.hour == 14 and candle.ts.minute == 30:
            seen.append((day_state.trading_date, session_levels))
        return StrategyResult(state=day_state, decisions=[])

    engine = _engine(evaluator)
    candles = (
        _candle("2026-01-15T01:00:00+00:00", high="1.1100", low="1.0900"),
        _candle("2026-01-15T04:59:00+00:00", high="1.1200", low="1.0800"),
        _candle("2026-01-15T07:00:00+00:00", high="1.1050", low="1.0950"),
        _candle("2026-01-15T09:59:00+00:00", high="1.1060", low="1.0940"),
        _candle("2026-01-15T14:30:00+00:00", high="1.1070", low="1.0930"),
        _candle("2026-01-16T01:00:00+00:00", high="1.2100", low="1.1900"),
        _candle("2026-01-16T04:59:00+00:00", high="1.2200", low="1.1800"),
        _candle("2026-01-16T07:00:00+00:00", high="1.2050", low="1.1950"),
        _candle("2026-01-16T09:59:00+00:00", high="1.2060", low="1.1940"),
        _candle("2026-01-16T14:30:00+00:00", high="1.2070", low="1.1930"),
    )

    engine.run(candles)

    assert [trading_date for trading_date, _ in seen] == [
        date(2026, 1, 15),
        date(2026, 1, 16),
    ]
    day_two_levels = seen[1][1]
    assert day_two_levels is not None
    assert day_two_levels.prev_day_high == Decimal("1.1200")
    assert day_two_levels.prev_day_low == Decimal("1.0800")


def test_shadow_engine_ignores_exact_duplicate_and_rejects_conflicting_timestamp() -> None:
    calls = 0

    def evaluator(day_state, candle, **kwargs):
        nonlocal calls
        calls += 1
        return StrategyResult(state=day_state, decisions=[])

    engine = _engine(evaluator)
    candle = _candle("2026-01-15T14:00:00+00:00")

    assert engine.process_candle(candle) == ()
    assert engine.process_candle(candle) == ()
    assert calls == 1
    with pytest.raises(ValueError, match="conflicting duplicate"):
        engine.process_candle(replace(candle, c=Decimal("1.1006")))


def test_shadow_engine_snapshot_round_trip_resumes_open_position_and_deduplicates() -> None:
    variant = PaperVariant(id=1, label="trial-1", params={}, source_trial_id=1)
    first = _candle("2026-01-15T14:00:00+00:00")
    entry = _candle("2026-01-15T14:01:00+00:00")
    target = _candle(
        "2026-01-15T14:02:00+00:00",
        high="1.1600",
        low="1.0990",
        close="1.1500",
    )
    original = _engine(_far_entry_evaluator, variant=variant)
    assert original.run((first, entry)) == ()
    checkpoint = json.loads(json.dumps(original.snapshot()))

    restored = _engine(_far_entry_evaluator, variant=variant, runtime_snapshot=checkpoint)

    assert restored.process_candle(entry) == ()
    trades = restored.process_candle(target)
    assert len(trades) == 1
    assert trades[0].entry_ts == entry.ts
    assert trades[0].exit_reason == "take_profit"


def test_shadow_engine_rolls_back_whole_batch_when_evaluation_fails() -> None:
    should_fail = True
    seen: list[datetime] = []

    def evaluator(day_state, candle, **kwargs):
        nonlocal should_fail
        seen.append(candle.ts)
        if should_fail and candle.ts.minute == 1:
            raise RuntimeError("evaluation failed")
        return StrategyResult(state=day_state, decisions=[])

    engine = _engine(evaluator)
    candles = (
        _candle("2026-01-15T14:00:00+00:00"),
        _candle("2026-01-15T14:01:00+00:00"),
    )
    with pytest.raises(RuntimeError, match="evaluation failed"):
        engine.run(candles)

    should_fail = False
    assert engine.run(candles) == ()
    assert seen.count(candles[0].ts) == 2


def _engine(evaluator, *, variant=None, runtime_snapshot=None) -> ShadowPaperEngine:
    return ShadowPaperEngine(
        variants=(variant or PaperVariant(id=1, label="trial-1", params={}, source_trial_id=1),),
        base_strategy_config=strategy_config_from_defaults(load_default_config()),
        instrument_rules=_rules(),
        paper_config=PaperEngineConfig(),
        strategy_evaluator=evaluator,
        runtime_snapshot=runtime_snapshot,
    )


def _far_entry_evaluator(day_state, candle, **kwargs):
    if candle.ts == datetime(2026, 1, 15, 14, 0, tzinfo=UTC):
        return StrategyResult(
            state=replace(day_state, has_open_position=True, trades_taken=1),
            decisions=[
                StrategyDecision(
                    kind="market_entry",
                    ts=candle.ts,
                    payload={"setup": _far_setup(candle.ts)},
                )
            ],
        )
    return StrategyResult(state=day_state, decisions=[])


def _far_setup(ts: datetime) -> MarketEntrySetup:
    return MarketEntrySetup(
        ts=ts,
        instrument="EUR_USD",
        side="long",
        level_name=LevelName.ASIA_LOW,
        entry_reference=Decimal("1.1000"),
        stop=Decimal("1.0500"),
        target=Decimal("1.1500"),
        risk=Decimal("0.0500"),
        units=Decimal("10000"),
    )


def _trade_candles() -> tuple[ClosedCandle, ...]:
    return (
        _candle("2026-01-15T14:00:00+00:00", high="1.1005", low="1.0995", close="1.1000"),
        _candle("2026-01-15T14:01:00+00:00", high="1.1030", low="1.0995", close="1.1025"),
    )


def _candle(
    ts: str,
    *,
    high: str = "1.1010",
    low: str = "1.0990",
    close: str = "1.1005",
    complete: bool = True,
) -> ClosedCandle:
    return ClosedCandle(
        instrument="EUR_USD",
        ts=datetime.fromisoformat(ts),
        o=Decimal("1.1000"),
        h=Decimal(high),
        low=Decimal(low),
        c=Decimal(close),
        volume=100,
        complete=complete,
    )


def _rules() -> InstrumentRules:
    return InstrumentRules(
        instrument="EUR_USD",
        pip_location=-4,
        display_precision=5,
        trade_units_precision=0,
        minimum_trade_size=Decimal("1"),
        unit_step=Decimal("1"),
    )
