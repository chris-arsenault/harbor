"""Persist point-in-time broker instrument financing vintages.

Revision ID: 0012_broker_financing
Revises: 0011_single_active_shadow
Create Date: 2026-07-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012_broker_financing"
down_revision: str | None = "0011_single_active_shadow"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("portfolio_financing_observations"):
        op.create_table(
            "portfolio_financing_observations",
            sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
            sa.Column("instrument", sa.String(length=32), nullable=False),
            sa.Column("observation_ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("published_ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("long_rate", sa.Numeric(precision=18, scale=10), nullable=False),
            sa.Column("short_rate", sa.Numeric(18, 10), nullable=False),
            sa.Column(
                "financing_days_json",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=False,
            ),
            sa.Column("source", sa.String(length=128), nullable=False),
            sa.Column("revision_key", sa.String(length=128), nullable=False),
            sa.Column(
                "ingested_ts",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id", name="pk_portfolio_financing_observations"),
            sa.UniqueConstraint(
                "source",
                "instrument",
                "observation_ts",
                "published_ts",
                "revision_key",
                name="portfolio_financing_observations_point_in_time_key",
            ),
        )
    index_name = "ix_portfolio_financing_observations_instrument_published_ts"
    indexes = {
        item["name"] for item in sa.inspect(bind).get_indexes("portfolio_financing_observations")
    }
    if index_name not in indexes:
        op.create_index(
            index_name,
            "portfolio_financing_observations",
            ["instrument", "published_ts"],
            unique=False,
        )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("portfolio_financing_observations"):
        op.drop_table("portfolio_financing_observations")
