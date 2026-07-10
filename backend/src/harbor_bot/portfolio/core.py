"""End-to-end pure model decision from closed panels to constrained targets."""

from collections.abc import Mapping, Sequence

from harbor_bot.portfolio.alpha import (
    carry_alpha,
    combine_alpha,
    equal_risk_no_alpha_scores,
    medium_term_momentum,
    pairwise_momentum_currency_scores,
    short_horizon_residual_reversal,
)
from harbor_bot.portfolio.construction import construct_target
from harbor_bot.portfolio.models import (
    CarrySnapshot,
    ClosedDailyPanel,
    HarRiskForecast,
    NamedValues,
    PortfolioTarget,
)
from harbor_bot.portfolio.panel import build_return_history
from harbor_bot.portfolio.risk import (
    expanding_har_forecast,
    forecast_covariance,
    har_forecast_from_returns,
)
from harbor_bot.portfolio.spec import PortfolioModelSpec


def generate_target(
    spec: PortfolioModelSpec,
    panels: Sequence[ClosedDailyPanel],
    *,
    carry: CarrySnapshot | None = None,
    har_forecast: HarRiskForecast | None = None,
    previous_pair_weights: NamedValues | Mapping[str, float] | None = None,
    signal_mode: str = "model",
) -> PortfolioTarget:
    """Generate one deterministic target using information through the last panel only."""
    frozen_panels = tuple(panels)
    if not frozen_panels:
        msg = "closed daily panel history cannot be empty"
        raise ValueError(msg)
    if any(panel.instruments != spec.pair_universe for panel in frozen_panels):
        msg = "every closed panel must exactly match the frozen model pair universe"
        raise ValueError(msg)
    history = build_return_history(frozen_panels)
    if len(history) < spec.minimum_history:
        msg = f"model requires {spec.minimum_history} return panels; received {len(history)}"
        raise ValueError(msg)
    alpha = _signal_scores(
        spec,
        history,
        signal_mode=signal_mode,
        carry=carry,
        as_of=frozen_panels[-1].as_of,
    )
    forecast = har_forecast
    if forecast is None:
        if spec.risk.har_mode == "expanding_ridge":
            forecast = expanding_har_forecast(
                history,
                weekly_window=spec.risk.har.weekly_window,
                monthly_window=spec.risk.har.monthly_window,
                minimum_training_observations=spec.risk.har_min_training_observations,
                ridge=spec.risk.har_regression_ridge,
                clip_quantiles=spec.risk.har_clip_quantiles,
                variance_floor=spec.risk.har.variance_floor,
            )
        else:
            forecast = har_forecast_from_returns(
                history,
                coefficients=spec.risk.har,
            )
    covariance = forecast_covariance(
        history,
        forecast,
        lookback=spec.risk.covariance_lookback,
        correlation_shrinkage=spec.risk.correlation_shrinkage,
    )
    return construct_target(
        as_of=frozen_panels[-1].as_of,
        alpha=alpha,
        covariance=covariance,
        spec=spec,
        previous_pair_weights=previous_pair_weights,
    )


def _signal_scores(
    spec: PortfolioModelSpec,
    history,
    *,
    signal_mode: str,
    carry: CarrySnapshot | None,
    as_of,
) -> NamedValues:
    alpha_spec = spec.alpha
    if signal_mode == "residual_reversal":
        return short_horizon_residual_reversal(
            history,
            horizon=alpha_spec.reversal_horizon,
        )
    if signal_mode == "pairwise_momentum":
        return pairwise_momentum_currency_scores(
            history,
            lookbacks=alpha_spec.momentum_lookbacks,
            skip=alpha_spec.momentum_skip,
        )
    if signal_mode == "equal_risk_no_alpha":
        return equal_risk_no_alpha_scores(spec.currencies)
    if signal_mode != "model":
        msg = f"unsupported portfolio signal mode {signal_mode!r}"
        raise ValueError(msg)

    momentum = (
        medium_term_momentum(
            history,
            lookbacks=alpha_spec.momentum_lookbacks,
            skip=alpha_spec.momentum_skip,
        )
        if alpha_spec.momentum_weight > 0
        else None
    )
    reversal = (
        short_horizon_residual_reversal(
            history,
            horizon=alpha_spec.reversal_horizon,
        )
        if alpha_spec.reversal_weight > 0
        else None
    )
    carry_scores = None
    if alpha_spec.carry_weight > 0:
        if carry is None:
            msg = "carry input is required when carry_weight is positive"
            raise ValueError(msg)
        carry_scores = carry_alpha(
            carry,
            currencies=spec.currencies,
            as_of=as_of,
        )
    return combine_alpha(
        spec=alpha_spec,
        momentum=momentum,
        reversal=reversal,
        carry=carry_scores,
    )
