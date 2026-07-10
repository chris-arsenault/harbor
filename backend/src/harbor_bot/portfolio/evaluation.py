from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True)
class PortfolioDay:
    ts: datetime
    opening_nav: Decimal
    gross_pnl: Decimal
    spread_slippage_cost: Decimal
    financing_pnl: Decimal
    currency_pnl: Mapping[str, Decimal]
    regime: str
    eligible: bool = True
    decision_observation: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "opening_nav", Decimal(str(self.opening_nav)))
        object.__setattr__(self, "gross_pnl", Decimal(str(self.gross_pnl)))
        object.__setattr__(
            self,
            "spread_slippage_cost",
            Decimal(str(self.spread_slippage_cost)),
        )
        object.__setattr__(self, "financing_pnl", Decimal(str(self.financing_pnl)))
        object.__setattr__(
            self,
            "currency_pnl",
            {currency: Decimal(str(value)) for currency, value in self.currency_pnl.items()},
        )
        if self.opening_nav <= 0:
            msg = "opening_nav must be positive"
            raise ValueError(msg)
        if self.spread_slippage_cost < 0:
            msg = "spread_slippage_cost must be non-negative"
            raise ValueError(msg)
        if not self.regime:
            msg = "regime must be non-empty"
            raise ValueError(msg)

    @property
    def net_pnl(self) -> Decimal:
        return self.gross_pnl - self.spread_slippage_cost + self.financing_pnl

    @property
    def net_return(self) -> float:
        return float(self.net_pnl / self.opening_nav)


@dataclass(frozen=True)
class ConfirmationThresholds:
    min_eligible_days: int = 500
    min_regimes: int = 2
    min_annualized_sharpe: float = 0.70
    max_drawdown_fraction: float = 0.15
    max_currency_pnl_concentration: float = 0.40
    cost_stress_multiplier: float = 1.50
    bootstrap_confidence: float = 0.95
    bootstrap_repetitions: int = 2_000
    bootstrap_block_length: int = 10
    bootstrap_seed: int = 11_710

    def __post_init__(self) -> None:
        if self.min_eligible_days <= 0:
            msg = "min_eligible_days must be positive"
            raise ValueError(msg)
        if self.min_regimes <= 0:
            msg = "min_regimes must be positive"
            raise ValueError(msg)
        if self.min_annualized_sharpe < 0:
            msg = "min_annualized_sharpe cannot be negative"
            raise ValueError(msg)
        if not 0 < self.max_drawdown_fraction < 1:
            msg = "max_drawdown_fraction must be between zero and one"
            raise ValueError(msg)
        if not 0 < self.max_currency_pnl_concentration <= 1:
            msg = "max_currency_pnl_concentration must be in (0, 1]"
            raise ValueError(msg)
        if self.cost_stress_multiplier < 1:
            msg = "cost_stress_multiplier must be at least one"
            raise ValueError(msg)
        if not 0 < self.bootstrap_confidence < 1:
            msg = "bootstrap_confidence must be between zero and one"
            raise ValueError(msg)
        if self.bootstrap_repetitions <= 0 or self.bootstrap_block_length <= 0:
            msg = "bootstrap repetitions and block length must be positive"
            raise ValueError(msg)


DEFAULT_CONFIRMATION_THRESHOLDS = ConfirmationThresholds()


@dataclass(frozen=True)
class ConfirmationResult:
    passed: bool
    failures: tuple[str, ...]
    eligible_days: int
    regime_count: int
    total_net_pnl: Decimal
    stressed_net_pnl: Decimal
    annualized_sharpe: float
    max_drawdown_fraction: float
    hac_t_stat: float
    bootstrap_mean_return_ci: tuple[float, float]
    max_currency_pnl_concentration: float
    control_net_pnl: Decimal

    def to_jsonable(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "failures": list(self.failures),
            "eligible_days": self.eligible_days,
            "regime_count": self.regime_count,
            "total_net_pnl": str(self.total_net_pnl),
            "stressed_net_pnl": str(self.stressed_net_pnl),
            "annualized_sharpe": _json_metric(self.annualized_sharpe),
            "max_drawdown_fraction": self.max_drawdown_fraction,
            "hac_t_stat": _json_metric(self.hac_t_stat),
            "bootstrap_mean_return_ci": [
                _json_metric(value) for value in self.bootstrap_mean_return_ci
            ],
            "max_currency_pnl_concentration": self.max_currency_pnl_concentration,
            "control_net_pnl": str(self.control_net_pnl),
        }


def evaluate_confirmation(
    days: Sequence[PortfolioDay],
    *,
    control_net_pnl: Decimal,
    implementation_parity_passed: bool,
    unresolved_findings: Sequence[str] = (),
    thresholds: ConfirmationThresholds = DEFAULT_CONFIRMATION_THRESHOLDS,
) -> ConfirmationResult:
    scored = tuple(sorted((day for day in days if day.eligible), key=lambda day: day.ts))
    eligible_day_count = sum(day.decision_observation for day in scored)
    returns = tuple(day.net_return for day in scored)
    total_net_pnl = sum((day.net_pnl for day in scored), Decimal("0"))
    stressed_net_pnl = sum(
        (
            day.gross_pnl
            + day.financing_pnl
            - day.spread_slippage_cost * Decimal(str(thresholds.cost_stress_multiplier))
            for day in scored
        ),
        Decimal("0"),
    )
    sharpe = annualized_sharpe(returns)
    max_drawdown = max_drawdown_fraction(scored)
    hac_t = newey_west_t_stat(returns)
    bootstrap_ci = moving_block_mean_ci(
        returns,
        confidence=thresholds.bootstrap_confidence,
        repetitions=thresholds.bootstrap_repetitions,
        block_length=thresholds.bootstrap_block_length,
        seed=thresholds.bootstrap_seed,
    )
    concentration = currency_pnl_concentration(scored)
    regime_count = len({day.regime for day in scored if day.decision_observation})
    control_net_pnl = Decimal(str(control_net_pnl))

    failures: list[str] = []
    if eligible_day_count < thresholds.min_eligible_days:
        failures.append("insufficient_eligible_days")
    if regime_count < thresholds.min_regimes:
        failures.append("insufficient_regimes")
    if total_net_pnl <= 0:
        failures.append("non_positive_net_pnl")
    if sharpe < thresholds.min_annualized_sharpe:
        failures.append("sharpe_below_threshold")
    if max_drawdown > thresholds.max_drawdown_fraction:
        failures.append("drawdown_above_threshold")
    if bootstrap_ci[0] <= 0:
        failures.append("bootstrap_mean_not_positive")
    if stressed_net_pnl <= 0:
        failures.append("cost_stress_not_positive")
    if concentration > thresholds.max_currency_pnl_concentration:
        failures.append("currency_pnl_too_concentrated")
    if not implementation_parity_passed:
        failures.append("implementation_parity_failed")
    if unresolved_findings:
        failures.append("unresolved_data_or_lookahead_findings")
    if total_net_pnl <= control_net_pnl:
        failures.append("did_not_beat_control")

    return ConfirmationResult(
        passed=not failures,
        failures=tuple(failures),
        eligible_days=eligible_day_count,
        regime_count=regime_count,
        total_net_pnl=total_net_pnl,
        stressed_net_pnl=stressed_net_pnl,
        annualized_sharpe=sharpe,
        max_drawdown_fraction=max_drawdown,
        hac_t_stat=hac_t,
        bootstrap_mean_return_ci=bootstrap_ci,
        max_currency_pnl_concentration=concentration,
        control_net_pnl=control_net_pnl,
    )


def annualized_sharpe(returns: Sequence[float], *, sessions_per_year: int = 252) -> float:
    if len(returns) < 2:
        return 0.0
    mean = sum(returns) / len(returns)
    variance = sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)
    if variance <= 0:
        return math.inf if mean > 0 else 0.0
    return math.sqrt(sessions_per_year) * mean / math.sqrt(variance)


def max_drawdown_fraction(days: Sequence[PortfolioDay]) -> float:
    if not days:
        return 0.0
    nav = days[0].opening_nav
    high_water = nav
    maximum = Decimal("0")
    for day in days:
        nav = day.opening_nav + day.net_pnl
        high_water = max(high_water, nav)
        if high_water > 0:
            maximum = max(maximum, (high_water - nav) / high_water)
    return float(maximum)


def currency_pnl_concentration(days: Sequence[PortfolioDay]) -> float:
    absolute_by_currency: defaultdict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    for day in days:
        for currency, pnl in day.currency_pnl.items():
            absolute_by_currency[currency] += abs(pnl)
    total = sum(absolute_by_currency.values(), Decimal("0"))
    if total == 0:
        return 0.0
    return float(max(absolute_by_currency.values(), default=Decimal("0")) / total)


def newey_west_t_stat(returns: Sequence[float], *, lag: int | None = None) -> float:
    count = len(returns)
    if count < 2:
        return 0.0
    mean = sum(returns) / count
    centered = tuple(value - mean for value in returns)
    selected_lag = (
        min(count - 1, max(1, int(4 * (count / 100) ** (2 / 9))))
        if lag is None
        else min(count - 1, max(0, lag))
    )
    long_run_variance = sum(value * value for value in centered) / count
    for offset in range(1, selected_lag + 1):
        covariance = (
            sum(centered[index] * centered[index - offset] for index in range(offset, count))
            / count
        )
        weight = 1 - offset / (selected_lag + 1)
        long_run_variance += 2 * weight * covariance
    if long_run_variance <= 0:
        return math.inf if mean > 0 else 0.0
    return mean / math.sqrt(long_run_variance / count)


def moving_block_mean_ci(
    returns: Sequence[float],
    *,
    confidence: float,
    repetitions: int,
    block_length: int,
    seed: int,
) -> tuple[float, float]:
    if not returns:
        return (0.0, 0.0)
    if len(returns) == 1:
        return (returns[0], returns[0])
    rng = random.Random(seed)
    count = len(returns)
    block_length = min(block_length, count)
    sample_means: list[float] = []
    for _ in range(repetitions):
        sample: list[float] = []
        while len(sample) < count:
            start = rng.randrange(count)
            sample.extend(returns[(start + offset) % count] for offset in range(block_length))
        sample_means.append(sum(sample[:count]) / count)
    sample_means.sort()
    tail = (1 - confidence) / 2
    lower_index = max(0, math.floor(tail * repetitions))
    upper_index = min(repetitions - 1, math.ceil((1 - tail) * repetitions) - 1)
    return (sample_means[lower_index], sample_means[upper_index])


def _json_metric(value: float) -> float | str:
    if math.isfinite(value):
        return value
    return "infinity" if value > 0 else "-infinity"
