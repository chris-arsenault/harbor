from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from harbor_bot.feed.candles import ClosedCandle
from harbor_bot.oanda.types import PriceFrame
from harbor_bot.persistence import portfolio_repository
from harbor_bot.persistence.market_repository import list_daily_candle_aggregates
from harbor_bot.portfolio.confirmation import (
    ChronologicalSplit,
    frozen_chronological_split,
    run_confirmation_suite,
)
from harbor_bot.portfolio.core import generate_target
from harbor_bot.portfolio.data import MarketDataSet, build_market_dataset
from harbor_bot.portfolio.historical import FinancingProvider
from harbor_bot.portfolio.market import build_market_quotes
from harbor_bot.portfolio.models import PortfolioTarget, split_instrument
from harbor_bot.portfolio.simulator import (
    FinancingInput,
    FinancingRate,
    MarketQuote,
    PaperPortfolioState,
    SimulationStep,
    execute_next_quote,
    initial_paper_state,
)
from harbor_bot.portfolio.spec import PortfolioModelSpec, h117_v1_spec
from harbor_bot.portfolio.tranches import (
    TrancheDecision,
    TrancheState,
    advance_tranches,
    initial_tranche_state,
)

_SECONDS_PER_YEAR = 365.25 * 86_400
_NEW_YORK = ZoneInfo("America/New_York")
_NEXT_EVENT_EPSILON = timedelta(microseconds=1)
_ONE_MINUTE = timedelta(minutes=1)
_OANDA_FX_CLOSE = time(16, 59)


@dataclass(frozen=True)
class FinancingPolicy:
    source: str
    tenor: str
    admin_spread_bps: Decimal
    mode: str = "rate_proxy"
    max_staleness_days: int = 7

    def __post_init__(self) -> None:
        if not self.source.strip() or not self.tenor.strip():
            msg = "financing source and tenor cannot be empty"
            raise ValueError(msg)
        object.__setattr__(self, "admin_spread_bps", Decimal(str(self.admin_spread_bps)))
        if self.admin_spread_bps < 0:
            msg = "financing admin_spread_bps cannot be negative"
            raise ValueError(msg)
        if self.mode not in {"broker_point_in_time", "rate_proxy"}:
            msg = "financing mode must be broker_point_in_time or rate_proxy"
            raise ValueError(msg)
        if self.mode == "broker_point_in_time" and self.admin_spread_bps != 0:
            msg = (
                "broker financing vintages already include the broker rate; "
                "admin spread must be zero"
            )
            raise ValueError(msg)
        if not isinstance(self.max_staleness_days, int) or self.max_staleness_days <= 0:
            msg = "financing max_staleness_days must be a positive integer"
            raise ValueError(msg)

    def to_jsonable(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "tenor": self.tenor,
            "admin_spread_bps": str(self.admin_spread_bps),
            "mode": self.mode,
            "max_staleness_days": self.max_staleness_days,
        }


@dataclass(frozen=True)
class ImplementationEvidence:
    code_revision: str
    verification_command: str
    passed: bool
    recorded_at: datetime
    unresolved_findings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.code_revision.strip() or self.code_revision == "unknown":
            msg = "implementation evidence requires a known code revision"
            raise ValueError(msg)
        if not self.verification_command.strip():
            msg = "implementation evidence requires its verification command"
            raise ValueError(msg)
        object.__setattr__(self, "recorded_at", _aware_utc(self.recorded_at))
        findings = tuple(
            sorted({item.strip() for item in self.unresolved_findings if item.strip()})
        )
        object.__setattr__(self, "unresolved_findings", findings)

    def to_jsonable(self) -> dict[str, Any]:
        return {
            "code_revision": self.code_revision,
            "verification_command": self.verification_command,
            "passed": self.passed,
            "recorded_at": self.recorded_at.isoformat(),
            "unresolved_findings": list(self.unresolved_findings),
        }


@dataclass(frozen=True)
class _PreparedShadowDecision:
    paper_run_id: int
    expected_state_version: int
    data_fingerprint: str
    target: PortfolioTarget
    tranche: TrancheDecision
    paper_state: PaperPortfolioState
    cumulative_cost_home: float
    history_start: datetime
    financing_policy: FinancingPolicy


@dataclass
class PortfolioWorkflowService:
    """Mutable H117 research/shadow workflow behind explicit evidence gates."""

    engine: AsyncEngine
    code_revision: str
    repository: Any = portfolio_repository
    daily_reader: Any = list_daily_candle_aggregates
    clock: Any = lambda: datetime.now(UTC)
    _pending_boundary: datetime | None = field(default=None, init=False, repr=False)
    _pending_quotes: dict[str, tuple[datetime, Decimal, Decimal]] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )
    _transition_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _prepared_decision: _PreparedShadowDecision | None = field(
        default=None,
        init=False,
        repr=False,
    )
    _prepared_at: datetime | None = field(default=None, init=False, repr=False)
    _execution_quotes: dict[str, tuple[datetime, Decimal, Decimal]] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )

    async def register_h117(self, *, actor: str) -> dict[str, Any]:
        _require_known_revision(self.code_revision)
        spec = h117_v1_spec()
        return await self.repository.register_model_spec(
            self.engine,
            model_key=spec.model_id,
            version=spec.version,
            code_revision=self.code_revision,
            config=asdict(spec),
            universe=spec.pair_universe,
            actor=actor,
            reason="frozen H117 specification registered for confirmation",
            notes="docs/specs/H117-multi-currency-portfolio-forward-test.md",
        )

    async def run_h117_confirmation(
        self,
        *,
        run_key: str,
        start: datetime,
        end: datetime,
        financing_policy: FinancingPolicy,
        implementation_evidence: ImplementationEvidence,
        initial_nav_home: Decimal = Decimal("100000"),
    ) -> dict[str, Any]:
        """Run and persist the frozen confirmation suite; never auto-promote it."""
        _require_known_revision(self.code_revision)
        if implementation_evidence.code_revision != self.code_revision:
            msg = "implementation evidence revision does not match the running revision"
            raise ValueError(msg)
        if implementation_evidence.recorded_at > self.clock() + timedelta(minutes=5):
            msg = "implementation evidence cannot be materially future-dated"
            raise ValueError(msg)
        spec = h117_v1_spec()
        identity = await self._registered_identity(spec)
        dataset = await self._load_dataset(spec=spec, start=start, end=end)
        decision_count = max(0, len(dataset.days) - spec.minimum_history - 2)
        split = frozen_chronological_split(decision_count)
        split_manifest = _dated_split_manifest(split, dataset=dataset, spec=spec)
        assumptions = {
            "model_fingerprint": spec.fingerprint(),
            "requested_window": {
                "start": _aware_utc(start).isoformat(),
                "end": _aware_utc(end).isoformat(),
            },
            "financing": financing_policy.to_jsonable(),
            "execution": asdict(spec.execution),
            "constraints": asdict(spec.constraints),
            "inference": {
                "hac": True,
                "moving_block_bootstrap": True,
                "cost_stress_multiplier": 1.5,
            },
            "controls": ["equal_risk_no_alpha", "sign_flipped", "cash"],
            "challengers": ["residual_reversal", "pairwise_momentum"],
            "implementation_evidence": implementation_evidence.to_jsonable(),
        }
        # External financing coverage is a preflight, not a scored attempt. A
        # missing dataset must not consume the model version's one confirmation
        # seal before the immutable run manifest can actually be evaluated.
        financing_provider = await self._historical_financing_provider(
            dataset,
            spec=spec,
            policy=financing_policy,
        )
        await self.repository.create_research_run(
            self.engine,
            run_key=run_key,
            model_spec_id=int(identity["id"]),
            data_fingerprint=dataset.data_fingerprint,
            code_revision=self.code_revision,
            split=split_manifest,
            assumptions=assumptions,
            singleton_for_model=True,
        )
        try:
            suite = await asyncio.to_thread(
                run_confirmation_suite,
                dataset,
                spec=spec,
                initial_nav_home=float(initial_nav_home),
                financing_mode=financing_policy.mode,
                financing_provider=financing_provider,
                implementation_parity_passed=implementation_evidence.passed,
                unresolved_findings=implementation_evidence.unresolved_findings,
            )
        except Exception as exc:
            await self.repository.complete_research_run(
                self.engine,
                run_key=run_key,
                status="error",
                metrics=None,
                diagnostics={"dataset": dataset.to_manifest()},
                failure_reason=str(exc),
            )
            raise

        report = suite.report.result
        status = "passed" if report.passed else "failed"
        failure_reason = None if report.passed else ", ".join(report.failures)
        completed = await self.repository.complete_research_run(
            self.engine,
            run_key=run_key,
            status=status,
            metrics=suite.report.to_jsonable(),
            diagnostics={
                "dataset": dataset.to_manifest(),
                "champion": suite.champion.to_audit_jsonable(),
                "controls": {
                    "equal_risk_no_alpha": (suite.equal_risk_no_alpha_control.to_audit_jsonable()),
                    "sign_flipped": suite.sign_flipped_control.to_audit_jsonable(),
                    "cash": suite.cash_control.to_audit_jsonable(),
                },
                "challengers": {
                    "residual_reversal": (suite.residual_reversal_challenger.to_audit_jsonable()),
                    "pairwise_momentum": (suite.pairwise_momentum_comparator.to_audit_jsonable()),
                },
            },
            failure_reason=failure_reason,
        )
        return {
            "research_run": completed,
            "suite": suite.to_jsonable(),
            "promoted": False,
        }

    async def start_h117_shadow(
        self,
        *,
        research_run_id: int,
        run_key: str,
        history_start: datetime,
        financing_policy: FinancingPolicy,
        actor: str,
        reason: str,
        initial_nav_home: Decimal = Decimal("100000"),
    ) -> dict[str, Any]:
        """Start a fresh-clock shadow run from one persisted passing run."""
        spec = h117_v1_spec()
        identity = await self._registered_identity(spec)
        summary = await self._model_summary(int(identity["id"]))
        research = next(
            (
                item
                for item in summary.get("research_runs", [])
                if int(item["id"]) == research_run_id
            ),
            None,
        )
        if research is None or research.get("status") != "passed":
            msg = "shadow start requires the selected H117 research run to have passed"
            raise ValueError(msg)
        if research.get("data_fingerprint") is None:
            msg = "shadow research run is missing its immutable data fingerprint"
            raise ValueError(msg)
        frozen_financing = (research.get("assumptions_json") or {}).get("financing")
        if frozen_financing != financing_policy.to_jsonable():
            msg = "shadow financing policy must match the passing confirmation manifest"
            raise ValueError(msg)
        frozen_window = (research.get("assumptions_json") or {}).get("requested_window") or {}
        frozen_history_start = frozen_window.get("start")
        if frozen_history_start is None or _aware_utc(
            datetime.fromisoformat(str(frozen_history_start))
        ) != _aware_utc(history_start):
            msg = "shadow history_start must match the passing confirmation manifest"
            raise ValueError(msg)
        paper_state = initial_paper_state(spec, initial_nav_home=float(initial_nav_home))
        tranche_state = initial_tranche_state(spec)
        state = _shadow_state(
            paper_state=paper_state,
            tranche_state=tranche_state,
            previous_full_target=None,
            cumulative_cost_home=0.0,
            history_start=history_start,
            financing_policy=financing_policy,
        )
        start = await self.repository.start_shadow_run(
            self.engine,
            run_key=run_key,
            model_spec_id=int(identity["id"]),
            research_run_id=research_run_id,
            initial_nav=initial_nav_home,
            state=state,
            reason=reason,
            actor=actor,
            evidence={
                "research_run_id": research_run_id,
                "research_run_key": research["run_key"],
                "data_fingerprint": research["data_fingerprint"],
            },
            started_ts=self.clock(),
        )
        return start

    async def prepare_h117_shadow_day(
        self,
        *,
        paper_run_id: int,
        dataset: MarketDataSet,
    ) -> _PreparedShadowDecision | dict[str, Any]:
        """Freeze the target before any execution quote is accepted."""
        spec = h117_v1_spec()
        if dataset.model_fingerprint != spec.fingerprint() or not dataset.confirmation_ready:
            msg = "shadow checkpoint requires a quality-complete H117 market dataset"
            raise ValueError(msg)
        if len(dataset.days) < spec.minimum_history + 1:
            msg = "shadow checkpoint has insufficient synchronized model history"
            raise ValueError(msg)
        async with self.engine.connect() as connection:
            stored = await self.repository.load_shadow_run_state(
                connection,
                paper_run_id=paper_run_id,
            )
        if stored is None or stored["status"] != "shadow":
            msg = "active shadow run was not found"
            raise ValueError(msg)
        runtime = _restore_shadow_state(stored["state"], spec=spec)
        panels = tuple(day.panel for day in dataset.days)
        decision_as_of = panels[-1].as_of
        if stored["last_decision_ts"] is not None and stored["last_decision_ts"] >= decision_as_of:
            return {"applied": False, "reason": "decision_already_checkpointed", **stored}

        target = await asyncio.to_thread(
            generate_target,
            spec,
            panels,
            previous_pair_weights=runtime["previous_full_target"],
        )
        tranche = advance_tranches(runtime["tranche_state"], target)
        return _PreparedShadowDecision(
            paper_run_id=paper_run_id,
            expected_state_version=int(stored["state_version"]),
            data_fingerprint=dataset.data_fingerprint,
            target=target,
            tranche=tranche,
            paper_state=runtime["paper_state"],
            cumulative_cost_home=runtime["cumulative_cost_home"],
            history_start=runtime["history_start"],
            financing_policy=runtime["financing_policy"],
        )

    async def _execute_prepared_shadow_day(
        self,
        prepared: _PreparedShadowDecision,
        *,
        next_quotes: tuple[MarketQuote, ...],
        quote_observed_as_of: Mapping[str, datetime] | None,
    ) -> dict[str, Any]:
        spec = h117_v1_spec()
        target = prepared.target
        tranche = prepared.tranche
        observed_times = (
            {quote.instrument: quote.as_of for quote in next_quotes}
            if quote_observed_as_of is None
            else {
                str(instrument): _aware_utc(as_of)
                for instrument, as_of in quote_observed_as_of.items()
            }
        )
        if set(observed_times) != {quote.instrument for quote in next_quotes}:
            msg = "observed quote timestamps must cover exactly the execution quote universe"
            raise ValueError(msg)
        if any(as_of <= target.as_of for as_of in observed_times.values()):
            msg = "every execution quote must be observed after the closed-panel decision"
            raise ValueError(msg)
        financing = await self._shadow_financing_input(
            prepared.paper_state,
            next_quotes,
            policy=prepared.financing_policy,
        )
        simulation = execute_next_quote(
            prepared.paper_state,
            tranche,
            next_quotes,
            costs=spec.execution,
            financing=financing,
        )
        cumulative_cost = prepared.cumulative_cost_home + simulation.execution_cost_home
        next_state = _shadow_state(
            paper_state=simulation.state,
            tranche_state=tranche.next_state,
            previous_full_target=target.pair_weights,
            cumulative_cost_home=cumulative_cost,
            history_start=prepared.history_start,
            financing_policy=prepared.financing_policy,
        )
        quote_map = {quote.instrument: quote for quote in next_quotes}
        input_hash = self.repository.canonical_hash(
            {
                "model_fingerprint": spec.fingerprint(),
                "data_fingerprint": prepared.data_fingerprint,
                "decision_as_of": target.as_of,
                "quotes": [
                    {
                        "instrument": quote.instrument,
                        "as_of": quote.as_of,
                        "observed_as_of": observed_times[quote.instrument],
                        "bid": quote.bid,
                        "ask": quote.ask,
                        "quote_to_home": quote.quote_to_home,
                        "quote_to_home_gain": quote.quote_to_home_gain,
                        "quote_to_home_loss": quote.quote_to_home_loss,
                    }
                    for quote in next_quotes
                ],
                "predecessor_state_version": prepared.expected_state_version,
            }
        )
        return await self.repository.checkpoint_shadow_run(
            self.engine,
            paper_run_id=prepared.paper_run_id,
            expected_state_version=prepared.expected_state_version,
            decision_key=f"{spec.model_version}:{target.as_of.isoformat()}",
            asof_ts=target.as_of,
            input_hash=input_hash,
            decision_status="target",
            target=_target_json(target, tranche.target_pair_weights),
            diagnostics={
                "data_fingerprint": prepared.data_fingerprint,
                "expected_daily_volatility": target.expected_daily_volatility,
                "gross_exposure": target.gross_exposure,
                "turnover": target.turnover,
                "accounting": {
                    "basis": "daily_mark_to_market_before_rebalance",
                    "starting_nav_home": simulation.starting_nav_home,
                    "ending_nav_home": simulation.ending_nav_home,
                    "market_pnl_home": simulation.market_pnl_home,
                    "market_pnl_by_instrument": dict(simulation.market_pnl_by_instrument),
                    "financing_pnl_home": simulation.financing_pnl_home,
                    "financing_pnl_by_instrument": dict(simulation.financing_pnl_by_instrument),
                    "execution_cost_home": simulation.execution_cost_home,
                    "fill_realized_pnl_basis": ("zero_after_pre_fill_mark_to_market_settlement"),
                },
                "quote_observed_as_of": {
                    instrument: as_of.isoformat()
                    for instrument, as_of in sorted(observed_times.items())
                },
            },
            state=next_state,
            snapshot=_snapshot_json(simulation, cumulative_cost_home=cumulative_cost),
            fills=_fill_rows(simulation, quote_map=quote_map),
            financing=_financing_rows(
                simulation,
                quote_map=quote_map,
                policy=prepared.financing_policy,
            ),
        )

    async def process_market_transition(
        self,
        candle: ClosedCandle,
        frame: PriceFrame,
    ) -> dict[str, Any]:
        """Collect the first actually observed quotes after a closed daily panel.

        OANDA's FX session closes at 16:59 New York and reopens at 17:05. The
        incoming ``frame`` is what caused the 16:58 M1 candle to close, so it is
        the executable, post-decision observation. Shadow execution must never
        query a later-completed 17:05 candle and backdate a fill to its open.
        """
        spec = h117_v1_spec()
        if candle.instrument not in spec.pair_universe:
            return {"applied": False, "reason": "instrument_not_in_h117"}
        if frame.instrument != candle.instrument:
            msg = "closed candle and next price frame instruments must match"
            raise ValueError(msg)
        decision_as_of = _aware_utc(candle.ts) + _ONE_MINUTE
        if decision_as_of.astimezone(_NEW_YORK).time() != _OANDA_FX_CLOSE:
            return {"applied": False, "reason": "not_daily_market_close"}
        observed_as_of = _aware_utc(frame.time)
        if observed_as_of < decision_as_of:
            msg = "next price frame cannot precede the closed-panel decision"
            raise ValueError(msg)
        if not frame.tradeable:
            return {"applied": False, "reason": "next_quote_not_tradeable"}
        if not frame.bids or not frame.asks:
            msg = "H117 next price frame requires a bid and ask"
            raise ValueError(msg)

        async with self._transition_lock:
            if self._pending_boundary is None or decision_as_of > self._pending_boundary:
                self._pending_boundary = decision_as_of
                self._pending_quotes.clear()
            elif decision_as_of < self._pending_boundary:
                return {"applied": False, "reason": "stale_daily_market_close"}
            self._pending_quotes.setdefault(
                frame.instrument,
                (observed_as_of, frame.bids[0].price, frame.asks[0].price),
            )
            if set(self._pending_quotes) != set(spec.pair_universe):
                return {
                    "applied": False,
                    "reason": "waiting_for_synchronized_next_quotes",
                    "observed": len(self._pending_quotes),
                    "required": len(spec.pair_universe),
                }
            observations = dict(self._pending_quotes)
            try:
                return await self._checkpoint_observed_boundary(
                    spec=spec,
                    decision_as_of=decision_as_of,
                    observations=observations,
                )
            finally:
                self._pending_boundary = None
                self._pending_quotes.clear()

    async def _checkpoint_observed_boundary(
        self,
        *,
        spec: PortfolioModelSpec,
        decision_as_of: datetime,
        observations: Mapping[str, tuple[datetime, Decimal, Decimal]],
    ) -> dict[str, Any]:
        async with self.engine.connect() as connection:
            identity = await self.repository.get_model_spec_by_identity(
                connection,
                model_key=spec.model_id,
                version=spec.version,
            )
            if identity is None or identity.get("lifecycle_status") != "shadow":
                return {"applied": False, "reason": "no_active_h117_shadow"}
            active = await self.repository.get_active_shadow_run(
                connection,
                model_spec_id=int(identity["id"]),
            )
            if active is None:
                return {"applied": False, "reason": "no_active_h117_shadow"}
            stored = await self.repository.load_shadow_run_state(
                connection,
                paper_run_id=int(active["id"]),
            )
        if stored is None:
            return {"applied": False, "reason": "shadow_state_not_found"}

        runtime = _restore_shadow_state(stored["state"], spec=spec)
        dataset = await self._load_dataset(
            spec=spec,
            start=runtime["history_start"],
            end=decision_as_of - _NEXT_EVENT_EPSILON,
        )
        if not dataset.days or dataset.days[-1].panel.as_of != decision_as_of:
            return {"applied": False, "reason": "waiting_for_synchronized_daily_close"}
        prepared = await self.prepare_h117_shadow_day(
            paper_run_id=int(active["id"]),
            dataset=dataset,
        )
        if isinstance(prepared, dict):
            return prepared
        self._prepared_decision = prepared
        self._prepared_at = max(item[0] for item in observations.values())
        self._execution_quotes.clear()
        return {"applied": False, "reason": "target_prepared_waiting_for_fresh_quotes"}

    async def process_price_frame(self, frame: PriceFrame) -> dict[str, Any]:
        """Execute a prepared daily target on quotes observed after target calculation."""
        spec = h117_v1_spec()
        if frame.instrument not in spec.pair_universe:
            return {"applied": False, "reason": "instrument_not_in_h117"}
        if not frame.tradeable:
            return {"applied": False, "reason": "quote_not_tradeable"}
        if not frame.bids or not frame.asks:
            msg = "H117 execution price frame requires a bid and ask"
            raise ValueError(msg)
        observed_as_of = _aware_utc(frame.time)
        async with self._transition_lock:
            prepared = self._prepared_decision
            if prepared is None or self._prepared_at is None:
                return {"applied": False, "reason": "no_prepared_h117_target"}
            if observed_as_of <= self._prepared_at:
                return {"applied": False, "reason": "quote_precedes_target_preparation"}
            self._execution_quotes.setdefault(
                frame.instrument,
                (observed_as_of, frame.bids[0].price, frame.asks[0].price),
            )
            if set(self._execution_quotes) != set(spec.pair_universe):
                return {
                    "applied": False,
                    "reason": "waiting_for_fresh_execution_quotes",
                    "observed": len(self._execution_quotes),
                    "required": len(spec.pair_universe),
                }
            observations = dict(self._execution_quotes)
            execution_as_of = max(item[0] for item in observations.values()) + _NEXT_EVENT_EPSILON
            next_quotes = build_market_quotes(
                as_of=execution_as_of,
                bids={instrument: float(item[1]) for instrument, item in observations.items()},
                asks={instrument: float(item[2]) for instrument, item in observations.items()},
                home_currency=spec.home_currency,
            )
            try:
                return await self._execute_prepared_shadow_day(
                    prepared,
                    next_quotes=next_quotes,
                    quote_observed_as_of={
                        instrument: item[0] for instrument, item in observations.items()
                    },
                )
            finally:
                self._prepared_decision = None
                self._prepared_at = None
                self._execution_quotes.clear()

    async def _registered_identity(self, spec: PortfolioModelSpec) -> Mapping[str, Any]:
        async with self.engine.connect() as connection:
            identity = await self.repository.get_model_spec_by_identity(
                connection,
                model_key=spec.model_id,
                version=spec.version,
            )
        if identity is None:
            msg = "frozen H117 model specification is not registered"
            raise ValueError(msg)
        if identity["code_revision"] != self.code_revision:
            msg = "registered H117 code revision does not match the running revision"
            raise ValueError(msg)
        expected_hash = self.repository.canonical_hash(
            {"config": asdict(spec), "universe": list(spec.pair_universe)}
        )
        if identity["config_hash"] != expected_hash:
            msg = "registered H117 configuration does not match the in-code frozen specification"
            raise ValueError(msg)
        return identity

    async def _model_summary(self, model_spec_id: int) -> Mapping[str, Any]:
        async with self.engine.connect() as connection:
            summary = await self.repository.get_model_summary(
                connection,
                model_spec_id=model_spec_id,
            )
        if summary is None:
            msg = "registered H117 model summary was not found"
            raise ValueError(msg)
        return summary

    async def _load_dataset(
        self,
        *,
        spec: PortfolioModelSpec,
        start: datetime,
        end: datetime,
    ) -> MarketDataSet:
        if end <= start:
            msg = "portfolio dataset end must follow start"
            raise ValueError(msg)
        async with self.engine.connect() as connection:
            rows = {
                instrument: await self.daily_reader(
                    connection,
                    instrument=instrument,
                    start=start,
                    end=end,
                    require_contiguous=False,
                )
                for instrument in spec.pair_universe
            }
        return build_market_dataset(rows, spec=spec)

    async def _historical_financing_provider(
        self,
        dataset: MarketDataSet,
        *,
        spec: PortfolioModelSpec,
        policy: FinancingPolicy,
    ) -> FinancingProvider:
        schedule: dict[datetime, Any] = {}
        quote_times = tuple(
            day.opening_quotes[0].as_of for day in dataset.days[spec.minimum_history + 1 :]
        )
        async with self.engine.connect() as connection:
            for as_of in quote_times:
                if policy.mode == "broker_point_in_time":
                    schedule[as_of] = await _broker_financing_at(
                        connection,
                        repository=self.repository,
                        as_of=as_of,
                        instruments=spec.pair_universe,
                        policy=policy,
                    )
                else:
                    schedule[as_of] = await _rates_at(
                        connection,
                        repository=self.repository,
                        as_of=as_of,
                        currencies=spec.currencies,
                        policy=policy,
                    )

        def provide(
            state: PaperPortfolioState,
            quotes: tuple[MarketQuote, ...],
        ) -> FinancingInput | None:
            if policy.mode == "broker_point_in_time":
                if state.as_of is None:
                    msg = "held positions require a prior financing timestamp"
                    raise ValueError(msg)
                return _financing_input_from_broker(
                    state,
                    quotes,
                    observations=schedule[state.as_of],
                )
            if state.as_of is None:
                msg = "held positions require a prior financing timestamp"
                raise ValueError(msg)
            return _financing_input_from_rates(
                state,
                quotes,
                rates=schedule[state.as_of],
                policy=policy,
            )

        return provide

    async def _shadow_financing_input(
        self,
        state: PaperPortfolioState,
        quotes: tuple[MarketQuote, ...],
        *,
        policy: FinancingPolicy,
    ) -> FinancingInput | None:
        if not state.positions:
            return None
        async with self.engine.connect() as connection:
            if policy.mode == "broker_point_in_time":
                observations = await _broker_financing_at(
                    connection,
                    repository=self.repository,
                    as_of=state.as_of,
                    instruments=h117_v1_spec().pair_universe,
                    policy=policy,
                )
                return _financing_input_from_broker(
                    state,
                    quotes,
                    observations=observations,
                )
            rates = await _rates_at(
                connection,
                repository=self.repository,
                as_of=state.as_of,
                currencies=h117_v1_spec().currencies,
                policy=policy,
            )
        return _financing_input_from_rates(state, quotes, rates=rates, policy=policy)


async def _rates_at(
    connection: AsyncConnection,
    *,
    repository: Any,
    as_of: datetime,
    currencies: Sequence[str],
    policy: FinancingPolicy,
) -> dict[str, Decimal]:
    rows = await repository.list_rates_available_as_of(
        connection,
        asof_ts=as_of,
        currencies=currencies,
    )
    selected = {
        str(row["currency"]): Decimal(str(row["rate"]))
        for row in rows
        if row["source"] == policy.source and row["tenor"] == policy.tenor
    }
    missing = tuple(sorted(set(currencies) - set(selected)))
    if missing:
        msg = (
            f"point-in-time financing rates missing at {as_of.isoformat()} for {', '.join(missing)}"
        )
        raise ValueError(msg)
    return selected


async def _broker_financing_at(
    connection: AsyncConnection,
    *,
    repository: Any,
    as_of: datetime,
    instruments: Sequence[str],
    policy: FinancingPolicy,
) -> dict[str, Mapping[str, Any]]:
    rows = await repository.list_financing_available_as_of(
        connection,
        asof_ts=as_of,
        instruments=instruments,
        source=policy.source,
    )
    selected = {str(row["instrument"]): row for row in rows}
    missing = tuple(sorted(set(instruments) - set(selected)))
    if missing:
        msg = f"broker financing vintages missing at {as_of.isoformat()} for " + ", ".join(missing)
        raise ValueError(msg)
    stale = tuple(
        sorted(
            instrument
            for instrument, row in selected.items()
            if _aware_utc(row["published_ts"])
            < _aware_utc(as_of) - timedelta(days=policy.max_staleness_days)
        )
    )
    if stale:
        msg = f"broker financing vintages stale at {as_of.isoformat()} for " + ", ".join(stale)
        raise ValueError(msg)
    return selected


def _financing_input_from_broker(
    state: PaperPortfolioState,
    quotes: tuple[MarketQuote, ...],
    *,
    observations: Mapping[str, Mapping[str, Any]],
) -> FinancingInput | None:
    if not state.positions:
        return None
    if state.as_of is None:
        msg = "held shadow positions require a prior mark timestamp"
        raise ValueError(msg)
    quote_as_of = quotes[0].as_of
    financing_rates: list[FinancingRate] = []
    for position in state.positions:
        observation = observations.get(position.instrument)
        if observation is None:
            msg = f"broker financing missing for held instrument {position.instrument}"
            raise ValueError(msg)
        days_charged = _days_charged(
            state.as_of,
            quote_as_of,
            observation["financing_days_json"],
        )
        financing_rates.append(
            FinancingRate(
                instrument=position.instrument,
                long_annualized=float(observation["long_rate"]),
                short_annualized=float(observation["short_rate"]),
                year_fraction=days_charged / 365.0,
            )
        )
    return FinancingInput(
        from_as_of=state.as_of,
        to_as_of=quote_as_of,
        year_fraction=(quote_as_of - state.as_of).total_seconds() / _SECONDS_PER_YEAR,
        rates=tuple(financing_rates),
    )


def _days_charged(
    start: datetime,
    end: datetime,
    schedule: Mapping[str, Any],
) -> int:
    if end <= start:
        msg = "broker financing interval must move forward"
        raise ValueError(msg)
    start = _aware_utc(start)
    end = _aware_utc(end)
    first_local_day = start.astimezone(_NEW_YORK).date()
    last_local_day = end.astimezone(_NEW_YORK).date()
    total = 0
    current = first_local_day
    while current <= last_local_day:
        rollover = datetime.combine(current, time(17, 0), tzinfo=_NEW_YORK).astimezone(UTC)
        if start < rollover <= end:
            day_name = rollover.astimezone(_NEW_YORK).strftime("%A").upper()
            raw_days = schedule.get(day_name, 0)
            if not isinstance(raw_days, int) or isinstance(raw_days, bool) or raw_days < 0:
                msg = "broker financing schedule contains an invalid daysCharged value"
                raise ValueError(msg)
            total += raw_days
        current += timedelta(days=1)
    return total


def _financing_input_from_rates(
    state: PaperPortfolioState,
    quotes: tuple[MarketQuote, ...],
    *,
    rates: Mapping[str, Decimal],
    policy: FinancingPolicy,
) -> FinancingInput | None:
    if not state.positions:
        return None
    if state.as_of is None:
        msg = "held shadow positions require a prior mark timestamp"
        raise ValueError(msg)
    quote_as_of = quotes[0].as_of
    admin = float(policy.admin_spread_bps / Decimal("10000"))
    financing_rates: list[FinancingRate] = []
    for position in state.positions:
        base, quote = split_instrument(position.instrument)
        differential = float(rates[base] - rates[quote])
        financing_rates.append(
            FinancingRate(
                instrument=position.instrument,
                long_annualized=differential - admin,
                short_annualized=-differential - admin,
            )
        )
    return FinancingInput(
        from_as_of=state.as_of,
        to_as_of=quote_as_of,
        year_fraction=(quote_as_of - state.as_of).total_seconds() / _SECONDS_PER_YEAR,
        rates=tuple(financing_rates),
    )


def _shadow_state(
    *,
    paper_state: PaperPortfolioState,
    tranche_state: TrancheState,
    previous_full_target,
    cumulative_cost_home: float,
    history_start: datetime,
    financing_policy: FinancingPolicy,
) -> dict[str, Any]:
    if history_start.tzinfo is None or history_start.utcoffset() is None:
        msg = "shadow history_start must be timezone-aware"
        raise ValueError(msg)
    return {
        "version": 1,
        "paper_state": paper_state.to_jsonable(),
        "tranche_state": tranche_state.to_jsonable(),
        "previous_full_target": (
            None
            if previous_full_target is None
            else [
                {"instrument": instrument, "weight": weight}
                for instrument, weight in previous_full_target
            ]
        ),
        "cumulative_cost_home": cumulative_cost_home,
        "history_start": history_start.astimezone(UTC).isoformat(),
        "financing_policy": financing_policy.to_jsonable(),
    }


def _restore_shadow_state(
    payload: Mapping[str, Any],
    *,
    spec: PortfolioModelSpec,
) -> dict[str, Any]:
    if int(payload.get("version", 0)) != 1:
        msg = "unsupported H117 shadow state version"
        raise ValueError(msg)
    paper_state = PaperPortfolioState.from_jsonable(dict(payload["paper_state"]))
    tranche_state = TrancheState.from_jsonable(dict(payload["tranche_state"]))
    if paper_state.model_fingerprint != spec.fingerprint():
        msg = "paper state model fingerprint does not match H117"
        raise ValueError(msg)
    if tranche_state.model_fingerprint != spec.fingerprint():
        msg = "tranche state model fingerprint does not match H117"
        raise ValueError(msg)
    previous = payload.get("previous_full_target")
    return {
        "paper_state": paper_state,
        "tranche_state": tranche_state,
        "previous_full_target": (
            None
            if previous is None
            else tuple((str(item["instrument"]), float(item["weight"])) for item in previous)
        ),
        "cumulative_cost_home": float(payload["cumulative_cost_home"]),
        "history_start": datetime.fromisoformat(str(payload["history_start"])),
        "financing_policy": FinancingPolicy(**dict(payload["financing_policy"])),
    }


def _target_json(target: PortfolioTarget, tranched_pair_weights) -> dict[str, Any]:
    return {
        "as_of": target.as_of.isoformat(),
        "model_version": target.model_version,
        "model_fingerprint": target.model_fingerprint,
        "currency_exposures": dict(target.currency_exposures),
        "full_pair_weights": dict(target.pair_weights),
        "tranched_pair_weights": dict(tranched_pair_weights),
        "expected_daily_volatility": target.expected_daily_volatility,
        "gross_exposure": target.gross_exposure,
        "turnover": target.turnover,
    }


def _fill_rows(
    step: SimulationStep,
    *,
    quote_map: Mapping[str, MarketQuote],
) -> tuple[dict[str, Any], ...]:
    return tuple(
        {
            "fill_key": f"{fill.reason}:{fill.instrument}:{fill.as_of.isoformat()}",
            "instrument": fill.instrument,
            "side": fill.side,
            "units": fill.units,
            "price": fill.fill_price,
            "ts": fill.as_of,
            "spread_cost": fill.spread_cost_home,
            "slippage_cost": fill.slippage_cost_home,
            "commission": fill.commission_home,
            "realized_pnl": 0,
            "quote_home_conversion": quote_map[fill.instrument].quote_to_home_loss,
            "reason": fill.reason,
            "metadata": {"mid_price": fill.mid_price},
        }
        for fill in step.fills
    )


def _financing_rows(
    step: SimulationStep,
    *,
    quote_map: Mapping[str, MarketQuote],
    policy: FinancingPolicy,
) -> tuple[dict[str, Any], ...]:
    return tuple(
        {
            "event_key": f"financing:{instrument}:{_step_ts(step).isoformat()}",
            "instrument": instrument,
            "ts": _step_ts(step),
            "amount": amount,
            "quote_home_conversion": (
                quote_map[instrument].quote_to_home_gain
                if amount >= 0
                else quote_map[instrument].quote_to_home_loss
            ),
            "source": policy.to_jsonable(),
        }
        for instrument, amount in step.financing_pnl_by_instrument
    )


def _snapshot_json(
    step: SimulationStep,
    *,
    cumulative_cost_home: float,
) -> dict[str, Any]:
    positions = step.state.to_jsonable()["positions"]
    gross = sum(
        abs(position.units * position.mark_mid * position.quote_to_home)
        for position in step.state.positions
    )
    return {
        "ts": _step_ts(step),
        "nav": step.state.nav_home,
        "cash": step.state.nav_home,
        "unrealized_pnl": 0,
        "gross_exposure": gross,
        "cumulative_cost": cumulative_cost_home,
        "positions": positions,
    }


def _step_ts(step: SimulationStep) -> datetime:
    if step.state.as_of is None:
        msg = "shadow simulation step is missing its mark timestamp"
        raise ValueError(msg)
    return step.state.as_of


def _require_known_revision(code_revision: str) -> None:
    if not code_revision.strip() or code_revision == "unknown":
        msg = "H117 workflow requires a known immutable code revision"
        raise ValueError(msg)


def _dated_split_manifest(
    split: ChronologicalSplit,
    *,
    dataset: MarketDataSet,
    spec: PortfolioModelSpec,
) -> dict[str, Any]:
    decisions = dataset.days[spec.minimum_history : -2]
    if len(decisions) != split.decision_count:
        msg = "dated split decisions do not match the frozen split count"
        raise ValueError(msg)

    def period(start: int, end: int) -> dict[str, str | None]:
        return {
            "first_decision_as_of": (
                decisions[start].panel.as_of.isoformat() if start < end else None
            ),
            "last_decision_as_of": (
                decisions[end - 1].panel.as_of.isoformat() if start < end else None
            ),
        }

    return {
        **split.to_jsonable(),
        "development_dates": period(0, split.development_end),
        "validation_dates": period(split.development_end, split.validation_end),
        "confirmation_dates": period(split.validation_end, split.decision_count),
    }


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        msg = "portfolio workflow timestamps must be timezone-aware"
        raise ValueError(msg)
    return value.astimezone(UTC)
