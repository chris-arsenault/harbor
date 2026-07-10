from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from harbor_bot.persistence.market_repository import list_daily_candle_aggregates
from harbor_bot.persistence.portfolio_repository import (
    get_financing_coverage,
    get_model_spec_by_identity,
    get_model_summary,
    get_rate_coverage,
    get_shadow_run_status,
)
from harbor_bot.portfolio.data import MarketDataSet, build_market_dataset
from harbor_bot.portfolio.spec import PortfolioModelSpec, h117_v1_spec

DailyReader = Callable[..., Awaitable[list[dict[str, Any]]]]
IdentityReader = Callable[..., Awaitable[dict[str, Any] | None]]
SummaryReader = Callable[..., Awaitable[dict[str, Any] | None]]
ShadowReader = Callable[..., Awaitable[dict[str, Any] | None]]
RateCoverageReader = Callable[..., Awaitable[list[dict[str, Any]]]]
Clock = Callable[[], datetime]

_NEW_YORK = ZoneInfo("America/New_York")
_DATA_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ONE_MINUTE = timedelta(minutes=1)
_OANDA_FX_CLOSE = time(16, 59)
_HISTORICAL_CONFIRMATION_MIN_DECISIONS = 500
_SHADOW_MIN_CALENDAR_DAYS = 60
_SHADOW_MIN_TARGET_DECISIONS = 40


@dataclass
class PortfolioStatusService:
    """Read-only H117 evidence and promotion preflight.

    This service deliberately does not register specifications, create research
    runs, or advance lifecycle state. It reports what the persisted evidence can
    prove under the frozen in-code specification.
    """

    engine: AsyncEngine
    code_revision: str
    clock: Clock = lambda: datetime.now(UTC)
    daily_reader: DailyReader = list_daily_candle_aggregates
    identity_reader: IdentityReader = get_model_spec_by_identity
    summary_reader: SummaryReader = get_model_summary
    shadow_reader: ShadowReader = get_shadow_run_status
    rate_coverage_reader: RateCoverageReader = get_rate_coverage
    financing_coverage_reader: RateCoverageReader = get_financing_coverage

    async def get_h117_status(self) -> dict[str, Any]:
        spec = h117_v1_spec()
        now = _aware_utc(self.clock())
        aggregate_end = _latest_closed_market_minute(now)

        async with self.engine.connect() as connection:
            rows_by_instrument = await self._read_daily_rows(
                connection,
                spec=spec,
                end=aggregate_end,
            )
            dataset = build_market_dataset(rows_by_instrument, spec=spec)
            identity = await self.identity_reader(
                connection,
                model_key=spec.model_id,
                version=spec.version,
            )
            summary = None
            shadow = None
            if identity is not None:
                summary = await self.summary_reader(
                    connection,
                    model_spec_id=int(identity["id"]),
                )
                latest_paper = summary.get("latest_paper_run") if summary is not None else None
                if latest_paper is not None:
                    shadow = await self.shadow_reader(
                        connection,
                        paper_run_id=int(latest_paper["id"]),
                    )
            rate_coverage = await self.rate_coverage_reader(
                connection,
                currencies=spec.currencies,
            )
            financing_manifest = _latest_financing_manifest(summary)
            financing_coverage = []
            if financing_manifest is not None:
                financing_coverage = await self.financing_coverage_reader(
                    connection,
                    instruments=spec.pair_universe,
                    source=str(financing_manifest["source"]),
                )

        data_status = _data_status(dataset, spec, rows_by_instrument)
        code_gate = _code_revision_gate(self.code_revision, identity)
        rate_status = _rate_status(
            rate_coverage,
            financing_coverage=financing_coverage,
            financing_manifest=financing_manifest,
            currencies=spec.currencies,
            eligible_start=data_status["eligible_from"],
            eligible_end=data_status["eligible_to"],
        )
        research_status = _research_status(identity, summary)
        shadow_status = _shadow_status(summary, shadow)
        historical_gate = _historical_gate(data_status, rate_status, research_status)
        shadow_gate = _shadow_gate(shadow_status)

        return {
            "generated_at": now,
            "model": _model_status(spec),
            "repository": _repository_status(identity),
            "code_revision": {
                "current": self.code_revision,
                "registered": identity.get("code_revision") if identity is not None else None,
                "known": _known_revision(self.code_revision),
            },
            "data": data_status,
            "rates": rate_status,
            "research": research_status,
            "shadow": shadow_status,
            "gates": {
                "known_code_revision": code_gate,
                "point_in_time_rates": _rate_gate(rate_status),
                "historical_confirmation": historical_gate,
                "shadow_to_practice": shadow_gate,
            },
        }

    async def _read_daily_rows(
        self,
        connection: AsyncConnection,
        *,
        spec: PortfolioModelSpec,
        end: datetime,
    ) -> dict[str, list[dict[str, Any]]]:
        rows: dict[str, list[dict[str, Any]]] = {}
        for instrument in spec.pair_universe:
            rows[instrument] = await self.daily_reader(
                connection,
                instrument=instrument,
                start=_DATA_EPOCH,
                end=end,
                require_contiguous=False,
            )
        return _trim_to_common_interval(rows)


def _model_status(spec: PortfolioModelSpec) -> dict[str, Any]:
    return {
        "hypothesis": "H117",
        "model_id": spec.model_id,
        "version": spec.version,
        "model_version": spec.model_version,
        "fingerprint": spec.fingerprint(),
        "home_currency": spec.home_currency,
        "universe": list(spec.pair_universe),
        "currencies": list(spec.currencies),
        "tranche_count": spec.tranche_count,
        "minimum_history_days": spec.minimum_history,
        "default_weights": {
            "momentum": spec.alpha.momentum_weight,
            "residual_reversal": spec.alpha.reversal_weight,
            "carry": spec.alpha.carry_weight,
        },
        "risk_overlay": {
            "model": "expanding HAR latent squared-return",
            "mode": spec.risk.har_mode,
            "version": spec.risk.har.version,
            "target_annual_volatility": spec.risk.target_annual_volatility,
        },
    }


def _repository_status(identity: Mapping[str, Any] | None) -> dict[str, Any]:
    if identity is None:
        return {
            "registered": False,
            "model_spec_id": None,
            "config_hash": None,
            "lifecycle_status": None,
        }
    return {
        "registered": True,
        "model_spec_id": int(identity["id"]),
        "config_hash": identity["config_hash"],
        "lifecycle_status": identity.get("lifecycle_status"),
    }


def _data_status(
    dataset: MarketDataSet,
    spec: PortfolioModelSpec,
    rows_by_instrument: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, Any]:
    # Historical execution reserves two synchronized rows after the final
    # decision: its next quote and mandatory end-of-data liquidation.
    usable_decisions = max(0, len(dataset.days) - spec.minimum_history - 2)
    confirmation_decisions = usable_decisions // 5
    validation_decisions = usable_decisions // 5
    development_decisions = usable_decisions - validation_decisions - confirmation_decisions
    eligible_from = dataset.days[spec.minimum_history].panel.as_of if usable_decisions > 0 else None
    eligible_to = dataset.days[-3].panel.as_of if usable_decisions > 0 else None
    reason_counts = Counter(
        reason for exclusion in dataset.exclusions for reason in exclusion.reasons
    )
    blocking_exclusions = len(dataset.blocking_exclusions)
    return {
        "data_fingerprint": dataset.data_fingerprint,
        "aggregate_rows": {
            instrument: len(rows_by_instrument[instrument]) for instrument in spec.pair_universe
        },
        "synchronized_days": len(dataset.days),
        "excluded_days": len(dataset.exclusions),
        "blocking_excluded_days": blocking_exclusions,
        "exclusion_reasons": dict(sorted(reason_counts.items())),
        "from": dataset.days[0].trading_day.isoformat() if dataset.days else None,
        "to": dataset.days[-1].trading_day.isoformat() if dataset.days else None,
        "eligible_from": eligible_from,
        "eligible_to": eligible_to,
        "usable_decisions": usable_decisions,
        "split": {
            "development_decisions": development_decisions,
            "validation_decisions": validation_decisions,
            "confirmation_decisions": confirmation_decisions,
            "policy": "chronological_60_20_20",
        },
    }


def _rate_status(
    coverage: Sequence[Mapping[str, Any]],
    *,
    financing_coverage: Sequence[Mapping[str, Any]],
    financing_manifest: Mapping[str, Any] | None,
    currencies: Sequence[str],
    eligible_start: datetime | None,
    eligible_end: datetime | None,
) -> dict[str, Any]:
    rows_by_currency = {str(row["currency"]): row for row in coverage}
    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    stale: list[str] = []
    for currency in currencies:
        source = rows_by_currency.get(currency, {})
        count = int(source.get("observation_count") or 0)
        first_published = source.get("min_published_ts")
        last_published = source.get("max_published_ts")
        available_at_start = bool(
            eligible_start is not None
            and count > 0
            and first_published is not None
            and _aware_utc(first_published) <= eligible_start
        )
        if not available_at_start:
            missing.append(currency)
        fresh_at_end = bool(
            eligible_end is not None
            and last_published is not None
            and _aware_utc(last_published) >= eligible_end - timedelta(days=45)
        )
        if not fresh_at_end:
            stale.append(currency)
        rows.append(
            {
                "currency": currency,
                "observation_count": count,
                "min_observation_ts": source.get("min_observation_ts"),
                "min_published_ts": first_published,
                "max_published_ts": last_published,
                "available_at_eligible_start": available_at_start,
                "fresh_at_eligible_end": fresh_at_end,
            }
        )
    financing_by_instrument = {str(row["instrument"]): row for row in financing_coverage}
    financing_max_staleness = int(
        financing_manifest.get("max_staleness_days", 7) if financing_manifest is not None else 7
    )
    financing_rows: list[dict[str, Any]] = []
    financing_missing: list[str] = []
    financing_stale: list[str] = []
    for instrument in h117_v1_spec().pair_universe:
        source = financing_by_instrument.get(instrument, {})
        count = int(source.get("observation_count") or 0)
        first_published = source.get("min_published_ts")
        last_published = source.get("max_published_ts")
        available_at_start = bool(
            eligible_start is not None
            and count > 0
            and first_published is not None
            and _aware_utc(first_published) <= eligible_start
        )
        fresh_at_end = bool(
            eligible_end is not None
            and last_published is not None
            and _aware_utc(last_published) >= eligible_end - timedelta(days=financing_max_staleness)
        )
        if not available_at_start:
            financing_missing.append(instrument)
        if not fresh_at_end:
            financing_stale.append(instrument)
        financing_rows.append(
            {
                "instrument": instrument,
                "observation_count": count,
                "min_published_ts": first_published,
                "max_published_ts": last_published,
                "available_at_eligible_start": available_at_start,
                "fresh_at_eligible_end": fresh_at_end,
            }
        )
    broker_mode = bool(
        financing_manifest is not None and financing_manifest.get("mode") == "broker_point_in_time"
    )
    complete = bool(
        broker_mode
        and eligible_start is not None
        and eligible_end is not None
        and not financing_missing
        and not financing_stale
    )
    return {
        "mode": "point_in_time_vintages",
        "carry_signal_enabled": False,
        "required_for": ["future_carry_signal"],
        "eligible_start": eligible_start,
        "eligible_end": eligible_end,
        "coverage": rows,
        "missing_at_eligible_start": missing,
        "stale_at_eligible_end": stale,
        "maximum_staleness_days": 45,
        "manifest_consistency": "source_and_tenor_consistency_required_at_run_creation",
        "broker_financing": {
            "manifest": dict(financing_manifest) if financing_manifest is not None else None,
            "coverage": financing_rows,
            "missing_at_eligible_start": financing_missing,
            "stale_at_eligible_end": financing_stale,
            "maximum_staleness_days": financing_max_staleness,
        },
        "cost_complete": complete,
    }


def _latest_financing_manifest(
    summary: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    run = summary.get("latest_research_run") if summary is not None else None
    assumptions = run.get("assumptions_json") if run is not None else None
    financing = assumptions.get("financing") if isinstance(assumptions, Mapping) else None
    if not isinstance(financing, Mapping):
        return None
    return financing


def _research_status(
    identity: Mapping[str, Any] | None,
    summary: Mapping[str, Any] | None,
) -> dict[str, Any]:
    latest = summary.get("latest_research_run") if summary is not None else None
    return {
        "registered": identity is not None,
        "lifecycle_status": identity.get("lifecycle_status") if identity is not None else None,
        "run_count": int(summary.get("research_run_count", 0)) if summary is not None else 0,
        "passed_run_count": (
            int(summary.get("passed_research_run_count", 0)) if summary is not None else 0
        ),
        "latest_run": _research_run_summary(latest),
    }


def _research_run_summary(run: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if run is None:
        return None
    return {
        "id": int(run["id"]),
        "run_key": run["run_key"],
        "status": run["status"],
        "created_ts": run.get("created_ts"),
        "started_ts": run.get("started_ts"),
        "finished_ts": run.get("finished_ts"),
        "data_fingerprint": run["data_fingerprint"],
        "code_revision": run["code_revision"],
        "metrics": run.get("metrics_json"),
        "diagnostics": run.get("diagnostics_json"),
        "failure_reason": run.get("failure_reason"),
    }


def _shadow_status(
    summary: Mapping[str, Any] | None,
    shadow: Mapping[str, Any] | None,
) -> dict[str, Any]:
    latest = summary.get("latest_paper_run") if summary is not None else None
    started_ts = latest.get("started_ts") if latest is not None else None
    last_decision_ts = shadow.get("last_decision_ts") if shadow is not None else None
    elapsed_days = _elapsed_calendar_days(started_ts, last_decision_ts)
    return {
        "run_count": int(summary.get("paper_run_count", 0)) if summary is not None else 0,
        "latest_run": _paper_run_summary(latest, shadow),
        "elapsed_calendar_days": elapsed_days,
        "decision_count": int(shadow.get("decision_count", 0)) if shadow is not None else 0,
        "target_decision_count": (
            int(shadow.get("target_decision_count", 0)) if shadow is not None else 0
        ),
        "fill_count": int(shadow.get("fill_count", 0)) if shadow is not None else 0,
        "financing_event_count": (
            int(shadow.get("financing_event_count", 0)) if shadow is not None else 0
        ),
    }


def _paper_run_summary(
    run: Mapping[str, Any] | None,
    status: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if run is None:
        return None
    return {
        "id": int(run["id"]),
        "run_key": run["run_key"],
        "status": run["status"],
        "started_ts": run.get("started_ts"),
        "ended_ts": run.get("ended_ts"),
        "last_decision_ts": status.get("last_decision_ts") if status is not None else None,
        "state_version": int(status.get("state_version", 0)) if status is not None else 0,
        "latest_snapshot": status.get("latest_snapshot") if status is not None else None,
    }


def _code_revision_gate(
    code_revision: str,
    identity: Mapping[str, Any] | None,
) -> dict[str, Any]:
    known = _known_revision(code_revision)
    registered = identity is not None
    matches = bool(registered and identity.get("code_revision") == code_revision)
    checks = [
        _check(
            "known_current_revision",
            "Current code revision is known",
            known,
            code_revision,
            "not 'unknown'",
        ),
        _check(
            "registered_identity",
            "Frozen H117 identity is registered",
            registered,
            registered,
            True,
        ),
        _check(
            "registered_revision_matches",
            "Registered and running revisions match",
            matches,
            identity.get("code_revision") if identity is not None else None,
            code_revision,
        ),
    ]
    return _gate(checks)


def _rate_gate(rate_status: Mapping[str, Any]) -> dict[str, Any]:
    return _gate(
        [
            _check(
                "cost_complete_rates",
                "Broker financing vintages cover every instrument and weekday charge schedule",
                bool(rate_status["cost_complete"]),
                {
                    "manifest": rate_status["broker_financing"]["manifest"],
                    "missing": rate_status["broker_financing"]["missing_at_eligible_start"],
                    "stale": rate_status["broker_financing"]["stale_at_eligible_end"],
                },
                {
                    "manifest": {"mode": "broker_point_in_time"},
                    "missing": [],
                    "stale": [],
                },
            )
        ]
    )


def _historical_gate(
    data_status: Mapping[str, Any],
    rate_status: Mapping[str, Any],
    research_status: Mapping[str, Any],
) -> dict[str, Any]:
    confirmation_count = int(data_status["split"]["confirmation_decisions"])
    checks = [
        _check(
            "confirmation_decisions",
            "Eligible confirmation decisions",
            confirmation_count >= _HISTORICAL_CONFIRMATION_MIN_DECISIONS,
            confirmation_count,
            _HISTORICAL_CONFIRMATION_MIN_DECISIONS,
        ),
        _check(
            "no_blocking_data_exclusions",
            "No partial or quality-failed market days are present",
            int(data_status["blocking_excluded_days"]) == 0,
            data_status["blocking_excluded_days"],
            0,
        ),
        _check(
            "cost_complete_rates",
            "Financing uses cost-complete point-in-time rates",
            bool(rate_status["cost_complete"]),
            {
                "manifest": rate_status["broker_financing"]["manifest"],
                "missing": rate_status["broker_financing"]["missing_at_eligible_start"],
                "stale": rate_status["broker_financing"]["stale_at_eligible_end"],
            },
            {
                "manifest": {"mode": "broker_point_in_time"},
                "missing": [],
                "stale": [],
            },
        ),
        _check(
            "passed_frozen_confirmation",
            "The sealed H117 confirmation run passed every metric gate",
            bool(
                research_status.get("latest_run") is not None
                and research_status["latest_run"].get("status") == "passed"
            ),
            (
                research_status["latest_run"].get("status")
                if research_status.get("latest_run") is not None
                else "not_run"
            ),
            "passed",
        ),
    ]
    return _gate(checks)


def _shadow_gate(shadow_status: Mapping[str, Any]) -> dict[str, Any]:
    elapsed = int(shadow_status["elapsed_calendar_days"])
    target_decisions = int(shadow_status["target_decision_count"])
    checks = [
        _check(
            "forward_duration",
            "Forward shadow duration",
            elapsed >= _SHADOW_MIN_CALENDAR_DAYS,
            elapsed,
            _SHADOW_MIN_CALENDAR_DAYS,
            unit="calendar_days",
        ),
        _check(
            "target_decisions",
            "Eligible forward target decisions",
            target_decisions >= _SHADOW_MIN_TARGET_DECISIONS,
            target_decisions,
            _SHADOW_MIN_TARGET_DECISIONS,
        ),
        _check(
            "human_approval",
            "Human approval is recorded at promotion",
            False,
            "not_evaluated_by_read_only_status",
            True,
        ),
        _check(
            "operational_checks",
            "Operational and exposure/cost checks pass",
            False,
            "not_evaluated_by_read_only_status",
            {
                "positive_forward_performance": True,
                "on_time_ratio_minimum": 0.95,
                "duplicate_count": 0,
                "unreconciled_restart_count": 0,
                "risk_limit_breach_count": 0,
                "exposure_cost_checks_passed": True,
            },
        ),
    ]
    result = _gate(checks)
    result["manual_checks_status"] = "not_evaluated"
    return result


def _check(
    key: str,
    label: str,
    passed: bool,
    actual: Any,
    required: Any,
    *,
    unit: str | None = None,
) -> dict[str, Any]:
    result = {
        "key": key,
        "label": label,
        "passed": passed,
        "actual": actual,
        "required": required,
        "unit": unit,
    }
    return result


def _gate(checks: list[dict[str, Any]]) -> dict[str, Any]:
    passed = all(bool(check["passed"]) for check in checks)
    return {
        "passed": passed,
        "status": "ready" if passed else "blocked",
        "checks": checks,
        "manual_checks_status": None,
    }


def _known_revision(value: str) -> bool:
    return bool(value.strip()) and value.strip().lower() != "unknown"


def _trim_to_common_interval(
    rows_by_instrument: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    """Remove harmless asymmetric tails before synchronized-day validation.

    A missing pair inside the shared candidate interval remains an exclusion;
    an older tail that was never part of every pair's coverage does not.
    """

    if not rows_by_instrument or any(not rows for rows in rows_by_instrument.values()):
        return {instrument: [] for instrument in rows_by_instrument}
    first_common_day = max(
        min(_row_day(row) for row in rows) for rows in rows_by_instrument.values()
    )
    last_common_day = min(
        max(_row_day(row) for row in rows) for rows in rows_by_instrument.values()
    )
    if first_common_day > last_common_day:
        return {instrument: [] for instrument in rows_by_instrument}
    return {
        instrument: [
            dict(row) for row in rows if first_common_day <= _row_day(row) <= last_common_day
        ]
        for instrument, rows in rows_by_instrument.items()
    }


def _row_day(row: Mapping[str, Any]) -> date:
    value = row["day"]
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _elapsed_calendar_days(start: Any, end: Any) -> int:
    if start is None or end is None:
        return 0
    return max(0, (_aware_utc(end).date() - _aware_utc(start).date()).days)


def _latest_closed_market_minute(now: datetime) -> datetime:
    local = now.astimezone(_NEW_YORK)
    boundary = datetime.combine(local.date(), _OANDA_FX_CLOSE, tzinfo=_NEW_YORK)
    if local < boundary:
        boundary -= timedelta(days=1)
    return boundary.astimezone(UTC) - _ONE_MINUTE


def _aware_utc(value: Any) -> datetime:
    if not isinstance(value, datetime):
        value = datetime.fromisoformat(str(value))
    if value.tzinfo is None or value.utcoffset() is None:
        msg = "portfolio status timestamps must be timezone-aware"
        raise ValueError(msg)
    return value.astimezone(UTC)
