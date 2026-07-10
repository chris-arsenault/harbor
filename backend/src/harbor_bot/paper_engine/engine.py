from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from harbor_bot.backtester.fills import (
    OpenBacktestPosition,
    force_close_position,
    simulate_exit,
    simulate_market_entry,
)
from harbor_bot.backtester.models import BacktestTrade, entry_setup_from_decision
from harbor_bot.feed.candles import ClosedCandle
from harbor_bot.optimizer.config import apply_params_to_strategy_config
from harbor_bot.paper_engine.models import PaperEngineConfig, PaperVariant, VariantTrade
from harbor_bot.strategy.core import RiskContext, StrategyResult, evaluate_closed_candle
from harbor_bot.strategy.models import (
    Bias,
    DayState,
    InstrumentRules,
    LevelName,
    MarketEntrySetup,
    SessionLevels,
    StrategyConfig,
    SweepState,
)
from harbor_bot.strategy.sessions import (
    compute_session_levels,
    session_windows_for_date,
    trading_date_for_candle,
)

StrategyEvaluator = Callable[..., StrategyResult]


@dataclass(frozen=True)
class PaperEngineCheckpoint:
    """Cheap in-process rollback token; use ``snapshot`` for durable serialization."""

    last_candle: ClosedCandle | None
    runtimes: dict[int, tuple["_VariantRuntime", int]]


class ShadowPaperEngine:
    def __init__(
        self,
        *,
        variants: Iterable[PaperVariant],
        base_strategy_config: StrategyConfig,
        instrument_rules: InstrumentRules,
        paper_config: PaperEngineConfig,
        strategy_evaluator: StrategyEvaluator = evaluate_closed_candle,
        runtime_snapshot: Mapping[str, Any] | None = None,
    ) -> None:
        if base_strategy_config.instrument != instrument_rules.instrument:
            msg = "paper engine strategy config and instrument rules must match"
            raise ValueError(msg)
        self._base_strategy_config = base_strategy_config
        self._instrument_rules = instrument_rules
        self._paper_config = paper_config
        self._fill_config = paper_config.to_backtest_config()
        self._strategy_evaluator = strategy_evaluator
        self._states = {
            variant.id: _VariantRuntime(
                variant=variant,
                strategy_config=apply_params_to_strategy_config(
                    base_strategy_config,
                    dict(variant.params),
                ),
                nav=paper_config.initial_nav,
                day_start_nav=paper_config.initial_nav,
            )
            for variant in variants
            if variant.status == "paper"
        }
        self._last_candle: ClosedCandle | None = None
        if runtime_snapshot is not None:
            self.restore(runtime_snapshot)

    def run(self, candles: Iterable[ClosedCandle]) -> tuple[VariantTrade, ...]:
        checkpoint = self.checkpoint()
        emitted: list[VariantTrade] = []
        try:
            for candle in sorted(candles, key=lambda item: item.ts):
                emitted.extend(self.process_candle(candle))
        except Exception:
            self.rollback(checkpoint)
            raise
        return tuple(emitted)

    def process_candle(self, candle: ClosedCandle) -> tuple[VariantTrade, ...]:
        if not candle.complete:
            msg = "paper engine accepts closed candles only"
            raise ValueError(msg)
        if candle.instrument != self._base_strategy_config.instrument:
            msg = "paper engine candle instrument must match strategy config"
            raise ValueError(msg)
        if self._last_candle is not None:
            if candle.ts < self._last_candle.ts:
                msg = "paper engine candles must be processed in timestamp order"
                raise ValueError(msg)
            if candle.ts == self._last_candle.ts:
                if candle == self._last_candle:
                    return ()
                msg = "paper engine received conflicting duplicate candle timestamp"
                raise ValueError(msg)

        emitted: list[VariantTrade] = []
        for runtime in self._states.values():
            emitted.extend(
                self._process_variant(
                    runtime,
                    candle,
                    previous_candle=self._last_candle,
                )
            )
        self._last_candle = candle
        return tuple(emitted)

    def checkpoint(self) -> PaperEngineCheckpoint:
        """Capture mutable state without copying the full candle history."""
        return PaperEngineCheckpoint(
            last_candle=self._last_candle,
            runtimes={
                variant_id: (replace(runtime), len(runtime.day_history))
                for variant_id, runtime in self._states.items()
            },
        )

    def rollback(self, checkpoint: PaperEngineCheckpoint) -> None:
        """Roll back to a transient checkpoint after processing or persistence fails."""
        restored: dict[int, _VariantRuntime] = {}
        for variant_id, (runtime, history_length) in checkpoint.runtimes.items():
            del runtime.day_history[history_length:]
            restored[variant_id] = runtime
        self._states = restored
        self._last_candle = checkpoint.last_candle

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable checkpoint of every mutable runtime field."""
        return {
            "version": 1,
            "instrument": self._base_strategy_config.instrument,
            "last_candle": _candle_to_snapshot(self._last_candle),
            "variants": [
                _runtime_to_snapshot(runtime) for _, runtime in sorted(self._states.items())
            ],
        }

    def restore(self, snapshot: Mapping[str, Any], *, strict: bool = True) -> None:
        """Restore a checkpoint.

        Strict restoration requires the same active variant ids and parameters.
        Non-strict restoration is useful when a service adds or retires variants:
        compatible runtimes continue while new or changed variants start fresh.
        """
        if int(snapshot.get("version", 0)) != 1:
            msg = "unsupported paper runtime snapshot version"
            raise ValueError(msg)
        if snapshot.get("instrument") != self._base_strategy_config.instrument:
            msg = "paper runtime snapshot instrument does not match engine"
            raise ValueError(msg)

        raw_variants = snapshot.get("variants")
        if not isinstance(raw_variants, list):
            msg = "paper runtime snapshot variants must be a list"
            raise ValueError(msg)
        payloads: dict[int, Mapping[str, Any]] = {}
        for value in raw_variants:
            payload = _mapping(value, label="paper variant runtime")
            variant_id = int(payload.get("variant_id", 0))
            if variant_id <= 0 or variant_id in payloads:
                msg = "paper runtime snapshot has invalid or duplicate variant id"
                raise ValueError(msg)
            payloads[variant_id] = payload

        current_ids = set(self._states)
        snapshot_ids = set(payloads)
        if strict and snapshot_ids != current_ids:
            msg = "paper runtime snapshot variants do not match engine variants"
            raise ValueError(msg)

        restored = dict(self._states)
        for variant_id, payload in payloads.items():
            current = self._states.get(variant_id)
            if current is None:
                continue
            if payload.get("variant_params") != _json_safe(dict(current.variant.params)):
                if strict:
                    msg = f"paper runtime snapshot parameters do not match variant {variant_id}"
                    raise ValueError(msg)
                continue
            restored[variant_id] = _runtime_from_snapshot(current, payload)

        last_candle = _candle_from_snapshot(snapshot.get("last_candle"))
        if (
            last_candle is not None
            and last_candle.instrument != self._base_strategy_config.instrument
        ):
            msg = "paper runtime snapshot candle instrument does not match engine"
            raise ValueError(msg)
        self._states = restored
        self._last_candle = last_candle

    def _process_variant(
        self,
        runtime: "_VariantRuntime",
        candle: ClosedCandle,
        *,
        previous_candle: ClosedCandle | None,
    ) -> tuple[VariantTrade, ...]:
        emitted: list[VariantTrade] = []
        next_trading_date = trading_date_for_candle(candle, runtime.strategy_config)
        if next_trading_date != runtime.trading_date:
            if runtime.position is not None and previous_candle is not None:
                trade = force_close_position(
                    runtime.position,
                    candle=previous_candle,
                    config=self._fill_config,
                    instrument_rules=self._instrument_rules,
                    reason="day_rollover",
                )
                emitted.append(_variant_trade(runtime.variant.id, trade))
                runtime.nav += trade.pnl
            runtime.reset_for_day(next_trading_date)

        runtime.candle_index += 1
        runtime.day_history.append(candle)
        runtime.current_day_high = (
            candle.h
            if runtime.current_day_high is None
            else max(runtime.current_day_high, candle.h)
        )
        runtime.current_day_low = (
            candle.low
            if runtime.current_day_low is None
            else min(runtime.current_day_low, candle.low)
        )
        if runtime.session_levels is None and _is_at_or_after_ny_window(
            candle,
            runtime.trading_date,
            runtime.strategy_config,
        ):
            runtime.session_levels = compute_session_levels(
                runtime.day_history,
                trading_date=runtime.trading_date,
                instrument=runtime.strategy_config.instrument,
                config=runtime.strategy_config,
                prev_day_high=runtime.prev_day_high,
                prev_day_low=runtime.prev_day_low,
            )

        if runtime.pending_entry is not None:
            runtime.position = simulate_market_entry(
                runtime.pending_entry,
                entry_candle=candle,
                config=self._fill_config,
                instrument_rules=self._instrument_rules,
            )
            runtime.pending_entry = None

        if runtime.position is not None:
            runtime.position, trade = simulate_exit(
                runtime.position,
                candle=candle,
                strategy_config=runtime.strategy_config,
                backtest_config=self._fill_config,
                instrument_rules=self._instrument_rules,
                recent_candles=runtime.day_history,
            )
            if trade is not None:
                emitted.append(_variant_trade(runtime.variant.id, trade))
                runtime.nav += trade.pnl
                runtime.position = None
                runtime.day_state = replace(runtime.day_state, has_open_position=False)

        result = self._strategy_evaluator(
            runtime.day_state,
            candle,
            candle_history=list(runtime.day_history),
            candle_index=runtime.candle_index,
            session_levels=runtime.session_levels,
            config=runtime.strategy_config,
            instrument_rules=self._instrument_rules,
            risk_context=RiskContext(
                nav=runtime.nav,
                day_start_nav=runtime.day_start_nav,
                spread_pips=self._paper_config.spread_pips,
                entry_price=candle.c,
            ),
        )
        runtime.day_state = result.state

        for decision in result.decisions:
            if (
                decision.kind == "market_entry"
                and runtime.position is None
                and runtime.pending_entry is None
            ):
                runtime.pending_entry = entry_setup_from_decision(decision)
            elif decision.kind == "flatten":
                runtime.pending_entry = None
                if runtime.position is not None and self._paper_config.force_ny_close:
                    trade = force_close_position(
                        runtime.position,
                        candle=candle,
                        config=self._fill_config,
                        instrument_rules=self._instrument_rules,
                    )
                    emitted.append(_variant_trade(runtime.variant.id, trade))
                    runtime.nav += trade.pnl
                    runtime.position = None
                    runtime.day_state = replace(runtime.day_state, has_open_position=False)

        return tuple(emitted)


@dataclass
class _VariantRuntime:
    variant: PaperVariant
    strategy_config: StrategyConfig
    nav: Decimal
    day_start_nav: Decimal
    trading_date: date | None = None
    candle_index: int = -1
    day_state: DayState | None = None
    session_levels: SessionLevels | None = None
    day_history: list[ClosedCandle] = field(default_factory=list)
    pending_entry: MarketEntrySetup | None = None
    position: OpenBacktestPosition | None = None
    prev_day_high: Decimal | None = None
    prev_day_low: Decimal | None = None
    current_day_high: Decimal | None = None
    current_day_low: Decimal | None = None

    def reset_for_day(self, trading_date: date) -> None:
        self.prev_day_high, self.prev_day_low = self.current_day_high, self.current_day_low
        self.current_day_high = None
        self.current_day_low = None
        self.trading_date = trading_date
        self.candle_index = -1
        self.day_start_nav = self.nav
        self.day_state = DayState(trading_date=trading_date)
        self.session_levels = None
        self.day_history = []
        self.pending_entry = None
        self.position = None


def _variant_trade(variant_id: int, trade: BacktestTrade) -> VariantTrade:
    return VariantTrade(
        variant_id=variant_id,
        side=trade.side,
        units=trade.units,
        entry_price=trade.entry_price,
        entry_ts=trade.entry_ts,
        exit_price=trade.exit_price,
        exit_ts=trade.exit_ts,
        pnl=trade.pnl,
        r_multiple=trade.r_multiple,
        exit_reason=trade.exit_reason,
    )


def _is_at_or_after_ny_window(
    candle: ClosedCandle,
    trading_date: date,
    config: StrategyConfig,
) -> bool:
    windows = session_windows_for_date(trading_date, config)
    return candle.ts.astimezone(UTC) >= windows.ny_trade.start


def _runtime_to_snapshot(runtime: _VariantRuntime) -> dict[str, Any]:
    return {
        "variant_id": runtime.variant.id,
        "variant_params": _json_safe(dict(runtime.variant.params)),
        "nav": str(runtime.nav),
        "day_start_nav": str(runtime.day_start_nav),
        "trading_date": _date_to_snapshot(runtime.trading_date),
        "candle_index": runtime.candle_index,
        "day_state": _day_state_to_snapshot(runtime.day_state),
        "session_levels": _session_levels_to_snapshot(runtime.session_levels),
        "day_history": [_candle_to_snapshot(candle) for candle in runtime.day_history],
        "pending_entry": _entry_setup_to_snapshot(runtime.pending_entry),
        "position": _position_to_snapshot(runtime.position),
        "prev_day_high": _decimal_to_snapshot(runtime.prev_day_high),
        "prev_day_low": _decimal_to_snapshot(runtime.prev_day_low),
        "current_day_high": _decimal_to_snapshot(runtime.current_day_high),
        "current_day_low": _decimal_to_snapshot(runtime.current_day_low),
    }


def _runtime_from_snapshot(
    current: _VariantRuntime,
    payload: Mapping[str, Any],
) -> _VariantRuntime:
    raw_history = payload.get("day_history")
    if not isinstance(raw_history, list):
        msg = "paper variant runtime day_history must be a list"
        raise ValueError(msg)
    day_history = [_required_candle(value) for value in raw_history]
    if any(candle.instrument != current.strategy_config.instrument for candle in day_history):
        msg = "paper variant runtime history instrument does not match variant"
        raise ValueError(msg)
    return _VariantRuntime(
        variant=current.variant,
        strategy_config=current.strategy_config,
        nav=_decimal(payload.get("nav"), label="nav"),
        day_start_nav=_decimal(payload.get("day_start_nav"), label="day_start_nav"),
        trading_date=_date_from_snapshot(payload.get("trading_date")),
        candle_index=int(payload.get("candle_index", -1)),
        day_state=_day_state_from_snapshot(payload.get("day_state")),
        session_levels=_session_levels_from_snapshot(payload.get("session_levels")),
        day_history=day_history,
        pending_entry=_entry_setup_from_snapshot(payload.get("pending_entry")),
        position=_position_from_snapshot(payload.get("position")),
        prev_day_high=_optional_decimal(payload.get("prev_day_high")),
        prev_day_low=_optional_decimal(payload.get("prev_day_low")),
        current_day_high=_optional_decimal(payload.get("current_day_high")),
        current_day_low=_optional_decimal(payload.get("current_day_low")),
    )


def _day_state_to_snapshot(state: DayState | None) -> dict[str, Any] | None:
    if state is None:
        return None
    return {
        "trading_date": state.trading_date.isoformat(),
        "taken_levels": sorted(level.value for level in state.taken_levels),
        "swept_levels": sorted(level.value for level in state.swept_levels),
        "trades_taken": state.trades_taken,
        "has_open_position": state.has_open_position,
        "trading_disabled": state.trading_disabled,
        "active_sweep": _sweep_to_snapshot(state.active_sweep),
    }


def _day_state_from_snapshot(value: Any) -> DayState | None:
    if value is None:
        return None
    payload = _mapping(value, label="day_state")
    trading_date = _date_from_snapshot(payload.get("trading_date"))
    if trading_date is None:
        msg = "paper runtime day_state requires a trading_date"
        raise ValueError(msg)
    return DayState(
        trading_date=trading_date,
        taken_levels=frozenset(
            LevelName(str(item)) for item in _list(payload.get("taken_levels"), "taken_levels")
        ),
        swept_levels=frozenset(
            LevelName(str(item)) for item in _list(payload.get("swept_levels"), "swept_levels")
        ),
        trades_taken=int(payload.get("trades_taken", 0)),
        has_open_position=bool(payload.get("has_open_position", False)),
        trading_disabled=bool(payload.get("trading_disabled", False)),
        active_sweep=_sweep_from_snapshot(payload.get("active_sweep")),
    )


def _sweep_to_snapshot(sweep: SweepState | None) -> dict[str, Any] | None:
    if sweep is None:
        return None
    return {
        "level_name": sweep.level_name.value,
        "level_price": str(sweep.level_price),
        "bias": sweep.bias.value,
        "sweep_extreme": str(sweep.sweep_extreme),
        "swept_ts": sweep.swept_ts.astimezone(UTC).isoformat(),
        "candle_index": sweep.candle_index,
        "fvg_deadline_index": sweep.fvg_deadline_index,
    }


def _sweep_from_snapshot(value: Any) -> SweepState | None:
    if value is None:
        return None
    payload = _mapping(value, label="active_sweep")
    return SweepState(
        level_name=LevelName(str(payload.get("level_name"))),
        level_price=_decimal(payload.get("level_price"), label="level_price"),
        bias=Bias(str(payload.get("bias"))),
        sweep_extreme=_decimal(payload.get("sweep_extreme"), label="sweep_extreme"),
        swept_ts=_datetime_from_snapshot(payload.get("swept_ts"), label="swept_ts"),
        candle_index=int(payload.get("candle_index", -1)),
        fvg_deadline_index=int(payload.get("fvg_deadline_index", -1)),
    )


def _session_levels_to_snapshot(levels: SessionLevels | None) -> dict[str, Any] | None:
    if levels is None:
        return None
    return {
        "trading_date": levels.trading_date.isoformat(),
        "instrument": levels.instrument,
        "asia_high": str(levels.asia_high),
        "asia_low": str(levels.asia_low),
        "london_high": str(levels.london_high),
        "london_low": str(levels.london_low),
        "prev_day_high": _decimal_to_snapshot(levels.prev_day_high),
        "prev_day_low": _decimal_to_snapshot(levels.prev_day_low),
    }


def _session_levels_from_snapshot(value: Any) -> SessionLevels | None:
    if value is None:
        return None
    payload = _mapping(value, label="session_levels")
    trading_date = _date_from_snapshot(payload.get("trading_date"))
    if trading_date is None:
        msg = "paper runtime session_levels requires a trading_date"
        raise ValueError(msg)
    return SessionLevels(
        trading_date=trading_date,
        instrument=str(payload.get("instrument")),
        asia_high=_decimal(payload.get("asia_high"), label="asia_high"),
        asia_low=_decimal(payload.get("asia_low"), label="asia_low"),
        london_high=_decimal(payload.get("london_high"), label="london_high"),
        london_low=_decimal(payload.get("london_low"), label="london_low"),
        prev_day_high=_optional_decimal(payload.get("prev_day_high")),
        prev_day_low=_optional_decimal(payload.get("prev_day_low")),
    )


def _entry_setup_to_snapshot(setup: MarketEntrySetup | None) -> dict[str, Any] | None:
    if setup is None:
        return None
    return {
        "ts": setup.ts.astimezone(UTC).isoformat(),
        "instrument": setup.instrument,
        "side": setup.side,
        "level_name": setup.level_name.value,
        "entry_reference": str(setup.entry_reference),
        "stop": str(setup.stop),
        "target": str(setup.target),
        "risk": str(setup.risk),
        "units": str(setup.units),
    }


def _entry_setup_from_snapshot(value: Any) -> MarketEntrySetup | None:
    if value is None:
        return None
    payload = _mapping(value, label="pending_entry")
    return MarketEntrySetup(
        ts=_datetime_from_snapshot(payload.get("ts"), label="entry ts"),
        instrument=str(payload.get("instrument")),
        side=str(payload.get("side")),
        level_name=LevelName(str(payload.get("level_name"))),
        entry_reference=_decimal(payload.get("entry_reference"), label="entry_reference"),
        stop=_decimal(payload.get("stop"), label="stop"),
        target=_decimal(payload.get("target"), label="target"),
        risk=_decimal(payload.get("risk"), label="risk"),
        units=_decimal(payload.get("units"), label="units"),
    )


def _position_to_snapshot(position: OpenBacktestPosition | None) -> dict[str, Any] | None:
    if position is None:
        return None
    return {
        "setup": _entry_setup_to_snapshot(position.setup),
        "entry_price": str(position.entry_price),
        "entry_ts": position.entry_ts.astimezone(UTC).isoformat(),
        "trailing_stop": _decimal_to_snapshot(position.trailing_stop),
        "extreme": _decimal_to_snapshot(position.extreme),
        "partial_realized": _decimal_to_snapshot(position.partial_realized),
        "remaining_units": _decimal_to_snapshot(position.remaining_units),
    }


def _position_from_snapshot(value: Any) -> OpenBacktestPosition | None:
    if value is None:
        return None
    payload = _mapping(value, label="position")
    setup = _entry_setup_from_snapshot(payload.get("setup"))
    if setup is None:
        msg = "paper runtime position requires an entry setup"
        raise ValueError(msg)
    return OpenBacktestPosition(
        setup=setup,
        entry_price=_decimal(payload.get("entry_price"), label="entry_price"),
        entry_ts=_datetime_from_snapshot(payload.get("entry_ts"), label="entry_ts"),
        trailing_stop=_optional_decimal(payload.get("trailing_stop")),
        extreme=_optional_decimal(payload.get("extreme")),
        partial_realized=_optional_decimal(payload.get("partial_realized")),
        remaining_units=_optional_decimal(payload.get("remaining_units")),
    )


def _candle_to_snapshot(candle: ClosedCandle | None) -> dict[str, Any] | None:
    if candle is None:
        return None
    return {
        "instrument": candle.instrument,
        "ts": candle.ts.astimezone(UTC).isoformat(),
        "o": str(candle.o),
        "h": str(candle.h),
        "low": str(candle.low),
        "c": str(candle.c),
        "volume": candle.volume,
        "complete": candle.complete,
        "bid_o": _decimal_to_snapshot(candle.bid_o),
        "bid_h": _decimal_to_snapshot(candle.bid_h),
        "bid_low": _decimal_to_snapshot(candle.bid_low),
        "bid_c": _decimal_to_snapshot(candle.bid_c),
        "ask_o": _decimal_to_snapshot(candle.ask_o),
        "ask_h": _decimal_to_snapshot(candle.ask_h),
        "ask_low": _decimal_to_snapshot(candle.ask_low),
        "ask_c": _decimal_to_snapshot(candle.ask_c),
    }


def _candle_from_snapshot(value: Any) -> ClosedCandle | None:
    if value is None:
        return None
    payload = _mapping(value, label="candle")
    return ClosedCandle(
        instrument=str(payload.get("instrument")),
        ts=_datetime_from_snapshot(payload.get("ts"), label="candle ts"),
        o=_decimal(payload.get("o"), label="candle open"),
        h=_decimal(payload.get("h"), label="candle high"),
        low=_decimal(payload.get("low"), label="candle low"),
        c=_decimal(payload.get("c"), label="candle close"),
        volume=int(payload.get("volume", 0)),
        complete=bool(payload.get("complete", True)),
        bid_o=_optional_decimal(payload.get("bid_o")),
        bid_h=_optional_decimal(payload.get("bid_h")),
        bid_low=_optional_decimal(payload.get("bid_low")),
        bid_c=_optional_decimal(payload.get("bid_c")),
        ask_o=_optional_decimal(payload.get("ask_o")),
        ask_h=_optional_decimal(payload.get("ask_h")),
        ask_low=_optional_decimal(payload.get("ask_low")),
        ask_c=_optional_decimal(payload.get("ask_c")),
    )


def _required_candle(value: Any) -> ClosedCandle:
    candle = _candle_from_snapshot(value)
    if candle is None:
        msg = "paper runtime day_history cannot contain null candles"
        raise ValueError(msg)
    return candle


def _mapping(value: Any, *, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        msg = f"paper runtime {label} must be an object"
        raise ValueError(msg)
    return value


def _list(value: Any, label: str) -> list[Any]:
    if not isinstance(value, list):
        msg = f"paper runtime {label} must be a list"
        raise ValueError(msg)
    return value


def _decimal(value: Any, *, label: str) -> Decimal:
    if value is None:
        msg = f"paper runtime {label} is required"
        raise ValueError(msg)
    return Decimal(str(value))


def _optional_decimal(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _decimal_to_snapshot(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _date_from_snapshot(value: Any) -> date | None:
    return None if value is None else date.fromisoformat(str(value))


def _date_to_snapshot(value: date | None) -> str | None:
    return None if value is None else value.isoformat()


def _datetime_from_snapshot(value: Any, *, label: str) -> datetime:
    if value is None:
        msg = f"paper runtime {label} is required"
        raise ValueError(msg)
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        msg = f"paper runtime {label} must be timezone-aware"
        raise ValueError(msg)
    return parsed.astimezone(UTC)


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return str(value)
