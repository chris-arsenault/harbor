"""Persist complete bid/ask OHLC components on candles.

Revision ID: 0008_candle_bid_ask_ohlc
Revises: 0007_persisted_jobs
Create Date: 2026-07-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_candle_bid_ask_ohlc"
down_revision: str | None = "0007_persisted_jobs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("bid_o", "bid_c", "ask_o", "ask_c")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = _column_names(inspector, "candles")
    for name in _COLUMNS:
        if name not in existing:
            # Nullable by design: candles written before this revision retain
            # midpoint/high-low fallback behavior until a repair import fills
            # the newly available components.
            op.add_column("candles", sa.Column(name, sa.Numeric(18, 8), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = _column_names(inspector, "candles")
    for name in reversed(_COLUMNS):
        if name in existing:
            op.drop_column("candles", name)


def _column_names(inspector: sa.Inspector, table_name: str) -> set[str]:
    return {column["name"] for column in inspector.get_columns(table_name)}
