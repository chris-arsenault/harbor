from decimal import Decimal
from typing import Any

from fastapi.testclient import TestClient

from harbor_bot.api import create_app
from harbor_bot.portfolio.workflow_service import FinancingPolicy


def test_h117_workflow_endpoints_submit_guarded_jobs() -> None:
    workflow = FakePortfolioWorkflow()
    client = TestClient(
        create_app(
            portfolio_status_service=FakePortfolioStatus(),
            portfolio_workflow_service=workflow,
        )
    )
    policy = {
        "source": "verified-rates",
        "tenor": "overnight",
        "admin_spread_bps": "20",
    }

    registered = client.post("/api/portfolio/h117/register", json={"actor": "researcher"})
    confirmation = client.post(
        "/api/portfolio/h117/confirmation",
        json={
            "run_key": "h117-v1-confirmation-1",
            "start": "2015-01-01T00:00:00+00:00",
            "end": "2026-01-01T00:00:00+00:00",
            "financing_policy": policy,
            "implementation_evidence": {
                "code_revision": "abc123",
                "verification_command": "make ci",
                "passed": True,
                "recorded_at": "2026-07-10T00:00:00+00:00",
                "unresolved_findings": [],
            },
            "initial_nav_home": "100000",
        },
    )
    shadow = client.post(
        "/api/portfolio/h117/shadow",
        json={
            "research_run_id": 17,
            "run_key": "h117-v1-shadow-1",
            "history_start": "2015-01-01T00:00:00+00:00",
            "financing_policy": policy,
            "actor": "researcher",
            "reason": "frozen confirmation passed",
        },
    )

    assert registered.status_code == 200
    assert registered.json()["kind"] == "portfolio.h117.register"
    assert confirmation.json()["kind"] == "portfolio.h117.confirmation"
    assert shadow.json()["kind"] == "portfolio.h117.shadow_start"
    assert workflow.registered == ["researcher"]
    assert workflow.confirmations[0]["financing_policy"] == FinancingPolicy(
        "verified-rates",
        "overnight",
        Decimal("20"),
    )
    assert workflow.confirmations[0]["implementation_evidence"].code_revision == "abc123"
    assert workflow.shadows[0]["research_run_id"] == 17


class FakePortfolioStatus:
    async def get_h117_status(self) -> dict[str, Any]:
        return {"model": {"model_id": "h117"}}


class FakePortfolioWorkflow:
    def __init__(self) -> None:
        self.registered: list[str] = []
        self.confirmations: list[dict[str, Any]] = []
        self.shadows: list[dict[str, Any]] = []

    async def register_h117(self, *, actor: str) -> dict[str, Any]:
        self.registered.append(actor)
        return {"model_key": "h117", "lifecycle_status": "research"}

    async def run_h117_confirmation(self, **kwargs: Any) -> dict[str, Any]:
        self.confirmations.append(kwargs)
        return {"status": "failed", "promoted": False}

    async def start_h117_shadow(self, **kwargs: Any) -> dict[str, Any]:
        self.shadows.append(kwargs)
        return {"id": 23, "status": "shadow"}
