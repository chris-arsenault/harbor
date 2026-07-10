"""Immutable five-tranche portfolio scheduling."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from harbor_bot.portfolio.models import (
    NamedValues,
    PortfolioTarget,
    freeze_named_values,
    utc_timestamp,
    values_dict,
)
from harbor_bot.portfolio.spec import PortfolioModelSpec


@dataclass(frozen=True)
class Tranche:
    opened_as_of: datetime
    full_target_weights: NamedValues

    def __post_init__(self) -> None:
        object.__setattr__(self, "opened_as_of", utc_timestamp(self.opened_as_of))
        object.__setattr__(
            self,
            "full_target_weights",
            freeze_named_values(
                self.full_target_weights,
                field_name="full_target_weights",
            ),
        )


@dataclass(frozen=True)
class TrancheState:
    model_version: str
    model_fingerprint: str
    pair_universe: tuple[str, ...]
    next_slot: int
    tranches: tuple[Tranche | None, ...]
    last_as_of: datetime | None = None

    def __post_init__(self) -> None:
        pairs = tuple(sorted(self.pair_universe))
        tranches = tuple(self.tranches)
        object.__setattr__(self, "pair_universe", pairs)
        object.__setattr__(self, "tranches", tranches)
        if not self.model_version or not self.model_fingerprint:
            msg = "tranche state requires model identity"
            raise ValueError(msg)
        if not pairs or len(pairs) != len(set(pairs)):
            msg = "tranche pair universe must be non-empty and unique"
            raise ValueError(msg)
        if len(tranches) != 5:
            msg = "tranche state requires exactly five slots"
            raise ValueError(msg)
        if not 0 <= self.next_slot < 5:
            msg = "next tranche slot must be between zero and four"
            raise ValueError(msg)
        if self.last_as_of is not None:
            object.__setattr__(self, "last_as_of", utc_timestamp(self.last_as_of))
        expected = pairs
        for tranche in tranches:
            if (
                tranche is not None
                and tuple(pair for pair, _ in tranche.full_target_weights) != expected
            ):
                msg = "every tranche must cover the state pair universe"
                raise ValueError(msg)

    def to_jsonable(self) -> dict[str, Any]:
        return {
            "model_version": self.model_version,
            "model_fingerprint": self.model_fingerprint,
            "pair_universe": list(self.pair_universe),
            "next_slot": self.next_slot,
            "last_as_of": self.last_as_of.isoformat() if self.last_as_of is not None else None,
            "tranches": [
                None
                if tranche is None
                else {
                    "opened_as_of": tranche.opened_as_of.isoformat(),
                    "full_target_weights": [
                        {"instrument": pair, "weight": weight}
                        for pair, weight in tranche.full_target_weights
                    ],
                }
                for tranche in self.tranches
            ],
        }

    @classmethod
    def from_jsonable(cls, payload: dict[str, Any]) -> "TrancheState":
        last_as_of = payload.get("last_as_of")
        return cls(
            model_version=str(payload["model_version"]),
            model_fingerprint=str(payload["model_fingerprint"]),
            pair_universe=tuple(str(pair) for pair in payload["pair_universe"]),
            next_slot=int(payload["next_slot"]),
            last_as_of=(
                datetime.fromisoformat(str(last_as_of)) if last_as_of is not None else None
            ),
            tranches=tuple(
                None
                if item is None
                else Tranche(
                    opened_as_of=datetime.fromisoformat(str(item["opened_as_of"])),
                    full_target_weights=tuple(
                        (str(weight["instrument"]), float(weight["weight"]))
                        for weight in item["full_target_weights"]
                    ),
                )
                for item in payload["tranches"]
            ),
        )


@dataclass(frozen=True)
class TrancheDecision:
    as_of: datetime
    replaced_slot: int
    target_pair_weights: NamedValues
    order_deltas: NamedValues
    next_state: TrancheState

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", utc_timestamp(self.as_of))
        object.__setattr__(
            self,
            "target_pair_weights",
            freeze_named_values(self.target_pair_weights, field_name="target_pair_weights"),
        )
        object.__setattr__(
            self,
            "order_deltas",
            freeze_named_values(self.order_deltas, field_name="order_deltas"),
        )
        if not 0 <= self.replaced_slot < 5:
            msg = "replaced_slot must be between zero and four"
            raise ValueError(msg)
        target_pairs = tuple(pair for pair, _ in self.target_pair_weights)
        delta_pairs = tuple(pair for pair, _ in self.order_deltas)
        if target_pairs != delta_pairs or target_pairs != self.next_state.pair_universe:
            msg = "tranche decision vectors must match the state pair universe"
            raise ValueError(msg)


def initial_tranche_state(spec: PortfolioModelSpec) -> TrancheState:
    return TrancheState(
        model_version=spec.model_version,
        model_fingerprint=spec.fingerprint(),
        pair_universe=spec.pair_universe,
        next_slot=0,
        tranches=(None, None, None, None, None),
    )


def advance_tranches(
    state: TrancheState,
    target: PortfolioTarget,
    *,
    current_pair_weights: NamedValues | Mapping[str, float] | None = None,
) -> TrancheDecision:
    """Replace one daily slot and emit delta orders to the five-slot average."""
    if target.model_version != state.model_version:
        msg = "target model version does not match tranche state"
        raise ValueError(msg)
    if target.model_fingerprint != state.model_fingerprint:
        msg = "target model fingerprint does not match tranche state"
        raise ValueError(msg)
    if tuple(pair for pair, _ in target.pair_weights) != state.pair_universe:
        msg = "target pair universe does not match tranche state"
        raise ValueError(msg)
    if state.last_as_of is not None and target.as_of <= state.last_as_of:
        msg = "tranche targets must move strictly forward in as_of time"
        raise ValueError(msg)

    tranches = list(state.tranches)
    slot = state.next_slot
    tranches[slot] = Tranche(
        opened_as_of=target.as_of,
        full_target_weights=target.pair_weights,
    )
    aggregate = _aggregate(tuple(tranches), state.pair_universe)
    if current_pair_weights is None:
        current = _aggregate(state.tranches, state.pair_universe)
    else:
        current = freeze_named_values(
            current_pair_weights,
            field_name="current_pair_weights",
        )
        if tuple(pair for pair, _ in current) != state.pair_universe:
            msg = "current pair weights must cover exactly the tranche universe"
            raise ValueError(msg)
    current_map = values_dict(current)
    deltas = freeze_named_values(
        {pair: value - current_map[pair] for pair, value in aggregate},
        field_name="order_deltas",
    )
    next_state = TrancheState(
        model_version=state.model_version,
        model_fingerprint=state.model_fingerprint,
        pair_universe=state.pair_universe,
        next_slot=(slot + 1) % 5,
        tranches=tuple(tranches),
        last_as_of=target.as_of,
    )
    return TrancheDecision(
        as_of=target.as_of,
        replaced_slot=slot,
        target_pair_weights=aggregate,
        order_deltas=deltas,
        next_state=next_state,
    )


def _aggregate(
    tranches: tuple[Tranche | None, ...],
    pairs: tuple[str, ...],
) -> NamedValues:
    totals = {pair: 0.0 for pair in pairs}
    for tranche in tranches:
        if tranche is None:
            continue
        for pair, value in tranche.full_target_weights:
            totals[pair] += value / 5.0
    return freeze_named_values(totals, field_name="aggregate_weights")
