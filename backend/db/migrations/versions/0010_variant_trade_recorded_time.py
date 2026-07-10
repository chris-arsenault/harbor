"""Track server-recorded time for non-backfillable variant evidence.

Revision ID: 0010_variant_trade_recorded_time
Revises: 0009_portfolio_research_pipeline
Create Date: 2026-07-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_variant_trade_recorded_time"
down_revision: str | None = "0009_portfolio_research_pipeline"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("variant_trades")}
    if "recorded_ts" not in columns:
        op.add_column(
            "variant_trades",
            sa.Column(
                "recorded_ts",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )


def downgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("variant_trades")}
    if "recorded_ts" in columns:
        op.drop_column("variant_trades", "recorded_ts")
