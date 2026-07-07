from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Select, and_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from harbor_bot.persistence.schema import job_events, jobs

TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")


async def create_job(
    connection: AsyncConnection,
    *,
    job_id: str,
    kind: str,
    params: Mapping[str, Any],
    priority: int = 0,
    dedupe_key: str | None = None,
    created_by: str | None = None,
    progress: Mapping[str, Any] | None = None,
    resources: Mapping[str, Any] | None = None,
    related_type: str | None = None,
    related_id: str | None = None,
) -> dict[str, Any]:
    now = _now()
    await connection.execute(
        jobs.insert().values(
            id=job_id,
            kind=kind,
            status="queued",
            priority=priority,
            dedupe_key=dedupe_key,
            params_json=dict(params),
            progress_json=dict(progress or {}),
            resource_json=dict(resources or {}),
            created_by=created_by,
            related_type=related_type,
            related_id=related_id,
            created_at=now,
            updated_at=now,
        )
    )
    await append_job_event(
        connection,
        job_id=job_id,
        level="info",
        event_type="job.queued",
        message="job queued",
        data={"kind": kind},
    )
    row = await get_job(connection, job_id=job_id)
    if row is None:  # pragma: no cover - insert succeeded, so this is defensive only.
        msg = f"job {job_id} was not found after insert"
        raise RuntimeError(msg)
    return row


async def get_job(connection: AsyncConnection, *, job_id: str) -> dict[str, Any] | None:
    result = await connection.execute(select(jobs).where(jobs.c.id == job_id))
    row = result.mappings().first()
    return dict(row) if row is not None else None


async def find_active_dedupe_job(
    connection: AsyncConnection,
    *,
    dedupe_key: str,
) -> dict[str, Any] | None:
    result = await connection.execute(
        select(jobs)
        .where(
            jobs.c.dedupe_key == dedupe_key,
            ~jobs.c.status.in_(TERMINAL_STATUSES),
        )
        .order_by(jobs.c.created_at.desc())
        .limit(1)
    )
    row = result.mappings().first()
    return dict(row) if row is not None else None


async def list_jobs(
    connection: AsyncConnection,
    *,
    limit: int = 50,
    status: str | None = None,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    statement: Select[Any] = select(jobs)
    filters = []
    if status:
        filters.append(jobs.c.status == status)
    if kind:
        filters.append(jobs.c.kind == kind)
    if filters:
        statement = statement.where(and_(*filters))
    statement = statement.order_by(jobs.c.created_at.desc()).limit(limit)
    result = await connection.execute(statement)
    return [dict(row) for row in result.mappings()]


async def list_job_events(
    connection: AsyncConnection,
    *,
    job_id: str,
    limit: int = 200,
) -> list[dict[str, Any]]:
    result = await connection.execute(
        select(job_events)
        .where(job_events.c.job_id == job_id)
        .order_by(job_events.c.ts.asc(), job_events.c.id.asc())
        .limit(limit)
    )
    return [dict(row) for row in result.mappings()]


async def claim_next_job(
    connection: AsyncConnection,
    *,
    worker_id: str,
    kinds: tuple[str, ...] | None = None,
) -> dict[str, Any] | None:
    now = _now()
    filters = [jobs.c.status == "queued"]
    if kinds:
        filters.append(jobs.c.kind.in_(kinds))
    subquery = (
        select(jobs.c.id)
        .where(and_(*filters))
        .order_by(jobs.c.priority.desc(), jobs.c.created_at.asc())
        .with_for_update(skip_locked=True)
        .limit(1)
        .scalar_subquery()
    )
    result = await connection.execute(
        update(jobs)
        .where(jobs.c.id == subquery)
        .values(
            status="running",
            worker_id=worker_id,
            started_at=now,
            updated_at=now,
        )
        .returning(jobs)
    )
    row = result.mappings().first()
    if row is None:
        return None
    claimed = dict(row)
    await append_job_event(
        connection,
        job_id=str(claimed["id"]),
        level="info",
        event_type="job.started",
        message="job started",
        data={"worker_id": worker_id},
    )
    return claimed


async def start_job(
    connection: AsyncConnection,
    *,
    job_id: str,
    worker_id: str,
) -> dict[str, Any] | None:
    now = _now()
    result = await connection.execute(
        update(jobs)
        .where(jobs.c.id == job_id, jobs.c.status == "queued")
        .values(
            status="running",
            worker_id=worker_id,
            started_at=now,
            updated_at=now,
        )
        .returning(jobs)
    )
    row = result.mappings().first()
    if row is None:
        return await get_job(connection, job_id=job_id)
    await append_job_event(
        connection,
        job_id=job_id,
        level="info",
        event_type="job.started",
        message="job started",
        data={"worker_id": worker_id},
    )
    return dict(row)


async def update_job_progress(
    connection: AsyncConnection,
    *,
    job_id: str,
    progress: Mapping[str, Any] | None = None,
    resources: Mapping[str, Any] | None = None,
    related_type: str | None = None,
    related_id: str | None = None,
) -> dict[str, Any] | None:
    values: dict[str, Any] = {"updated_at": _now()}
    if progress is not None:
        values["progress_json"] = dict(progress)
    if resources is not None:
        values["resource_json"] = dict(resources)
    if related_type is not None:
        values["related_type"] = related_type
    if related_id is not None:
        values["related_id"] = related_id
    result = await connection.execute(
        update(jobs).where(jobs.c.id == job_id).values(**values).returning(jobs)
    )
    row = result.mappings().first()
    return dict(row) if row is not None else None


async def complete_job(
    connection: AsyncConnection,
    *,
    job_id: str,
    result: Mapping[str, Any] | list[Any] | None,
    resources: Mapping[str, Any],
    related_type: str | None = None,
    related_id: str | None = None,
) -> dict[str, Any] | None:
    now = _now()
    values: dict[str, Any] = {
        "status": "succeeded",
        "result_json": result,
        "resource_json": dict(resources),
        "finished_at": now,
        "updated_at": now,
    }
    if related_type is not None:
        values["related_type"] = related_type
    if related_id is not None:
        values["related_id"] = related_id
    result_rows = await connection.execute(
        update(jobs).where(jobs.c.id == job_id).values(**values).returning(jobs)
    )
    await append_job_event(
        connection,
        job_id=job_id,
        level="info",
        event_type="job.succeeded",
        message="job succeeded",
        data={},
    )
    row = result_rows.mappings().first()
    return dict(row) if row is not None else None


async def fail_job(
    connection: AsyncConnection,
    *,
    job_id: str,
    error: Mapping[str, Any],
    resources: Mapping[str, Any],
) -> dict[str, Any] | None:
    now = _now()
    result = await connection.execute(
        update(jobs)
        .where(jobs.c.id == job_id)
        .values(
            status="failed",
            error_json=dict(error),
            resource_json=dict(resources),
            finished_at=now,
            updated_at=now,
        )
        .returning(jobs)
    )
    await append_job_event(
        connection,
        job_id=job_id,
        level="error",
        event_type="job.failed",
        message=str(error.get("message") or "job failed"),
        data=dict(error),
    )
    row = result.mappings().first()
    return dict(row) if row is not None else None


async def cancel_job(connection: AsyncConnection, *, job_id: str) -> dict[str, Any] | None:
    now = _now()
    result = await connection.execute(
        update(jobs)
        .where(jobs.c.id == job_id, jobs.c.status.in_(("queued", "running")))
        .values(status="cancelled", finished_at=now, updated_at=now)
        .returning(jobs)
    )
    row = result.mappings().first()
    if row is None:
        return await get_job(connection, job_id=job_id)
    await append_job_event(
        connection,
        job_id=job_id,
        level="warning",
        event_type="job.cancelled",
        message="job cancelled",
        data={},
    )
    return dict(row)


async def append_job_event(
    connection: AsyncConnection,
    *,
    job_id: str,
    level: str,
    event_type: str,
    message: str,
    data: Mapping[str, Any],
) -> dict[str, Any]:
    result = await connection.execute(
        job_events.insert()
        .values(
            job_id=job_id,
            ts=_now(),
            level=level,
            event_type=event_type,
            message=message,
            data_json=dict(data),
        )
        .returning(job_events)
    )
    return dict(result.mappings().one())


def _now() -> datetime:
    return datetime.now(UTC)
