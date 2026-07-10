from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB

from harbor_bot.persistence.schema import metadata

EXPECTED_TABLES = {
    "backtest_runs",
    "backtest_trades",
    "book_snapshots",
    "broker_transactions",
    "candles",
    "config",
    "equity_snapshots",
    "events",
    "fvgs",
    "job_events",
    "jobs",
    "opt_studies",
    "opt_trials",
    "portfolio_decisions",
    "portfolio_fills",
    "portfolio_financing_events",
    "portfolio_financing_observations",
    "portfolio_forecast_outcomes",
    "portfolio_forecasts",
    "portfolio_lifecycle_events",
    "portfolio_model_specs",
    "portfolio_paper_runs",
    "portfolio_rate_observations",
    "portfolio_research_runs",
    "portfolio_snapshots",
    "sessions",
    "signals",
    "sweeps",
    "trades",
    "variant_trades",
    "variants",
}


def test_metadata_defines_m2_tables() -> None:
    assert set(metadata.tables) == EXPECTED_TABLES


def test_market_fact_tables_match_spec_shape() -> None:
    candles = metadata.tables["candles"]
    assert {
        "instrument",
        "ts",
        "o",
        "h",
        "l",
        "c",
        "volume",
        "complete",
        "bid_o",
        "bid_h",
        "bid_l",
        "bid_c",
        "ask_o",
        "ask_h",
        "ask_l",
        "ask_c",
    } <= set(candles.columns.keys())
    assert _has_unique_constraint(candles, ["instrument", "ts"])

    sessions = metadata.tables["sessions"]
    assert {
        "date",
        "instrument",
        "asia_high",
        "asia_low",
        "london_high",
        "london_low",
    } <= set(sessions.columns.keys())
    assert _has_unique_constraint(sessions, ["date", "instrument"])


def test_decision_tables_have_relationships_and_enumerated_checks() -> None:
    assert _has_check_constraint(metadata.tables["sweeps"], "sweeps_direction_check")
    assert _has_check_constraint(metadata.tables["fvgs"], "fvgs_type_check")
    assert _has_foreign_key(metadata.tables["fvgs"], ["sweep_id"], "sweeps")

    assert _has_check_constraint(metadata.tables["signals"], "signals_direction_check")
    assert _has_check_constraint(metadata.tables["signals"], "signals_status_check")
    assert _has_unique_constraint(metadata.tables["signals"], ["signal_key"])

    trades = metadata.tables["trades"]
    assert _has_check_constraint(trades, "trades_side_check")
    assert _has_foreign_key(trades, ["signal_id"], "signals")
    assert _has_unique_constraint(trades, ["client_order_id"])

    variant_trades = metadata.tables["variant_trades"]
    assert _has_foreign_key(variant_trades, ["variant_id"], "variants")
    assert "recorded_ts" in variant_trades.columns


def test_research_tables_have_json_and_relationship_constraints() -> None:
    assert _is_jsonb("backtest_runs", "params_json")
    assert _is_jsonb("backtest_runs", "stats_json")
    assert _has_foreign_key(metadata.tables["backtest_trades"], ["run_id"], "backtest_runs")

    assert _is_jsonb("opt_studies", "search_space_json")
    assert _is_jsonb("opt_studies", "walkforward_json")
    assert _is_jsonb("opt_trials", "params_json")
    assert {"status", "failure_reason"} <= set(metadata.tables["opt_trials"].columns.keys())
    assert _has_unique_constraint(metadata.tables["opt_trials"], ["study_id", "trial_no"])
    assert _has_foreign_key(metadata.tables["opt_trials"], ["study_id"], "opt_studies")

    variants = metadata.tables["variants"]
    assert _is_jsonb("variants", "params_json")
    assert _has_foreign_key(variants, ["source_trial_id"], "opt_trials")
    assert _has_check_constraint(variants, "variants_status_check")


def test_portfolio_pipeline_has_immutable_identities_and_restart_state() -> None:
    specs = metadata.tables["portfolio_model_specs"]
    assert _has_unique_constraint(specs, ["model_key", "version"])
    assert _is_jsonb("portfolio_model_specs", "config_json")
    assert _is_jsonb("portfolio_model_specs", "universe_json")

    lifecycle = metadata.tables["portfolio_lifecycle_events"]
    assert _has_foreign_key(lifecycle, ["model_spec_id"], "portfolio_model_specs")
    assert _has_check_constraint(lifecycle, "lifecycle_to_status_check")

    research = metadata.tables["portfolio_research_runs"]
    assert _has_foreign_key(research, ["model_spec_id"], "portfolio_model_specs")
    assert _has_unique_constraint(research, ["run_key"])
    assert _is_jsonb("portfolio_research_runs", "assumptions_json")

    paper = metadata.tables["portfolio_paper_runs"]
    assert _has_foreign_key(paper, ["research_run_id"], "portfolio_research_runs")
    assert {"state_version", "last_decision_ts", "state_json"} <= set(paper.columns.keys())
    assert _has_partial_unique_index(
        paper,
        name="uq_portfolio_paper_runs_one_shadow_per_model",
        columns=["model_spec_id"],
        predicate="status = 'shadow'",
    )

    decisions = metadata.tables["portfolio_decisions"]
    assert {"input_hash", "checkpoint_hash", "target_json", "diagnostics_json"} <= set(
        decisions.columns.keys()
    )
    assert _has_unique_constraint(decisions, ["paper_run_id", "decision_key"])
    assert _has_foreign_key(decisions, ["paper_run_id"], "portfolio_paper_runs")

    assert _has_unique_constraint(metadata.tables["portfolio_fills"], ["paper_run_id", "fill_key"])
    assert _has_unique_constraint(
        metadata.tables["portfolio_financing_events"], ["paper_run_id", "event_key"]
    )
    assert _has_unique_constraint(metadata.tables["portfolio_snapshots"], ["paper_run_id", "ts"])
    assert _has_unique_constraint(
        metadata.tables["portfolio_financing_observations"],
        ["source", "instrument", "observation_ts", "published_ts", "revision_key"],
    )
    assert _has_unique_constraint(
        metadata.tables["portfolio_forecasts"],
        ["model_spec_id", "model_name", "target_key", "asof_ts", "horizon"],
    )
    assert _has_unique_constraint(metadata.tables["portfolio_forecast_outcomes"], ["forecast_id"])


def test_config_and_events_store_jsonb_payloads() -> None:
    assert _is_jsonb("config", "value_json")
    assert _is_jsonb("events", "data_json")
    assert _is_jsonb("broker_transactions", "raw_json")
    assert _has_unique_constraint(metadata.tables["broker_transactions"], ["transaction_id"])


def test_jobs_tables_store_persisted_work_and_events() -> None:
    jobs = metadata.tables["jobs"]
    assert {
        "id",
        "kind",
        "status",
        "priority",
        "dedupe_key",
        "params_json",
        "progress_json",
        "result_json",
        "error_json",
        "resource_json",
        "created_by",
        "worker_id",
        "related_type",
        "related_id",
        "created_at",
        "started_at",
        "finished_at",
        "updated_at",
    } <= set(jobs.columns.keys())
    assert _has_check_constraint(jobs, "jobs_status_check")
    assert _is_jsonb("jobs", "params_json")
    assert _is_jsonb("jobs", "progress_json")
    assert _is_jsonb("jobs", "result_json")
    assert _is_jsonb("jobs", "error_json")
    assert _is_jsonb("jobs", "resource_json")
    assert _has_index(jobs, ["status", "priority", "created_at"])
    assert _has_index(jobs, ["kind", "created_at"])
    assert _has_index(jobs, ["dedupe_key"])

    job_events = metadata.tables["job_events"]
    assert {"job_id", "level", "event_type", "message", "data_json"} <= set(
        job_events.columns.keys()
    )
    assert _has_foreign_key(job_events, ["job_id"], "jobs")
    assert _is_jsonb("job_events", "data_json")
    assert _has_index(job_events, ["job_id", "ts"])


def test_book_snapshots_are_append_only_jsonb_snapshots() -> None:
    snapshots = metadata.tables["book_snapshots"]
    assert {
        "book_type",
        "instrument",
        "snapshot_time",
        "mid_price",
        "bucket_width",
        "bucket_count",
        "buckets_json",
        "recorded_ts",
    } <= set(snapshots.columns.keys())
    assert _is_jsonb("book_snapshots", "buckets_json")
    assert _has_unique_constraint(snapshots, ["book_type", "instrument", "snapshot_time"])
    assert _has_check_constraint(snapshots, "book_type_check")


def _has_unique_constraint(table, columns: list[str]) -> bool:
    expected = set(columns)
    return any(
        isinstance(constraint, UniqueConstraint)
        and {column.name for column in constraint.columns} == expected
        for constraint in table.constraints
    )


def _has_foreign_key(table, columns: list[str], referred_table: str) -> bool:
    expected = set(columns)
    return any(
        isinstance(constraint, ForeignKeyConstraint)
        and {column.name for column in constraint.columns} == expected
        and next(iter(constraint.elements)).column.table.name == referred_table
        for constraint in table.constraints
    )


def _has_check_constraint(table, name: str) -> bool:
    expected_names = {name, f"ck_{table.name}_{name}"}
    return any(
        isinstance(constraint, CheckConstraint) and constraint.name in expected_names
        for constraint in table.constraints
    )


def _has_index(table, columns: list[str]) -> bool:
    expected = set(columns)
    return any({column.name for column in index.columns} == expected for index in table.indexes)


def _has_partial_unique_index(
    table,
    *,
    name: str,
    columns: list[str],
    predicate: str,
) -> bool:
    expected_columns = set(columns)
    return any(
        index.name == name
        and index.unique
        and {column.name for column in index.columns} == expected_columns
        and str(index.dialect_options["postgresql"]["where"]) == predicate
        for index in table.indexes
    )


def _is_jsonb(table_name: str, column_name: str) -> bool:
    return isinstance(metadata.tables[table_name].c[column_name].type, JSONB)
