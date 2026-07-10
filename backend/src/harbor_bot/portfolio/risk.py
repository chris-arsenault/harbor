"""HAR variance adaptation, covariance forecasting, and volatility scaling."""

from collections.abc import Sequence
from math import sqrt

from harbor_bot.portfolio._linalg import quadratic_risk, solve_linear
from harbor_bot.portfolio.models import (
    CovarianceForecast,
    CurrencyReturnEstimate,
    HarRiskForecast,
    NamedValues,
    freeze_named_values,
    values_dict,
)
from harbor_bot.portfolio.spec import HarCoefficients


def har_forecast_from_returns(
    history: Sequence[CurrencyReturnEstimate],
    *,
    coefficients: HarCoefficients,
) -> HarRiskForecast:
    """Adapt latent daily returns to a one-step HAR-style variance forecast."""
    currencies = _history_currencies(history)
    if len(history) < coefficients.monthly_window:
        msg = "insufficient return history for HAR forecast"
        raise ValueError(msg)
    squared = {
        currency: [values_dict(item.currency_returns)[currency] ** 2 for item in history]
        for currency in currencies
    }
    forecasts: dict[str, float] = {}
    for currency, values in squared.items():
        daily = values[-1]
        weekly = sum(values[-coefficients.weekly_window :]) / coefficients.weekly_window
        monthly = sum(values[-coefficients.monthly_window :]) / coefficients.monthly_window
        variance = (
            coefficients.intercept
            + coefficients.daily * daily
            + coefficients.weekly * weekly
            + coefficients.monthly * monthly
        )
        forecasts[currency] = max(variance, coefficients.variance_floor)
    return HarRiskForecast(
        as_of=history[-1].as_of,
        daily_variances=tuple(forecasts.items()),
        source_version=coefficients.version,
    )


def expanding_har_forecast(
    history: Sequence[CurrencyReturnEstimate],
    *,
    weekly_window: int,
    monthly_window: int,
    minimum_training_observations: int,
    ridge: float,
    clip_quantiles: tuple[float, float],
    variance_floor: float,
) -> HarRiskForecast:
    """Fit expanding per-currency HAR regressions using only outcomes through as-of.

    Each training row predicts observed squared return from an intercept and the
    prior daily, weekly, and monthly realized variances. The next prediction is
    clipped to training-target quantiles, so neither fitting nor clipping can
    inspect the forecast outcome.
    """
    currencies = _history_currencies(history)
    if weekly_window <= 0 or monthly_window < weekly_window:
        msg = "expanding HAR windows must be positive with monthly >= weekly"
        raise ValueError(msg)
    if minimum_training_observations < 2 or ridge <= 0 or variance_floor <= 0:
        msg = "expanding HAR training count, ridge, and floor must be positive"
        raise ValueError(msg)
    lower_quantile, upper_quantile = clip_quantiles
    if not 0 <= lower_quantile < upper_quantile <= 1:
        msg = "expanding HAR clip quantiles are invalid"
        raise ValueError(msg)
    training_count = len(history) - monthly_window
    if training_count < minimum_training_observations:
        msg = "insufficient return history for expanding HAR estimation"
        raise ValueError(msg)

    forecasts: dict[str, float] = {}
    for currency in currencies:
        squared = [values_dict(item.currency_returns)[currency] ** 2 for item in history]
        features: list[list[float]] = []
        targets: list[float] = []
        for index in range(monthly_window, len(squared)):
            features.append(
                [
                    1.0,
                    squared[index - 1],
                    sum(squared[index - weekly_window : index]) / weekly_window,
                    sum(squared[index - monthly_window : index]) / monthly_window,
                ]
            )
            targets.append(squared[index])
        normal = [[0.0] * 4 for _ in range(4)]
        rhs = [0.0] * 4
        for row, target in zip(features, targets, strict=True):
            for left in range(4):
                rhs[left] += row[left] * target
                for right in range(4):
                    normal[left][right] += row[left] * row[right]
        for index in range(1, 4):
            normal[index][index] += ridge
        coefficients = solve_linear(normal, rhs)
        next_features = (
            1.0,
            squared[-1],
            sum(squared[-weekly_window:]) / weekly_window,
            sum(squared[-monthly_window:]) / monthly_window,
        )
        raw_forecast = sum(
            coefficient * feature
            for coefficient, feature in zip(coefficients, next_features, strict=True)
        )
        lower = _percentile(targets, lower_quantile)
        upper = _percentile(targets, upper_quantile)
        forecasts[currency] = max(variance_floor, lower, min(upper, raw_forecast))
    version = (
        "expanding-har-ridge-v1"
        f":w{weekly_window}:m{monthly_window}:n{training_count}"
        f":ridge{ridge:.12g}:clip{lower_quantile:.6g}-{upper_quantile:.6g}"
    )
    return HarRiskForecast(
        as_of=history[-1].as_of,
        daily_variances=tuple(forecasts.items()),
        source_version=version,
    )


def forecast_covariance(
    history: Sequence[CurrencyReturnEstimate],
    forecast: HarRiskForecast,
    *,
    lookback: int,
    correlation_shrinkage: float,
) -> CovarianceForecast:
    """Combine forecast variances with a shrunk trailing sample correlation."""
    currencies = _history_currencies(history)
    if lookback < 2 or len(history) < lookback:
        msg = "insufficient return history for covariance forecast"
        raise ValueError(msg)
    if not 0 <= correlation_shrinkage <= 1:
        msg = "correlation_shrinkage must be between zero and one"
        raise ValueError(msg)
    if forecast.as_of != history[-1].as_of:
        msg = "HAR forecast must be synchronized to the return-history as_of"
        raise ValueError(msg)
    if forecast.currencies != currencies:
        msg = "HAR forecast must cover exactly the return-history currencies"
        raise ValueError(msg)

    window = history[-lookback:]
    series = {
        currency: [values_dict(item.currency_returns)[currency] for item in window]
        for currency in currencies
    }
    means = {currency: sum(values) / len(values) for currency, values in series.items()}
    sample = [[0.0] * len(currencies) for _ in currencies]
    for row, first in enumerate(currencies):
        for column, second in enumerate(currencies):
            sample[row][column] = sum(
                (left - means[first]) * (right - means[second])
                for left, right in zip(series[first], series[second], strict=True)
            ) / (lookback - 1)

    forecast_variances = values_dict(forecast.daily_variances)
    matrix: list[list[float]] = []
    for row, first in enumerate(currencies):
        output_row: list[float] = []
        for column, second in enumerate(currencies):
            if row == column:
                correlation = 1.0
            else:
                denominator = sqrt(max(sample[row][row] * sample[column][column], 0.0))
                raw_correlation = sample[row][column] / denominator if denominator > 1e-18 else 0.0
                correlation = (1.0 - correlation_shrinkage) * max(-1.0, min(1.0, raw_correlation))
            output_row.append(
                correlation * sqrt(forecast_variances[first] * forecast_variances[second])
            )
        matrix.append(output_row)
    return CovarianceForecast(
        as_of=forecast.as_of,
        currencies=currencies,
        matrix=tuple(tuple(row) for row in matrix),
    )


def covariance_weighted_signal(
    alpha: NamedValues,
    covariance: CovarianceForecast,
    *,
    ridge: float,
) -> NamedValues:
    """Compute a net-neutral inverse-covariance alpha direction."""
    names = tuple(name for name, _ in alpha)
    if names != covariance.currencies:
        msg = "alpha and covariance currency universes must match"
        raise ValueError(msg)
    if ridge <= 0:
        msg = "risk ridge must be positive"
        raise ValueError(msg)
    size = len(names)
    system = [
        [
            covariance.matrix[row][column] + (ridge if row == column else 0.0)
            for column in range(size)
        ]
        + [1.0]
        for row in range(size)
    ]
    system.append([1.0] * size + [0.0])
    rhs = [value for _, value in alpha] + [0.0]
    solution = solve_linear(system, rhs)[:-1]
    return freeze_named_values(zip(names, solution, strict=True), field_name="risk_weights")


def scale_to_target_volatility(
    weights: NamedValues,
    covariance: CovarianceForecast,
    *,
    target_daily_volatility: float,
) -> NamedValues:
    """Scale a direction to forecast volatility without increasing a zero vector."""
    names = tuple(name for name, _ in weights)
    if names != covariance.currencies:
        msg = "weights and covariance currency universes must match"
        raise ValueError(msg)
    if target_daily_volatility <= 0:
        msg = "target_daily_volatility must be positive"
        raise ValueError(msg)
    vector = [value for _, value in weights]
    volatility = quadratic_risk(vector, covariance.matrix)
    if volatility <= 1e-18:
        scaled = [0.0] * len(vector)
    else:
        multiplier = target_daily_volatility / volatility
        scaled = [value * multiplier for value in vector]
    return freeze_named_values(zip(names, scaled, strict=True), field_name="scaled_weights")


def forecast_portfolio_volatility(
    weights: NamedValues,
    covariance: CovarianceForecast,
) -> float:
    names = tuple(name for name, _ in weights)
    if names != covariance.currencies:
        msg = "weights and covariance currency universes must match"
        raise ValueError(msg)
    return quadratic_risk([value for _, value in weights], covariance.matrix)


def _history_currencies(history: Sequence[CurrencyReturnEstimate]) -> tuple[str, ...]:
    if not history:
        msg = "currency return history cannot be empty"
        raise ValueError(msg)
    currencies = history[0].currencies
    previous_as_of = history[0].from_as_of
    for item in history:
        if item.currencies != currencies:
            msg = "currency return history must have one stable universe"
            raise ValueError(msg)
        if item.from_as_of != previous_as_of:
            msg = "currency return history must be contiguous"
            raise ValueError(msg)
        previous_as_of = item.as_of
    return currencies


def _percentile(values: Sequence[float], quantile: float) -> float:
    ordered = tuple(sorted(values))
    if len(ordered) == 1:
        return ordered[0]
    position = quantile * (len(ordered) - 1)
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + fraction * (ordered[upper] - ordered[lower])
