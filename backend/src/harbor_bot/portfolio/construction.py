"""Constrained currency construction and deterministic pair implementation."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from harbor_bot.portfolio._linalg import constrained_laplacian_solve
from harbor_bot.portfolio.models import (
    CovarianceForecast,
    NamedValues,
    PortfolioTarget,
    freeze_named_values,
    split_instrument,
    utc_timestamp,
    values_dict,
)
from harbor_bot.portfolio.risk import (
    covariance_weighted_signal,
    forecast_portfolio_volatility,
    scale_to_target_volatility,
)
from harbor_bot.portfolio.spec import PortfolioConstraints, PortfolioModelSpec


def map_currency_exposures_to_pairs(
    currency_exposures: NamedValues | Mapping[str, float],
    *,
    pair_universe: Sequence[str],
    previous_pair_weights: NamedValues | Mapping[str, float] | None = None,
) -> NamedValues:
    """Map currency exposures to the minimum-change tradable pair solution.

    With no previous weights this minimizes total absolute pair notional using
    deterministic lexical tie-breaking. Supplying previous weights instead
    makes the requested exposure change with minimum L2 turnover.
    """
    exposures = freeze_named_values(currency_exposures, field_name="currency_exposures")
    pairs = tuple(sorted(pair_universe))
    if not pairs or len(pairs) != len(set(pairs)):
        msg = "pair_universe must be non-empty and unique"
        raise ValueError(msg)
    currencies = tuple(sorted({currency for pair in pairs for currency in split_instrument(pair)}))
    if tuple(name for name, _ in exposures) != currencies:
        msg = "currency exposures must cover exactly the pair-universe currencies"
        raise ValueError(msg)
    target = values_dict(exposures)
    if abs(sum(target.values())) > 1e-9:
        msg = "currency exposures must sum to zero"
        raise ValueError(msg)
    if previous_pair_weights is None:
        return _minimum_gross_pair_flow(target, pairs)
    previous = _pair_vector(previous_pair_weights, pairs)
    previous_exposures = currency_exposures_from_pairs(previous, currencies=currencies)
    residual = {
        currency: target[currency] - previous_exposures[currency] for currency in currencies
    }

    index = {currency: position for position, currency in enumerate(currencies)}
    laplacian = [[0.0] * len(currencies) for _ in currencies]
    for pair in pairs:
        base, quote = split_instrument(pair)
        left, right = index[base], index[quote]
        laplacian[left][left] += 1.0
        laplacian[right][right] += 1.0
        laplacian[left][right] -= 1.0
        laplacian[right][left] -= 1.0
    try:
        potential = constrained_laplacian_solve(
            laplacian,
            [residual[currency] for currency in currencies],
        )
    except ValueError as exc:
        msg = "pair_universe must form one connected currency graph"
        raise ValueError(msg) from exc
    result = dict(previous)
    for pair in pairs:
        base, quote = split_instrument(pair)
        result[pair] += potential[index[base]] - potential[index[quote]]
    return freeze_named_values(result, field_name="pair_weights")


@dataclass
class _FlowEdge:
    destination: int
    reverse: int
    capacity: float
    cost: float
    initial_capacity: float


def _minimum_gross_pair_flow(
    exposures: dict[str, float],
    pairs: tuple[str, ...],
) -> NamedValues:
    """Solve the small uncapacitated unit-cost currency flow problem."""
    currencies = tuple(sorted(exposures))
    currency_index = {currency: index for index, currency in enumerate(currencies)}
    source, sink = len(currencies), len(currencies) + 1
    graph: list[list[_FlowEdge]] = [[] for _ in range(len(currencies) + 2)]

    def add_edge(origin: int, destination: int, capacity: float, cost: float) -> int:
        forward_index = len(graph[origin])
        reverse_index = len(graph[destination])
        graph[origin].append(_FlowEdge(destination, reverse_index, capacity, cost, capacity))
        graph[destination].append(_FlowEdge(origin, forward_index, 0.0, -cost, 0.0))
        return forward_index

    total = sum(max(value, 0.0) for value in exposures.values())
    if total <= 1e-15:
        return freeze_named_values(
            {pair: 0.0 for pair in pairs},
            field_name="pair_weights",
        )
    directed_edges: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {}
    for pair in pairs:
        base, quote = split_instrument(pair)
        base_index, quote_index = currency_index[base], currency_index[quote]
        forward = add_edge(base_index, quote_index, total, 1.0)
        reverse = add_edge(quote_index, base_index, total, 1.0)
        directed_edges[pair] = (
            (base_index, forward),
            (quote_index, reverse),
        )
    for currency in currencies:
        value = exposures[currency]
        if value > 1e-15:
            add_edge(source, currency_index[currency], value, 0.0)
        elif value < -1e-15:
            add_edge(currency_index[currency], sink, -value, 0.0)

    delivered = 0.0
    node_count = len(graph)
    while delivered < total - 1e-12:
        distance = [float("inf")] * node_count
        predecessor: list[tuple[int, int] | None] = [None] * node_count
        distance[source] = 0.0
        for _ in range(node_count - 1):
            changed = False
            for origin in range(node_count):
                if distance[origin] == float("inf"):
                    continue
                for edge_index, edge in enumerate(graph[origin]):
                    if edge.capacity <= 1e-15:
                        continue
                    candidate = distance[origin] + edge.cost
                    if candidate < distance[edge.destination] - 1e-12:
                        distance[edge.destination] = candidate
                        predecessor[edge.destination] = (origin, edge_index)
                        changed = True
            if not changed:
                break
        if predecessor[sink] is None:
            msg = "pair universe cannot implement the requested currency exposures"
            raise ValueError(msg)
        increment = total - delivered
        node = sink
        while node != source:
            prior = predecessor[node]
            if prior is None:  # pragma: no cover - guarded by predecessor[sink]
                msg = "incomplete minimum-gross flow path"
                raise ValueError(msg)
            origin, edge_index = prior
            increment = min(increment, graph[origin][edge_index].capacity)
            node = origin
        node = sink
        while node != source:
            prior = predecessor[node]
            if prior is None:  # pragma: no cover - guarded by predecessor[sink]
                msg = "incomplete minimum-gross flow path"
                raise ValueError(msg)
            origin, edge_index = prior
            edge = graph[origin][edge_index]
            edge.capacity -= increment
            graph[node][edge.reverse].capacity += increment
            node = origin
        delivered += increment

    weights: dict[str, float] = {}
    for pair, (forward_ref, reverse_ref) in directed_edges.items():
        forward = graph[forward_ref[0]][forward_ref[1]]
        reverse = graph[reverse_ref[0]][reverse_ref[1]]
        forward_flow = forward.initial_capacity - forward.capacity
        reverse_flow = reverse.initial_capacity - reverse.capacity
        weights[pair] = forward_flow - reverse_flow
    return freeze_named_values(weights, field_name="pair_weights")


def currency_exposures_from_pairs(
    pair_weights: NamedValues | Mapping[str, float],
    *,
    currencies: Sequence[str] | None = None,
) -> dict[str, float]:
    """Expand pair weights into signed base/quote currency NAV exposures."""
    weights = freeze_named_values(pair_weights, field_name="pair_weights")
    available = {currency for pair, _ in weights for currency in split_instrument(pair)}
    names = tuple(sorted(currencies)) if currencies is not None else tuple(sorted(available))
    if set(names) != available:
        msg = "currencies must match the pair-weight universe"
        raise ValueError(msg)
    exposures = {currency: 0.0 for currency in names}
    for pair, weight in weights:
        base, quote = split_instrument(pair)
        exposures[base] += weight
        exposures[quote] -= weight
    return exposures


def construct_target(
    *,
    as_of: datetime,
    alpha: NamedValues,
    covariance: CovarianceForecast,
    spec: PortfolioModelSpec,
    previous_pair_weights: NamedValues | Mapping[str, float] | None = None,
) -> PortfolioTarget:
    """Create a risk-scaled target and project it through all frozen limits."""
    decision_as_of = utc_timestamp(as_of)
    if covariance.as_of != decision_as_of:
        msg = "covariance forecast must be synchronized to target as_of"
        raise ValueError(msg)
    if covariance.currencies != spec.currencies:
        msg = "covariance currency universe must match the model spec"
        raise ValueError(msg)
    direction = covariance_weighted_signal(alpha, covariance, ridge=spec.risk.ridge)
    desired_currency = scale_to_target_volatility(
        direction,
        covariance,
        target_daily_volatility=spec.risk.target_daily_volatility,
    )
    candidate = map_currency_exposures_to_pairs(
        desired_currency,
        pair_universe=spec.pair_universe,
    )
    candidate = _scale_to_static_limits(candidate, spec.constraints, spec.currencies)

    previous = _pair_vector(previous_pair_weights, spec.pair_universe)
    _require_feasible_previous(previous, spec.constraints, spec.currencies)
    candidate_map = values_dict(candidate)
    previous_map = values_dict(previous)
    turnover = sum(abs(candidate_map[pair] - previous_map[pair]) for pair in spec.pair_universe)
    interpolation = min(1.0, spec.constraints.max_turnover / turnover) if turnover else 1.0
    final_pairs = freeze_named_values(
        {
            pair: previous_map[pair] + interpolation * (candidate_map[pair] - previous_map[pair])
            for pair in spec.pair_universe
        },
        field_name="pair_weights",
    )
    final_currency_map = currency_exposures_from_pairs(
        final_pairs,
        currencies=spec.currencies,
    )
    final_currency = freeze_named_values(
        final_currency_map,
        field_name="currency_exposures",
    )
    actual_turnover = sum(abs(value - previous_map[pair]) for pair, value in final_pairs)
    return PortfolioTarget(
        as_of=decision_as_of,
        model_version=spec.model_version,
        model_fingerprint=spec.fingerprint(),
        currency_exposures=final_currency,
        pair_weights=final_pairs,
        expected_daily_volatility=forecast_portfolio_volatility(final_currency, covariance),
        gross_exposure=sum(abs(value) for _, value in final_currency),
        turnover=actual_turnover,
    )


def _pair_vector(
    weights: NamedValues | Mapping[str, float] | None,
    pairs: Sequence[str],
) -> NamedValues:
    expected = tuple(sorted(pairs))
    if weights is None:
        return tuple((pair, 0.0) for pair in expected)
    frozen = freeze_named_values(weights, field_name="previous_pair_weights")
    if tuple(pair for pair, _ in frozen) != expected:
        msg = "previous pair weights must cover exactly the pair universe"
        raise ValueError(msg)
    return frozen


def _scale_to_static_limits(
    pair_weights: NamedValues,
    constraints: PortfolioConstraints,
    currencies: Sequence[str],
) -> NamedValues:
    pair_map = values_dict(pair_weights)
    currency_map = currency_exposures_from_pairs(pair_weights, currencies=currencies)
    gross = sum(abs(value) for value in currency_map.values())
    max_pair = max(abs(value) for value in pair_map.values())
    max_currency = max(abs(value) for value in currency_map.values())
    scales = [1.0]
    if gross:
        scales.append(constraints.max_gross_exposure / gross)
    if max_pair:
        scales.append(constraints.max_pair_concentration / max_pair)
    if max_currency:
        scales.append(constraints.max_currency_concentration / max_currency)
    scale = min(scales)
    return freeze_named_values(
        {pair: value * scale for pair, value in pair_map.items()},
        field_name="pair_weights",
    )


def _require_feasible_previous(
    previous: NamedValues,
    constraints: PortfolioConstraints,
    currencies: Sequence[str],
) -> None:
    pair_map = values_dict(previous)
    currency_map = currency_exposures_from_pairs(previous, currencies=currencies)
    tolerance = 1e-12
    if sum(abs(value) for value in currency_map.values()) > (
        constraints.max_gross_exposure + tolerance
    ):
        msg = "previous currency exposures violate max_gross_exposure"
        raise ValueError(msg)
    if max(abs(value) for value in pair_map.values()) > (
        constraints.max_pair_concentration + tolerance
    ):
        msg = "previous pair weights violate max_pair_concentration"
        raise ValueError(msg)
    if max(abs(value) for value in currency_map.values()) > (
        constraints.max_currency_concentration + tolerance
    ):
        msg = "previous pair weights violate max_currency_concentration"
        raise ValueError(msg)
