"""Cost-aware, next-quote paper simulator for target-weight decisions."""

from dataclasses import dataclass, replace
from datetime import datetime
from math import isfinite
from typing import Any

from harbor_bot.portfolio.models import utc_timestamp, values_dict
from harbor_bot.portfolio.spec import ExecutionCostSpec, PortfolioModelSpec
from harbor_bot.portfolio.tranches import TrancheDecision, TrancheState


@dataclass(frozen=True)
class MarketQuote:
    instrument: str
    as_of: datetime
    bid: float
    ask: float
    quote_to_home: float
    quote_to_home_gain: float | None = None
    quote_to_home_loss: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", utc_timestamp(self.as_of))
        for field_name in ("bid", "ask", "quote_to_home"):
            value = float(getattr(self, field_name))
            object.__setattr__(self, field_name, value)
            if not isfinite(value) or value <= 0:
                msg = f"quote {field_name} must be finite and positive"
                raise ValueError(msg)
        gain = (
            self.quote_to_home
            if self.quote_to_home_gain is None
            else float(self.quote_to_home_gain)
        )
        loss = (
            self.quote_to_home
            if self.quote_to_home_loss is None
            else float(self.quote_to_home_loss)
        )
        if not isfinite(gain) or gain <= 0 or not isfinite(loss) or loss <= 0:
            msg = "quote gain/loss home conversions must be finite and positive"
            raise ValueError(msg)
        object.__setattr__(self, "quote_to_home_gain", gain)
        object.__setattr__(self, "quote_to_home_loss", loss)
        if self.bid > self.ask:
            msg = "quote bid cannot exceed ask"
            raise ValueError(msg)

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    def convert_quote_pnl(self, amount: float) -> float:
        factor = self.quote_to_home_gain if amount >= 0 else self.quote_to_home_loss
        if factor is None:  # normalized in __post_init__; retained for type narrowing
            msg = "quote conversion factor is unavailable"
            raise ValueError(msg)
        return amount * factor


@dataclass(frozen=True)
class FinancingRate:
    instrument: str
    long_annualized: float
    short_annualized: float
    year_fraction: float | None = None

    def __post_init__(self) -> None:
        for field_name in ("long_annualized", "short_annualized"):
            value = float(getattr(self, field_name))
            object.__setattr__(self, field_name, value)
            if not isfinite(value):
                msg = "financing rates must be finite"
                raise ValueError(msg)
        if self.year_fraction is not None:
            fraction = float(self.year_fraction)
            object.__setattr__(self, "year_fraction", fraction)
            if not isfinite(fraction) or fraction < 0:
                msg = "financing rate year_fraction must be finite and non-negative"
                raise ValueError(msg)


@dataclass(frozen=True)
class FinancingInput:
    """Explicit financing accrual, including any broker-specific multi-day roll."""

    from_as_of: datetime
    to_as_of: datetime
    year_fraction: float
    rates: tuple[FinancingRate, ...]

    def __post_init__(self) -> None:
        start = utc_timestamp(self.from_as_of, field_name="from_as_of")
        end = utc_timestamp(self.to_as_of, field_name="to_as_of")
        rates = tuple(sorted(self.rates, key=lambda item: item.instrument))
        object.__setattr__(self, "from_as_of", start)
        object.__setattr__(self, "to_as_of", end)
        object.__setattr__(self, "year_fraction", float(self.year_fraction))
        object.__setattr__(self, "rates", rates)
        if end <= start:
            msg = "financing interval must move forward in time"
            raise ValueError(msg)
        if not isfinite(self.year_fraction) or self.year_fraction <= 0:
            msg = "financing year_fraction must be finite and positive"
            raise ValueError(msg)
        instruments = [item.instrument for item in rates]
        if len(instruments) != len(set(instruments)):
            msg = "financing instruments must be unique"
            raise ValueError(msg)


@dataclass(frozen=True)
class PaperPosition:
    instrument: str
    units: float
    mark_mid: float
    quote_to_home: float

    def __post_init__(self) -> None:
        for field_name in ("units", "mark_mid", "quote_to_home"):
            value = float(getattr(self, field_name))
            object.__setattr__(self, field_name, value)
            if not isfinite(value):
                msg = f"position {field_name} must be finite"
                raise ValueError(msg)
        if abs(self.units) <= 1e-15:
            msg = "paper position units cannot be zero"
            raise ValueError(msg)
        if self.mark_mid <= 0 or self.quote_to_home <= 0:
            msg = "paper position marks and conversions must be positive"
            raise ValueError(msg)


@dataclass(frozen=True)
class PaperPortfolioState:
    """Replayable MTM state; nav includes P&L settled through ``as_of``."""

    model_version: str
    model_fingerprint: str
    nav_home: float
    positions: tuple[PaperPosition, ...] = ()
    as_of: datetime | None = None

    def __post_init__(self) -> None:
        positions = tuple(sorted(self.positions, key=lambda item: item.instrument))
        object.__setattr__(self, "positions", positions)
        object.__setattr__(self, "nav_home", float(self.nav_home))
        if self.as_of is not None:
            object.__setattr__(self, "as_of", utc_timestamp(self.as_of))
        if not self.model_version or not self.model_fingerprint:
            msg = "paper state requires model identity"
            raise ValueError(msg)
        if not isfinite(self.nav_home) or self.nav_home <= 0:
            msg = "paper state nav_home must be finite and positive"
            raise ValueError(msg)
        instruments = [position.instrument for position in positions]
        if len(instruments) != len(set(instruments)):
            msg = "paper positions must have unique instruments"
            raise ValueError(msg)
        if positions and self.as_of is None:
            msg = "paper positions require an as_of mark timestamp"
            raise ValueError(msg)

    def to_jsonable(self) -> dict[str, Any]:
        return {
            "model_version": self.model_version,
            "model_fingerprint": self.model_fingerprint,
            "nav_home": self.nav_home,
            "as_of": self.as_of.isoformat() if self.as_of is not None else None,
            "positions": [
                {
                    "instrument": position.instrument,
                    "units": position.units,
                    "mark_mid": position.mark_mid,
                    "quote_to_home": position.quote_to_home,
                }
                for position in self.positions
            ],
        }

    @classmethod
    def from_jsonable(cls, payload: dict[str, Any]) -> "PaperPortfolioState":
        as_of = payload.get("as_of")
        return cls(
            model_version=str(payload["model_version"]),
            model_fingerprint=str(payload["model_fingerprint"]),
            nav_home=float(payload["nav_home"]),
            as_of=datetime.fromisoformat(str(as_of)) if as_of is not None else None,
            positions=tuple(
                PaperPosition(
                    instrument=str(item["instrument"]),
                    units=float(item["units"]),
                    mark_mid=float(item["mark_mid"]),
                    quote_to_home=float(item["quote_to_home"]),
                )
                for item in payload.get("positions", [])
            ),
        )


@dataclass(frozen=True)
class ExecutionFill:
    instrument: str
    as_of: datetime
    side: str
    units: float
    fill_price: float
    mid_price: float
    spread_cost_home: float
    slippage_cost_home: float
    commission_home: float
    reason: str = "rebalance"

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", utc_timestamp(self.as_of))
        if self.side not in {"buy", "sell"}:
            msg = "execution fill side must be buy or sell"
            raise ValueError(msg)
        for field_name in (
            "units",
            "fill_price",
            "mid_price",
            "spread_cost_home",
            "slippage_cost_home",
            "commission_home",
        ):
            value = float(getattr(self, field_name))
            object.__setattr__(self, field_name, value)
            if not isfinite(value) or value < 0:
                msg = f"execution fill {field_name} must be finite and non-negative"
                raise ValueError(msg)
        if self.units <= 0 or self.fill_price <= 0 or self.mid_price <= 0:
            msg = "execution fill units and prices must be positive"
            raise ValueError(msg)
        if not self.reason.strip():
            msg = "execution fill reason cannot be empty"
            raise ValueError(msg)

    @property
    def total_cost_home(self) -> float:
        return self.spread_cost_home + self.slippage_cost_home + self.commission_home


@dataclass(frozen=True)
class SimulationStep:
    starting_nav_home: float
    market_pnl_home: float
    financing_pnl_home: float
    execution_cost_home: float
    market_pnl_by_instrument: tuple[tuple[str, float], ...]
    financing_pnl_by_instrument: tuple[tuple[str, float], ...]
    fills: tuple[ExecutionFill, ...]
    state: PaperPortfolioState
    quotes: tuple[MarketQuote, ...] = ()

    def __post_init__(self) -> None:
        market = _freeze_attribution(
            self.market_pnl_by_instrument,
            field_name="market_pnl_by_instrument",
        )
        financing = _freeze_attribution(
            self.financing_pnl_by_instrument,
            field_name="financing_pnl_by_instrument",
        )
        object.__setattr__(self, "market_pnl_by_instrument", market)
        object.__setattr__(self, "financing_pnl_by_instrument", financing)
        quotes = tuple(sorted(self.quotes, key=lambda item: item.instrument))
        object.__setattr__(self, "quotes", quotes)
        if len({quote.instrument for quote in quotes}) != len(quotes):
            msg = "simulation quotes must have unique instruments"
            raise ValueError(msg)
        market_error = abs(sum(value for _, value in market) - self.market_pnl_home)
        if market_error > 1e-10 * max(1.0, abs(self.market_pnl_home)):
            msg = "market P&L attribution must sum to aggregate market P&L"
            raise ValueError(msg)
        financing_error = abs(sum(value for _, value in financing) - self.financing_pnl_home)
        if financing_error > 1e-10 * max(1.0, abs(self.financing_pnl_home)):
            msg = "financing attribution must sum to aggregate financing P&L"
            raise ValueError(msg)

    @property
    def ending_nav_home(self) -> float:
        return self.state.nav_home


def initial_paper_state(
    spec: PortfolioModelSpec,
    *,
    initial_nav_home: float,
) -> PaperPortfolioState:
    return PaperPortfolioState(
        model_version=spec.model_version,
        model_fingerprint=spec.fingerprint(),
        nav_home=initial_nav_home,
    )


def execute_next_quote(
    state: PaperPortfolioState,
    decision: TrancheDecision,
    quotes: tuple[MarketQuote, ...],
    *,
    costs: ExecutionCostSpec,
    financing: FinancingInput | None = None,
) -> SimulationStep:
    """Mark existing risk, accrue explicit financing, then fill at the next quote."""
    _validate_identity(state, decision)
    quote_map, quote_as_of = _validate_quotes(state, decision, quotes)
    positions = {position.instrument: position for position in state.positions}
    starting_nav = state.nav_home

    market_by_instrument = tuple(
        (
            instrument,
            quote_map[instrument].convert_quote_pnl(
                position.units * (quote_map[instrument].mid - position.mark_mid)
            ),
        )
        for instrument, position in sorted(positions.items())
    )
    market_pnl = sum(value for _, value in market_by_instrument)
    financing_by_instrument = _financing_pnl(
        state,
        positions,
        quote_map,
        quote_as_of,
        financing,
    )
    financing_pnl = sum(value for _, value in financing_by_instrument)
    marked_nav = starting_nav + market_pnl + financing_pnl
    if marked_nav <= 0:
        msg = "marked-to-market NAV is non-positive; cannot size target weights"
        raise ValueError(msg)

    target_weights = values_dict(decision.target_pair_weights)
    target_units = {
        instrument: target_weights[instrument] * marked_nav / (quote.mid * quote.quote_to_home)
        for instrument, quote in quote_map.items()
    }
    fills: list[ExecutionFill] = []
    for instrument in decision.next_state.pair_universe:
        quote = quote_map[instrument]
        current_units = positions[instrument].units if instrument in positions else 0.0
        delta = target_units[instrument] - current_units
        if abs(delta) <= 1e-12:
            continue
        side = "buy" if delta > 0 else "sell"
        units = abs(delta)
        slippage_price = quote.mid * costs.slippage_bps / 10_000.0
        fill_price = quote.ask + slippage_price if delta > 0 else quote.bid - slippage_price
        spread_price = quote.ask - quote.mid if delta > 0 else quote.mid - quote.bid
        loss_conversion = quote.quote_to_home_loss
        if loss_conversion is None:  # normalized in MarketQuote
            msg = "loss conversion factor is unavailable"
            raise ValueError(msg)
        spread_cost = units * spread_price * loss_conversion
        slippage_cost = units * slippage_price * loss_conversion
        commission = units * quote.mid * loss_conversion * costs.commission_bps / 10_000.0
        fills.append(
            ExecutionFill(
                instrument=instrument,
                as_of=quote_as_of,
                side=side,
                units=units,
                fill_price=fill_price,
                mid_price=quote.mid,
                spread_cost_home=spread_cost,
                slippage_cost_home=slippage_cost,
                commission_home=commission,
            )
        )
    execution_cost = sum(fill.total_cost_home for fill in fills)
    ending_nav = marked_nav - execution_cost
    if ending_nav <= 0:
        msg = "execution costs exhausted paper NAV"
        raise ValueError(msg)
    next_positions = tuple(
        PaperPosition(
            instrument=instrument,
            units=units,
            mark_mid=quote_map[instrument].mid,
            quote_to_home=quote_map[instrument].quote_to_home,
        )
        for instrument, units in sorted(target_units.items())
        if abs(units) > 1e-12
    )
    next_state = PaperPortfolioState(
        model_version=state.model_version,
        model_fingerprint=state.model_fingerprint,
        nav_home=ending_nav,
        positions=next_positions,
        as_of=quote_as_of,
    )
    return SimulationStep(
        starting_nav_home=starting_nav,
        market_pnl_home=market_pnl,
        financing_pnl_home=financing_pnl,
        execution_cost_home=execution_cost,
        market_pnl_by_instrument=market_by_instrument,
        financing_pnl_by_instrument=financing_by_instrument,
        fills=tuple(fills),
        state=next_state,
        quotes=tuple(quote_map[instrument] for instrument in sorted(quote_map)),
    )


def liquidate_next_quote(
    state: PaperPortfolioState,
    quotes: tuple[MarketQuote, ...],
    *,
    costs: ExecutionCostSpec,
    financing: FinancingInput | None = None,
    reason: str = "end_of_data",
) -> SimulationStep:
    """Force all held pairs flat through the ordinary next-quote execution path."""
    if not reason.strip():
        msg = "liquidation reason cannot be empty"
        raise ValueError(msg)
    if not state.positions:
        if not quotes:
            msg = "liquidation requires at least one synchronized quote"
            raise ValueError(msg)
        instruments = [quote.instrument for quote in quotes]
        if len(instruments) != len(set(instruments)):
            msg = "liquidation quotes must have unique instruments"
            raise ValueError(msg)
        quote_times = {quote.as_of for quote in quotes}
        if len(quote_times) != 1:
            msg = "liquidation quotes must share one synchronized timestamp"
            raise ValueError(msg)
        quote_as_of = next(iter(quote_times))
        if state.as_of is not None and quote_as_of <= state.as_of:
            msg = "liquidation quote must move strictly forward from the prior mark"
            raise ValueError(msg)
        if financing is not None and state.as_of is not None:
            _validate_financing_period(state, quote_as_of, financing)
        return SimulationStep(
            starting_nav_home=state.nav_home,
            market_pnl_home=0.0,
            financing_pnl_home=0.0,
            execution_cost_home=0.0,
            market_pnl_by_instrument=(),
            financing_pnl_by_instrument=(),
            fills=(),
            state=PaperPortfolioState(
                model_version=state.model_version,
                model_fingerprint=state.model_fingerprint,
                nav_home=state.nav_home,
                positions=(),
                as_of=quote_as_of,
            ),
            quotes=tuple(sorted(quotes, key=lambda item: item.instrument)),
        )
    if state.as_of is None:  # guarded by PaperPortfolioState; retained for narrowing
        msg = "liquidation requires a prior marked timestamp"
        raise ValueError(msg)
    supplied: dict[str, MarketQuote] = {}
    for quote in quotes:
        if quote.instrument in supplied:
            msg = "liquidation quotes must have unique instruments"
            raise ValueError(msg)
        supplied[quote.instrument] = quote
    pairs = tuple(position.instrument for position in state.positions)
    missing = tuple(pair for pair in pairs if pair not in supplied)
    if missing:
        msg = f"liquidation quotes missing held instruments: {', '.join(missing)}"
        raise ValueError(msg)
    selected_quotes = tuple(supplied[pair] for pair in pairs)
    empty_state = TrancheState(
        model_version=state.model_version,
        model_fingerprint=state.model_fingerprint,
        pair_universe=pairs,
        next_slot=0,
        tranches=(None, None, None, None, None),
        last_as_of=state.as_of,
    )
    zero_weights = tuple((pair, 0.0) for pair in pairs)
    decision = TrancheDecision(
        as_of=state.as_of,
        replaced_slot=0,
        target_pair_weights=zero_weights,
        order_deltas=zero_weights,
        next_state=empty_state,
    )
    step = execute_next_quote(
        state,
        decision,
        selected_quotes,
        costs=costs,
        financing=financing,
    )
    liquidation_fills = tuple(replace(fill, reason=reason) for fill in step.fills)
    return replace(
        step,
        fills=liquidation_fills,
        quotes=tuple(sorted(quotes, key=lambda item: item.instrument)),
    )


def _validate_identity(state: PaperPortfolioState, decision: TrancheDecision) -> None:
    next_state = decision.next_state
    if state.model_version != next_state.model_version:
        msg = "paper and tranche model versions do not match"
        raise ValueError(msg)
    if state.model_fingerprint != next_state.model_fingerprint:
        msg = "paper and tranche model fingerprints do not match"
        raise ValueError(msg)


def _validate_quotes(
    state: PaperPortfolioState,
    decision: TrancheDecision,
    quotes: tuple[MarketQuote, ...],
) -> tuple[dict[str, MarketQuote], datetime]:
    frozen = tuple(sorted(quotes, key=lambda item: item.instrument))
    expected = decision.next_state.pair_universe
    instruments = tuple(quote.instrument for quote in frozen)
    if instruments != expected:
        msg = "next quotes must cover exactly the decision pair universe"
        raise ValueError(msg)
    as_of_values = {quote.as_of for quote in frozen}
    if len(as_of_values) != 1:
        msg = "next quotes must share one synchronized as_of timestamp"
        raise ValueError(msg)
    quote_as_of = next(iter(as_of_values))
    if quote_as_of <= decision.as_of:
        msg = "fills require a quote strictly after the closed-panel decision"
        raise ValueError(msg)
    if state.as_of is not None and quote_as_of <= state.as_of:
        msg = "paper quotes must move strictly forward from the prior mark"
        raise ValueError(msg)
    return {quote.instrument: quote for quote in frozen}, quote_as_of


def _financing_pnl(
    state: PaperPortfolioState,
    positions: dict[str, PaperPosition],
    quotes: dict[str, MarketQuote],
    quote_as_of: datetime,
    financing: FinancingInput | None,
) -> tuple[tuple[str, float], ...]:
    if not positions:
        if financing is not None and state.as_of is not None:
            _validate_financing_period(state, quote_as_of, financing)
        return ()
    if state.as_of is None:  # guarded by PaperPortfolioState, retained for type narrowing
        msg = "marked positions require a prior state timestamp"
        raise ValueError(msg)
    if financing is None:
        msg = "explicit financing input is required while positions are held"
        raise ValueError(msg)
    _validate_financing_period(state, quote_as_of, financing)
    rates = {rate.instrument: rate for rate in financing.rates}
    if set(rates) != set(positions):
        msg = "financing rates must cover exactly the held instruments"
        raise ValueError(msg)
    pnl: list[tuple[str, float]] = []
    for instrument, position in positions.items():
        quote = quotes[instrument]
        rate = (
            rates[instrument].long_annualized
            if position.units > 0
            else rates[instrument].short_annualized
        )
        notional_home = abs(position.units) * quote.mid * quote.quote_to_home
        year_fraction = (
            financing.year_fraction
            if rates[instrument].year_fraction is None
            else rates[instrument].year_fraction
        )
        if year_fraction is None:  # narrowed above
            msg = "financing year fraction is unavailable"
            raise ValueError(msg)
        pnl.append((instrument, notional_home * rate * year_fraction))
    return tuple(sorted(pnl))


def _validate_financing_period(
    state: PaperPortfolioState,
    quote_as_of: datetime,
    financing: FinancingInput,
) -> None:
    if financing.from_as_of != state.as_of or financing.to_as_of != quote_as_of:
        msg = "financing input must exactly span the prior and current quote marks"
        raise ValueError(msg)


def _freeze_attribution(
    values: tuple[tuple[str, float], ...],
    *,
    field_name: str,
) -> tuple[tuple[str, float], ...]:
    frozen = tuple(sorted((str(name), float(value)) for name, value in values))
    names = [name for name, _ in frozen]
    if len(names) != len(set(names)) or any(not isfinite(value) for _, value in frozen):
        msg = f"{field_name} must have unique names and finite values"
        raise ValueError(msg)
    return frozen
