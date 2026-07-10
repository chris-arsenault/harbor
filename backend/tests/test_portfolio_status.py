import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi.testclient import TestClient

from harbor_bot.api import create_app
from harbor_bot.portfolio.data import trading_day_boundaries
from harbor_bot.portfolio.spec import h117_v1_spec
from harbor_bot.portfolio.status_service import PortfolioStatusService


class _ConnectionContext:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *args: object) -> bool:
        return False


class _Engine:
    def connect(self) -> _ConnectionContext:
        return _ConnectionContext()


def test_h117_status_is_read_only_and_reports_honest_confirmation_gap() -> None:
    spec = h117_v1_spec()
    rows = _daily_rows(count=140)
    rows[spec.pair_universe[0]].insert(
        0,
        _daily_row(date(2025, 1, 1), spec.pair_universe[0]),
    )
    calls: list[dict[str, Any]] = []

    async def daily_reader(connection: object, **kwargs: Any) -> list[dict[str, Any]]:
        calls.append(kwargs)
        return rows[kwargs["instrument"]]

    async def identity_reader(connection: object, **kwargs: Any) -> dict[str, Any]:
        assert kwargs == {"model_key": "h117", "version": "v1"}
        return {
            "id": 17,
            "model_key": "h117",
            "version": "v1",
            "config_hash": "a" * 64,
            "code_revision": "abc123",
            "lifecycle_status": "shadow",
        }

    async def summary_reader(connection: object, **kwargs: Any) -> dict[str, Any]:
        assert kwargs == {"model_spec_id": 17}
        return {
            "research_run_count": 1,
            "passed_research_run_count": 1,
            "latest_research_run": {
                "id": 22,
                "run_key": "h117-confirmation",
                "status": "passed",
                "created_ts": datetime(2026, 1, 1, tzinfo=UTC),
                "started_ts": datetime(2026, 1, 1, tzinfo=UTC),
                "finished_ts": datetime(2026, 1, 2, tzinfo=UTC),
                "data_fingerprint": "data-hash",
                "code_revision": "abc123",
                "assumptions_json": {
                    "financing": {
                        "source": "oanda-v20",
                        "tenor": "broker",
                        "admin_spread_bps": "0",
                        "mode": "broker_point_in_time",
                        "max_staleness_days": 7,
                    }
                },
                "metrics_json": {"net_sharpe": "0.8"},
                "diagnostics_json": {},
                "failure_reason": None,
            },
            "paper_run_count": 1,
            "latest_paper_run": {
                "id": 33,
                "run_key": "h117-shadow",
                "status": "shadow",
                "started_ts": datetime(2026, 1, 1, tzinfo=UTC),
                "ended_ts": None,
            },
        }

    async def shadow_reader(connection: object, **kwargs: Any) -> dict[str, Any]:
        assert kwargs == {"paper_run_id": 33}
        return {
            "last_decision_ts": datetime(2026, 3, 5, tzinfo=UTC),
            "state_version": 50,
            "latest_snapshot": {"nav": Decimal("101000")},
            "decision_count": 45,
            "target_decision_count": 41,
            "fill_count": 9,
            "financing_event_count": 8,
        }

    async def rate_reader(connection: object, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "currency": currency,
                "observation_count": 100,
                "min_observation_ts": datetime(2020, 1, 1, tzinfo=UTC),
                "min_published_ts": datetime(2020, 1, 1, tzinfo=UTC),
                "max_published_ts": datetime(2026, 1, 1, tzinfo=UTC),
            }
            for currency in kwargs["currencies"]
        ]

    async def financing_reader(connection: object, **kwargs: Any) -> list[dict[str, Any]]:
        assert kwargs["source"] == "oanda-v20"
        return [
            {
                "instrument": instrument,
                "observation_count": 100,
                "min_observation_ts": datetime(2020, 1, 1, tzinfo=UTC),
                "min_published_ts": datetime(2020, 1, 1, tzinfo=UTC),
                "max_published_ts": datetime(2026, 1, 1, tzinfo=UTC),
            }
            for instrument in kwargs["instruments"]
        ]

    service = PortfolioStatusService(
        engine=_Engine(),  # type: ignore[arg-type]
        code_revision="abc123",
        clock=lambda: datetime(2026, 7, 10, 12, tzinfo=UTC),
        daily_reader=daily_reader,
        identity_reader=identity_reader,
        summary_reader=summary_reader,
        shadow_reader=shadow_reader,
        rate_coverage_reader=rate_reader,
        financing_coverage_reader=financing_reader,
    )

    status = asyncio.run(service.get_h117_status())

    assert len(calls) == len(spec.pair_universe)
    assert all(call["require_contiguous"] is False for call in calls)
    assert status["model"]["fingerprint"] == spec.fingerprint()
    assert status["model"]["default_weights"] == {
        "momentum": 1.0,
        "residual_reversal": 0.0,
        "carry": 0.0,
    }
    assert status["data"]["synchronized_days"] == 140
    assert set(status["data"]["aggregate_rows"].values()) == {140}
    assert status["data"]["usable_decisions"] == 7
    assert status["data"]["split"]["confirmation_decisions"] == 1
    assert status["data"]["excluded_days"] == 0
    assert status["data"]["blocking_excluded_days"] == 0
    assert status["gates"]["known_code_revision"]["passed"] is True
    assert status["gates"]["point_in_time_rates"]["passed"] is True
    assert status["gates"]["historical_confirmation"]["passed"] is False
    assert status["shadow"]["elapsed_calendar_days"] == 63
    assert status["shadow"]["target_decision_count"] == 41
    # Duration and count are necessary but never substitute for explicit human
    # and operational evidence at the lifecycle transition.
    assert status["gates"]["shadow_to_practice"]["passed"] is False
    assert status["gates"]["shadow_to_practice"]["manual_checks_status"] == "not_evaluated"


def test_h117_status_route_uses_injected_read_only_service() -> None:
    class FakeStatusService:
        async def get_h117_status(self) -> dict[str, Any]:
            return {
                "generated_at": datetime(2026, 7, 10, tzinfo=UTC),
                "model": {"hypothesis": "H117"},
            }

    client = TestClient(create_app(portfolio_status_service=FakeStatusService()))

    response = client.get("/api/portfolio/h117/status")

    assert response.status_code == 200
    assert response.json() == {
        "generated_at": "2026-07-10T00:00:00+00:00",
        "model": {"hypothesis": "H117"},
    }


def _daily_rows(*, count: int) -> dict[str, list[dict[str, Any]]]:
    spec = h117_v1_spec()
    trading_days: list[date] = []
    current = date(2025, 1, 2)
    while len(trading_days) < count:
        if current.weekday() < 5:
            trading_days.append(current)
        current += timedelta(days=1)
    return {
        instrument: [_daily_row(trading_day, instrument) for trading_day in trading_days]
        for instrument in spec.pair_universe
    }


def _daily_row(trading_day: date, instrument: str) -> dict[str, Any]:
    start, end = trading_day_boundaries(trading_day)
    midpoint = Decimal("1.0000") + Decimal(sum(map(ord, instrument)) % 10) / Decimal("100")
    spread = Decimal("0.0001")
    return {
        "day": trading_day,
        "first_ts": start,
        "first_open": midpoint,
        "bid_open": midpoint - spread,
        "ask_open": midpoint + spread,
        "close_ts": end - timedelta(minutes=1),
        "close": midpoint,
        "bid_close": midpoint - spread,
        "ask_close": midpoint + spread,
        "candle_count": int((end - start) / timedelta(minutes=1)),
        "gap_count": 0,
    }
