"""Synchronized panel validation and latent currency-return estimation."""

from collections.abc import Sequence
from math import log

from harbor_bot.portfolio._linalg import constrained_laplacian_solve
from harbor_bot.portfolio.models import (
    ClosedDailyPanel,
    CurrencyReturnEstimate,
    split_instrument,
)


def estimate_currency_returns(
    previous: ClosedDailyPanel,
    current: ClosedDailyPanel,
) -> CurrencyReturnEstimate:
    """Fit pair log returns as ``base_return - quote_return + residual``.

    The symmetric zero-sum gauge makes the overlapping-pair least-squares
    solution unique without assigning an artificial zero variance to a
    privileged anchor currency.
    """
    if current.as_of <= previous.as_of:
        msg = "daily panels must move strictly forward in as_of time"
        raise ValueError(msg)
    if current.instruments != previous.instruments:
        msg = "adjacent daily panels must have the same synchronized instrument universe"
        raise ValueError(msg)

    prior_prices = previous.prices()
    current_prices = current.prices()
    instruments = current.instruments
    currencies = current.currencies
    currency_index = {currency: index for index, currency in enumerate(currencies)}
    laplacian = [[0.0] * len(currencies) for _ in currencies]
    rhs = [0.0] * len(currencies)
    pair_returns: dict[str, float] = {}

    for instrument in instruments:
        base, quote = split_instrument(instrument)
        base_index, quote_index = currency_index[base], currency_index[quote]
        pair_return = log(current_prices[instrument] / prior_prices[instrument])
        pair_returns[instrument] = pair_return
        laplacian[base_index][base_index] += 1.0
        laplacian[quote_index][quote_index] += 1.0
        laplacian[base_index][quote_index] -= 1.0
        laplacian[quote_index][base_index] -= 1.0
        rhs[base_index] += pair_return
        rhs[quote_index] -= pair_return

    try:
        estimates = constrained_laplacian_solve(laplacian, rhs)
    except ValueError as exc:
        msg = "daily panel pair graph must be connected"
        raise ValueError(msg) from exc
    currency_returns = dict(zip(currencies, estimates, strict=True))
    residuals = {
        instrument: pair_return
        - (
            currency_returns[split_instrument(instrument)[0]]
            - currency_returns[split_instrument(instrument)[1]]
        )
        for instrument, pair_return in pair_returns.items()
    }
    return CurrencyReturnEstimate(
        from_as_of=previous.as_of,
        as_of=current.as_of,
        currency_returns=tuple(currency_returns.items()),
        pair_returns=tuple(pair_returns.items()),
        residual_returns=tuple(residuals.items()),
    )


def build_return_history(
    panels: Sequence[ClosedDailyPanel],
) -> tuple[CurrencyReturnEstimate, ...]:
    """Convert ordered, synchronized close panels into one-step factor returns."""
    frozen = tuple(panels)
    if len(frozen) < 2:
        msg = "at least two closed daily panels are required"
        raise ValueError(msg)
    universe = frozen[0].instruments
    for index, panel in enumerate(frozen):
        if panel.instruments != universe:
            msg = "every daily panel must use the same synchronized instrument universe"
            raise ValueError(msg)
        if index and panel.as_of <= frozen[index - 1].as_of:
            msg = "daily panel history must be strictly ordered by as_of"
            raise ValueError(msg)
    return tuple(
        estimate_currency_returns(
            frozen[index - 1],
            frozen[index],
        )
        for index in range(1, len(frozen))
    )
