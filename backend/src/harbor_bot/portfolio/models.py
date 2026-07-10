"""Immutable value objects for the pure multi-currency portfolio core."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite

NamedValues = tuple[tuple[str, float], ...]


def utc_timestamp(value: datetime, *, field_name: str = "as_of") -> datetime:
    """Return an aware timestamp normalized to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        msg = f"{field_name} must be timezone-aware"
        raise ValueError(msg)
    return value.astimezone(UTC)


def freeze_named_values(
    values: Mapping[str, float] | Iterable[tuple[str, float]],
    *,
    field_name: str,
    positive: bool = False,
    non_negative: bool = False,
) -> NamedValues:
    """Copy a named vector into a deterministic, immutable representation."""
    items = values.items() if isinstance(values, Mapping) else values
    frozen = tuple(sorted((str(name), float(value)) for name, value in items))
    names = [name for name, _ in frozen]
    if not frozen:
        msg = f"{field_name} cannot be empty"
        raise ValueError(msg)
    if any(not name for name in names):
        msg = f"{field_name} names cannot be empty"
        raise ValueError(msg)
    if len(names) != len(set(names)):
        msg = f"{field_name} names must be unique"
        raise ValueError(msg)
    if any(not isfinite(value) for _, value in frozen):
        msg = f"{field_name} values must be finite"
        raise ValueError(msg)
    if positive and any(value <= 0 for _, value in frozen):
        msg = f"{field_name} values must be positive"
        raise ValueError(msg)
    if non_negative and any(value < 0 for _, value in frozen):
        msg = f"{field_name} values cannot be negative"
        raise ValueError(msg)
    return frozen


def values_dict(values: NamedValues) -> dict[str, float]:
    return dict(values)


def split_instrument(instrument: str) -> tuple[str, str]:
    """Split an OANDA-style pair name into distinct base and quote currencies."""
    parts = instrument.split("_")
    if len(parts) != 2 or not all(parts) or parts[0] == parts[1]:
        msg = f"invalid FX instrument {instrument!r}; expected BASE_QUOTE"
        raise ValueError(msg)
    return parts[0], parts[1]


@dataclass(frozen=True)
class DailyPairClose:
    """One complete pair close at a caller-defined daily decision cutoff."""

    instrument: str
    as_of: datetime
    close: float
    complete: bool = True

    def __post_init__(self) -> None:
        split_instrument(self.instrument)
        object.__setattr__(self, "as_of", utc_timestamp(self.as_of))
        object.__setattr__(self, "close", float(self.close))
        if not self.complete:
            msg = "portfolio decisions require closed daily observations"
            raise ValueError(msg)
        if not isfinite(self.close) or self.close <= 0:
            msg = "daily close must be finite and positive"
            raise ValueError(msg)


@dataclass(frozen=True)
class ClosedDailyPanel:
    """A synchronized cross-section available at exactly one decision time."""

    as_of: datetime
    closes: tuple[DailyPairClose, ...]

    def __post_init__(self) -> None:
        as_of = utc_timestamp(self.as_of)
        closes = tuple(sorted(self.closes, key=lambda item: item.instrument))
        object.__setattr__(self, "as_of", as_of)
        object.__setattr__(self, "closes", closes)
        if not closes:
            msg = "closed daily panel cannot be empty"
            raise ValueError(msg)
        instruments = [item.instrument for item in closes]
        if len(instruments) != len(set(instruments)):
            msg = "closed daily panel instruments must be unique"
            raise ValueError(msg)
        if any(item.as_of != as_of for item in closes):
            msg = "every daily close must have the panel's synchronized as_of timestamp"
            raise ValueError(msg)

    @property
    def instruments(self) -> tuple[str, ...]:
        return tuple(item.instrument for item in self.closes)

    @property
    def currencies(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                {currency for item in self.closes for currency in split_instrument(item.instrument)}
            )
        )

    def prices(self) -> dict[str, float]:
        return {item.instrument: item.close for item in self.closes}


@dataclass(frozen=True)
class CurrencyReturnEstimate:
    """Least-squares currency factors and pair residuals for one panel interval."""

    from_as_of: datetime
    as_of: datetime
    currency_returns: NamedValues
    pair_returns: NamedValues
    residual_returns: NamedValues

    def __post_init__(self) -> None:
        start = utc_timestamp(self.from_as_of, field_name="from_as_of")
        end = utc_timestamp(self.as_of)
        object.__setattr__(self, "from_as_of", start)
        object.__setattr__(self, "as_of", end)
        object.__setattr__(
            self,
            "currency_returns",
            freeze_named_values(self.currency_returns, field_name="currency_returns"),
        )
        object.__setattr__(
            self,
            "pair_returns",
            freeze_named_values(self.pair_returns, field_name="pair_returns"),
        )
        object.__setattr__(
            self,
            "residual_returns",
            freeze_named_values(self.residual_returns, field_name="residual_returns"),
        )
        if end <= start:
            msg = "currency return interval must move forward in time"
            raise ValueError(msg)
        if tuple(name for name, _ in self.pair_returns) != tuple(
            name for name, _ in self.residual_returns
        ):
            msg = "pair and residual return instruments must match"
            raise ValueError(msg)

    @property
    def currencies(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.currency_returns)

    @property
    def instruments(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.pair_returns)


@dataclass(frozen=True)
class CarrySnapshot:
    """Caller-supplied annualized currency carry inputs; never synthesized here."""

    as_of: datetime
    annualized_rates: NamedValues
    observation_as_of: datetime
    published_as_of: datetime
    source: str
    source_version: str
    tenor: str
    revision_policy: str

    def __post_init__(self) -> None:
        as_of = utc_timestamp(self.as_of)
        observed = utc_timestamp(self.observation_as_of, field_name="observation_as_of")
        published = utc_timestamp(self.published_as_of, field_name="published_as_of")
        object.__setattr__(self, "as_of", as_of)
        object.__setattr__(self, "observation_as_of", observed)
        object.__setattr__(self, "published_as_of", published)
        object.__setattr__(
            self,
            "annualized_rates",
            freeze_named_values(self.annualized_rates, field_name="annualized_rates"),
        )
        metadata = (self.source, self.source_version, self.tenor, self.revision_policy)
        if any(not value.strip() for value in metadata):
            msg = "carry source, version, tenor, and revision policy cannot be empty"
            raise ValueError(msg)
        if observed > published or published > as_of:
            msg = "carry observation and publication timestamps cannot exceed decision as_of"
            raise ValueError(msg)


@dataclass(frozen=True)
class HarRiskForecast:
    """One-step daily variance forecast aligned to a closed decision panel."""

    as_of: datetime
    daily_variances: NamedValues
    source_version: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", utc_timestamp(self.as_of))
        object.__setattr__(
            self,
            "daily_variances",
            freeze_named_values(
                self.daily_variances,
                field_name="daily_variances",
                positive=True,
            ),
        )
        if not self.source_version.strip():
            msg = "HAR source_version cannot be empty"
            raise ValueError(msg)

    @property
    def currencies(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.daily_variances)


@dataclass(frozen=True)
class CovarianceForecast:
    """Named, symmetric daily covariance matrix."""

    as_of: datetime
    currencies: tuple[str, ...]
    matrix: tuple[tuple[float, ...], ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", utc_timestamp(self.as_of))
        currencies = tuple(self.currencies)
        matrix = tuple(tuple(float(value) for value in row) for row in self.matrix)
        object.__setattr__(self, "currencies", currencies)
        object.__setattr__(self, "matrix", matrix)
        if not currencies or tuple(sorted(currencies)) != currencies:
            msg = "covariance currencies must be non-empty, unique, and sorted"
            raise ValueError(msg)
        if len(set(currencies)) != len(currencies):
            msg = "covariance currencies must be unique"
            raise ValueError(msg)
        size = len(currencies)
        if len(matrix) != size or any(len(row) != size for row in matrix):
            msg = "covariance matrix shape must match currencies"
            raise ValueError(msg)
        for row in range(size):
            for column in range(size):
                value = matrix[row][column]
                if not isfinite(value):
                    msg = "covariance entries must be finite"
                    raise ValueError(msg)
                if abs(value - matrix[column][row]) > 1e-12:
                    msg = "covariance matrix must be symmetric"
                    raise ValueError(msg)
            if matrix[row][row] <= 0:
                msg = "covariance diagonal must be positive"
                raise ValueError(msg)


@dataclass(frozen=True)
class PortfolioTarget:
    """Constrained targets expressed in both currencies and tradable pairs."""

    as_of: datetime
    model_version: str
    model_fingerprint: str
    currency_exposures: NamedValues
    pair_weights: NamedValues
    expected_daily_volatility: float
    gross_exposure: float
    turnover: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", utc_timestamp(self.as_of))
        object.__setattr__(
            self,
            "currency_exposures",
            freeze_named_values(self.currency_exposures, field_name="currency_exposures"),
        )
        object.__setattr__(
            self,
            "pair_weights",
            freeze_named_values(self.pair_weights, field_name="pair_weights"),
        )
        for field_name in ("expected_daily_volatility", "gross_exposure", "turnover"):
            value = float(getattr(self, field_name))
            object.__setattr__(self, field_name, value)
            if not isfinite(value) or value < 0:
                msg = f"{field_name} must be finite and non-negative"
                raise ValueError(msg)
        if not self.model_version or not self.model_fingerprint:
            msg = "portfolio target requires a model version and fingerprint"
            raise ValueError(msg)
        if abs(sum(value for _, value in self.currency_exposures)) > 1e-9:
            msg = "currency exposures must be net neutral"
            raise ValueError(msg)
