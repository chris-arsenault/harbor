"""Allow at most one active portfolio shadow run per model specification.

Revision ID: 0011_single_active_shadow
Revises: 0010_variant_trade_recorded_time
Create Date: 2026-07-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_single_active_shadow"
down_revision: str | None = "0010_variant_trade_recorded_time"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX_NAME = "uq_portfolio_paper_runs_one_shadow_per_model"


def upgrade() -> None:
    # Do not silently retire or rewrite duplicate active runs. If historical
    # state violates the invariant, index creation fails and requires an
    # explicit, evidence-backed resolution.
    if _INDEX_NAME not in _index_names("portfolio_paper_runs"):
        op.create_index(
            _INDEX_NAME,
            "portfolio_paper_runs",
            ["model_spec_id"],
            unique=True,
            postgresql_where=sa.text("status = 'shadow'"),
        )


def downgrade() -> None:
    if _INDEX_NAME in _index_names("portfolio_paper_runs"):
        op.drop_index(_INDEX_NAME, table_name="portfolio_paper_runs")


def _index_names(table_name: str) -> set[str]:
    return {
        index["name"]
        for index in sa.inspect(op.get_bind()).get_indexes(table_name)
        if index["name"] is not None
    }
