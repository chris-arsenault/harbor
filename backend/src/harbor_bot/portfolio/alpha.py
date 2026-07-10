"""Currency-level alpha models over latent closed-panel returns."""

from collections.abc import Sequence
from datetime import datetime

from harbor_bot.portfolio.models import (
    CarrySnapshot,
    CurrencyReturnEstimate,
    NamedValues,
    freeze_named_values,
    split_instrument,
    utc_timestamp,
    values_dict,
)
from harbor_bot.portfolio.spec import AlphaSpec


def medium_term_momentum(
    history: Sequence[CurrencyReturnEstimate],
    *,
    lookbacks: Sequence[int],
    skip: int = 0,
) -> NamedValues:
    """Mean multiple trailing currency returns ending ``skip`` panels before as-of."""
    currencies = _validate_history(history)
    windows = tuple(sorted(lookbacks))
    if not windows or any(lookback <= 0 for lookback in windows) or skip < 0:
        msg = "momentum lookbacks must be positive and skip cannot be negative"
        raise ValueError(msg)
    if len(history) < max(windows) + skip:
        msg = "insufficient return history for medium-term momentum"
        raise ValueError(msg)
    end = len(history) - skip if skip else len(history)
    scores: dict[str, float] = {}
    for currency in currencies:
        trailing_returns = [
            sum(
                values_dict(item.currency_returns)[currency]
                for item in history[end - lookback : end]
            )
            for lookback in windows
        ]
        scores[currency] = sum(trailing_returns) / len(trailing_returns)
    return _normalize(scores)


def short_horizon_residual_reversal(
    history: Sequence[CurrencyReturnEstimate],
    *,
    horizon: int,
) -> NamedValues:
    """Reverse winsorized short currency returns after cross-sectional demeaning."""
    currencies = _validate_history(history)
    if horizon <= 0:
        msg = "residual reversal horizon must be positive"
        raise ValueError(msg)
    if len(history) < horizon:
        msg = "insufficient return history for residual reversal"
        raise ValueError(msg)
    recent = history[-horizon:]
    scores = {currency: 0.0 for currency in currencies}
    for item in recent:
        row = values_dict(item.currency_returns)
        row_mean = sum(row.values()) / len(row)
        for currency in currencies:
            scores[currency] -= row[currency] - row_mean
    lower = _percentile(tuple(scores.values()), 0.10)
    upper = _percentile(tuple(scores.values()), 0.90)
    winsorized = {name: max(lower, min(upper, value)) for name, value in scores.items()}
    return _normalize(winsorized)


def pairwise_momentum_currency_scores(
    history: Sequence[CurrencyReturnEstimate],
    *,
    lookbacks: Sequence[int],
    skip: int = 0,
) -> NamedValues:
    """Build the declared direct-pair momentum comparator in currency space."""
    currencies = _validate_history(history)
    windows = tuple(sorted(lookbacks))
    if not windows or any(lookback <= 0 for lookback in windows) or skip < 0:
        msg = "pairwise momentum lookbacks must be positive and skip cannot be negative"
        raise ValueError(msg)
    if len(history) < max(windows) + skip:
        msg = "insufficient return history for pairwise momentum"
        raise ValueError(msg)
    end = len(history) - skip if skip else len(history)
    instruments = history[0].instruments
    pair_scores: dict[str, float] = {}
    for instrument in instruments:
        trailing = [
            sum(
                values_dict(item.pair_returns)[instrument] for item in history[end - lookback : end]
            )
            for lookback in windows
        ]
        pair_scores[instrument] = sum(trailing) / len(trailing)
    scores = {currency: 0.0 for currency in currencies}
    for instrument, score in pair_scores.items():
        base, quote = split_instrument(instrument)
        scores[base] += score
        scores[quote] -= score
    return _normalize(scores)


def equal_risk_no_alpha_scores(currencies: Sequence[str]) -> NamedValues:
    """Return a frozen, data-independent currency direction for the risk-only control."""
    names = tuple(sorted(currencies))
    if len(names) < 2 or len(names) != len(set(names)):
        msg = "equal-risk control requires at least two unique currencies"
        raise ValueError(msg)
    midpoint = (len(names) - 1) / 2
    return _normalize({name: index - midpoint for index, name in enumerate(names)})


def carry_alpha(
    snapshot: CarrySnapshot,
    *,
    currencies: Sequence[str],
    as_of: datetime,
) -> NamedValues:
    """Normalize explicit annualized rates into a long-high-carry currency signal."""
    decision_as_of = utc_timestamp(as_of)
    expected = tuple(sorted(currencies))
    supplied = tuple(name for name, _ in snapshot.annualized_rates)
    if snapshot.as_of != decision_as_of:
        msg = "carry snapshot must be synchronized to the decision as_of"
        raise ValueError(msg)
    if supplied != expected:
        msg = "carry snapshot must cover exactly the model currency universe"
        raise ValueError(msg)
    return _normalize(values_dict(snapshot.annualized_rates))


def combine_alpha(
    *,
    spec: AlphaSpec,
    momentum: NamedValues | None,
    reversal: NamedValues | None,
    carry: NamedValues | None,
) -> NamedValues:
    """Blend normalized components with the model's frozen non-negative weights."""
    components = (
        ("momentum", spec.momentum_weight, momentum),
        ("reversal", spec.reversal_weight, reversal),
        ("carry", spec.carry_weight, carry),
    )
    required = [(name, values) for name, weight, values in components if weight > 0]
    missing = [name for name, values in required if values is None]
    if missing:
        msg = f"missing required alpha components: {', '.join(missing)}"
        raise ValueError(msg)
    universes = {tuple(name for name, _ in values) for _, values in required if values is not None}
    if len(universes) != 1:
        msg = "alpha components must cover the same currency universe"
        raise ValueError(msg)
    currencies = next(iter(universes))
    combined = {currency: 0.0 for currency in currencies}
    for _, weight, values in components:
        if weight <= 0 or values is None:
            continue
        mapping = values_dict(values)
        for currency in currencies:
            combined[currency] += weight * mapping[currency]
    return _normalize(combined)


def _validate_history(history: Sequence[CurrencyReturnEstimate]) -> tuple[str, ...]:
    if not history:
        msg = "currency return history cannot be empty"
        raise ValueError(msg)
    currencies = history[0].currencies
    previous_as_of = history[0].from_as_of
    for item in history:
        if item.currencies != currencies:
            msg = "currency return history must have one stable universe"
            raise ValueError(msg)
        if item.from_as_of != previous_as_of or item.as_of <= item.from_as_of:
            msg = "currency return history must be contiguous and strictly ordered"
            raise ValueError(msg)
        previous_as_of = item.as_of
    return currencies


def _normalize(values: dict[str, float]) -> NamedValues:
    mean = sum(values.values()) / len(values)
    centered = {name: value - mean for name, value in values.items()}
    gross = sum(abs(value) for value in centered.values())
    if gross <= 1e-15:
        centered = {name: 0.0 for name in centered}
    else:
        centered = {name: value / gross for name, value in centered.items()}
    return freeze_named_values(centered, field_name="alpha")


def _percentile(values: tuple[float, ...], quantile: float) -> float:
    ordered = tuple(sorted(values))
    if len(ordered) == 1:
        return ordered[0]
    position = quantile * (len(ordered) - 1)
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + fraction * (ordered[upper] - ordered[lower])
