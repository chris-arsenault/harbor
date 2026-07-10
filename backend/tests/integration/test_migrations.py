import asyncio
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

EXPECTED_TABLES = {
    "alembic_version",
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

EXPECTED_CONSTRAINTS = {
    "broker_transactions_transaction_id_key",
    "book_snapshots_book_type_instrument_snapshot_time_key",
    "candles_instrument_ts_key",
    "sessions_date_instrument_key",
    "signals_signal_key_key",
    "trades_client_order_id_key",
    "opt_trials_study_id_trial_no_key",
    "ck_sweeps_sweeps_direction_check",
    "ck_fvgs_fvgs_type_check",
    "ck_signals_signals_direction_check",
    "ck_signals_signals_status_check",
    "ck_trades_trades_side_check",
    "ck_variants_variants_status_check",
    "ck_book_snapshots_book_type_check",
    "ck_jobs_jobs_status_check",
    "portfolio_model_specs_model_key_version_key",
    "portfolio_decisions_paper_run_id_decision_key_key",
    "portfolio_fills_paper_run_id_fill_key_key",
    "portfolio_financing_events_paper_run_id_event_key_key",
    "portfolio_financing_observations_point_in_time_key",
    "portfolio_snapshots_paper_run_id_ts_key",
    "portfolio_rate_observations_point_in_time_key",
    "portfolio_forecasts_identity_key",
    "portfolio_forecast_outcomes_forecast_id_key",
    "ck_portfolio_lifecycle_events_lifecycle_to_status_check",
    "ck_portfolio_research_runs_portfolio_research_runs_status_check",
    "ck_portfolio_paper_runs_portfolio_paper_runs_status_check",
    "ck_portfolio_decisions_portfolio_decisions_status_check",
    "ck_portfolio_fills_portfolio_fills_side_check",
}


def test_migrations_apply_to_empty_postgres(postgres_url: str) -> None:
    command.upgrade(_alembic_config(postgres_url), "head")

    rows = asyncio.run(
        _fetch_all(
            postgres_url,
            "SELECT version_num FROM alembic_version ORDER BY version_num",
        )
    )

    assert rows == [("0012_broker_financing",)]


def test_expected_tables_and_constraints_exist(postgres_url: str) -> None:
    command.upgrade(_alembic_config(postgres_url), "head")

    tables = {
        row[0]
        for row in asyncio.run(
            _fetch_all(
                postgres_url,
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                """,
            )
        )
    }
    constraints = {
        row[0]
        for row in asyncio.run(
            _fetch_all(
                postgres_url,
                """
                SELECT conname
                FROM pg_constraint
                WHERE connamespace = 'public'::regnamespace
                """,
            )
        )
    }
    candle_columns = {
        row[0]
        for row in asyncio.run(
            _fetch_all(
                postgres_url,
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'candles'
                """,
            )
        )
    }
    variant_trade_columns = {
        row[0]
        for row in asyncio.run(
            _fetch_all(
                postgres_url,
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'variant_trades'
                """,
            )
        )
    }
    portfolio_indexes = {
        row[0]: row[1]
        for row in asyncio.run(
            _fetch_all(
                postgres_url,
                """
                SELECT indexname, indexdef
                FROM pg_indexes
                WHERE schemaname = 'public' AND tablename = 'portfolio_paper_runs'
                """,
            )
        )
    }

    assert tables == EXPECTED_TABLES
    assert constraints >= EXPECTED_CONSTRAINTS
    assert {"bid_o", "bid_h", "bid_l", "bid_c", "ask_o", "ask_h", "ask_l", "ask_c"} <= (
        candle_columns
    )
    assert "recorded_ts" in variant_trade_columns
    active_shadow_index = portfolio_indexes["uq_portfolio_paper_runs_one_shadow_per_model"]
    assert "UNIQUE INDEX" in active_shadow_index
    assert "WHERE" in active_shadow_index and "shadow" in active_shadow_index


def test_portfolio_migration_upgrades_a_legacy_0008_database(postgres_url: str) -> None:
    config = _alembic_config(postgres_url)
    command.upgrade(config, "0008_candle_bid_ask_ohlc")
    asyncio.run(_drop_portfolio_tables(postgres_url))

    command.upgrade(config, "head")
    tables = {
        row[0]
        for row in asyncio.run(
            _fetch_all(
                postgres_url,
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public' AND table_name LIKE 'portfolio_%'
                """,
            )
        )
    }
    decision_columns = {
        row[0]
        for row in asyncio.run(
            _fetch_all(
                postgres_url,
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'portfolio_decisions'
                """,
            )
        )
    }
    indexes = {
        row[0]
        for row in asyncio.run(
            _fetch_all(
                postgres_url,
                """
                SELECT indexname
                FROM pg_indexes
                WHERE schemaname = 'public' AND tablename = 'portfolio_paper_runs'
                """,
            )
        )
    }
    assert tables == {name for name in EXPECTED_TABLES if name.startswith("portfolio_")}
    assert "checkpoint_hash" in decision_columns
    assert "uq_portfolio_paper_runs_one_shadow_per_model" in indexes

    command.downgrade(config, "0008_candle_bid_ask_ohlc")
    assert (
        asyncio.run(
            _fetch_all(
                postgres_url,
                """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public' AND table_name LIKE 'portfolio_%'
            """,
            )
        )
        == []
    )


def _alembic_config(database_url: str) -> Config:
    config = Config(Path("alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    return config


async def _fetch_all(database_url: str, sql: str) -> list[tuple]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text(sql))
            return list(result)
    finally:
        await engine.dispose()


async def _drop_portfolio_tables(database_url: str) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            tables = await connection.execute(
                text(
                    """
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_schema = 'public' AND table_name LIKE 'portfolio_%'
                    """
                )
            )
            for (table_name,) in tables:
                await connection.execute(text(f'DROP TABLE "{table_name}" CASCADE'))
    finally:
        await engine.dispose()
