"""Frozen configuration contracts for one reproducible portfolio model."""

from dataclasses import asdict, dataclass, field
from hashlib import sha256
from json import dumps
from math import isfinite

from harbor_bot.portfolio.models import split_instrument


@dataclass(frozen=True)
class AlphaSpec:
    momentum_lookbacks: tuple[int, ...] = (21, 63, 126)
    momentum_skip: int = 5
    reversal_horizon: int = 5
    momentum_weight: float = 1.0
    reversal_weight: float = 0.0
    carry_weight: float = 0.0

    def __post_init__(self) -> None:
        lookbacks = tuple(sorted(self.momentum_lookbacks))
        object.__setattr__(self, "momentum_lookbacks", lookbacks)
        if not lookbacks or len(lookbacks) != len(set(lookbacks)):
            msg = "momentum_lookbacks must be non-empty and unique"
            raise ValueError(msg)
        if any(lookback <= 0 for lookback in lookbacks):
            msg = "momentum lookbacks must be positive"
            raise ValueError(msg)
        if self.momentum_skip < 0:
            msg = "momentum_skip cannot be negative"
            raise ValueError(msg)
        if self.reversal_horizon <= 0:
            msg = "reversal_horizon must be positive"
            raise ValueError(msg)
        weights = (self.momentum_weight, self.reversal_weight, self.carry_weight)
        if any(not isfinite(weight) or weight < 0 for weight in weights):
            msg = "alpha weights must be finite and non-negative"
            raise ValueError(msg)
        if sum(weights) <= 0:
            msg = "at least one alpha weight must be positive"
            raise ValueError(msg)

    @property
    def minimum_history(self) -> int:
        return max(max(self.momentum_lookbacks) + self.momentum_skip, self.reversal_horizon)


@dataclass(frozen=True)
class HarCoefficients:
    """Fixed HAR variance coefficients; estimation belongs in offline research."""

    intercept: float = 1e-8
    daily: float = 0.20
    weekly: float = 0.35
    monthly: float = 0.40
    weekly_window: int = 5
    monthly_window: int = 22
    variance_floor: float = 1e-10
    version: str = "har-fixed-v1"

    def __post_init__(self) -> None:
        numeric = (self.intercept, self.daily, self.weekly, self.monthly, self.variance_floor)
        if any(not isfinite(value) or value < 0 for value in numeric):
            msg = "HAR coefficients must be finite and non-negative"
            raise ValueError(msg)
        if self.weekly_window <= 0 or self.monthly_window < self.weekly_window:
            msg = "HAR windows must be positive with monthly >= weekly"
            raise ValueError(msg)
        if self.variance_floor <= 0:
            msg = "HAR variance_floor must be positive"
            raise ValueError(msg)
        if not self.version.strip():
            msg = "HAR coefficient version cannot be empty"
            raise ValueError(msg)


@dataclass(frozen=True)
class RiskSpec:
    covariance_lookback: int = 60
    correlation_shrinkage: float = 0.25
    target_annual_volatility: float = 0.10
    annualization_sessions: int = 252
    ridge: float = 1e-10
    har_mode: str = "expanding_ridge"
    har_min_training_observations: int = 60
    har_regression_ridge: float = 1e-8
    har_clip_quantiles: tuple[float, float] = (0.01, 0.99)
    har: HarCoefficients = field(default_factory=HarCoefficients)

    def __post_init__(self) -> None:
        clip_quantiles = tuple(float(value) for value in self.har_clip_quantiles)
        object.__setattr__(self, "har_clip_quantiles", clip_quantiles)
        if len(clip_quantiles) != 2:
            msg = "HAR clip quantiles must contain lower and upper values"
            raise ValueError(msg)
        if self.covariance_lookback < 2:
            msg = "covariance_lookback must be at least two"
            raise ValueError(msg)
        if not 0 <= self.correlation_shrinkage <= 1:
            msg = "correlation_shrinkage must be between zero and one"
            raise ValueError(msg)
        if not isfinite(self.target_annual_volatility) or self.target_annual_volatility <= 0:
            msg = "target_annual_volatility must be finite and positive"
            raise ValueError(msg)
        if self.annualization_sessions <= 0:
            msg = "annualization_sessions must be positive"
            raise ValueError(msg)
        if not isfinite(self.ridge) or self.ridge <= 0:
            msg = "risk ridge must be finite and positive"
            raise ValueError(msg)
        if self.har_mode not in {"expanding_ridge", "fixed"}:
            msg = "har_mode must be expanding_ridge or fixed"
            raise ValueError(msg)
        if self.har_min_training_observations < 2:
            msg = "HAR minimum training observations must be at least two"
            raise ValueError(msg)
        if not isfinite(self.har_regression_ridge) or self.har_regression_ridge <= 0:
            msg = "HAR regression ridge must be finite and positive"
            raise ValueError(msg)
        lower, upper = clip_quantiles
        if not 0 <= lower < upper <= 1:
            msg = "HAR clip quantiles must satisfy 0 <= lower < upper <= 1"
            raise ValueError(msg)

    @property
    def minimum_history(self) -> int:
        har_history = self.har.monthly_window
        if self.har_mode == "expanding_ridge":
            har_history += self.har_min_training_observations
        return max(self.covariance_lookback, har_history)

    @property
    def target_daily_volatility(self) -> float:
        return self.target_annual_volatility / self.annualization_sessions**0.5


@dataclass(frozen=True)
class PortfolioConstraints:
    """Convex limits expressed as fractions of current marked-to-market NAV."""

    max_gross_exposure: float = 2.0
    max_currency_concentration: float = 0.75
    max_pair_concentration: float = 0.35
    max_turnover: float = 2.0

    def __post_init__(self) -> None:
        values = (
            self.max_gross_exposure,
            self.max_currency_concentration,
            self.max_pair_concentration,
            self.max_turnover,
        )
        if any(not isfinite(value) or value <= 0 for value in values):
            msg = "portfolio constraints must be finite and positive"
            raise ValueError(msg)


@dataclass(frozen=True)
class ExecutionCostSpec:
    slippage_bps: float = 0.10
    commission_bps: float = 0.0

    def __post_init__(self) -> None:
        if any(
            not isfinite(value) or value < 0 for value in (self.slippage_bps, self.commission_bps)
        ):
            msg = "execution costs must be finite and non-negative"
            raise ValueError(msg)


@dataclass(frozen=True)
class PortfolioModelSpec:
    """A complete, immutable and fingerprinted model definition."""

    model_id: str
    version: str
    pair_universe: tuple[str, ...]
    home_currency: str = "USD"
    alpha: AlphaSpec = field(default_factory=AlphaSpec)
    risk: RiskSpec = field(default_factory=RiskSpec)
    constraints: PortfolioConstraints = field(default_factory=PortfolioConstraints)
    execution: ExecutionCostSpec = field(default_factory=ExecutionCostSpec)
    tranche_count: int = 5

    def __post_init__(self) -> None:
        pairs = tuple(sorted(self.pair_universe))
        object.__setattr__(self, "pair_universe", pairs)
        if not self.model_id.strip() or not self.version.strip():
            msg = "model_id and version cannot be empty"
            raise ValueError(msg)
        if not pairs or len(pairs) != len(set(pairs)):
            msg = "pair_universe must be non-empty and unique"
            raise ValueError(msg)
        for pair in pairs:
            split_instrument(pair)
        if self.home_currency not in self.currencies:
            msg = "home_currency must be present in the pair universe"
            raise ValueError(msg)
        if self.tranche_count != 5:
            msg = "portfolio model requires exactly five staggered tranches"
            raise ValueError(msg)
        _require_connected(pairs)

    @property
    def currencies(self) -> tuple[str, ...]:
        return tuple(
            sorted({currency for pair in self.pair_universe for currency in split_instrument(pair)})
        )

    @property
    def model_version(self) -> str:
        return f"{self.model_id}@{self.version}"

    @property
    def minimum_history(self) -> int:
        return max(self.alpha.minimum_history, self.risk.minimum_history)

    def fingerprint(self) -> str:
        payload = dumps(asdict(self), sort_keys=True, separators=(",", ":"), allow_nan=False)
        return sha256(payload.encode()).hexdigest()


def _require_connected(pairs: tuple[str, ...]) -> None:
    adjacency: dict[str, set[str]] = {}
    for pair in pairs:
        base, quote = split_instrument(pair)
        adjacency.setdefault(base, set()).add(quote)
        adjacency.setdefault(quote, set()).add(base)
    pending = [min(adjacency)]
    visited: set[str] = set()
    while pending:
        currency = pending.pop()
        if currency in visited:
            continue
        visited.add(currency)
        pending.extend(sorted(adjacency[currency] - visited, reverse=True))
    if visited != set(adjacency):
        msg = "pair_universe must form one connected currency graph"
        raise ValueError(msg)


H117_PAIR_UNIVERSE = (
    "AUD_JPY",
    "AUD_USD",
    "EUR_GBP",
    "EUR_JPY",
    "EUR_USD",
    "GBP_JPY",
    "GBP_USD",
    "USD_JPY",
)


def h117_v1_spec() -> PortfolioModelSpec:
    """Return the frozen H117 champion definition; inputs and costs remain explicit."""
    return PortfolioModelSpec(
        model_id="h117",
        version="v1",
        pair_universe=H117_PAIR_UNIVERSE,
    )
