from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from harbor_bot.config.models import ConfigUpdateRequest
from harbor_bot.jobs.service import JobContext, JobService
from harbor_bot.portfolio.workflow_service import FinancingPolicy, ImplementationEvidence
from harbor_bot.research.service import DEFAULT_RESEARCH_WINDOW_DAYS


def register_default_job_handlers(
    jobs: JobService,
    *,
    candle_source_service: Any,
    research_service: Any,
    backtest_service: Any,
    optimizer_service: Any,
    lab_service: Any,
    config_service: Any,
    control_service: Any,
    portfolio_workflow_service: Any,
) -> None:
    jobs.register(
        "candles.backfill",
        lambda ctx, params: _candles_backfill(ctx, params, service=candle_source_service),
    )
    jobs.register(
        "candles.import",
        lambda ctx, params: _call(
            ctx,
            params,
            service=candle_source_service,
            method="import_historical",
        ),
    )
    jobs.register(
        "candles.sync",
        lambda ctx, params: _call(ctx, params, service=candle_source_service, method="sync"),
    )
    jobs.register(
        "research.edge_scan",
        lambda ctx, params: _research_edge_scan(ctx, params, service=research_service),
    )
    jobs.register(
        "research.pooled_edge_scan",
        lambda ctx, params: _research_pooled_edge_scan(ctx, params, service=research_service),
    )
    jobs.register(
        "research.barrier_scan",
        lambda ctx, params: _research_barrier_scan(ctx, params, service=research_service),
    )
    jobs.register(
        "research.capture_scan",
        lambda ctx, params: _research_capture_scan(ctx, params, service=research_service),
    )
    jobs.register(
        "research.direction_scan",
        lambda ctx, params: _research_direction_scan(ctx, params, service=research_service),
    )
    jobs.register(
        "research.cross_scan",
        lambda ctx, params: _research_cross_scan(ctx, params, service=research_service),
    )
    jobs.register(
        "research.triangular_capture",
        lambda ctx, params: _research_triangular_capture(ctx, params, service=research_service),
    )
    jobs.register(
        "backtest.run",
        lambda ctx, params: _call(ctx, params, service=backtest_service, method="start_backtest"),
    )
    jobs.register(
        "optimization.run",
        lambda ctx, params: _optimization_run(ctx, params, service=optimizer_service),
    )
    jobs.register(
        "optimization.preflight",
        lambda ctx, params: _call(
            ctx,
            params,
            service=optimizer_service,
            method="preflight_optimization",
        ),
    )
    jobs.register(
        "variant.create",
        lambda ctx, params: _variant_create(ctx, params, service=lab_service),
    )
    jobs.register(
        "variant.retire",
        lambda ctx, params: _variant_retire(ctx, params, service=lab_service),
    )
    jobs.register(
        "variant.promote",
        lambda ctx, params: _variant_promote(ctx, params, service=lab_service),
    )
    jobs.register(
        "config.update",
        lambda ctx, params: _config_update(ctx, params, service=config_service),
    )
    jobs.register(
        "control.set_trading_enabled",
        lambda ctx, params: _control_trading(ctx, params, service=control_service),
    )
    jobs.register(
        "control.flatten",
        lambda ctx, params: _control_flatten(ctx, params, service=control_service),
    )
    jobs.register(
        "portfolio.h117.register",
        lambda ctx, params: _portfolio_register(
            ctx,
            params,
            service=portfolio_workflow_service,
        ),
    )
    jobs.register(
        "portfolio.h117.confirmation",
        lambda ctx, params: _portfolio_confirmation(
            ctx,
            params,
            service=portfolio_workflow_service,
        ),
    )
    jobs.register(
        "portfolio.h117.shadow_start",
        lambda ctx, params: _portfolio_shadow_start(
            ctx,
            params,
            service=portfolio_workflow_service,
        ),
    )


async def _call(
    ctx: JobContext,
    params: Mapping[str, Any],
    *,
    service: Any,
    method: str,
) -> Any:
    _require_service(service, method)
    await ctx.progress(stage=ctx.kind)
    return await getattr(service, method)(params)


async def _candles_backfill(
    ctx: JobContext,
    params: Mapping[str, Any],
    *,
    service: Any,
) -> Any:
    _require_service(service, "run_backfill")
    await ctx.progress(stage="planning")
    return await service.run_backfill(params)


async def _research_edge_scan(ctx: JobContext, params: Mapping[str, Any], *, service: Any) -> Any:
    await ctx.progress(stage="loading")
    return await service.edge_scan(
        instruments=_optional_str_tuple(params.get("instruments"), upper=True),
        horizons=_int_tuple(params.get("horizons"), default=(15, 30, 60, 120)),
        algorithm_ids=_optional_str_tuple(params.get("algorithms")),
        window_days=_int(params.get("window_days"), DEFAULT_RESEARCH_WINDOW_DAYS),
    )


async def _research_pooled_edge_scan(
    ctx: JobContext, params: Mapping[str, Any], *, service: Any
) -> Any:
    await ctx.progress(stage="loading")
    return await service.pooled_edge_scan(
        instruments=_optional_str_tuple(params.get("instruments"), upper=True),
        horizons=_int_tuple(params.get("horizons"), default=(15, 30, 60, 120)),
        algorithm_ids=_optional_str_tuple(params.get("algorithms")),
        window_days=_int(params.get("window_days"), DEFAULT_RESEARCH_WINDOW_DAYS),
    )


async def _research_barrier_scan(
    ctx: JobContext, params: Mapping[str, Any], *, service: Any
) -> Any:
    await ctx.progress(stage="loading")
    return await service.barrier_scan(
        instrument=str(params.get("instrument") or "EUR_USD").strip().upper(),
        horizons=_int_tuple(params.get("horizons"), default=(30, 60, 120)),
        barrier_r=params.get("barrier_r", "5.0"),
        algorithm_ids=_optional_str_tuple(params.get("algorithms")),
        window_days=_int(params.get("window_days"), DEFAULT_RESEARCH_WINDOW_DAYS),
    )


async def _research_capture_scan(
    ctx: JobContext, params: Mapping[str, Any], *, service: Any
) -> Any:
    await ctx.progress(stage="loading")
    return await service.capture_scan(
        instrument=str(params.get("instrument") or "EUR_USD").strip().upper(),
        horizons=_int_tuple(params.get("horizons"), default=(15, 30, 60)),
        algorithm_ids=_optional_str_tuple(params.get("algorithms"))
        or (
            "generic_sweep_continuation",
            "early_ny_sweep_continuation",
        ),
        window_days=_int(params.get("window_days"), DEFAULT_RESEARCH_WINDOW_DAYS),
        spread_pips=params.get("spread_pips", "0.8"),
        slippage_pips=params.get("slippage_pips", "0.1"),
    )


async def _research_direction_scan(
    ctx: JobContext, params: Mapping[str, Any], *, service: Any
) -> Any:
    await ctx.progress(stage="loading")
    return await service.direction_scan(
        instruments=_optional_str_tuple(params.get("instruments"), upper=True),
        algorithm_ids=_optional_str_tuple(params.get("algorithms")),
        window_days=_int(params.get("window_days"), DEFAULT_RESEARCH_WINDOW_DAYS),
    )


async def _research_cross_scan(ctx: JobContext, params: Mapping[str, Any], *, service: Any) -> Any:
    await ctx.progress(stage="loading")
    return await service.cross_scan(
        instruments=_optional_str_tuple(params.get("instruments"), upper=True),
        algorithm_ids=_optional_str_tuple(params.get("algorithms")),
        window_days=_int(params.get("window_days"), DEFAULT_RESEARCH_WINDOW_DAYS),
    )


async def _research_triangular_capture(
    ctx: JobContext, params: Mapping[str, Any], *, service: Any
) -> Any:
    await ctx.progress(stage="loading")
    return await service.triangular_capture(
        window_days=_int(params.get("window_days"), DEFAULT_RESEARCH_WINDOW_DAYS),
        thresholds=_float_tuple(params.get("thresholds"), default=(1.0, 1.5, 2.0)),
        horizons=_int_tuple(params.get("horizons"), default=(1, 3, 5, 10)),
        cost_bps_per_leg=float(params.get("cost_bps_per_leg") or 1.5),
    )


async def _optimization_run(ctx: JobContext, params: Mapping[str, Any], *, service: Any) -> Any:
    _require_service(service, "start_optimization")
    await ctx.progress(stage="starting")
    if getattr(service, "should_queue_optimization", lambda _payload: False)(params):
        response = await service.queue_optimization(params)
        study_id = response.get("study_id")
        if study_id is not None:
            await ctx.progress(
                stage="running",
                detail=f"optimization study {study_id}",
                extra={"study_id": study_id},
            )
        await service.finish_queued_optimization(int(study_id), dict(params))
        return {**response, "status": "completed"}
    return await service.start_optimization(params, background_tasks=None)


async def _variant_create(ctx: JobContext, params: Mapping[str, Any], *, service: Any) -> Any:
    _require_service(service, "create_paper_variant")
    await ctx.progress(stage="variant.create")
    return await service.create_paper_variant(
        trial_id=int(params["trial_id"]),
        label=None if params.get("label") is None else str(params["label"]),
    )


async def _variant_retire(ctx: JobContext, params: Mapping[str, Any], *, service: Any) -> Any:
    _require_service(service, "retire_paper_variant")
    await ctx.progress(stage="variant.retire")
    return await service.retire_paper_variant(variant_id=int(params["variant_id"]))


async def _variant_promote(ctx: JobContext, params: Mapping[str, Any], *, service: Any) -> Any:
    _require_service(service, "promote_variant_for_practice")
    await ctx.progress(stage="variant.promote")
    return await service.promote_variant_for_practice(
        variant_id=int(params["variant_id"]),
        trading_enabled=False,
        open_broker_trade_count=0,
    )


async def _config_update(ctx: JobContext, params: Mapping[str, Any], *, service: Any) -> Any:
    _require_service(service, "update_config")
    await ctx.progress(stage="config.update")
    return await service.update_config(
        ConfigUpdateRequest(
            updates=params["updates"],
            confirmation=str(params["confirmation"]),
        )
    )


async def _control_trading(ctx: JobContext, params: Mapping[str, Any], *, service: Any) -> Any:
    _require_service(service, "set_trading_enabled")
    await ctx.progress(stage="control.trading")
    return await service.set_trading_enabled(
        enabled=bool(params["enabled"]),
        confirmation_token=str(params["confirmation_token"]),
    )


async def _control_flatten(ctx: JobContext, params: Mapping[str, Any], *, service: Any) -> Any:
    _require_service(service, "flatten_now")
    await ctx.progress(stage="control.flatten")
    return await service.flatten_now(
        reason=str(params.get("reason", "manual")),
        confirmation_token=str(params["confirmation_token"]),
    )


async def _portfolio_register(
    ctx: JobContext,
    params: Mapping[str, Any],
    *,
    service: Any,
) -> Any:
    _require_service(service, "register_h117")
    await ctx.progress(stage="portfolio.h117.register")
    return await service.register_h117(actor=str(params["actor"]))


async def _portfolio_confirmation(
    ctx: JobContext,
    params: Mapping[str, Any],
    *,
    service: Any,
) -> Any:
    _require_service(service, "run_h117_confirmation")
    await ctx.progress(stage="portfolio.h117.confirmation", detail="loading frozen dataset")
    return await service.run_h117_confirmation(
        run_key=str(params["run_key"]),
        start=_datetime(params["start"]),
        end=_datetime(params["end"]),
        financing_policy=_financing_policy(params),
        implementation_evidence=_implementation_evidence(params),
        initial_nav_home=Decimal(str(params.get("initial_nav_home", "100000"))),
    )


async def _portfolio_shadow_start(
    ctx: JobContext,
    params: Mapping[str, Any],
    *,
    service: Any,
) -> Any:
    _require_service(service, "start_h117_shadow")
    await ctx.progress(stage="portfolio.h117.shadow_start")
    return await service.start_h117_shadow(
        research_run_id=int(params["research_run_id"]),
        run_key=str(params["run_key"]),
        history_start=_datetime(params["history_start"]),
        financing_policy=_financing_policy(params),
        actor=str(params["actor"]),
        reason=str(params["reason"]),
        initial_nav_home=Decimal(str(params.get("initial_nav_home", "100000"))),
    )


def _financing_policy(params: Mapping[str, Any]) -> FinancingPolicy:
    raw = params["financing_policy"]
    if not isinstance(raw, Mapping):
        msg = "financing_policy must be a mapping"
        raise ValueError(msg)
    return FinancingPolicy(
        source=str(raw["source"]),
        tenor=str(raw["tenor"]),
        admin_spread_bps=raw["admin_spread_bps"],
        mode=str(raw.get("mode", "rate_proxy")),
        max_staleness_days=int(raw.get("max_staleness_days", 7)),
    )


def _implementation_evidence(params: Mapping[str, Any]) -> ImplementationEvidence:
    raw = params["implementation_evidence"]
    if not isinstance(raw, Mapping):
        msg = "implementation_evidence must be a mapping"
        raise ValueError(msg)
    findings = raw.get("unresolved_findings", ())
    if not isinstance(findings, (list, tuple)):
        msg = "implementation evidence unresolved_findings must be a list"
        raise ValueError(msg)
    passed = raw.get("passed")
    if not isinstance(passed, bool):
        msg = "implementation evidence passed must be a boolean"
        raise ValueError(msg)
    return ImplementationEvidence(
        code_revision=str(raw["code_revision"]),
        verification_command=str(raw["verification_command"]),
        passed=passed,
        recorded_at=_datetime(raw["recorded_at"]),
        unresolved_findings=tuple(str(item) for item in findings),
    )


def _datetime(value: Any) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        msg = "portfolio workflow timestamps must be timezone-aware"
        raise ValueError(msg)
    return parsed


def _require_service(service: Any, method: str) -> None:
    if service is None or not hasattr(service, method):
        msg = f"service method unavailable: {method}"
        raise ValueError(msg)


def _optional_str_tuple(value: Any, *, upper: bool = False) -> tuple[str, ...] | None:
    if not isinstance(value, list):
        return None
    result = []
    for item in value:
        text = str(item).strip()
        if not text:
            continue
        result.append(text.upper() if upper else text)
    return tuple(result)


def _int_tuple(value: Any, *, default: tuple[int, ...]) -> tuple[int, ...]:
    if not isinstance(value, list):
        return default
    return tuple(int(item) for item in value)


def _float_tuple(value: Any, *, default: tuple[float, ...]) -> tuple[float, ...]:
    if not isinstance(value, list):
        return default
    return tuple(float(item) for item in value)


def _int(value: Any, default: int) -> int:
    return int(value or default)
