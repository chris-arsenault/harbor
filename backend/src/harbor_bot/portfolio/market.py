from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from datetime import datetime
from math import isfinite

from harbor_bot.portfolio.models import split_instrument
from harbor_bot.portfolio.simulator import MarketQuote


def currency_to_home_rates(
    pair_midpoints: Mapping[str, float],
    *,
    home_currency: str,
) -> dict[str, float]:
    """Derive deterministic contemporaneous midpoint conversions over a pair graph."""
    if not home_currency:
        msg = "home_currency cannot be empty"
        raise ValueError(msg)
    adjacency: dict[str, list[tuple[str, float, str]]] = {}
    for instrument, raw_midpoint in sorted(pair_midpoints.items()):
        base, quote = split_instrument(instrument)
        midpoint = float(raw_midpoint)
        if not isfinite(midpoint) or midpoint <= 0:
            msg = f"midpoint for {instrument} must be finite and positive"
            raise ValueError(msg)
        adjacency.setdefault(base, []).append((quote, midpoint, instrument))
        adjacency.setdefault(quote, []).append((base, 1.0 / midpoint, instrument))
    if home_currency not in adjacency:
        msg = "home_currency must be present in the pair graph"
        raise ValueError(msg)

    rates = {home_currency: 1.0}
    queue = deque([home_currency])
    while queue:
        known = queue.popleft()
        for neighbor, neighbor_per_known, _instrument in sorted(
            adjacency[known],
            key=lambda item: (item[0], item[2]),
        ):
            if neighbor in rates:
                continue
            # The edge states: 1 known = neighbor_per_known neighbor.
            # Therefore one neighbor is worth 1 / neighbor_per_known known.
            rates[neighbor] = rates[known] / neighbor_per_known
            queue.append(neighbor)
    if len(rates) != len(adjacency):
        missing = sorted(set(adjacency) - set(rates))
        msg = f"pair graph cannot convert currencies to {home_currency}: {', '.join(missing)}"
        raise ValueError(msg)
    return rates


def build_market_quotes(
    *,
    as_of: datetime,
    bids: Mapping[str, float],
    asks: Mapping[str, float],
    home_currency: str,
) -> tuple[MarketQuote, ...]:
    """Build synchronized executable quotes with explicit quote/home conversions."""
    if set(bids) != set(asks) or not bids:
        msg = "bid and ask inputs must cover one identical non-empty pair universe"
        raise ValueError(msg)
    midpoints: dict[str, float] = {}
    for instrument in sorted(bids):
        bid = float(bids[instrument])
        ask = float(asks[instrument])
        if not isfinite(bid) or not isfinite(ask) or bid <= 0 or ask <= 0:
            msg = f"bid and ask for {instrument} must be finite and positive"
            raise ValueError(msg)
        if bid > ask:
            msg = f"bid for {instrument} cannot exceed ask"
            raise ValueError(msg)
        midpoints[instrument] = (bid + ask) / 2.0
    conversion = currency_to_home_rates(midpoints, home_currency=home_currency)
    gain_conversion = _currency_to_home_executable_rates(
        bids,
        asks,
        home_currency=home_currency,
        loss=False,
    )
    loss_conversion = _currency_to_home_executable_rates(
        bids,
        asks,
        home_currency=home_currency,
        loss=True,
    )
    return tuple(
        MarketQuote(
            instrument=instrument,
            as_of=as_of,
            bid=float(bids[instrument]),
            ask=float(asks[instrument]),
            quote_to_home=conversion[split_instrument(instrument)[1]],
            quote_to_home_gain=gain_conversion[split_instrument(instrument)[1]],
            quote_to_home_loss=loss_conversion[split_instrument(instrument)[1]],
        )
        for instrument in sorted(bids)
    )


def _currency_to_home_executable_rates(
    bids: Mapping[str, float],
    asks: Mapping[str, float],
    *,
    home_currency: str,
    loss: bool,
) -> dict[str, float]:
    """Convert gains or losses through executable sides of the quote graph."""
    adjacency: dict[str, list[tuple[str, float, str]]] = {}
    for instrument in sorted(bids):
        base, quote = split_instrument(instrument)
        bid = float(bids[instrument])
        ask = float(asks[instrument])
        base_to_quote = ask if loss else bid
        quote_to_base = 1.0 / (bid if loss else ask)
        adjacency.setdefault(base, []).append((quote, base_to_quote, instrument))
        adjacency.setdefault(quote, []).append((base, quote_to_base, instrument))
    if home_currency not in adjacency:
        msg = "home_currency must be present in the executable conversion graph"
        raise ValueError(msg)

    rates: dict[str, float] = {home_currency: 1.0}
    for source in sorted(adjacency):
        if source == home_currency:
            continue
        queue = deque([(source, 1.0)])
        visited: set[str] = set()
        while queue:
            currency, factor = queue.popleft()
            if currency in visited:
                continue
            visited.add(currency)
            if currency == home_currency:
                rates[source] = factor
                break
            for destination, edge_factor, _instrument in sorted(
                adjacency[currency],
                key=lambda item: (item[0], item[2]),
            ):
                if destination not in visited:
                    queue.append((destination, factor * edge_factor))
        if source not in rates:
            msg = f"currency {source} cannot be converted to {home_currency}"
            raise ValueError(msg)
    return rates
