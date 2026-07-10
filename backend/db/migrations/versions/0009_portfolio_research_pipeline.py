"""Add the immutable portfolio research and shadow-paper ledger.

Revision ID: 0009_portfolio_research_pipeline
Revises: 0008_candle_bid_ask_ohlc
Create Date: 2026-07-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009_portfolio_research_pipeline"
down_revision: str | None = "0008_candle_bid_ask_ohlc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON_OBJECT_DEFAULT = sa.text("'{}'::jsonb")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("portfolio_model_specs"):
        op.create_table(
            "portfolio_model_specs",
            sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
            sa.Column("model_key", sa.String(length=128), nullable=False),
            sa.Column("version", sa.String(length=64), nullable=False),
            sa.Column(
                "created_ts",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("config_hash", sa.String(length=64), nullable=False),
            sa.Column("code_revision", sa.String(length=128), nullable=False),
            sa.Column("config_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("universe_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.UniqueConstraint(
                "model_key",
                "version",
                name="portfolio_model_specs_model_key_version_key",
            ),
        )

    if not inspector.has_table("portfolio_lifecycle_events"):
        op.create_table(
            "portfolio_lifecycle_events",
            sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
            sa.Column(
                "model_spec_id",
                sa.BigInteger(),
                sa.ForeignKey("portfolio_model_specs.id"),
                nullable=False,
            ),
            sa.Column(
                "ts",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("from_status", sa.String(length=32), nullable=True),
            sa.Column("to_status", sa.String(length=32), nullable=False),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("actor", sa.String(length=128), nullable=False),
            sa.Column(
                "evidence_json",
                postgresql.JSONB(astext_type=sa.Text()),
                server_default=_JSON_OBJECT_DEFAULT,
                nullable=False,
            ),
            sa.CheckConstraint(
                "to_status IN ('research', 'rejected', 'shadow', 'practice', 'retired')",
                name=op.f("ck_portfolio_lifecycle_events_lifecycle_to_status_check"),
            ),
        )
        op.create_index(
            "ix_portfolio_lifecycle_events_model_spec_id_ts",
            "portfolio_lifecycle_events",
            ["model_spec_id", "ts", "id"],
        )

    if not inspector.has_table("portfolio_research_runs"):
        op.create_table(
            "portfolio_research_runs",
            sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
            sa.Column("run_key", sa.String(length=128), nullable=False),
            sa.Column(
                "model_spec_id",
                sa.BigInteger(),
                sa.ForeignKey("portfolio_model_specs.id"),
                nullable=False,
            ),
            sa.Column(
                "created_ts",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("started_ts", sa.DateTime(timezone=True), nullable=True),
            sa.Column("finished_ts", sa.DateTime(timezone=True), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("data_fingerprint", sa.String(length=128), nullable=False),
            sa.Column("code_revision", sa.String(length=128), nullable=False),
            sa.Column("split_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column(
                "assumptions_json",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=False,
            ),
            sa.Column("metrics_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column(
                "diagnostics_json",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=True,
            ),
            sa.Column("failure_reason", sa.Text(), nullable=True),
            sa.UniqueConstraint("run_key", name=op.f("uq_portfolio_research_runs_run_key")),
            sa.CheckConstraint(
                "status IN ('pending', 'running', 'passed', 'failed', 'error')",
                name=op.f("ck_portfolio_research_runs_portfolio_research_runs_status_check"),
            ),
        )
        op.create_index(
            "ix_portfolio_research_runs_model_spec_id_created_ts",
            "portfolio_research_runs",
            ["model_spec_id", "created_ts"],
        )

    if not inspector.has_table("portfolio_paper_runs"):
        op.create_table(
            "portfolio_paper_runs",
            sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
            sa.Column("run_key", sa.String(length=128), nullable=False),
            sa.Column(
                "model_spec_id",
                sa.BigInteger(),
                sa.ForeignKey("portfolio_model_specs.id"),
                nullable=False,
            ),
            sa.Column(
                "research_run_id",
                sa.BigInteger(),
                sa.ForeignKey("portfolio_research_runs.id"),
                nullable=False,
            ),
            sa.Column(
                "created_ts",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("started_ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("ended_ts", sa.DateTime(timezone=True), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("initial_nav", sa.Numeric(20, 8), nullable=False),
            sa.Column("state_version", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("last_decision_ts", sa.DateTime(timezone=True), nullable=True),
            sa.Column("state_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.UniqueConstraint("run_key", name=op.f("uq_portfolio_paper_runs_run_key")),
            sa.CheckConstraint(
                "status IN ('shadow', 'stopped', 'promoted', 'failed')",
                name=op.f("ck_portfolio_paper_runs_portfolio_paper_runs_status_check"),
            ),
        )
        op.create_index(
            "ix_portfolio_paper_runs_model_spec_id_created_ts",
            "portfolio_paper_runs",
            ["model_spec_id", "created_ts"],
        )

    if not inspector.has_table("portfolio_decisions"):
        op.create_table(
            "portfolio_decisions",
            sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
            sa.Column(
                "paper_run_id",
                sa.BigInteger(),
                sa.ForeignKey("portfolio_paper_runs.id"),
                nullable=False,
            ),
            sa.Column("decision_key", sa.String(length=256), nullable=False),
            sa.Column("asof_ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("input_hash", sa.String(length=64), nullable=False),
            sa.Column("checkpoint_hash", sa.String(length=64), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("target_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column(
                "diagnostics_json",
                postgresql.JSONB(astext_type=sa.Text()),
                server_default=_JSON_OBJECT_DEFAULT,
                nullable=False,
            ),
            sa.Column(
                "created_ts",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.UniqueConstraint(
                "paper_run_id",
                "decision_key",
                name="portfolio_decisions_paper_run_id_decision_key_key",
            ),
            sa.CheckConstraint(
                "status IN ('target', 'skipped')",
                name=op.f("ck_portfolio_decisions_portfolio_decisions_status_check"),
            ),
        )
        op.create_index(
            "ix_portfolio_decisions_paper_run_id_asof_ts",
            "portfolio_decisions",
            ["paper_run_id", "asof_ts"],
        )

    if not inspector.has_table("portfolio_fills"):
        op.create_table(
            "portfolio_fills",
            sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
            sa.Column(
                "paper_run_id",
                sa.BigInteger(),
                sa.ForeignKey("portfolio_paper_runs.id"),
                nullable=False,
            ),
            sa.Column(
                "decision_id",
                sa.BigInteger(),
                sa.ForeignKey("portfolio_decisions.id"),
                nullable=True,
            ),
            sa.Column("fill_key", sa.String(length=256), nullable=False),
            sa.Column("instrument", sa.String(length=32), nullable=False),
            sa.Column("side", sa.String(length=8), nullable=False),
            sa.Column("units", sa.Numeric(20, 8), nullable=False),
            sa.Column("price", sa.Numeric(18, 8), nullable=False),
            sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("spread_cost", sa.Numeric(20, 8), nullable=False),
            sa.Column("slippage_cost", sa.Numeric(20, 8), nullable=False),
            sa.Column("commission", sa.Numeric(20, 8), nullable=False),
            sa.Column("realized_pnl", sa.Numeric(20, 8), nullable=False),
            sa.Column("quote_home_conversion", sa.Numeric(18, 8), nullable=False),
            sa.Column("reason", sa.String(length=64), nullable=False),
            sa.Column(
                "metadata_json",
                postgresql.JSONB(astext_type=sa.Text()),
                server_default=_JSON_OBJECT_DEFAULT,
                nullable=False,
            ),
            sa.UniqueConstraint(
                "paper_run_id",
                "fill_key",
                name="portfolio_fills_paper_run_id_fill_key_key",
            ),
            sa.CheckConstraint(
                "side IN ('buy', 'sell')",
                name=op.f("ck_portfolio_fills_portfolio_fills_side_check"),
            ),
        )
        op.create_index(
            "ix_portfolio_fills_paper_run_id_ts",
            "portfolio_fills",
            ["paper_run_id", "ts"],
        )

    if not inspector.has_table("portfolio_financing_events"):
        op.create_table(
            "portfolio_financing_events",
            sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
            sa.Column(
                "paper_run_id",
                sa.BigInteger(),
                sa.ForeignKey("portfolio_paper_runs.id"),
                nullable=False,
            ),
            sa.Column("event_key", sa.String(length=256), nullable=False),
            sa.Column("instrument", sa.String(length=32), nullable=False),
            sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("amount", sa.Numeric(20, 8), nullable=False),
            sa.Column("quote_home_conversion", sa.Numeric(18, 8), nullable=False),
            sa.Column("source_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.UniqueConstraint(
                "paper_run_id",
                "event_key",
                name="portfolio_financing_events_paper_run_id_event_key_key",
            ),
        )
        op.create_index(
            "ix_portfolio_financing_events_paper_run_id_ts",
            "portfolio_financing_events",
            ["paper_run_id", "ts"],
        )

    if not inspector.has_table("portfolio_snapshots"):
        op.create_table(
            "portfolio_snapshots",
            sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
            sa.Column(
                "paper_run_id",
                sa.BigInteger(),
                sa.ForeignKey("portfolio_paper_runs.id"),
                nullable=False,
            ),
            sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("nav", sa.Numeric(20, 8), nullable=False),
            sa.Column("cash", sa.Numeric(20, 8), nullable=False),
            sa.Column("unrealized_pnl", sa.Numeric(20, 8), nullable=False),
            sa.Column("gross_exposure", sa.Numeric(20, 8), nullable=False),
            sa.Column("cumulative_cost", sa.Numeric(20, 8), nullable=False),
            sa.Column("positions_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("state_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.UniqueConstraint(
                "paper_run_id",
                "ts",
                name="portfolio_snapshots_paper_run_id_ts_key",
            ),
        )
        op.create_index(
            "ix_portfolio_snapshots_paper_run_id_ts",
            "portfolio_snapshots",
            ["paper_run_id", "ts"],
        )

    if not inspector.has_table("portfolio_rate_observations"):
        op.create_table(
            "portfolio_rate_observations",
            sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("observation_ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("published_ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("tenor", sa.String(length=32), nullable=False),
            sa.Column("rate", sa.Numeric(18, 10), nullable=False),
            sa.Column("source", sa.String(length=128), nullable=False),
            sa.Column("revision_key", sa.String(length=128), nullable=False),
            sa.Column(
                "ingested_ts",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.UniqueConstraint(
                "source",
                "currency",
                "observation_ts",
                "published_ts",
                "tenor",
                "revision_key",
                name="portfolio_rate_observations_point_in_time_key",
            ),
        )
        op.create_index(
            "ix_portfolio_rate_observations_currency_published_ts",
            "portfolio_rate_observations",
            ["currency", "published_ts"],
        )

    if not inspector.has_table("portfolio_forecasts"):
        op.create_table(
            "portfolio_forecasts",
            sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
            sa.Column(
                "model_spec_id",
                sa.BigInteger(),
                sa.ForeignKey("portfolio_model_specs.id"),
                nullable=False,
            ),
            sa.Column("model_name", sa.String(length=128), nullable=False),
            sa.Column("target_key", sa.String(length=64), nullable=False),
            sa.Column("asof_ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("horizon", sa.String(length=32), nullable=False),
            sa.Column("input_hash", sa.String(length=64), nullable=False),
            sa.Column("prediction", sa.Numeric(20, 10), nullable=False),
            sa.Column(
                "metadata_json",
                postgresql.JSONB(astext_type=sa.Text()),
                server_default=_JSON_OBJECT_DEFAULT,
                nullable=False,
            ),
            sa.Column(
                "created_ts",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.UniqueConstraint(
                "model_spec_id",
                "model_name",
                "target_key",
                "asof_ts",
                "horizon",
                name="portfolio_forecasts_identity_key",
            ),
        )

    if not inspector.has_table("portfolio_forecast_outcomes"):
        op.create_table(
            "portfolio_forecast_outcomes",
            sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
            sa.Column(
                "forecast_id",
                sa.BigInteger(),
                sa.ForeignKey("portfolio_forecasts.id"),
                nullable=False,
            ),
            sa.Column("realized", sa.Numeric(20, 10), nullable=False),
            sa.Column(
                "recorded_ts",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.UniqueConstraint(
                "forecast_id",
                name="portfolio_forecast_outcomes_forecast_id_key",
            ),
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table_name in (
        "portfolio_forecast_outcomes",
        "portfolio_forecasts",
        "portfolio_rate_observations",
        "portfolio_snapshots",
        "portfolio_financing_events",
        "portfolio_fills",
        "portfolio_decisions",
        "portfolio_paper_runs",
        "portfolio_research_runs",
        "portfolio_lifecycle_events",
        "portfolio_model_specs",
    ):
        if inspector.has_table(table_name):
            op.drop_table(table_name)
