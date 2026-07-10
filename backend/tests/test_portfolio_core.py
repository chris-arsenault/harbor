from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from math import exp, sin

import pytest

from harbor_bot.portfolio import (
    H117_PAIR_UNIVERSE,
    AlphaSpec,
    CarrySnapshot,
    ClosedDailyPanel,
    CovarianceForecast,
    CurrencyReturnEstimate,
    DailyPairClose,
    HarCoefficients,
    HarRiskForecast,
    PortfolioConstraints,
    PortfolioModelSpec,
    PortfolioTarget,
    RiskSpec,
    advance_tranches,
    build_return_history,
    carry_alpha,
    construct_target,
    currency_exposures_from_pairs,
    estimate_currency_returns,
    expanding_har_forecast,
    forecast_covariance,
    generate_target,
    h117_v1_spec,
    har_forecast_from_returns,
    initial_tranche_state,
    map_currency_exposures_to_pairs,
    medium_term_momentum,
    short_horizon_residual_reversal,
)


def test_closed_panel_requires_complete_synchronized_observations() -> None:
    as_of = _ts(0)
    with pytest.raises(ValueError, match="closed daily"):
        DailyPairClose("EUR_USD", as_of, 1.1, complete=False)
    with pytest.raises(ValueError, match="synchronized"):
        ClosedDailyPanel(
            as_of=as_of,
            closes=(DailyPairClose("EUR_USD", _ts(1), 1.1),),
        )
    with pytest.raises(ValueError, match="timezone-aware"):
        DailyPairClose("EUR_USD", datetime(2026, 1, 1), 1.1)


def test_incidence_least_squares_recovers_latent_currency_returns() -> None:
    latent = {"EUR": 0.010, "GBP": -0.002, "USD": -0.008}
    previous = _panel(0, {"EUR": 0.0, "GBP": 0.0, "USD": 0.0})
    current = _panel(1, latent)

    result = estimate_currency_returns(previous, current)

    assert dict(result.currency_returns) == pytest.approx(latent, abs=1e-12)
    assert dict(result.pair_returns) == pytest.approx(
        {"EUR_GBP": 0.012, "EUR_USD": 0.018, "GBP_USD": 0.006},
        abs=1e-12,
    )
    assert dict(result.residual_returns) == pytest.approx(
        {"EUR_GBP": 0.0, "EUR_USD": 0.0, "GBP_USD": 0.0},
        abs=1e-12,
    )
    assert sum(dict(result.currency_returns).values()) == pytest.approx(0.0, abs=1e-12)


def test_return_history_rejects_universe_changes_and_out_of_order_panels() -> None:
    first = _panel(0, {"EUR": 0.0, "GBP": 0.0, "USD": 0.0})
    second = _panel(1, {"EUR": 0.01, "GBP": 0.0, "USD": -0.01})
    reduced = ClosedDailyPanel(
        as_of=_ts(2),
        closes=(DailyPairClose("EUR_USD", _ts(2), 1.1),),
    )

    with pytest.raises(ValueError, match="same synchronized instrument universe"):
        estimate_currency_returns(first, reduced)
    with pytest.raises(ValueError, match="strictly ordered"):
        build_return_history((second, first))


def test_currency_alpha_models_use_currency_factors_not_pair_rank_duplication() -> None:
    history = _history(
        [
            {"EUR": 0.001, "GBP": 0.0, "USD": -0.001},
            {"EUR": 0.001, "GBP": 0.0, "USD": -0.001},
            {"EUR": 0.001, "GBP": 0.0, "USD": -0.001},
            {"EUR": 0.010, "GBP": -0.004, "USD": -0.006},
            {"EUR": 0.010, "GBP": -0.004, "USD": -0.006},
        ]
    )

    momentum = dict(medium_term_momentum(history, lookbacks=(2, 3), skip=2))
    reversal = dict(short_horizon_residual_reversal(history, horizon=2))

    assert momentum["EUR"] > momentum["GBP"] > momentum["USD"]
    assert reversal["EUR"] < reversal["GBP"] < reversal["USD"]
    assert sum(momentum.values()) == pytest.approx(0.0)
    assert sum(reversal.values()) == pytest.approx(0.0)
    assert sum(abs(value) for value in momentum.values()) == pytest.approx(1.0)
    assert sum(abs(value) for value in reversal.values()) == pytest.approx(1.0)


def test_carry_is_an_explicit_synchronized_complete_input() -> None:
    snapshot = CarrySnapshot(
        as_of=_ts(3),
        annualized_rates={"EUR": 0.02, "GBP": 0.04, "USD": 0.01},
        observation_as_of=_ts(1),
        published_as_of=_ts(2),
        source="central-bank-test",
        source_version="rates-2026-01-04",
        tenor="overnight",
        revision_policy="first-release",
    )

    scores = dict(carry_alpha(snapshot, currencies=("USD", "EUR", "GBP"), as_of=_ts(3)))

    assert scores["GBP"] > scores["EUR"] > scores["USD"]
    with pytest.raises(ValueError, match="synchronized"):
        carry_alpha(snapshot, currencies=("EUR", "GBP", "USD"), as_of=_ts(4))
    with pytest.raises(ValueError, match="exactly"):
        carry_alpha(snapshot, currencies=("EUR", "USD"), as_of=_ts(3))


def test_har_adapter_uses_fixed_daily_weekly_monthly_variance_inputs() -> None:
    history = _history(
        [
            {"EUR": 0.01, "GBP": 0.00, "USD": -0.01},
            {"EUR": 0.02, "GBP": -0.01, "USD": -0.01},
            {"EUR": 0.03, "GBP": -0.01, "USD": -0.02},
        ]
    )
    coefficients = HarCoefficients(
        intercept=0.0,
        daily=1.0,
        weekly=1.0,
        monthly=1.0,
        weekly_window=2,
        monthly_window=3,
        variance_floor=1e-12,
        version="test-har",
    )

    forecast = har_forecast_from_returns(history, coefficients=coefficients)

    eur_squared = [0.01**2, 0.02**2, 0.03**2]
    expected_eur = eur_squared[-1] + sum(eur_squared[-2:]) / 2 + sum(eur_squared) / 3
    assert dict(forecast.daily_variances)["EUR"] == pytest.approx(expected_eur)
    assert forecast.as_of == history[-1].as_of
    assert forecast.source_version == "test-har"


def test_expanding_har_uses_only_past_training_targets_and_clips_prediction() -> None:
    rows = [
        {"EUR": value, "GBP": -value / 2, "USD": -value / 2}
        for value in (0.01, 0.012, 0.009, 0.015, 0.011, 0.014, 0.013, 0.016)
    ]
    history = _history(rows)

    forecast = expanding_har_forecast(
        history,
        weekly_window=2,
        monthly_window=3,
        minimum_training_observations=5,
        ridge=1e-8,
        clip_quantiles=(0.1, 0.9),
        variance_floor=1e-12,
    )

    assert forecast.as_of == history[-1].as_of
    assert forecast.source_version.startswith("expanding-har-ridge-v1")
    eur_training_targets = [value**2 for value in (0.015, 0.011, 0.014, 0.013, 0.016)]
    assert (
        min(eur_training_targets)
        <= dict(forecast.daily_variances)["EUR"]
        <= max(eur_training_targets)
    )


def test_covariance_combines_har_diagonal_with_shrunk_sample_correlation() -> None:
    history = _history(
        [
            {"EUR": 0.01, "GBP": 0.00, "USD": -0.01},
            {"EUR": 0.02, "GBP": -0.01, "USD": -0.01},
            {"EUR": -0.01, "GBP": 0.02, "USD": -0.01},
            {"EUR": 0.00, "GBP": -0.01, "USD": 0.01},
        ]
    )
    variances = {
        currency: value
        for currency, value in zip(
            history[-1].currencies,
            (1e-4, 4e-4, 9e-4),
            strict=True,
        )
    }
    forecast = HarRiskForecast(
        as_of=history[-1].as_of,
        daily_variances=variances,
        source_version="external-h110-adapter-v1",
    )

    covariance = forecast_covariance(
        history,
        forecast,
        lookback=4,
        correlation_shrinkage=1.0,
    )

    assert tuple(covariance.matrix[index][index] for index in range(3)) == pytest.approx(
        tuple(variances[currency] for currency in covariance.currencies)
    )
    assert covariance.matrix[0][1] == pytest.approx(0.0)
    assert covariance.matrix[1][2] == pytest.approx(0.0)
    with pytest.raises(ValueError, match="synchronized"):
        forecast_covariance(
            history,
            HarRiskForecast(
                as_of=_ts(99),
                daily_variances=variances,
                source_version="future",
            ),
            lookback=4,
            correlation_shrinkage=0.25,
        )


def test_currency_exposure_mapping_is_exact_minimum_gross_and_order_deterministic() -> None:
    exposures = {"EUR": 0.6, "GBP": -0.2, "USD": -0.4}

    first = map_currency_exposures_to_pairs(
        exposures,
        pair_universe=("GBP_USD", "EUR_USD", "EUR_GBP"),
    )
    second = map_currency_exposures_to_pairs(
        tuple(reversed(tuple(exposures.items()))),
        pair_universe=("EUR_GBP", "EUR_USD", "GBP_USD"),
    )

    assert first == second
    assert currency_exposures_from_pairs(first) == pytest.approx(exposures, abs=1e-12)
    assert dict(first) == pytest.approx({"EUR_GBP": 0.2, "EUR_USD": 0.4, "GBP_USD": 0.0})
    assert sum(abs(value) for _, value in first) == pytest.approx(0.6)


def test_target_construction_enforces_gross_currency_pair_and_turnover_limits() -> None:
    spec = _spec(
        constraints=PortfolioConstraints(
            max_gross_exposure=0.30,
            max_currency_concentration=0.20,
            max_pair_concentration=0.15,
            max_turnover=0.10,
        )
    )
    covariance = CovarianceForecast(
        as_of=_ts(8),
        currencies=spec.currencies,
        matrix=((0.0001, 0.0, 0.0), (0.0, 0.0001, 0.0), (0.0, 0.0, 0.0001)),
    )

    target = construct_target(
        as_of=_ts(8),
        alpha=(("EUR", 2.0), ("GBP", -0.5), ("USD", -1.5)),
        covariance=covariance,
        spec=spec,
    )

    pair_weights = dict(target.pair_weights)
    currencies = dict(target.currency_exposures)
    assert target.gross_exposure <= 0.30 + 1e-12
    assert target.turnover == pytest.approx(0.10)
    assert max(abs(value) for value in pair_weights.values()) <= 0.15 + 1e-12
    assert max(abs(value) for value in currencies.values()) <= 0.20 + 1e-12
    assert sum(currencies.values()) == pytest.approx(0.0, abs=1e-12)
    assert target.expected_daily_volatility <= spec.risk.target_daily_volatility


def test_model_spec_is_frozen_versioned_connected_and_fingerprinted() -> None:
    spec = _spec()
    same = _spec()

    assert spec.model_version == "currency-factors@1.0.0"
    assert spec.fingerprint() == same.fingerprint()
    assert len(spec.fingerprint()) == 64
    with pytest.raises(FrozenInstanceError):
        spec.version = "mutated"
    with pytest.raises(ValueError, match="connected"):
        PortfolioModelSpec(
            model_id="bad",
            version="1",
            pair_universe=("EUR_USD", "GBP_JPY"),
        )


def test_h117_factory_freezes_champion_signal_risk_and_limits() -> None:
    spec = h117_v1_spec()

    assert spec.pair_universe == H117_PAIR_UNIVERSE
    assert spec.currencies == ("AUD", "EUR", "GBP", "JPY", "USD")
    assert spec.home_currency == "USD"
    assert spec.alpha.momentum_lookbacks == (21, 63, 126)
    assert spec.alpha.momentum_skip == 5
    assert spec.alpha.reversal_horizon == 5
    assert (
        spec.alpha.momentum_weight,
        spec.alpha.reversal_weight,
        spec.alpha.carry_weight,
    ) == (1.0, 0.0, 0.0)
    assert spec.risk.target_annual_volatility == 0.10
    assert spec.risk.har_mode == "expanding_ridge"
    assert spec.constraints.max_currency_concentration == 0.75
    assert spec.constraints.max_pair_concentration == 0.35
    assert spec.constraints.max_gross_exposure == 2.0
    assert spec.tranche_count == 5
    with pytest.raises(ValueError, match="exactly five"):
        PortfolioModelSpec(
            model_id="bad",
            version="1",
            pair_universe=("EUR_USD",),
            tranche_count=4,
        )


def test_h117_default_expanding_model_generates_a_constrained_target() -> None:
    spec = h117_v1_spec()
    panels = _h117_panels(spec.minimum_history + 1)

    target = generate_target(spec, panels)

    assert target.as_of == panels[-1].as_of
    assert tuple(pair for pair, _ in target.pair_weights) == H117_PAIR_UNIVERSE
    assert target.gross_exposure <= 2.0 + 1e-12
    assert max(abs(value) for _, value in target.pair_weights) <= 0.35 + 1e-12
    assert max(abs(value) for _, value in target.currency_exposures) <= 0.75 + 1e-12
    assert sum(value for _, value in target.currency_exposures) == pytest.approx(0.0)


def test_generate_target_requires_real_carry_and_is_prefix_deterministic() -> None:
    spec = _spec(
        alpha=AlphaSpec(
            momentum_lookbacks=(2, 3),
            momentum_skip=1,
            reversal_horizon=2,
            momentum_weight=0.5,
            reversal_weight=0.25,
            carry_weight=0.25,
        )
    )
    panels = _path_panels(8)

    with pytest.raises(ValueError, match="carry input is required"):
        generate_target(spec, panels)
    carry = CarrySnapshot(
        as_of=panels[-1].as_of,
        annualized_rates={"EUR": 0.02, "GBP": 0.04, "USD": 0.01},
        observation_as_of=panels[-3].as_of,
        published_as_of=panels[-2].as_of,
        source="central-bank-test",
        source_version="rates-v1",
        tenor="overnight",
        revision_policy="first-release",
    )
    first = generate_target(spec, tuple(panels), carry=carry)
    second = generate_target(spec, list(panels), carry=carry)

    assert first == second
    assert first.as_of == panels[-1].as_of
    assert first.model_fingerprint == spec.fingerprint()


def test_five_tranches_ramp_then_hold_the_average_and_reject_stale_targets() -> None:
    spec = _spec()
    state = initial_tranche_state(spec)
    full_weights = (("EUR_GBP", 0.2), ("EUR_USD", 0.3), ("GBP_USD", 0.1))

    for day in range(5):
        target = _target(spec, day, full_weights)
        decision = advance_tranches(state, target)
        assert decision.replaced_slot == day
        assert dict(decision.target_pair_weights) == pytest.approx(
            {pair: value * (day + 1) / 5 for pair, value in full_weights}
        )
        state = decision.next_state

    sixth = advance_tranches(state, _target(spec, 5, full_weights))
    assert sixth.replaced_slot == 0
    assert dict(sixth.target_pair_weights) == pytest.approx(dict(full_weights))
    assert dict(sixth.order_deltas) == pytest.approx({pair: 0.0 for pair, _ in full_weights})
    with pytest.raises(ValueError, match="strictly forward"):
        advance_tranches(sixth.next_state, _target(spec, 5, full_weights))


def _ts(day: int) -> datetime:
    return datetime(2026, 1, 1, 22, tzinfo=UTC) + timedelta(days=day)


def _panel(day: int, levels: dict[str, float]) -> ClosedDailyPanel:
    as_of = _ts(day)
    closes = tuple(
        DailyPairClose(pair, as_of, exp(levels[base] - levels[quote]))
        for pair, base, quote in (
            ("EUR_GBP", "EUR", "GBP"),
            ("EUR_USD", "EUR", "USD"),
            ("GBP_USD", "GBP", "USD"),
        )
    )
    return ClosedDailyPanel(as_of=as_of, closes=closes)


def _path_panels(days: int) -> tuple[ClosedDailyPanel, ...]:
    levels = {"EUR": 0.0, "GBP": 0.0, "USD": 0.0}
    panels = [_panel(0, levels)]
    for day in range(1, days + 1):
        eur = 0.001 * day + (0.003 if day >= days - 1 else 0.0)
        gbp = -0.0004 * day
        usd = -(eur + gbp)
        levels = {"EUR": eur, "GBP": gbp, "USD": usd}
        panels.append(_panel(day, levels))
    return tuple(panels)


def _h117_panels(count: int) -> tuple[ClosedDailyPanel, ...]:
    panels: list[ClosedDailyPanel] = []
    for day in range(count):
        levels = {
            "AUD": 0.00015 * day + 0.002 * sin(day / 11),
            "EUR": 0.00008 * day + 0.001 * sin(day / 7),
            "GBP": -0.00004 * day + 0.0015 * sin(day / 13),
            "JPY": -0.00011 * day + 0.001 * sin(day / 5),
            "USD": -0.00008 * day + 0.0008 * sin(day / 17),
        }
        as_of = _ts(day)
        panels.append(
            ClosedDailyPanel(
                as_of=as_of,
                closes=tuple(
                    DailyPairClose(
                        pair,
                        as_of,
                        exp(levels[pair.split("_")[0]] - levels[pair.split("_")[1]]),
                    )
                    for pair in H117_PAIR_UNIVERSE
                ),
            )
        )
    return tuple(panels)


def _history(rows: list[dict[str, float]]) -> tuple[CurrencyReturnEstimate, ...]:
    return tuple(
        CurrencyReturnEstimate(
            from_as_of=_ts(index),
            as_of=_ts(index + 1),
            currency_returns=row,
            pair_returns=(("EUR_USD", row["EUR"] - row["USD"]),),
            residual_returns=(("EUR_USD", 0.0),),
        )
        for index, row in enumerate(rows)
    )


def _spec(
    *,
    alpha: AlphaSpec | None = None,
    constraints: PortfolioConstraints | None = None,
) -> PortfolioModelSpec:
    return PortfolioModelSpec(
        model_id="currency-factors",
        version="1.0.0",
        pair_universe=("EUR_GBP", "EUR_USD", "GBP_USD"),
        alpha=alpha
        or AlphaSpec(
            momentum_lookbacks=(2, 3),
            momentum_skip=1,
            reversal_horizon=2,
            momentum_weight=1.0,
            reversal_weight=0.0,
            carry_weight=0.0,
        ),
        risk=RiskSpec(
            covariance_lookback=3,
            correlation_shrinkage=0.5,
            target_annual_volatility=0.01 * 252**0.5,
            ridge=1e-8,
            har_mode="fixed",
            har=HarCoefficients(
                intercept=1e-8,
                daily=0.2,
                weekly=0.3,
                monthly=0.4,
                weekly_window=2,
                monthly_window=3,
                variance_floor=1e-8,
                version="test-har",
            ),
        ),
        constraints=constraints or PortfolioConstraints(max_turnover=2.0),
    )


def _target(
    spec: PortfolioModelSpec,
    day: int,
    weights: tuple[tuple[str, float], ...],
):
    currency = currency_exposures_from_pairs(weights)
    return PortfolioTarget(
        as_of=_ts(day),
        model_version=spec.model_version,
        model_fingerprint=spec.fingerprint(),
        currency_exposures=tuple(currency.items()),
        pair_weights=weights,
        expected_daily_volatility=0.01,
        gross_exposure=sum(abs(value) for _, value in weights),
        turnover=0.0,
    )
