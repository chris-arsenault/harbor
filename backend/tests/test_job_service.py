import asyncio
from typing import Any

from harbor_bot.jobs.service import JobContext, JobService


def test_memory_job_service_runs_inline_and_exposes_result_resources_and_events() -> None:
    service = JobService(backend="memory")

    async def handler(ctx: JobContext, params: dict[str, Any]) -> dict[str, Any]:
        await ctx.progress(stage="working", current=1, total=1)
        return {"echo": params["value"]}

    service.register("test.echo", handler)

    async def flow() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        submitted = await service.submit(kind="test.echo", params={"value": "ok"})
        listed = await service.list_jobs()
        events = await service.list_events(submitted["job_id"])
        return submitted, listed, events

    submitted, listed, events = asyncio.run(flow())

    assert submitted["status"] == "succeeded"
    assert submitted["result"] == {"echo": "ok"}
    assert submitted["resources"]["elapsed_ms"] >= 0
    assert listed["summary"]["succeeded"] == 1
    assert [event["event_type"] for event in events["events"]] == [
        "job.queued",
        "job.started",
        "job.progress",
        "job.progress",
        "job.succeeded",
    ]


def test_memory_job_service_reports_failures() -> None:
    service = JobService(backend="memory")

    async def handler(ctx: JobContext, params: dict[str, Any]) -> dict[str, Any]:
        _ = ctx, params
        raise RuntimeError("boom")

    service.register("test.fail", handler)

    async def flow() -> dict[str, Any]:
        return await service.submit(kind="test.fail", params={})

    submitted = asyncio.run(flow())

    assert submitted["status"] == "failed"
    assert submitted["error"]["message"] == "boom"
