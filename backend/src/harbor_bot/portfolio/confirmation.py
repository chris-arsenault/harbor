from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from math import floor, isfinite
from typing import Any

from harbor_bot.portfolio.data import MarketDataSet
from harbor_bot.portfolio.evaluation import (
    DEFAULT_CONFIRMATION_THRESHOLDS,
    ConfirmationResult,
    ConfirmationThresholds,
    annualized_sharpe,
    currency_pnl_concentration,
    evaluate_confirmation,
    max_drawdown_fraction,
    newey_west_t_stat,
)
from harbor_bot.portfolio.historical import (
    FinancingProvider,
    HistoricalRunResult,
    run_historical_portfolio,
)
from harbor_bot.portfolio.spec import PortfolioModelSpec


@dataclass(frozen=True)
class ChronologicalSplit:
    decision_count: int
    development_end: int
    validation_end: int

    def __post_init__(self) -> None:
        if self.decision_count < 3:
            msg = "chronological research split requires at least three decisions"
            raise ValueError(msg)
        if not 0 < self.development_end < self.validation_end < self.decision_count:
            msg = "chronological split boundaries must create three non-empty periods"
            raise ValueError(msg)

    @property
    def development_count(self) -> int:
        return self.development_end

    @property
    def validation_count(self) -> int:
        return self.validation_end - self.development_end

    @property
    def confirmation_count(self) -> int:
        return self.decision_count - self.validation_end

    def to_jsonable(self) -> dict[str, int]:
        return {
            "decision_count": self.decision_count,
            "development_start": 0,
            "development_end": self.development_end,
            "development_count": self.development_count,
            "validation_start": self.development_end,
            "validation_end": self.validation_end,
            "validation_count": self.validation_count,
            "confirmation_start": self.validation_end,
            "confirmation_end": self.decision_count,
            "confirmation_count": self.confirmation_count,
        }


@dataclass(frozen=True)
class HistoricalConfirmationReport:
    split: ChronologicalSplit
    result: ConfirmationResult
    financing_mode: str
    model_fingerprint: str
    data_fingerprint: str
    cost_stress_grid: tuple[tuple[str, Decimal], ...]

    def to_jsonable(self) -> dict[str, object]:
        return {
            "split": self.split.to_jsonable(),
            "confirmation": self.result.to_jsonable(),
            "financing_mode": self.financing_mode,
            "cost_complete": self.financing_mode == "broker_point_in_time",
            "model_fingerprint": self.model_fingerprint,
            "data_fingerprint": self.data_fingerprint,
            "cost_stress_grid": {
                multiplier: str(net_pnl) for multiplier, net_pnl in self.cost_stress_grid
            },
        }


@dataclass(frozen=True)
class ConfirmationSuite:
    champion: HistoricalRunResult
    residual_reversal_challenger: HistoricalRunResult
    pairwise_momentum_comparator: HistoricalRunResult
    equal_risk_no_alpha_control: HistoricalRunResult
    sign_flipped_control: HistoricalRunResult
    cash_control: HistoricalRunResult
    report: HistoricalConfirmationReport

    def to_jsonable(self) -> dict[str, Any]:
        return {
            "champion": self.champion.to_manifest(),
            "controls": {
                "equal_risk_no_alpha": self.equal_risk_no_alpha_control.to_manifest(),
                "sign_flipped": self.sign_flipped_control.to_manifest(),
                "cash": self.cash_control.to_manifest(),
            },
            "challengers": {
                "residual_reversal": self.residual_reversal_challenger.to_manifest(),
                "pairwise_momentum": self.pairwise_momentum_comparator.to_manifest(),
            },
            "report": self.report.to_jsonable(),
            "comparison_metrics": {
                "champion": _run_comparison_metrics(self.champion, self.report.split),
                "residual_reversal": _run_comparison_metrics(
                    self.residual_reversal_challenger,
                    self.report.split,
                ),
                "pairwise_momentum": _run_comparison_metrics(
                    self.pairwise_momentum_comparator,
                    self.report.split,
                ),
                "equal_risk_no_alpha": _run_comparison_metrics(
                    self.equal_risk_no_alpha_control,
                    self.report.split,
                ),
                "sign_flipped": _run_comparison_metrics(
                    self.sign_flipped_control,
                    self.report.split,
                ),
                "cash": _run_comparison_metrics(self.cash_control, self.report.split),
            },
        }


def frozen_chronological_split(
    decision_count: int,
    *,
    development_fraction: float = 0.60,
    validation_fraction: float = 0.20,
) -> ChronologicalSplit:
    if not 0 < development_fraction < 1:
        msg = "development_fraction must be between zero and one"
        raise ValueError(msg)
    if not 0 < validation_fraction < 1:
        msg = "validation_fraction must be between zero and one"
        raise ValueError(msg)
    if development_fraction + validation_fraction >= 1:
        msg = "development and validation fractions must leave a confirmation period"
        raise ValueError(msg)
    development_end = floor(decision_count * development_fraction)
    validation_end = development_end + floor(decision_count * validation_fraction)
    return ChronologicalSplit(
        decision_count=decision_count,
        development_end=development_end,
        validation_end=validation_end,
    )


def evaluate_historical_confirmation(
    run: HistoricalRunResult,
    *,
    control_confirmation_net_pnl: Decimal,
    implementation_parity_passed: bool,
    unresolved_findings: tuple[str, ...] = (),
    thresholds: ConfirmationThresholds = DEFAULT_CONFIRMATION_THRESHOLDS,
) -> HistoricalConfirmationReport:
    split = frozen_chronological_split(len(run.decisions))
    findings = list(unresolved_findings)
    if not run.cost_complete:
        findings.append("broker_financing_missing_or_proxy_only")
    # Each row contains one decision's entry cost and its subsequent holding
    # return. The final row also includes forced-liquidation cost, so the split
    # never inherits a validation position or adds an uncounted observation.
    confirmation_days = run.performance[split.validation_end :]
    result = evaluate_confirmation(
        confirmation_days,
        control_net_pnl=control_confirmation_net_pnl,
        implementation_parity_passed=implementation_parity_passed,
        unresolved_findings=tuple(sorted(set(findings))),
        thresholds=thresholds,
    )
    return HistoricalConfirmationReport(
        split=split,
        result=result,
        financing_mode=run.financing_mode,
        model_fingerprint=run.model_fingerprint,
        data_fingerprint=run.data_fingerprint,
        cost_stress_grid=_cost_stress_grid(confirmation_days),
    )


def run_confirmation_suite(
    dataset: MarketDataSet,
    *,
    spec: PortfolioModelSpec,
    initial_nav_home: float,
    financing_mode: str,
    financing_provider: FinancingProvider | None,
    implementation_parity_passed: bool,
    unresolved_findings: tuple[str, ...] = (),
    thresholds: ConfirmationThresholds = DEFAULT_CONFIRMATION_THRESHOLDS,
) -> ConfirmationSuite:
    """Run the champion and predeclared same-data controls without parameter search."""
    common = {
        "spec": spec,
        "initial_nav_home": initial_nav_home,
        "financing_mode": financing_mode,
        "financing_provider": financing_provider,
    }
    champion = run_historical_portfolio(
        dataset,
        **common,
        run_label="champion",
        target_sign=1,
    )
    residual_reversal = run_historical_portfolio(
        dataset,
        **common,
        run_label="residual_reversal_challenger",
        signal_mode="residual_reversal",
    )
    pairwise_momentum = run_historical_portfolio(
        dataset,
        **common,
        run_label="pairwise_momentum_comparator",
        signal_mode="pairwise_momentum",
    )
    equal_risk = run_historical_portfolio(
        dataset,
        **common,
        run_label="equal_risk_no_alpha_control",
        signal_mode="equal_risk_no_alpha",
    )
    sign_flipped = run_historical_portfolio(
        dataset,
        **common,
        run_label="sign_flipped_control",
        target_sign=-1,
    )
    cash = run_historical_portfolio(
        dataset,
        **common,
        run_label="cash_control",
        target_sign=0,
    )
    split = frozen_chronological_split(len(champion.decisions))
    control_pnl = _confirmation_net_pnl(equal_risk, split)
    report = evaluate_historical_confirmation(
        champion,
        control_confirmation_net_pnl=control_pnl,
        implementation_parity_passed=implementation_parity_passed,
        unresolved_findings=unresolved_findings,
        thresholds=thresholds,
    )
    return ConfirmationSuite(
        champion=champion,
        residual_reversal_challenger=residual_reversal,
        pairwise_momentum_comparator=pairwise_momentum,
        equal_risk_no_alpha_control=equal_risk,
        sign_flipped_control=sign_flipped,
        cash_control=cash,
        report=report,
    )


def _confirmation_net_pnl(
    run: HistoricalRunResult,
    split: ChronologicalSplit,
) -> Decimal:
    if len(run.decisions) != split.decision_count:
        msg = "control and champion decision counts must match"
        raise ValueError(msg)
    days = run.performance[split.validation_end :]
    return sum((day.net_pnl for day in days), Decimal("0"))


def _cost_stress_grid(
    days,
    *,
    multipliers: tuple[Decimal, ...] = (
        Decimal("1.00"),
        Decimal("1.25"),
        Decimal("1.50"),
        Decimal("2.00"),
    ),
) -> tuple[tuple[str, Decimal], ...]:
    return tuple(
        (
            format(multiplier, "f"),
            sum(
                (
                    day.gross_pnl + day.financing_pnl - day.spread_slippage_cost * multiplier
                    for day in days
                ),
                Decimal("0"),
            ),
        )
        for multiplier in multipliers
    )


def _run_comparison_metrics(
    run: HistoricalRunResult,
    split: ChronologicalSplit,
) -> dict[str, object]:
    days = run.performance[split.validation_end :]
    returns = tuple(day.net_return for day in days if day.eligible)
    return {
        "eligible_days": sum(day.decision_observation for day in days if day.eligible),
        "total_net_pnl": str(sum((day.net_pnl for day in days), Decimal("0"))),
        "annualized_sharpe": _safe_metric(annualized_sharpe(returns)),
        "max_drawdown_fraction": max_drawdown_fraction(days),
        "hac_t_stat": _safe_metric(newey_west_t_stat(returns)),
        "currency_factor_pnl_concentration": currency_pnl_concentration(days),
        "cost_stress_grid": {
            multiplier: str(value) for multiplier, value in _cost_stress_grid(days)
        },
    }


def _safe_metric(value: float) -> float | str:
    if isfinite(value):
        return value
    return "infinity" if value > 0 else "-infinity"
