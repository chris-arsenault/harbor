import asyncio
import os
import resource
import time
import traceback
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncEngine

from harbor_bot.persistence import job_repository
from harbor_bot.persistence.database import transaction

JobHandler = Callable[["JobContext", Mapping[str, Any]], Awaitable[Any]]

TERMINAL_STATUSES = {"succeeded", "failed", "cancelled"}


@dataclass(frozen=True)
class JobContext:
    service: "JobService"
    job_id: str
    kind: str
    started_monotonic: float
    started_process_time: float

    async def progress(
        self,
        *,
        stage: str | None = None,
        current: int | None = None,
        total: int | None = None,
        detail: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = dict(extra or {})
        if stage is not None:
            payload["stage"] = stage
        if current is not None:
            payload["current"] = current
        if total is not None:
            payload["total"] = total
        if detail is not None:
            payload["detail"] = detail
        await self.service.update_progress(self.job_id, progress=payload)

    async def event(
        self,
        *,
        event_type: str,
        message: str,
        level: str = "info",
        data: Mapping[str, Any] | None = None,
    ) -> None:
        await self.service.append_event(
            self.job_id,
            level=level,
            event_type=event_type,
            message=message,
            data=dict(data or {}),
        )


class JobService:
    def __init__(
        self,
        *,
        engine: AsyncEngine | None = None,
        backend: str = "postgres",
        worker_count: int = 1,
        poll_interval_seconds: float = 0.5,
        run_inline: bool = False,
    ) -> None:
        self._engine = engine
        self._backend = backend
        self._worker_count = worker_count
        self._poll_interval_seconds = poll_interval_seconds
        self._run_inline = run_inline or backend == "memory"
        self._handlers: dict[str, JobHandler] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._stopping = asyncio.Event()
        self._memory_jobs: dict[str, dict[str, Any]] = {}
        self._memory_events: dict[str, list[dict[str, Any]]] = {}

    @property
    def persistent(self) -> bool:
        return self._backend == "postgres" and self._engine is not None

    def register(self, kind: str, handler: JobHandler) -> None:
        self._handlers[kind] = handler

    async def start(self) -> None:
        if self._run_inline or not self.persistent or self._tasks:
            return
        self._stopping.clear()
        for index in range(self._worker_count):
            self._tasks.append(
                asyncio.create_task(self._worker_loop(worker_id=f"job-worker-{index}"))
            )

    async def stop(self) -> None:
        self._stopping.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()

    async def submit(
        self,
        *,
        kind: str,
        params: Mapping[str, Any] | None = None,
        priority: int = 0,
        dedupe_key: str | None = None,
        created_by: str | None = None,
        run_inline: bool | None = None,
    ) -> dict[str, Any]:
        if kind not in self._handlers:
            msg = f"unknown job kind: {kind}"
            raise ValueError(msg)
        params_json = _jsonable(dict(params or {}))
        job_id = uuid4().hex
        initial_resources = _resource_snapshot(
            started_monotonic=time.monotonic(),
            started_cpu=time.process_time(),
        )
        if self.persistent:
            async with transaction(self._engine) as connection:
                if dedupe_key is not None:
                    existing = await job_repository.find_active_dedupe_job(
                        connection,
                        dedupe_key=dedupe_key,
                    )
                    if existing is not None:
                        return public_job(existing)
                job = await job_repository.create_job(
                    connection,
                    job_id=job_id,
                    kind=kind,
                    params=params_json,
                    priority=priority,
                    dedupe_key=dedupe_key,
                    created_by=created_by,
                    resources=initial_resources,
                )
        else:
            job = self._memory_create_job(
                job_id=job_id,
                kind=kind,
                params=params_json,
                priority=priority,
                dedupe_key=dedupe_key,
                created_by=created_by,
                resources=initial_resources,
            )
        if self._run_inline if run_inline is None else run_inline:
            await self.run_job(job_id)
            completed = await self.get_job(job_id)
            if completed is not None:
                return completed
        return public_job(job)

    async def get_job(self, job_id: str) -> dict[str, Any] | None:
        if self.persistent:
            async with self._engine.connect() as connection:
                row = await job_repository.get_job(connection, job_id=job_id)
            return public_job(row) if row is not None else None
        row = self._memory_jobs.get(job_id)
        return public_job(row) if row is not None else None

    async def list_jobs(
        self,
        *,
        limit: int = 50,
        status: str | None = None,
        kind: str | None = None,
    ) -> dict[str, Any]:
        if self.persistent:
            async with self._engine.connect() as connection:
                rows = await job_repository.list_jobs(
                    connection,
                    limit=limit,
                    status=status,
                    kind=kind,
                )
        else:
            rows = [
                job
                for job in self._memory_jobs.values()
                if (status is None or job["status"] == status)
                and (kind is None or job["kind"] == kind)
            ]
            rows.sort(key=lambda job: str(job["created_at"]), reverse=True)
            rows = rows[:limit]
        public = [public_job(row) for row in rows]
        return {
            "jobs": public,
            "summary": _job_summary(public),
        }

    async def list_events(self, job_id: str, *, limit: int = 200) -> dict[str, Any]:
        if self.persistent:
            async with self._engine.connect() as connection:
                events = await job_repository.list_job_events(
                    connection,
                    job_id=job_id,
                    limit=limit,
                )
        else:
            events = self._memory_events.get(job_id, [])[:limit]
        return {"events": [_public_event(event) for event in events]}

    async def cancel(self, job_id: str) -> dict[str, Any] | None:
        if self.persistent:
            async with transaction(self._engine) as connection:
                row = await job_repository.cancel_job(connection, job_id=job_id)
            return public_job(row) if row is not None else None
        job = self._memory_jobs.get(job_id)
        if job is None:
            return None
        if job["status"] in {"queued", "running"}:
            job.update({"status": "cancelled", "finished_at": _now(), "updated_at": _now()})
            self._memory_append_event(
                job_id=job_id,
                level="warning",
                event_type="job.cancelled",
                message="job cancelled",
                data={},
            )
        return public_job(job)

    async def run_job(self, job_id: str) -> None:
        job = await self._claim_specific_or_get(job_id)
        if job is None or job["status"] == "cancelled":
            return
        await self._execute_job(job)

    async def update_progress(
        self,
        job_id: str,
        *,
        progress: Mapping[str, Any],
        related_type: str | None = None,
        related_id: str | None = None,
    ) -> None:
        row = await self._raw_get_job(job_id)
        if row is None:
            return
        resources = _resource_snapshot_from_job(row)
        if self.persistent:
            async with transaction(self._engine) as connection:
                await job_repository.update_job_progress(
                    connection,
                    job_id=job_id,
                    progress=_jsonable(progress),
                    resources=resources,
                    related_type=related_type,
                    related_id=related_id,
                )
                await job_repository.append_job_event(
                    connection,
                    job_id=job_id,
                    level="info",
                    event_type="job.progress",
                    message=str(progress.get("stage") or progress.get("detail") or "job progress"),
                    data=_jsonable(progress),
                )
        else:
            job = self._memory_jobs[job_id]
            job.update(
                {
                    "progress_json": _jsonable(progress),
                    "resource_json": resources,
                    "updated_at": _now(),
                }
            )
            if related_type is not None:
                job["related_type"] = related_type
            if related_id is not None:
                job["related_id"] = related_id
            self._memory_append_event(
                job_id=job_id,
                level="info",
                event_type="job.progress",
                message=str(progress.get("stage") or progress.get("detail") or "job progress"),
                data=_jsonable(progress),
            )

    async def append_event(
        self,
        job_id: str,
        *,
        level: str,
        event_type: str,
        message: str,
        data: Mapping[str, Any],
    ) -> None:
        if self.persistent:
            async with transaction(self._engine) as connection:
                await job_repository.append_job_event(
                    connection,
                    job_id=job_id,
                    level=level,
                    event_type=event_type,
                    message=message,
                    data=_jsonable(data),
                )
        else:
            self._memory_append_event(
                job_id=job_id,
                level=level,
                event_type=event_type,
                message=message,
                data=_jsonable(data),
            )

    async def _worker_loop(self, *, worker_id: str) -> None:
        while not self._stopping.is_set():
            job = await self._claim_next(worker_id=worker_id)
            if job is None:
                await asyncio.sleep(self._poll_interval_seconds)
                continue
            await self._execute_job(job)

    async def _claim_next(self, *, worker_id: str) -> dict[str, Any] | None:
        if self.persistent:
            async with transaction(self._engine) as connection:
                return await job_repository.claim_next_job(connection, worker_id=worker_id)
        for job in sorted(
            self._memory_jobs.values(),
            key=lambda item: (-int(item["priority"]), str(item["created_at"])),
        ):
            if job["status"] == "queued":
                job.update(
                    {
                        "status": "running",
                        "worker_id": worker_id,
                        "started_at": _now(),
                        "updated_at": _now(),
                    }
                )
                self._memory_append_event(
                    job_id=str(job["id"]),
                    level="info",
                    event_type="job.started",
                    message="job started",
                    data={"worker_id": worker_id},
                )
                return dict(job)
        return None

    async def _claim_specific_or_get(self, job_id: str) -> dict[str, Any] | None:
        row = await self._raw_get_job(job_id)
        if row is None:
            return None
        if row["status"] == "queued":
            if self.persistent:
                async with transaction(self._engine) as connection:
                    return await job_repository.start_job(
                        connection,
                        job_id=job_id,
                        worker_id="inline",
                    )
            else:
                row = self._memory_jobs[job_id]
                row.update(
                    {
                        "status": "running",
                        "worker_id": "inline",
                        "started_at": _now(),
                        "updated_at": _now(),
                    }
                )
                self._memory_append_event(
                    job_id=job_id,
                    level="info",
                    event_type="job.started",
                    message="job started",
                    data={"worker_id": "inline"},
                )
                return dict(row)
        return row

    async def _execute_job(self, row: Mapping[str, Any]) -> None:
        job_id = str(row["id"])
        kind = str(row["kind"])
        handler = self._handlers.get(kind)
        if handler is None:
            await self._mark_failed(
                row,
                {
                    "type": "unknown_job_kind",
                    "message": f"unknown job kind: {kind}",
                },
            )
            return
        context = JobContext(
            service=self,
            job_id=job_id,
            kind=kind,
            started_monotonic=time.monotonic(),
            started_process_time=time.process_time(),
        )
        await context.progress(stage="running")
        try:
            result = await handler(context, dict(row["params_json"] or {}))
            await self._mark_completed(
                row,
                _jsonable(result),
                related=_related_from_result(result),
            )
        except asyncio.CancelledError:
            await self.cancel(job_id)
            raise
        except Exception as exc:  # noqa: BLE001 - job boundary persists failure details.
            await self._mark_failed(
                row,
                {
                    "type": exc.__class__.__name__,
                    "message": str(exc),
                    "traceback": traceback.format_exc(limit=20),
                },
            )

    async def _mark_completed(
        self,
        row: Mapping[str, Any],
        result: Any,
        *,
        related: tuple[str | None, str | None],
    ) -> None:
        resources = _resource_snapshot_from_job(row)
        related_type, related_id = related
        if self.persistent:
            async with transaction(self._engine) as connection:
                await job_repository.complete_job(
                    connection,
                    job_id=str(row["id"]),
                    result=result,
                    resources=resources,
                    related_type=related_type,
                    related_id=related_id,
                )
        else:
            job = self._memory_jobs[str(row["id"])]
            job.update(
                {
                    "status": "succeeded",
                    "result_json": result,
                    "resource_json": resources,
                    "finished_at": _now(),
                    "updated_at": _now(),
                    "related_type": related_type,
                    "related_id": related_id,
                }
            )
            self._memory_append_event(
                job_id=str(row["id"]),
                level="info",
                event_type="job.succeeded",
                message="job succeeded",
                data={},
            )

    async def _mark_failed(self, row: Mapping[str, Any], error: Mapping[str, Any]) -> None:
        resources = _resource_snapshot_from_job(row)
        if self.persistent:
            async with transaction(self._engine) as connection:
                await job_repository.fail_job(
                    connection,
                    job_id=str(row["id"]),
                    error=_jsonable(error),
                    resources=resources,
                )
        else:
            job = self._memory_jobs[str(row["id"])]
            job.update(
                {
                    "status": "failed",
                    "error_json": _jsonable(error),
                    "resource_json": resources,
                    "finished_at": _now(),
                    "updated_at": _now(),
                }
            )
            self._memory_append_event(
                job_id=str(row["id"]),
                level="error",
                event_type="job.failed",
                message=str(error.get("message") or "job failed"),
                data=_jsonable(error),
            )

    async def _raw_get_job(self, job_id: str) -> dict[str, Any] | None:
        if self.persistent:
            async with self._engine.connect() as connection:
                return await job_repository.get_job(connection, job_id=job_id)
        job = self._memory_jobs.get(job_id)
        return dict(job) if job is not None else None

    def _memory_create_job(
        self,
        *,
        job_id: str,
        kind: str,
        params: Mapping[str, Any],
        priority: int,
        dedupe_key: str | None,
        created_by: str | None,
        resources: Mapping[str, Any],
    ) -> dict[str, Any]:
        now = _now()
        job = {
            "id": job_id,
            "kind": kind,
            "status": "queued",
            "priority": priority,
            "dedupe_key": dedupe_key,
            "params_json": dict(params),
            "progress_json": {},
            "result_json": None,
            "error_json": None,
            "resource_json": dict(resources),
            "created_by": created_by,
            "worker_id": None,
            "related_type": None,
            "related_id": None,
            "created_at": now,
            "started_at": None,
            "finished_at": None,
            "updated_at": now,
        }
        self._memory_jobs[job_id] = job
        self._memory_events[job_id] = []
        self._memory_append_event(
            job_id=job_id,
            level="info",
            event_type="job.queued",
            message="job queued",
            data={"kind": kind},
        )
        return dict(job)

    def _memory_append_event(
        self,
        *,
        job_id: str,
        level: str,
        event_type: str,
        message: str,
        data: Mapping[str, Any],
    ) -> dict[str, Any]:
        event = {
            "id": len(self._memory_events.setdefault(job_id, [])) + 1,
            "job_id": job_id,
            "ts": _now(),
            "level": level,
            "event_type": event_type,
            "message": message,
            "data_json": dict(data),
        }
        self._memory_events[job_id].append(event)
        return event


def public_job(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "job_id": str(row["id"]),
        "kind": str(row["kind"]),
        "status": str(row["status"]),
        "priority": int(row.get("priority") or 0),
        "dedupe_key": row.get("dedupe_key"),
        "params": row.get("params_json") or {},
        "progress": row.get("progress_json") or {},
        "result": row.get("result_json"),
        "error": row.get("error_json"),
        "resources": row.get("resource_json") or {},
        "created_by": row.get("created_by"),
        "worker_id": row.get("worker_id"),
        "related_type": row.get("related_type"),
        "related_id": row.get("related_id"),
        "created_at": _iso(row.get("created_at")),
        "started_at": _iso(row.get("started_at")),
        "finished_at": _iso(row.get("finished_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def _public_event(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "job_id": str(row["job_id"]),
        "ts": _iso(row.get("ts")),
        "level": str(row["level"]),
        "event_type": str(row["event_type"]),
        "message": str(row["message"]),
        "data": row.get("data_json") or {},
    }


def _job_summary(jobs: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "queued": sum(1 for job in jobs if job["status"] == "queued"),
        "running": sum(1 for job in jobs if job["status"] == "running"),
        "succeeded": sum(1 for job in jobs if job["status"] == "succeeded"),
        "failed": sum(1 for job in jobs if job["status"] == "failed"),
        "cancelled": sum(1 for job in jobs if job["status"] == "cancelled"),
    }


def _jsonable(value: Any) -> Any:
    if hasattr(value, "to_jsonable"):
        return _jsonable(value.to_jsonable())
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [_jsonable(item) for item in value]
    return value


def _resource_snapshot_from_job(row: Mapping[str, Any]) -> dict[str, Any]:
    resources = dict(row.get("resource_json") or {})
    started_monotonic = float(resources.get("_started_monotonic") or time.monotonic())
    started_cpu = float(resources.get("_started_cpu") or time.process_time())
    return _resource_snapshot(started_monotonic=started_monotonic, started_cpu=started_cpu)


def _resource_snapshot(*, started_monotonic: float, started_cpu: float) -> dict[str, Any]:
    current_rss = _current_rss_mb()
    peak_rss = _peak_rss_mb()
    return {
        "_started_monotonic": started_monotonic,
        "_started_cpu": started_cpu,
        "elapsed_ms": int((time.monotonic() - started_monotonic) * 1000),
        "cpu_seconds": round(time.process_time() - started_cpu, 4),
        "rss_mb": current_rss,
        "peak_rss_mb": peak_rss,
    }


def _current_rss_mb() -> float | None:
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        with open("/proc/self/statm", encoding="utf-8") as handle:
            pages = int(handle.read().split()[1])
        return round(pages * page_size / 1024 / 1024, 2)
    except (OSError, ValueError, IndexError):
        return None


def _peak_rss_mb() -> float | None:
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if usage <= 0:
        return None
    # Linux reports kilobytes; macOS reports bytes. Harbor deploys on Linux,
    # but this keeps local macOS runs readable.
    divisor = 1024 if usage < 10_000_000 else 1024 * 1024
    return round(usage / divisor, 2)


def _related_from_result(result: Any) -> tuple[str | None, str | None]:
    if not isinstance(result, Mapping):
        return None, None
    if result.get("run_id") is not None:
        return "backtest_run", str(result["run_id"])
    if result.get("study_id") is not None:
        return "optimization_study", str(result["study_id"])
    if result.get("variant_id") is not None:
        return "variant", str(result["variant_id"])
    return None, None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return str(value)


def _now() -> datetime:
    return datetime.now(UTC)
