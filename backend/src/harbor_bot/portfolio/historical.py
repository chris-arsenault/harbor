from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from math import exp
from statistics import median

from harbor_bot.portfolio.construction import currency_exposures_from_pairs
from harbor_bot.portfolio.core import generate_target
from harbor_bot.portfolio.data import MarketDataSet
from harbor_bot.portfolio.evaluation import PortfolioDay
from harbor_bot.portfolio.models import (
    ClosedDailyPanel,
    DailyPairClose,
    PortfolioTarget,
    values_dict,
)
from harbor_bot.portfolio.panel import estimate_currency_returns
from harbor_bot.portfolio.simulator import (
    ExecutionFill,
    FinancingInput,
    FinancingRate,
    MarketQuote,
    PaperPortfolioState,
    SimulationStep,
    execute_next_quote,
    initial_paper_state,
    liquidate_next_quote,
)
from harbor_bot.portfolio.spec import PortfolioModelSpec
from harbor_bot.portfolio.tranches import (
    TrancheDecision,
    TrancheState,
    advance_tranches,
    initial_tranche_state,
)

FinancingProvider = Callable[
    [PaperPortfolioState, tuple[MarketQuote, ...]],
    FinancingInput | None,
]


@dataclass(frozen=True)
class HistoricalDecision:
    trading_day: str
    target: PortfolioTarget
    tranche: TrancheDecision
    simulation: SimulationStep
    regime: str

    def to_jsonable(self) -> dict[str, object]:
        return {
            "trading_day": self.trading_day,
            "decision_as_of": self.target.as_of.isoformat(),
            "execution_as_of": self.simulation.state.as_of.isoformat()
            if self.simulation.state.as_of is not None
            else None,
            "model_version": self.target.model_version,
            "model_fingerprint": self.target.model_fingerprint,
            "currency_exposures": dict(self.target.currency_exposures),
            "full_pair_target": dict(self.target.pair_weights),
            "tranched_pair_target": dict(self.tranche.target_pair_weights),
            "order_deltas": dict(self.tranche.order_deltas),
            "expected_daily_volatility": self.target.expected_daily_volatility,
            "gross_exposure": self.target.gross_exposure,
            "turnover": self.target.turnover,
            "regime": self.regime,
            "starting_nav_home": self.simulation.starting_nav_home,
            "ending_nav_home": self.simulation.ending_nav_home,
            "market_pnl_home": self.simulation.market_pnl_home,
            "financing_pnl_home": self.simulation.financing_pnl_home,
            "execution_cost_home": self.simulation.execution_cost_home,
            "market_pnl_by_instrument": dict(self.simulation.market_pnl_by_instrument),
            "financing_pnl_by_instrument": dict(self.simulation.financing_pnl_by_instrument),
            "fills": [_fill_jsonable(fill) for fill in self.simulation.fills],
            "resulting_state": self.simulation.state.to_jsonable(),
        }


@dataclass(frozen=True)
class HistoricalRunResult:
    run_label: str
    signal_mode: str
    target_sign: int
    model_version: str
    model_fingerprint: str
    data_fingerprint: str
    financing_mode: str
    initial_nav_home: float
    decisions: tuple[HistoricalDecision, ...]
    performance: tuple[PortfolioDay, ...]
    liquidation: SimulationStep
    final_paper_state: PaperPortfolioState
    final_tranche_state: TrancheState

    @property
    def cost_complete(self) -> bool:
        return self.financing_mode == "broker_point_in_time"

    def to_manifest(self) -> dict[str, object]:
        return {
            "model_version": self.model_version,
            "model_fingerprint": self.model_fingerprint,
            "data_fingerprint": self.data_fingerprint,
            "financing_mode": self.financing_mode,
            "run_label": self.run_label,
            "signal_mode": self.signal_mode,
            "target_sign": self.target_sign,
            "cost_complete": self.cost_complete,
            "initial_nav_home": self.initial_nav_home,
            "decision_count": len(self.decisions),
            "performance_day_count": len(self.performance),
            "from": self.decisions[0].trading_day if self.decisions else None,
            "to": self.decisions[-1].trading_day if self.decisions else None,
            "ending_nav_home": self.final_paper_state.nav_home,
            "forced_liquidation_fill_count": len(self.liquidation.fills),
        }

    def to_audit_jsonable(self) -> dict[str, object]:
        return {
            "manifest": self.to_manifest(),
            "decisions": [decision.to_jsonable() for decision in self.decisions],
            "performance": [_portfolio_day_jsonable(day) for day in self.performance],
            "liquidation": {
                "as_of": _step_as_of(self.liquidation).isoformat(),
                "starting_nav_home": self.liquidation.starting_nav_home,
                "ending_nav_home": self.liquidation.ending_nav_home,
                "market_pnl_home": self.liquidation.market_pnl_home,
                "financing_pnl_home": self.liquidation.financing_pnl_home,
                "execution_cost_home": self.liquidation.execution_cost_home,
                "fills": [_fill_jsonable(fill) for fill in self.liquidation.fills],
                "resulting_state": self.liquidation.state.to_jsonable(),
            },
        }


def run_historical_portfolio(
    dataset: MarketDataSet,
    *,
    spec: PortfolioModelSpec,
    initial_nav_home: float,
    financing_mode: str,
    financing_provider: FinancingProvider | None = None,
    run_label: str = "champion",
    target_sign: int = 1,
    signal_mode: str = "model",
) -> HistoricalRunResult:
    """Run closed-panel decisions and next-quote fills through the paper core.

    The final synchronized market day is reserved for forced liquidation. A
    cost-floor run uses explicit zero rates but is permanently labeled
    incomplete and cannot satisfy the confirmation gate.
    """
    if dataset.model_fingerprint != spec.fingerprint():
        msg = "market dataset model fingerprint does not match the portfolio specification"
        raise ValueError(msg)
    if not dataset.confirmation_ready:
        msg = "historical confirmation requires a dataset with no quality exclusions"
        raise ValueError(msg)
    if financing_mode not in {"broker_point_in_time", "rate_proxy", "cost_floor"}:
        msg = "unsupported historical financing_mode"
        raise ValueError(msg)
    if target_sign not in {-1, 0, 1}:
        msg = "target_sign must be -1, 0, or 1"
        raise ValueError(msg)
    if not run_label.strip():
        msg = "run_label cannot be empty"
        raise ValueError(msg)
    if signal_mode not in {
        "model",
        "residual_reversal",
        "pairwise_momentum",
        "equal_risk_no_alpha",
    }:
        msg = "unsupported historical signal mode"
        raise ValueError(msg)
    if financing_mode in {"broker_point_in_time", "rate_proxy"} and financing_provider is None:
        msg = "point-in-time financing requires an explicit financing provider"
        raise ValueError(msg)
    minimum_days = spec.minimum_history + 3
    if len(dataset.days) < minimum_days:
        msg = f"historical run requires at least {minimum_days} synchronized market days"
        raise ValueError(msg)

    paper_state = initial_paper_state(spec, initial_nav_home=initial_nav_home)
    tranche_state = initial_tranche_state(spec)
    decisions: list[HistoricalDecision] = []
    previous_full_target = None
    forecast_volatility_history: list[float] = []
    panels = tuple(day.panel for day in dataset.days)

    # Two rows remain after the final decision: one for its next-quote fill and
    # one later quote for mandatory end-of-data liquidation.
    for index in range(spec.minimum_history, len(dataset.days) - 2):
        generator_previous = _generator_previous_target(previous_full_target, target_sign)
        generated_target = generate_target(
            spec,
            panels[: index + 1],
            previous_pair_weights=generator_previous,
            signal_mode=signal_mode,
        )
        target = _signed_target(generated_target, target_sign)
        tranche = advance_tranches(tranche_state, target)
        next_quotes = dataset.days[index + 1].opening_quotes
        financing = _financing_input(
            paper_state,
            next_quotes,
            mode=financing_mode,
            provider=financing_provider,
        )
        simulation = execute_next_quote(
            paper_state,
            tranche,
            next_quotes,
            costs=spec.execution,
            financing=financing,
        )
        regime = _point_in_time_regime(
            target.expected_daily_volatility,
            forecast_volatility_history,
        )
        forecast_volatility_history.append(target.expected_daily_volatility)
        decisions.append(
            HistoricalDecision(
                trading_day=dataset.days[index].trading_day.isoformat(),
                target=target,
                tranche=tranche,
                simulation=simulation,
                regime=regime,
            )
        )
        previous_full_target = target.pair_weights
        tranche_state = tranche.next_state
        paper_state = simulation.state

    liquidation_quotes = dataset.days[-1].opening_quotes
    liquidation_financing = _financing_input(
        paper_state,
        liquidation_quotes,
        mode=financing_mode,
        provider=financing_provider,
    )
    liquidation = liquidate_next_quote(
        paper_state,
        liquidation_quotes,
        costs=spec.execution,
        financing=liquidation_financing,
        reason="end_of_data",
    )
    performance = tuple(
        _decision_outcome_day(
            entry=decision.simulation,
            holding=(
                decisions[index + 1].simulation if index + 1 < len(decisions) else liquidation
            ),
            regime=decision.regime,
            include_holding_execution_cost=index + 1 == len(decisions),
        )
        for index, decision in enumerate(decisions)
    )
    return HistoricalRunResult(
        run_label=run_label,
        signal_mode=signal_mode,
        target_sign=target_sign,
        model_version=spec.model_version,
        model_fingerprint=spec.fingerprint(),
        data_fingerprint=dataset.data_fingerprint,
        financing_mode=financing_mode,
        initial_nav_home=initial_nav_home,
        decisions=tuple(decisions),
        performance=performance,
        liquidation=liquidation,
        final_paper_state=liquidation.state,
        final_tranche_state=tranche_state,
    )


def _generator_previous_target(previous, target_sign: int):
    if previous is None or target_sign in {0, 1}:
        return previous
    return tuple((instrument, -weight) for instrument, weight in previous)


def _signed_target(target: PortfolioTarget, target_sign: int) -> PortfolioTarget:
    if target_sign == 1:
        return target
    return PortfolioTarget(
        as_of=target.as_of,
        model_version=target.model_version,
        model_fingerprint=target.model_fingerprint,
        currency_exposures=tuple(
            (currency, exposure * target_sign) for currency, exposure in target.currency_exposures
        ),
        pair_weights=tuple(
            (instrument, weight * target_sign) for instrument, weight in target.pair_weights
        ),
        expected_daily_volatility=(target.expected_daily_volatility if target_sign else 0.0),
        gross_exposure=target.gross_exposure if target_sign else 0.0,
        turnover=target.turnover if target_sign else 0.0,
    )


def _financing_input(
    state: PaperPortfolioState,
    quotes: tuple[MarketQuote, ...],
    *,
    mode: str,
    provider: FinancingProvider | None,
) -> FinancingInput | None:
    if not state.positions:
        return None
    if mode in {"broker_point_in_time", "rate_proxy"}:
        if provider is None:  # guarded at run start; retained for type narrowing
            msg = "point_in_time financing provider is required"
            raise ValueError(msg)
        supplied = provider(state, quotes)
        if supplied is None:
            msg = "point_in_time financing provider returned no input for held positions"
            raise ValueError(msg)
        return supplied
    if state.as_of is None:  # guarded by PaperPortfolioState
        msg = "held positions require a prior paper-state timestamp"
        raise ValueError(msg)
    quote_as_of = quotes[0].as_of
    return FinancingInput(
        from_as_of=state.as_of,
        to_as_of=quote_as_of,
        year_fraction=(quote_as_of - state.as_of).total_seconds() / (365.25 * 86_400),
        rates=tuple(
            FinancingRate(
                instrument=position.instrument,
                long_annualized=0.0,
                short_annualized=0.0,
            )
            for position in state.positions
        ),
    )


def _point_in_time_regime(current: float, history: list[float]) -> str:
    if not history:
        return "warmup"
    return "high_volatility" if current > median(history) else "low_volatility"


def _decision_outcome_day(
    *,
    entry: SimulationStep,
    holding: SimulationStep,
    include_holding_execution_cost: bool,
    regime: str,
) -> PortfolioDay:
    currency_pnl = _currency_factor_pnl(entry, holding)
    execution_cost = Decimal(str(entry.execution_cost_home))
    if include_holding_execution_cost:
        execution_cost += Decimal(str(holding.execution_cost_home))
    opening_nav = Decimal(
        str(entry.starting_nav_home + entry.market_pnl_home + entry.financing_pnl_home)
    )
    return PortfolioDay(
        ts=_step_as_of(holding),
        opening_nav=opening_nav,
        gross_pnl=Decimal(str(holding.market_pnl_home)),
        spread_slippage_cost=execution_cost,
        financing_pnl=Decimal(str(holding.financing_pnl_home)),
        currency_pnl=dict(currency_pnl),
        regime=regime,
    )


def _currency_factor_pnl(
    entry: SimulationStep,
    holding: SimulationStep,
) -> dict[str, Decimal]:
    """Attribute the holding return to latent currency factors, not pair labels."""
    if not entry.state.positions:
        return {}
    if not entry.quotes or not holding.quotes:
        msg = "currency-factor attribution requires entry and holding quote panels"
        raise ValueError(msg)
    prior = _quote_panel(entry.quotes)
    current = _quote_panel(holding.quotes)
    estimate = estimate_currency_returns(prior, current)
    pair_notionals = {quote.instrument: 0.0 for quote in entry.quotes}
    for position in entry.state.positions:
        pair_notionals[position.instrument] = (
            position.units * position.mark_mid * position.quote_to_home
        )
    currency_notionals = currency_exposures_from_pairs(
        pair_notionals,
        currencies=estimate.currencies,
    )
    returns = values_dict(estimate.currency_returns)
    return {
        currency: Decimal(str(notional * (exp(returns[currency]) - 1.0)))
        for currency, notional in currency_notionals.items()
    }


def _quote_panel(quotes: tuple[MarketQuote, ...]) -> ClosedDailyPanel:
    as_of_values = {quote.as_of for quote in quotes}
    if len(as_of_values) != 1:
        msg = "currency-factor quote panel must be synchronized"
        raise ValueError(msg)
    as_of = next(iter(as_of_values))
    return ClosedDailyPanel(
        as_of=as_of,
        closes=tuple(
            DailyPairClose(
                instrument=quote.instrument,
                as_of=as_of,
                close=quote.mid,
            )
            for quote in quotes
        ),
    )


def _step_as_of(step: SimulationStep) -> datetime:
    if step.state.as_of is None:
        msg = "simulation step must have a resulting mark timestamp"
        raise ValueError(msg)
    return step.state.as_of


def _fill_jsonable(fill: ExecutionFill) -> dict[str, object]:
    return {
        "instrument": fill.instrument,
        "as_of": fill.as_of.isoformat(),
        "side": fill.side,
        "units": fill.units,
        "fill_price": fill.fill_price,
        "mid_price": fill.mid_price,
        "spread_cost_home": fill.spread_cost_home,
        "slippage_cost_home": fill.slippage_cost_home,
        "commission_home": fill.commission_home,
        "reason": fill.reason,
    }


def _portfolio_day_jsonable(day: PortfolioDay) -> dict[str, object]:
    return {
        "ts": day.ts.isoformat(),
        "opening_nav": str(day.opening_nav),
        "gross_pnl": str(day.gross_pnl),
        "spread_slippage_cost": str(day.spread_slippage_cost),
        "financing_pnl": str(day.financing_pnl),
        "net_pnl": str(day.net_pnl),
        "net_return": day.net_return,
        "currency_factor_pnl": {
            currency: str(value) for currency, value in sorted(day.currency_pnl.items())
        },
        "regime": day.regime,
        "eligible": day.eligible,
        "decision_observation": day.decision_observation,
    }
