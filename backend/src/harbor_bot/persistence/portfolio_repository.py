from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from harbor_bot.persistence.database import transaction
from harbor_bot.persistence.schema import (
    portfolio_decisions,
    portfolio_fills,
    portfolio_financing_events,
    portfolio_financing_observations,
    portfolio_forecast_outcomes,
    portfolio_forecasts,
    portfolio_lifecycle_events,
    portfolio_model_specs,
    portfolio_paper_runs,
    portfolio_rate_observations,
    portfolio_research_runs,
    portfolio_snapshots,
)

_RESEARCH_TERMINAL_STATUSES = frozenset({"passed", "failed", "error"})
_PAPER_TERMINAL_STATUSES = frozenset({"stopped", "promoted", "failed"})
_LEGAL_LIFECYCLE_TRANSITIONS = {
    "research": frozenset({"shadow", "rejected", "retired"}),
    "shadow": frozenset({"practice", "rejected", "retired"}),
    "practice": frozenset({"retired"}),
    "rejected": frozenset({"retired"}),
    "retired": frozenset(),
}
_EIGHT_PLACES = Decimal("0.00000001")
_TEN_PLACES = Decimal("0.0000000001")
_SHADOW_CLOCK_TOLERANCE = timedelta(minutes=5)


class ImmutableRecordConflict(ValueError):
    """An idempotency identity was replayed with different immutable content."""


class IllegalLifecycleTransition(ValueError):
    """A model lifecycle transition is not permitted from its current state."""


class ConcurrentCheckpointError(ValueError):
    """A shadow checkpoint was based on a stale state version."""


async def register_model_spec(
    engine: AsyncEngine,
    *,
    model_key: str,
    version: str,
    code_revision: str,
    config: Mapping[str, Any],
    universe: Sequence[str] | Mapping[str, Any],
    actor: str,
    reason: str = "model specification registered for research",
    notes: str | None = None,
    created_ts: datetime | None = None,
) -> dict[str, Any]:
    """Register a frozen model version and its initial research lifecycle event.

    The ``(model_key, version)`` identity is idempotent only for byte-equivalent
    canonical content. A version can never be repointed at different code,
    configuration, or universe data.
    """

    config_json = _json_value(config)
    universe_json = _json_value(universe)
    config_hash = canonical_hash({"config": config_json, "universe": universe_json})
    timestamp = _utc_datetime(created_ts or _now())

    values = {
        "model_key": _required_text(model_key, "model_key"),
        "version": _required_text(version, "version"),
        "created_ts": timestamp,
        "config_hash": config_hash,
        "code_revision": _required_text(code_revision, "code_revision"),
        "config_json": config_json,
        "universe_json": universe_json,
        "notes": notes,
    }
    async with transaction(engine) as connection:
        result = await connection.execute(
            pg_insert(portfolio_model_specs)
            .values(**values)
            .on_conflict_do_nothing(constraint="portfolio_model_specs_model_key_version_key")
            .returning(portfolio_model_specs.c.id)
        )
        inserted_id = result.scalar_one_or_none()
        if inserted_id is None:
            existing = await _model_spec_by_identity(
                connection,
                model_key=values["model_key"],
                version=values["version"],
            )
            if existing is None:  # pragma: no cover - unique conflict guarantees a row.
                raise RuntimeError("model specification conflict did not return an existing row")
            _require_matching_fields(
                "model specification",
                existing,
                values,
                (
                    "model_key",
                    "version",
                    "config_hash",
                    "code_revision",
                    "config_json",
                    "universe_json",
                    "notes",
                ),
            )
            return await _model_spec_with_status(connection, int(existing["id"]))

        model_spec_id = int(inserted_id)
        await connection.execute(
            portfolio_lifecycle_events.insert().values(
                model_spec_id=model_spec_id,
                ts=timestamp,
                from_status=None,
                to_status="research",
                reason=_required_text(reason, "reason"),
                actor=_required_text(actor, "actor"),
                evidence_json={},
            )
        )
        return await _model_spec_with_status(connection, model_spec_id)


async def transition_model_lifecycle(
    engine: AsyncEngine,
    *,
    model_spec_id: int,
    to_status: str,
    reason: str,
    actor: str,
    evidence: Mapping[str, Any] | None = None,
    ts: datetime | None = None,
) -> dict[str, Any]:
    """Append one legal lifecycle transition while serializing on the model row."""

    target = _required_text(to_status, "to_status")
    async with transaction(engine) as connection:
        await _lock_model_spec(connection, model_spec_id)
        current = await _current_lifecycle_event(connection, model_spec_id)
        if current is None:
            raise IllegalLifecycleTransition(
                f"model specification {model_spec_id} has no initial lifecycle event"
            )
        current_status = str(current["to_status"])
        if current_status == target:
            return dict(current)
        if target not in _LEGAL_LIFECYCLE_TRANSITIONS.get(current_status, frozenset()):
            raise IllegalLifecycleTransition(
                f"cannot transition model specification {model_spec_id} "
                f"from {current_status!r} to {target!r}"
            )
        if target == "shadow" and not await _has_passed_research_run(connection, model_spec_id):
            raise IllegalLifecycleTransition(
                "a model specification cannot enter shadow without a passed research run"
            )
        evidence_json = _json_value(evidence or {})
        if target == "practice":
            await _enforce_practice_gate(
                connection,
                model_spec_id=model_spec_id,
                evidence=evidence_json,
            )
        transition_ts = _utc_datetime(ts or _now())
        if transition_ts < _utc_datetime(current["ts"]):
            raise IllegalLifecycleTransition(
                "a lifecycle transition timestamp cannot precede the current event"
            )

        result = await connection.execute(
            portfolio_lifecycle_events.insert()
            .values(
                model_spec_id=model_spec_id,
                ts=transition_ts,
                from_status=current_status,
                to_status=target,
                reason=_required_text(reason, "reason"),
                actor=_required_text(actor, "actor"),
                evidence_json=evidence_json,
            )
            .returning(portfolio_lifecycle_events)
        )
        return dict(result.mappings().one())


async def create_research_run(
    engine: AsyncEngine,
    *,
    run_key: str,
    model_spec_id: int,
    data_fingerprint: str,
    code_revision: str,
    split: Mapping[str, Any],
    assumptions: Mapping[str, Any],
    started_ts: datetime | None = None,
    singleton_for_model: bool = False,
) -> dict[str, Any]:
    """Create an immutable, already-started research manifest."""

    split_json = _json_value(split)
    assumptions_json = _json_value(assumptions)
    explicit_started_ts = _utc_datetime(started_ts) if started_ts is not None else None
    values = {
        "run_key": _required_text(run_key, "run_key"),
        "model_spec_id": model_spec_id,
        "started_ts": explicit_started_ts or _now(),
        "status": "running",
        "data_fingerprint": _required_text(data_fingerprint, "data_fingerprint"),
        "code_revision": _required_text(code_revision, "code_revision"),
        "split_json": split_json,
        "assumptions_json": assumptions_json,
    }

    async with transaction(engine) as connection:
        spec = await _lock_model_spec(connection, model_spec_id)
        if str(spec["code_revision"]) != values["code_revision"]:
            raise ImmutableRecordConflict(
                "research code_revision must match the frozen model specification"
            )
        if singleton_for_model:
            sealed_result = await connection.execute(
                select(portfolio_research_runs)
                .where(portfolio_research_runs.c.model_spec_id == model_spec_id)
                .order_by(portfolio_research_runs.c.id)
                .limit(1)
            )
            sealed = sealed_result.mappings().first()
            if sealed is not None and sealed["run_key"] != values["run_key"]:
                raise ImmutableRecordConflict(
                    "this frozen model version already opened its one confirmation run "
                    f"as {sealed['run_key']!r}"
                )

        result = await connection.execute(
            pg_insert(portfolio_research_runs)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[portfolio_research_runs.c.run_key])
            .returning(portfolio_research_runs)
        )
        inserted = result.mappings().first()
        if inserted is not None:
            current_status = await _current_lifecycle_status(connection, model_spec_id)
            if current_status != "research":
                raise IllegalLifecycleTransition(
                    f"new research runs require research lifecycle, found {current_status!r}"
                )
            return dict(inserted)

        existing = await _research_run_by_key(connection, values["run_key"])
        if existing is None:  # pragma: no cover - unique conflict guarantees a row.
            raise RuntimeError("research run conflict did not return an existing row")
        fields = [
            "run_key",
            "model_spec_id",
            "data_fingerprint",
            "code_revision",
            "split_json",
            "assumptions_json",
        ]
        if explicit_started_ts is not None:
            fields.append("started_ts")
        _require_matching_fields("research run manifest", existing, values, tuple(fields))
        return dict(existing)


async def complete_research_run(
    engine: AsyncEngine,
    *,
    run_key: str,
    status: str,
    metrics: Mapping[str, Any] | None,
    diagnostics: Mapping[str, Any] | None,
    failure_reason: str | None = None,
    finished_ts: datetime | None = None,
) -> dict[str, Any]:
    """Complete a research run once; exact retries return the immutable result."""

    terminal_status = _required_text(status, "status")
    if terminal_status not in _RESEARCH_TERMINAL_STATUSES:
        raise ValueError(f"research completion status must be one of {_RESEARCH_TERMINAL_STATUSES}")
    if terminal_status == "passed" and failure_reason is not None:
        raise ValueError("a passed research run cannot have a failure_reason")

    outcome = {
        "status": terminal_status,
        "metrics_json": _json_value(metrics) if metrics is not None else None,
        "diagnostics_json": _json_value(diagnostics) if diagnostics is not None else None,
        "failure_reason": failure_reason,
    }
    async with transaction(engine) as connection:
        result = await connection.execute(
            select(portfolio_research_runs)
            .where(portfolio_research_runs.c.run_key == run_key)
            .with_for_update()
        )
        current = result.mappings().first()
        if current is None:
            raise ValueError(f"research run {run_key!r} was not found")
        if current["status"] in _RESEARCH_TERMINAL_STATUSES:
            _require_matching_fields(
                "research run completion",
                current,
                outcome,
                ("status", "metrics_json", "diagnostics_json", "failure_reason"),
            )
            return dict(current)
        if current["status"] not in {"pending", "running"}:
            raise ValueError(f"research run {run_key!r} cannot complete from {current['status']!r}")

        result = await connection.execute(
            update(portfolio_research_runs)
            .where(portfolio_research_runs.c.id == current["id"])
            .values(**outcome, finished_ts=_utc_datetime(finished_ts or _now()))
            .returning(portfolio_research_runs)
        )
        return dict(result.mappings().one())


async def start_shadow_run(
    engine: AsyncEngine,
    *,
    run_key: str,
    model_spec_id: int,
    research_run_id: int,
    initial_nav: Decimal,
    state: Mapping[str, Any],
    reason: str,
    actor: str,
    evidence: Mapping[str, Any] | None = None,
    started_ts: datetime | None = None,
    transition_ts: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Atomically enter shadow lifecycle and create its initial restart state."""

    values, explicit_started_ts = _shadow_run_values(
        run_key=run_key,
        model_spec_id=model_spec_id,
        research_run_id=research_run_id,
        initial_nav=initial_nav,
        state=state,
        started_ts=started_ts,
    )
    reason_text = _required_text(reason, "reason")
    actor_text = _required_text(actor, "actor")
    evidence_json = _json_value(evidence or {})
    async with transaction(engine) as connection:
        await _lock_model_spec(connection, model_spec_id)
        await _validate_shadow_research_run(
            connection,
            model_spec_id=model_spec_id,
            research_run_id=research_run_id,
        )
        current = await _current_lifecycle_event(connection, model_spec_id)
        if current is None:
            raise IllegalLifecycleTransition(
                f"model specification {model_spec_id} has no initial lifecycle event"
            )
        current_status = str(current["to_status"])
        if current_status == "research":
            event_ts = _utc_datetime(transition_ts or _now())
            if event_ts < _utc_datetime(current["ts"]):
                raise IllegalLifecycleTransition(
                    "a lifecycle transition timestamp cannot precede the current event"
                )
            event_result = await connection.execute(
                portfolio_lifecycle_events.insert()
                .values(
                    model_spec_id=model_spec_id,
                    ts=event_ts,
                    from_status="research",
                    to_status="shadow",
                    reason=reason_text,
                    actor=actor_text,
                    evidence_json=evidence_json,
                )
                .returning(portfolio_lifecycle_events)
            )
            lifecycle_event = dict(event_result.mappings().one())
        elif current_status == "shadow":
            lifecycle_event = dict(current)
        else:
            raise IllegalLifecycleTransition(
                f"cannot start a shadow run while model lifecycle is {current_status!r}"
            )

        paper_run = await _create_shadow_run_row(
            connection,
            values=values,
            explicit_started_ts=explicit_started_ts,
        )
        return {"lifecycle_event": lifecycle_event, "paper_run": paper_run}


async def create_shadow_run(
    engine: AsyncEngine,
    *,
    run_key: str,
    model_spec_id: int,
    research_run_id: int,
    initial_nav: Decimal,
    state: Mapping[str, Any],
    started_ts: datetime | None = None,
) -> dict[str, Any]:
    """Create restartable state for a model already in shadow lifecycle."""

    values, explicit_started_ts = _shadow_run_values(
        run_key=run_key,
        model_spec_id=model_spec_id,
        research_run_id=research_run_id,
        initial_nav=initial_nav,
        state=state,
        started_ts=started_ts,
    )

    async with transaction(engine) as connection:
        await _lock_model_spec(connection, model_spec_id)
        current_status = await _current_lifecycle_status(connection, model_spec_id)
        if current_status != "shadow":
            raise IllegalLifecycleTransition(
                f"new shadow runs require shadow lifecycle, found {current_status!r}"
            )
        await _validate_shadow_research_run(
            connection,
            model_spec_id=model_spec_id,
            research_run_id=research_run_id,
        )
        return await _create_shadow_run_row(
            connection,
            values=values,
            explicit_started_ts=explicit_started_ts,
        )


async def finish_shadow_run(
    engine: AsyncEngine,
    *,
    run_key: str,
    status: str,
    ended_ts: datetime | None = None,
) -> dict[str, Any]:
    """Move an active shadow run to one immutable terminal run status."""

    terminal = _required_text(status, "status")
    if terminal not in _PAPER_TERMINAL_STATUSES:
        raise ValueError(f"shadow completion status must be one of {_PAPER_TERMINAL_STATUSES}")
    async with transaction(engine) as connection:
        result = await connection.execute(
            select(portfolio_paper_runs)
            .where(portfolio_paper_runs.c.run_key == run_key)
            .with_for_update()
        )
        current = result.mappings().first()
        if current is None:
            raise ValueError(f"shadow run {run_key!r} was not found")
        if current["status"] in _PAPER_TERMINAL_STATUSES:
            if current["status"] != terminal:
                raise ImmutableRecordConflict(
                    f"shadow run {run_key!r} already completed as {current['status']!r}"
                )
            return dict(current)
        if current["status"] != "shadow":
            raise ValueError(f"shadow run {run_key!r} cannot finish from {current['status']!r}")
        if terminal == "promoted":
            lifecycle_status = await _current_lifecycle_status(
                connection, int(current["model_spec_id"])
            )
            if lifecycle_status != "practice":
                raise IllegalLifecycleTransition(
                    "a shadow run can be marked promoted only after the model enters practice"
                )
        result = await connection.execute(
            update(portfolio_paper_runs)
            .where(portfolio_paper_runs.c.id == current["id"])
            .values(status=terminal, ended_ts=_utc_datetime(ended_ts or _now()))
            .returning(portfolio_paper_runs)
        )
        return dict(result.mappings().one())


async def checkpoint_shadow_run(
    engine: AsyncEngine,
    *,
    paper_run_id: int,
    expected_state_version: int,
    decision_key: str,
    asof_ts: datetime,
    input_hash: str,
    decision_status: str,
    target: Mapping[str, Any],
    diagnostics: Mapping[str, Any] | None,
    state: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    fills: Sequence[Mapping[str, Any]] = (),
    financing: Sequence[Mapping[str, Any]] = (),
    reason: str | None = None,
) -> dict[str, Any]:
    """Atomically persist one decision and the complete resulting restart state.

    ``decision_key`` identifies the whole checkpoint. An exact replay is a no-op,
    even after later checkpoints have advanced the run. Any changed content under
    the same key raises :class:`ImmutableRecordConflict`.
    """

    if expected_state_version < 0:
        raise ValueError("expected_state_version cannot be negative")
    status = _required_text(decision_status, "decision_status")
    if status not in {"target", "skipped"}:
        raise ValueError("decision_status must be 'target' or 'skipped'")
    if status == "skipped" and fills:
        raise ValueError("a skipped decision cannot contain fills")

    decision_ts = _utc_datetime(asof_ts)
    target_json = _json_value(target)
    diagnostics_json = _json_value(diagnostics or {})
    state_json = _json_value(state)
    prepared_fills = tuple(sorted((_prepare_fill(item) for item in fills), key=_fill_key))
    prepared_financing = tuple(
        sorted((_prepare_financing(item) for item in financing), key=_financing_key)
    )
    prepared_snapshot = _prepare_snapshot(snapshot, state_json)
    if prepared_snapshot["ts"] < decision_ts:
        raise ValueError("snapshot ts cannot precede the closed-candle decision asof_ts")
    if any(fill["ts"] < decision_ts for fill in prepared_fills):
        raise ValueError("fill ts cannot precede the closed-candle decision asof_ts")
    if any(fill["ts"] > prepared_snapshot["ts"] for fill in prepared_fills):
        raise ValueError("fill ts cannot follow the checkpoint snapshot ts")
    if any(event["ts"] > prepared_snapshot["ts"] for event in prepared_financing):
        raise ValueError("financing event ts cannot follow the checkpoint snapshot ts")
    _require_unique_keys(prepared_fills, "fill_key", "fills")
    _require_unique_keys(prepared_financing, "event_key", "financing events")

    checkpoint_payload = {
        "paper_run_id": paper_run_id,
        "predecessor_state_version": expected_state_version,
        "decision": {
            "decision_key": _required_text(decision_key, "decision_key"),
            "asof_ts": decision_ts,
            "input_hash": _required_hash(input_hash, "input_hash"),
            "status": status,
            "reason": reason,
            "target": target_json,
            "diagnostics": diagnostics_json,
        },
        "fills": prepared_fills,
        "financing": prepared_financing,
        "snapshot": prepared_snapshot,
        "state": state_json,
    }
    checkpoint_hash = canonical_hash(checkpoint_payload)
    normalized_decision_key = checkpoint_payload["decision"]["decision_key"]
    normalized_input_hash = checkpoint_payload["decision"]["input_hash"]

    async with transaction(engine) as connection:
        paper_run = await _lock_paper_run(connection, paper_run_id)
        existing = await _decision_by_key(connection, paper_run_id, normalized_decision_key)
        if existing is not None:
            if existing["checkpoint_hash"] != checkpoint_hash:
                raise ImmutableRecordConflict(
                    f"decision key {normalized_decision_key!r} was replayed with different "
                    "checkpoint content"
                )
            return {
                "applied": False,
                "decision_id": int(existing["id"]),
                "checkpoint_hash": checkpoint_hash,
                "state_version": int(paper_run["state_version"]),
                "state": paper_run["state_json"],
            }

        if paper_run["status"] != "shadow":
            raise ValueError(
                f"paper run {paper_run_id} cannot checkpoint from {paper_run['status']!r}"
            )
        lifecycle_status = await _current_lifecycle_status(
            connection, int(paper_run["model_spec_id"])
        )
        if lifecycle_status != "shadow":
            raise IllegalLifecycleTransition(
                f"paper run {paper_run_id} cannot checkpoint while model lifecycle is "
                f"{lifecycle_status!r}"
            )
        started_ts = _utc_datetime(paper_run["started_ts"])
        if decision_ts < started_ts:
            raise ValueError("decision asof_ts cannot precede the shadow run start")
        server_now = _now()
        if decision_ts > server_now + _SHADOW_CLOCK_TOLERANCE:
            raise ValueError(
                "decision asof_ts cannot be materially ahead of the current server clock"
            )
        if prepared_snapshot["ts"] > server_now + _SHADOW_CLOCK_TOLERANCE:
            raise ValueError("snapshot ts cannot be materially ahead of the current server clock")
        actual_version = int(paper_run["state_version"])
        if actual_version != expected_state_version:
            raise ConcurrentCheckpointError(
                f"paper run {paper_run_id} state version is {actual_version}, "
                f"not expected {expected_state_version}"
            )
        if paper_run["last_decision_ts"] is not None:
            last_decision_ts = _utc_datetime(paper_run["last_decision_ts"])
            if decision_ts <= last_decision_ts:
                raise ValueError(
                    "new decisions must be strictly later than the last checkpointed decision"
                )

        await _reject_child_identity_conflicts(
            connection,
            paper_run_id=paper_run_id,
            fills=prepared_fills,
            financing=prepared_financing,
            snapshot_ts=prepared_snapshot["ts"],
        )
        decision_result = await connection.execute(
            portfolio_decisions.insert()
            .values(
                paper_run_id=paper_run_id,
                decision_key=normalized_decision_key,
                asof_ts=decision_ts,
                input_hash=normalized_input_hash,
                checkpoint_hash=checkpoint_hash,
                status=status,
                reason=reason,
                target_json=target_json,
                diagnostics_json=diagnostics_json,
            )
            .returning(portfolio_decisions.c.id)
        )
        decision_id = int(decision_result.scalar_one())

        if prepared_fills:
            await connection.execute(
                portfolio_fills.insert(),
                [
                    {
                        **fill,
                        "paper_run_id": paper_run_id,
                        "decision_id": decision_id,
                    }
                    for fill in prepared_fills
                ],
            )
        if prepared_financing:
            await connection.execute(
                portfolio_financing_events.insert(),
                [{**event, "paper_run_id": paper_run_id} for event in prepared_financing],
            )
        await connection.execute(
            portfolio_snapshots.insert().values(
                paper_run_id=paper_run_id,
                **prepared_snapshot,
            )
        )

        next_version = actual_version + 1
        update_result = await connection.execute(
            update(portfolio_paper_runs)
            .where(
                portfolio_paper_runs.c.id == paper_run_id,
                portfolio_paper_runs.c.state_version == expected_state_version,
                portfolio_paper_runs.c.status == "shadow",
            )
            .values(
                state_version=next_version,
                last_decision_ts=decision_ts,
                state_json=state_json,
            )
            .returning(portfolio_paper_runs.c.id)
        )
        if update_result.scalar_one_or_none() is None:  # pragma: no cover - row lock is held.
            raise ConcurrentCheckpointError("shadow state changed during checkpoint")
        return {
            "applied": True,
            "decision_id": decision_id,
            "checkpoint_hash": checkpoint_hash,
            "state_version": next_version,
            "state": state_json,
        }


async def load_shadow_run_state(
    connection: AsyncConnection,
    *,
    paper_run_id: int | None = None,
    run_key: str | None = None,
) -> dict[str, Any] | None:
    """Load the exact persisted state needed to resume a shadow run."""

    if (paper_run_id is None) == (run_key is None):
        raise ValueError("provide exactly one of paper_run_id or run_key")
    condition = (
        portfolio_paper_runs.c.id == paper_run_id
        if paper_run_id is not None
        else portfolio_paper_runs.c.run_key == run_key
    )
    result = await connection.execute(select(portfolio_paper_runs).where(condition))
    run = result.mappings().first()
    if run is None:
        return None
    snapshot_result = await connection.execute(
        select(portfolio_snapshots)
        .where(portfolio_snapshots.c.paper_run_id == run["id"])
        .order_by(portfolio_snapshots.c.ts.desc(), portfolio_snapshots.c.id.desc())
        .limit(1)
    )
    latest_snapshot = snapshot_result.mappings().first()
    return {
        "paper_run_id": int(run["id"]),
        "run_key": run["run_key"],
        "status": run["status"],
        "state_version": int(run["state_version"]),
        "last_decision_ts": run["last_decision_ts"],
        "state": run["state_json"],
        "latest_snapshot": dict(latest_snapshot) if latest_snapshot is not None else None,
    }


async def get_model_summary(
    connection: AsyncConnection,
    *,
    model_spec_id: int,
    limit: int = 20,
) -> dict[str, Any] | None:
    if limit <= 0:
        raise ValueError("limit must be positive")
    spec = await _model_spec_with_status(connection, model_spec_id, required=False)
    if spec is None:
        return None
    research_counts_result = await connection.execute(
        select(
            func.count(portfolio_research_runs.c.id).label("run_count"),
            func.count(portfolio_research_runs.c.id)
            .filter(portfolio_research_runs.c.status == "passed")
            .label("passed_count"),
        ).where(portfolio_research_runs.c.model_spec_id == model_spec_id)
    )
    research_counts = research_counts_result.mappings().one()
    research_result = await connection.execute(
        select(portfolio_research_runs)
        .where(portfolio_research_runs.c.model_spec_id == model_spec_id)
        .order_by(portfolio_research_runs.c.created_ts.desc(), portfolio_research_runs.c.id.desc())
        .limit(limit)
    )
    research_rows = [dict(row) for row in research_result.mappings()]
    paper_count_result = await connection.execute(
        select(func.count(portfolio_paper_runs.c.id)).where(
            portfolio_paper_runs.c.model_spec_id == model_spec_id
        )
    )
    paper_result = await connection.execute(
        select(portfolio_paper_runs)
        .where(portfolio_paper_runs.c.model_spec_id == model_spec_id)
        .order_by(portfolio_paper_runs.c.created_ts.desc(), portfolio_paper_runs.c.id.desc())
        .limit(limit)
    )
    paper_rows = [dict(row) for row in paper_result.mappings()]
    return {
        "model_spec": spec,
        "research_run_count": int(research_counts["run_count"]),
        "passed_research_run_count": int(research_counts["passed_count"]),
        "research_runs": research_rows,
        "latest_research_run": research_rows[0] if research_rows else None,
        "paper_run_count": int(paper_count_result.scalar_one()),
        "paper_runs": paper_rows,
        "latest_paper_run": paper_rows[0] if paper_rows else None,
    }


async def get_active_shadow_run(
    connection: AsyncConnection,
    *,
    model_spec_id: int,
) -> dict[str, Any] | None:
    """Return the model's sole active shadow run, rejecting corrupt legacy duplicates."""

    row = await _active_shadow_run_for_model(
        connection,
        model_spec_id,
        for_update=False,
    )
    return dict(row) if row is not None else None


async def get_model_spec_by_identity(
    connection: AsyncConnection,
    *,
    model_key: str,
    version: str,
) -> dict[str, Any] | None:
    """Resolve a frozen model identity with its current append-only lifecycle status."""

    row = await _model_spec_by_identity(
        connection,
        model_key=_required_text(model_key, "model_key"),
        version=_required_text(version, "version"),
    )
    if row is None:
        return None
    return await _model_spec_with_status(connection, int(row["id"]))


async def get_shadow_run_status(
    connection: AsyncConnection,
    *,
    paper_run_id: int,
) -> dict[str, Any] | None:
    state = await load_shadow_run_state(connection, paper_run_id=paper_run_id)
    if state is None:
        return None
    counts_result = await connection.execute(
        select(
            select(func.count(portfolio_decisions.c.id))
            .where(portfolio_decisions.c.paper_run_id == paper_run_id)
            .scalar_subquery()
            .label("decision_count"),
            select(func.count(portfolio_decisions.c.id))
            .where(
                portfolio_decisions.c.paper_run_id == paper_run_id,
                portfolio_decisions.c.status == "target",
            )
            .scalar_subquery()
            .label("target_decision_count"),
            select(func.count(portfolio_fills.c.id))
            .where(portfolio_fills.c.paper_run_id == paper_run_id)
            .scalar_subquery()
            .label("fill_count"),
            select(func.count(portfolio_financing_events.c.id))
            .where(portfolio_financing_events.c.paper_run_id == paper_run_id)
            .scalar_subquery()
            .label("financing_event_count"),
        )
    )
    return {**state, **dict(counts_result.mappings().one())}


async def record_forecast(
    engine: AsyncEngine,
    *,
    model_spec_id: int,
    model_name: str,
    target_key: str,
    asof_ts: datetime,
    horizon: str,
    input_hash: str,
    prediction: Decimal,
    metadata: Mapping[str, Any] | None = None,
    created_ts: datetime | None = None,
) -> dict[str, Any]:
    """Persist a pre-outcome forecast; identity replays must be exact."""

    values = {
        "model_spec_id": model_spec_id,
        "model_name": _required_text(model_name, "model_name"),
        "target_key": _required_text(target_key, "target_key"),
        "asof_ts": _utc_datetime(asof_ts),
        "horizon": _required_text(horizon, "horizon"),
        "input_hash": _required_hash(input_hash, "input_hash"),
        "prediction": _fixed_decimal(prediction, _TEN_PLACES, "prediction"),
        "metadata_json": _json_value(metadata or {}),
        "created_ts": _utc_datetime(created_ts or _now()),
    }
    async with transaction(engine) as connection:
        result = await connection.execute(
            pg_insert(portfolio_forecasts)
            .values(**values)
            .on_conflict_do_nothing(constraint="portfolio_forecasts_identity_key")
            .returning(portfolio_forecasts)
        )
        inserted = result.mappings().first()
        if inserted is not None:
            return dict(inserted)
        existing_result = await connection.execute(
            select(portfolio_forecasts).where(
                portfolio_forecasts.c.model_spec_id == model_spec_id,
                portfolio_forecasts.c.model_name == values["model_name"],
                portfolio_forecasts.c.target_key == values["target_key"],
                portfolio_forecasts.c.asof_ts == values["asof_ts"],
                portfolio_forecasts.c.horizon == values["horizon"],
            )
        )
        existing = existing_result.mappings().one()
        _require_matching_fields(
            "forecast",
            existing,
            values,
            (
                "model_spec_id",
                "model_name",
                "target_key",
                "asof_ts",
                "horizon",
                "input_hash",
                "prediction",
                "metadata_json",
            ),
        )
        return dict(existing)


async def record_forecast_outcome(
    engine: AsyncEngine,
    *,
    forecast_id: int,
    realized: Decimal,
    recorded_ts: datetime | None = None,
) -> dict[str, Any]:
    """Attach exactly one immutable realized outcome to a forecast."""

    value = _fixed_decimal(realized, _TEN_PLACES, "realized")
    async with transaction(engine) as connection:
        result = await connection.execute(
            pg_insert(portfolio_forecast_outcomes)
            .values(
                forecast_id=forecast_id,
                realized=value,
                recorded_ts=_utc_datetime(recorded_ts or _now()),
            )
            .on_conflict_do_nothing(constraint="portfolio_forecast_outcomes_forecast_id_key")
            .returning(portfolio_forecast_outcomes)
        )
        inserted = result.mappings().first()
        if inserted is not None:
            return dict(inserted)
        existing_result = await connection.execute(
            select(portfolio_forecast_outcomes).where(
                portfolio_forecast_outcomes.c.forecast_id == forecast_id
            )
        )
        existing = existing_result.mappings().one()
        if existing["realized"] != value:
            raise ImmutableRecordConflict(
                f"forecast {forecast_id} already has a different realized outcome"
            )
        return dict(existing)


async def record_rate_observation(
    engine: AsyncEngine,
    *,
    currency: str,
    observation_ts: datetime,
    published_ts: datetime,
    tenor: str,
    rate: Decimal,
    source: str,
    revision_key: str,
    ingested_ts: datetime | None = None,
) -> dict[str, Any]:
    """Record an immutable point-in-time rate vintage."""

    observation = _utc_datetime(observation_ts)
    publication = _utc_datetime(published_ts)
    if publication < observation:
        raise ValueError("published_ts cannot precede observation_ts")
    values = {
        "currency": _required_text(currency, "currency").upper(),
        "observation_ts": observation,
        "published_ts": publication,
        "tenor": _required_text(tenor, "tenor"),
        "rate": _fixed_decimal(rate, _TEN_PLACES, "rate"),
        "source": _required_text(source, "source"),
        "revision_key": _required_text(revision_key, "revision_key"),
        "ingested_ts": _utc_datetime(ingested_ts or _now()),
    }
    async with transaction(engine) as connection:
        result = await connection.execute(
            pg_insert(portfolio_rate_observations)
            .values(**values)
            .on_conflict_do_nothing(constraint="portfolio_rate_observations_point_in_time_key")
            .returning(portfolio_rate_observations)
        )
        inserted = result.mappings().first()
        if inserted is not None:
            return dict(inserted)
        existing_result = await connection.execute(
            select(portfolio_rate_observations).where(
                portfolio_rate_observations.c.source == values["source"],
                portfolio_rate_observations.c.currency == values["currency"],
                portfolio_rate_observations.c.observation_ts == observation,
                portfolio_rate_observations.c.published_ts == publication,
                portfolio_rate_observations.c.tenor == values["tenor"],
                portfolio_rate_observations.c.revision_key == values["revision_key"],
            )
        )
        existing = existing_result.mappings().one()
        if existing["rate"] != values["rate"]:
            raise ImmutableRecordConflict("rate vintage identity already has a different value")
        return dict(existing)


async def list_rates_available_as_of(
    connection: AsyncConnection,
    *,
    asof_ts: datetime,
    currencies: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Return the latest vintage per currency/tenor/source known at ``asof_ts``."""

    asof = _utc_datetime(asof_ts)
    statement = select(portfolio_rate_observations).where(
        portfolio_rate_observations.c.published_ts <= asof,
        portfolio_rate_observations.c.observation_ts <= asof,
    )
    if currencies:
        statement = statement.where(
            portfolio_rate_observations.c.currency.in_(
                tuple(_required_text(item, "currency").upper() for item in currencies)
            )
        )
    statement = statement.distinct(
        portfolio_rate_observations.c.currency,
        portfolio_rate_observations.c.tenor,
        portfolio_rate_observations.c.source,
    ).order_by(
        portfolio_rate_observations.c.currency,
        portfolio_rate_observations.c.tenor,
        portfolio_rate_observations.c.source,
        portfolio_rate_observations.c.observation_ts.desc(),
        portfolio_rate_observations.c.published_ts.desc(),
        portfolio_rate_observations.c.ingested_ts.desc(),
        portfolio_rate_observations.c.id.desc(),
    )
    result = await connection.execute(statement)
    return [dict(row) for row in result.mappings()]


async def record_financing_observation(
    engine: AsyncEngine,
    *,
    instrument: str,
    observation_ts: datetime,
    published_ts: datetime,
    long_rate: Decimal,
    short_rate: Decimal,
    financing_days: Mapping[str, int],
    source: str,
    revision_key: str,
    ingested_ts: datetime | None = None,
) -> dict[str, Any]:
    """Append one immutable, point-in-time broker instrument financing vintage."""

    observation = _utc_datetime(observation_ts)
    publication = _utc_datetime(published_ts)
    if publication < observation:
        raise ValueError("published_ts cannot precede observation_ts")
    schedule = _financing_days(financing_days)
    values = {
        "instrument": _required_text(instrument, "instrument").upper(),
        "observation_ts": observation,
        "published_ts": publication,
        "long_rate": _fixed_decimal(long_rate, _TEN_PLACES, "long_rate"),
        "short_rate": _fixed_decimal(short_rate, _TEN_PLACES, "short_rate"),
        "financing_days_json": schedule,
        "source": _required_text(source, "source"),
        "revision_key": _required_text(revision_key, "revision_key"),
        "ingested_ts": _utc_datetime(ingested_ts or _now()),
    }
    async with transaction(engine) as connection:
        result = await connection.execute(
            pg_insert(portfolio_financing_observations)
            .values(**values)
            .on_conflict_do_nothing(constraint="portfolio_financing_observations_point_in_time_key")
            .returning(portfolio_financing_observations)
        )
        inserted = result.mappings().first()
        if inserted is not None:
            return dict(inserted)
        existing_result = await connection.execute(
            select(portfolio_financing_observations).where(
                portfolio_financing_observations.c.source == values["source"],
                portfolio_financing_observations.c.instrument == values["instrument"],
                portfolio_financing_observations.c.observation_ts == observation,
                portfolio_financing_observations.c.published_ts == publication,
                portfolio_financing_observations.c.revision_key == values["revision_key"],
            )
        )
        existing = existing_result.mappings().one()
        _require_matching_fields(
            "financing vintage",
            existing,
            values,
            ("long_rate", "short_rate", "financing_days_json"),
        )
        return dict(existing)


async def list_financing_available_as_of(
    connection: AsyncConnection,
    *,
    asof_ts: datetime,
    instruments: Sequence[str],
    source: str,
) -> list[dict[str, Any]]:
    """Return the latest broker financing vintage per requested instrument."""

    normalized = tuple(
        dict.fromkeys(_required_text(item, "instrument").upper() for item in instruments)
    )
    if not normalized:
        return []
    asof = _utc_datetime(asof_ts)
    statement = (
        select(portfolio_financing_observations)
        .where(
            portfolio_financing_observations.c.instrument.in_(normalized),
            portfolio_financing_observations.c.source == _required_text(source, "source"),
            portfolio_financing_observations.c.published_ts <= asof,
            portfolio_financing_observations.c.observation_ts <= asof,
        )
        .distinct(portfolio_financing_observations.c.instrument)
        .order_by(
            portfolio_financing_observations.c.instrument,
            portfolio_financing_observations.c.observation_ts.desc(),
            portfolio_financing_observations.c.published_ts.desc(),
            portfolio_financing_observations.c.ingested_ts.desc(),
            portfolio_financing_observations.c.id.desc(),
        )
    )
    result = await connection.execute(statement)
    return [dict(row) for row in result.mappings()]


async def get_rate_coverage(
    connection: AsyncConnection,
    *,
    currencies: Sequence[str],
    source: str | None = None,
) -> list[dict[str, Any]]:
    """Summarize immutable rate-vintage coverage, including requested gaps."""

    normalized_currencies = tuple(
        dict.fromkeys(_required_text(item, "currency").upper() for item in currencies)
    )
    if not normalized_currencies:
        return []
    statement = (
        select(
            portfolio_rate_observations.c.currency,
            func.count(portfolio_rate_observations.c.id).label("observation_count"),
            func.min(portfolio_rate_observations.c.observation_ts).label("min_observation_ts"),
            func.min(portfolio_rate_observations.c.published_ts).label("min_published_ts"),
            func.max(portfolio_rate_observations.c.published_ts).label("max_published_ts"),
        )
        .where(portfolio_rate_observations.c.currency.in_(normalized_currencies))
        .group_by(portfolio_rate_observations.c.currency)
    )
    if source is not None:
        statement = statement.where(
            portfolio_rate_observations.c.source == _required_text(source, "source")
        )
    result = await connection.execute(statement)
    found = {str(row["currency"]): dict(row) for row in result.mappings()}
    return [
        found.get(
            currency,
            {
                "currency": currency,
                "observation_count": 0,
                "min_observation_ts": None,
                "min_published_ts": None,
                "max_published_ts": None,
            },
        )
        for currency in normalized_currencies
    ]


async def get_financing_coverage(
    connection: AsyncConnection,
    *,
    instruments: Sequence[str],
    source: str,
) -> list[dict[str, Any]]:
    """Summarize broker financing-vintage coverage for one immutable source."""

    normalized = tuple(
        dict.fromkeys(_required_text(item, "instrument").upper() for item in instruments)
    )
    if not normalized:
        return []
    result = await connection.execute(
        select(
            portfolio_financing_observations.c.instrument,
            func.count(portfolio_financing_observations.c.id).label("observation_count"),
            func.min(portfolio_financing_observations.c.observation_ts).label("min_observation_ts"),
            func.min(portfolio_financing_observations.c.published_ts).label("min_published_ts"),
            func.max(portfolio_financing_observations.c.published_ts).label("max_published_ts"),
        )
        .where(
            portfolio_financing_observations.c.instrument.in_(normalized),
            portfolio_financing_observations.c.source == _required_text(source, "source"),
        )
        .group_by(portfolio_financing_observations.c.instrument)
    )
    found = {str(row["instrument"]): dict(row) for row in result.mappings()}
    return [
        found.get(
            instrument,
            {
                "instrument": instrument,
                "observation_count": 0,
                "min_observation_ts": None,
                "min_published_ts": None,
                "max_published_ts": None,
            },
        )
        for instrument in normalized
    ]


def canonical_hash(value: Any) -> str:
    """Return a stable SHA-256 digest for JSON-like audit content."""

    canonical = json.dumps(
        _canonical_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _model_spec_by_identity(
    connection: AsyncConnection,
    *,
    model_key: str,
    version: str,
) -> Mapping[str, Any] | None:
    result = await connection.execute(
        select(portfolio_model_specs).where(
            portfolio_model_specs.c.model_key == model_key,
            portfolio_model_specs.c.version == version,
        )
    )
    return result.mappings().first()


async def _model_spec_with_status(
    connection: AsyncConnection,
    model_spec_id: int,
    *,
    required: bool = True,
) -> dict[str, Any] | None:
    result = await connection.execute(
        select(portfolio_model_specs).where(portfolio_model_specs.c.id == model_spec_id)
    )
    row = result.mappings().first()
    if row is None:
        if required:
            raise ValueError(f"model specification {model_spec_id} was not found")
        return None
    data = dict(row)
    data["lifecycle_status"] = await _current_lifecycle_status(connection, model_spec_id)
    return data


async def _lock_model_spec(
    connection: AsyncConnection,
    model_spec_id: int,
) -> Mapping[str, Any]:
    result = await connection.execute(
        select(portfolio_model_specs)
        .where(portfolio_model_specs.c.id == model_spec_id)
        .with_for_update()
    )
    row = result.mappings().first()
    if row is None:
        raise ValueError(f"model specification {model_spec_id} was not found")
    return row


async def _current_lifecycle_event(
    connection: AsyncConnection,
    model_spec_id: int,
) -> Mapping[str, Any] | None:
    result = await connection.execute(
        select(portfolio_lifecycle_events)
        .where(portfolio_lifecycle_events.c.model_spec_id == model_spec_id)
        .order_by(portfolio_lifecycle_events.c.id.desc())
        .limit(1)
    )
    return result.mappings().first()


async def _current_lifecycle_status(
    connection: AsyncConnection,
    model_spec_id: int,
) -> str | None:
    current = await _current_lifecycle_event(connection, model_spec_id)
    return str(current["to_status"]) if current is not None else None


async def _has_passed_research_run(
    connection: AsyncConnection,
    model_spec_id: int,
) -> bool:
    result = await connection.execute(
        select(portfolio_research_runs.c.id)
        .where(
            portfolio_research_runs.c.model_spec_id == model_spec_id,
            portfolio_research_runs.c.status == "passed",
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def _enforce_practice_gate(
    connection: AsyncConnection,
    *,
    model_spec_id: int,
    evidence: Mapping[str, Any],
) -> None:
    failures: list[str] = []

    if evidence.get("human_approved") is not True:
        failures.append("human_approved must be explicitly true")
    on_time_ratio = _evidence_decimal(evidence.get("on_time_ratio"))
    if on_time_ratio is None or on_time_ratio < Decimal("0.95"):
        failures.append("on_time_ratio must be at least 0.95")
    for key in (
        "duplicate_count",
        "unreconciled_restart_count",
        "risk_limit_breach_count",
    ):
        if not _evidence_is_zero_count(evidence.get(key)):
            failures.append(f"{key} must be explicitly zero")
    if evidence.get("exposure_cost_checks_passed") is not True:
        failures.append("exposure_cost_checks_passed must be explicitly true")

    paper_run = await _active_shadow_run_for_model(
        connection,
        model_spec_id,
        for_update=True,
    )
    if paper_run is None:
        failures.append("an active shadow run is required")
    else:
        last_decision_ts = paper_run["last_decision_ts"]
        if last_decision_ts is None:
            failures.append("the active shadow run has no forward decisions")
        else:
            elapsed_days = (
                _utc_datetime(last_decision_ts).date()
                - _utc_datetime(paper_run["started_ts"]).date()
            ).days
            if elapsed_days < 60:
                failures.append(f"forward duration is {elapsed_days} calendar days; require 60")

        decision_count_result = await connection.execute(
            select(func.count(portfolio_decisions.c.id)).where(
                portfolio_decisions.c.paper_run_id == paper_run["id"],
                portfolio_decisions.c.status == "target",
            )
        )
        eligible_decision_count = int(decision_count_result.scalar_one())
        if eligible_decision_count < 40:
            failures.append(
                f"eligible target decision count is {eligible_decision_count}; require 40"
            )

        snapshot_result = await connection.execute(
            select(portfolio_snapshots.c.nav)
            .where(portfolio_snapshots.c.paper_run_id == paper_run["id"])
            .order_by(portfolio_snapshots.c.ts.desc(), portfolio_snapshots.c.id.desc())
            .limit(1)
        )
        latest_nav = snapshot_result.scalar_one_or_none()
        if latest_nav is None:
            failures.append("the active shadow run has no NAV snapshot")
        elif latest_nav <= paper_run["initial_nav"]:
            failures.append(
                f"latest NAV {latest_nav} must exceed initial NAV {paper_run['initial_nav']}"
            )

    if failures:
        raise IllegalLifecycleTransition("shadow -> practice gate failed: " + "; ".join(failures))


async def _research_run_by_key(
    connection: AsyncConnection,
    run_key: str,
) -> Mapping[str, Any] | None:
    result = await connection.execute(
        select(portfolio_research_runs).where(portfolio_research_runs.c.run_key == run_key)
    )
    return result.mappings().first()


async def _research_run_by_id(
    connection: AsyncConnection,
    research_run_id: int,
) -> Mapping[str, Any] | None:
    result = await connection.execute(
        select(portfolio_research_runs).where(portfolio_research_runs.c.id == research_run_id)
    )
    return result.mappings().first()


def _shadow_run_values(
    *,
    run_key: str,
    model_spec_id: int,
    research_run_id: int,
    initial_nav: Decimal,
    state: Mapping[str, Any],
    started_ts: datetime | None,
) -> tuple[dict[str, Any], datetime | None]:
    nav = _fixed_decimal(initial_nav, _EIGHT_PLACES, "initial_nav")
    if nav <= 0:
        raise ValueError("initial_nav must be positive")
    explicit_started_ts = _utc_datetime(started_ts) if started_ts is not None else None
    return (
        {
            "run_key": _required_text(run_key, "run_key"),
            "model_spec_id": model_spec_id,
            "research_run_id": research_run_id,
            "started_ts": explicit_started_ts or _now(),
            "status": "shadow",
            "initial_nav": nav,
            "state_version": 0,
            "last_decision_ts": None,
            "state_json": _json_value(state),
        },
        explicit_started_ts,
    )


async def _validate_shadow_research_run(
    connection: AsyncConnection,
    *,
    model_spec_id: int,
    research_run_id: int,
) -> None:
    research = await _research_run_by_id(connection, research_run_id)
    if research is None or int(research["model_spec_id"]) != model_spec_id:
        raise ValueError("shadow research_run_id must belong to the same model specification")
    if research["status"] != "passed":
        raise ValueError("shadow research_run_id must reference a passed research run")


async def _create_shadow_run_row(
    connection: AsyncConnection,
    *,
    values: Mapping[str, Any],
    explicit_started_ts: datetime | None,
) -> dict[str, Any]:
    existing = await _paper_run_by_key(connection, str(values["run_key"]))
    if existing is not None:
        fields = [
            "run_key",
            "model_spec_id",
            "research_run_id",
            "initial_nav",
            "state_json",
        ]
        if explicit_started_ts is not None:
            fields.append("started_ts")
        _require_matching_fields("shadow run", existing, values, tuple(fields))
        return dict(existing)

    model_spec_id = int(values["model_spec_id"])
    active_run = await _active_shadow_run_for_model(
        connection,
        model_spec_id,
        for_update=True,
    )
    if active_run is not None:
        raise ValueError(
            f"model specification {model_spec_id} already has active shadow run "
            f"{active_run['run_key']!r}"
        )
    clock_drift = abs(_utc_datetime(values["started_ts"]) - _now())
    if clock_drift > _SHADOW_CLOCK_TOLERANCE:
        raise ValueError(
            "a new shadow run must start at the current server clock; "
            "forward evidence cannot be backfilled"
        )

    result = await connection.execute(
        pg_insert(portfolio_paper_runs)
        .values(**values)
        .on_conflict_do_nothing(index_elements=[portfolio_paper_runs.c.run_key])
        .returning(portfolio_paper_runs)
    )
    inserted = result.mappings().first()
    if inserted is not None:
        return dict(inserted)

    # A concurrent run-key collision can involve another model specification;
    # compare the frozen identity instead of silently accepting it.
    existing = await _paper_run_by_key(connection, str(values["run_key"]))
    if existing is None:  # pragma: no cover - unique conflict guarantees a row.
        raise RuntimeError("shadow run conflict did not return an existing row")
    fields = (
        "run_key",
        "model_spec_id",
        "research_run_id",
        "initial_nav",
        "state_json",
    )
    _require_matching_fields("shadow run", existing, values, fields)
    return dict(existing)


async def _paper_run_by_key(
    connection: AsyncConnection,
    run_key: str,
) -> Mapping[str, Any] | None:
    result = await connection.execute(
        select(portfolio_paper_runs).where(portfolio_paper_runs.c.run_key == run_key)
    )
    return result.mappings().first()


async def _active_shadow_run_for_model(
    connection: AsyncConnection,
    model_spec_id: int,
    *,
    for_update: bool = False,
) -> Mapping[str, Any] | None:
    statement = (
        select(portfolio_paper_runs)
        .where(
            portfolio_paper_runs.c.model_spec_id == model_spec_id,
            portfolio_paper_runs.c.status == "shadow",
        )
        .order_by(portfolio_paper_runs.c.id)
        .limit(2)
    )
    if for_update:
        statement = statement.with_for_update()
    result = await connection.execute(statement)
    rows = result.mappings().all()
    if len(rows) > 1:
        raise RuntimeError(
            f"portfolio invariant violated: model specification {model_spec_id} "
            "has multiple active shadow runs"
        )
    return rows[0] if rows else None


async def _lock_paper_run(
    connection: AsyncConnection,
    paper_run_id: int,
) -> Mapping[str, Any]:
    result = await connection.execute(
        select(portfolio_paper_runs)
        .where(portfolio_paper_runs.c.id == paper_run_id)
        .with_for_update()
    )
    row = result.mappings().first()
    if row is None:
        raise ValueError(f"paper run {paper_run_id} was not found")
    return row


async def _decision_by_key(
    connection: AsyncConnection,
    paper_run_id: int,
    decision_key: str,
) -> Mapping[str, Any] | None:
    result = await connection.execute(
        select(portfolio_decisions).where(
            portfolio_decisions.c.paper_run_id == paper_run_id,
            portfolio_decisions.c.decision_key == decision_key,
        )
    )
    return result.mappings().first()


async def _reject_child_identity_conflicts(
    connection: AsyncConnection,
    *,
    paper_run_id: int,
    fills: Sequence[Mapping[str, Any]],
    financing: Sequence[Mapping[str, Any]],
    snapshot_ts: datetime,
) -> None:
    if fills:
        result = await connection.execute(
            select(portfolio_fills.c.fill_key).where(
                portfolio_fills.c.paper_run_id == paper_run_id,
                portfolio_fills.c.fill_key.in_(tuple(item["fill_key"] for item in fills)),
            )
        )
        conflict = result.scalars().first()
        if conflict is not None:
            raise ImmutableRecordConflict(f"fill key {conflict!r} is already recorded")
    if financing:
        result = await connection.execute(
            select(portfolio_financing_events.c.event_key).where(
                portfolio_financing_events.c.paper_run_id == paper_run_id,
                portfolio_financing_events.c.event_key.in_(
                    tuple(item["event_key"] for item in financing)
                ),
            )
        )
        conflict = result.scalars().first()
        if conflict is not None:
            raise ImmutableRecordConflict(f"financing key {conflict!r} is already recorded")
    result = await connection.execute(
        select(portfolio_snapshots.c.id).where(
            portfolio_snapshots.c.paper_run_id == paper_run_id,
            portfolio_snapshots.c.ts == snapshot_ts,
        )
    )
    if result.scalar_one_or_none() is not None:
        raise ImmutableRecordConflict(
            f"a snapshot at {snapshot_ts.isoformat()} is already recorded"
        )


def _prepare_fill(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "fill_key": _required_text(_field(item, "fill_key"), "fill_key"),
        "instrument": _required_text(_field(item, "instrument"), "instrument"),
        "side": _required_text(_field(item, "side"), "side"),
        "units": _fixed_decimal(_field(item, "units"), _EIGHT_PLACES, "units"),
        "price": _fixed_decimal(_field(item, "price"), _EIGHT_PLACES, "price"),
        "ts": _utc_datetime(_field(item, "ts")),
        "spread_cost": _fixed_decimal(
            item.get("spread_cost", Decimal("0")), _EIGHT_PLACES, "spread_cost"
        ),
        "slippage_cost": _fixed_decimal(
            item.get("slippage_cost", Decimal("0")), _EIGHT_PLACES, "slippage_cost"
        ),
        "commission": _fixed_decimal(
            item.get("commission", Decimal("0")), _EIGHT_PLACES, "commission"
        ),
        "realized_pnl": _fixed_decimal(
            item.get("realized_pnl", Decimal("0")), _EIGHT_PLACES, "realized_pnl"
        ),
        "quote_home_conversion": _fixed_decimal(
            _field(item, "quote_home_conversion"),
            _EIGHT_PLACES,
            "quote_home_conversion",
        ),
        "reason": _required_text(_field(item, "reason"), "reason"),
        "metadata_json": _json_value(item.get("metadata", {})),
    }


def _prepare_financing(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "event_key": _required_text(_field(item, "event_key"), "event_key"),
        "instrument": _required_text(_field(item, "instrument"), "instrument"),
        "ts": _utc_datetime(_field(item, "ts")),
        "amount": _fixed_decimal(_field(item, "amount"), _EIGHT_PLACES, "amount"),
        "quote_home_conversion": _fixed_decimal(
            _field(item, "quote_home_conversion"),
            _EIGHT_PLACES,
            "quote_home_conversion",
        ),
        "source_json": _json_value(_field(item, "source")),
    }


def _prepare_snapshot(item: Mapping[str, Any], state: Any) -> dict[str, Any]:
    return {
        "ts": _utc_datetime(_field(item, "ts")),
        "nav": _fixed_decimal(_field(item, "nav"), _EIGHT_PLACES, "nav"),
        "cash": _fixed_decimal(_field(item, "cash"), _EIGHT_PLACES, "cash"),
        "unrealized_pnl": _fixed_decimal(
            _field(item, "unrealized_pnl"), _EIGHT_PLACES, "unrealized_pnl"
        ),
        "gross_exposure": _fixed_decimal(
            _field(item, "gross_exposure"), _EIGHT_PLACES, "gross_exposure"
        ),
        "cumulative_cost": _fixed_decimal(
            _field(item, "cumulative_cost"), _EIGHT_PLACES, "cumulative_cost"
        ),
        "positions_json": _json_value(_field(item, "positions")),
        "state_json": state,
    }


def _require_matching_fields(
    record_name: str,
    existing: Mapping[str, Any],
    requested: Mapping[str, Any],
    fields: Sequence[str],
) -> None:
    conflicts = [
        field
        for field in fields
        if _canonical_value(existing[field]) != _canonical_value(requested[field])
    ]
    if conflicts:
        raise ImmutableRecordConflict(
            f"{record_name} identity already exists with different immutable "
            f"field(s): {', '.join(conflicts)}"
        )


def _require_unique_keys(
    rows: Sequence[Mapping[str, Any]],
    key: str,
    label: str,
) -> None:
    values = [row[key] for row in rows]
    if len(values) != len(set(values)):
        raise ValueError(f"{label} must have unique {key} values")


def _financing_days(value: Mapping[str, int]) -> dict[str, int]:
    allowed = {
        "MONDAY",
        "TUESDAY",
        "WEDNESDAY",
        "THURSDAY",
        "FRIDAY",
        "SATURDAY",
        "SUNDAY",
    }
    normalized: dict[str, int] = {}
    for raw_day, raw_count in value.items():
        day = _required_text(raw_day, "financing day").upper()
        if day not in allowed:
            raise ValueError(f"unsupported financing day {day!r}")
        if not isinstance(raw_count, int) or isinstance(raw_count, bool) or raw_count < 0:
            raise ValueError("financing daysCharged values must be non-negative integers")
        normalized[day] = raw_count
    if not normalized or not any(normalized.values()):
        raise ValueError("financing schedule must contain at least one charged day")
    return dict(sorted(normalized.items()))


def _fill_key(item: Mapping[str, Any]) -> str:
    return str(item["fill_key"])


def _financing_key(item: Mapping[str, Any]) -> str:
    return str(item["event_key"])


def _json_value(value: Any) -> Any:
    return json.loads(
        json.dumps(
            _canonical_value(value),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    )


def _canonical_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _canonical_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    if isinstance(value, datetime):
        return _utc_datetime(value).isoformat().replace("+00:00", "Z")
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Enum):
        return _canonical_value(value.value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"unsupported audit payload value: {type(value).__name__}")


def _field(item: Mapping[str, Any], name: str) -> Any:
    if name not in item:
        raise ValueError(f"missing required field {name!r}")
    return item[name]


def _required_text(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    text = value.strip()
    if not text:
        raise ValueError(f"{name} cannot be empty")
    return text


def _required_hash(value: Any, name: str) -> str:
    text = _required_text(value, name)
    if len(text) != 64:
        raise ValueError(f"{name} must be a 64-character SHA-256 digest")
    try:
        int(text, 16)
    except ValueError as exc:
        raise ValueError(f"{name} must be a hexadecimal SHA-256 digest") from exc
    return text


def _evidence_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def _evidence_is_zero_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == 0


def _fixed_decimal(value: Any, quantum: Decimal, name: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
        quantized = parsed.quantize(quantum)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} must be a finite decimal") from exc
    if not parsed.is_finite() or parsed != quantized:
        raise ValueError(
            f"{name} must be finite and have at most {abs(quantum.as_tuple().exponent)} decimals"
        )
    return quantized


def _utc_datetime(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("audit timestamps must be timezone-aware datetimes")
    return value.astimezone(UTC)


def _now() -> datetime:
    return datetime.now(UTC)
