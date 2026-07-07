"""Persist backend jobs and job events.

Revision ID: 0007_persisted_jobs
Revises: 0006_orderbook_positionbook
Create Date: 2026-07-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007_persisted_jobs"
down_revision: str | None = "0006_orderbook_positionbook"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("jobs"):
        op.create_table(
            "jobs",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("kind", sa.String(length=128), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("priority", sa.Integer(), server_default="0", nullable=False),
            sa.Column("dedupe_key", sa.String(length=256), nullable=True),
            sa.Column(
                "params_json",
                postgresql.JSONB(astext_type=sa.Text()),
                server_default="{}",
                nullable=False,
            ),
            sa.Column(
                "progress_json",
                postgresql.JSONB(astext_type=sa.Text()),
                server_default="{}",
                nullable=False,
            ),
            sa.Column("result_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("error_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column(
                "resource_json",
                postgresql.JSONB(astext_type=sa.Text()),
                server_default="{}",
                nullable=False,
            ),
            sa.Column("created_by", sa.String(length=128), nullable=True),
            sa.Column("worker_id", sa.String(length=128), nullable=True),
            sa.Column("related_type", sa.String(length=64), nullable=True),
            sa.Column("related_id", sa.String(length=128), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.CheckConstraint(
                "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')",
                name=op.f("ck_jobs_jobs_status_check"),
            ),
        )

    job_indexes = _index_names("jobs")
    if "ix_jobs_status_priority_created_at" not in job_indexes:
        op.create_index(
            "ix_jobs_status_priority_created_at",
            "jobs",
            ["status", "priority", "created_at"],
        )
    if "ix_jobs_kind_created_at" not in job_indexes:
        op.create_index("ix_jobs_kind_created_at", "jobs", ["kind", "created_at"])
    if "ix_jobs_dedupe_key" not in job_indexes:
        op.create_index("ix_jobs_dedupe_key", "jobs", ["dedupe_key"])

    inspector = sa.inspect(bind)
    if not inspector.has_table("job_events"):
        op.create_table(
            "job_events",
            sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
            sa.Column(
                "job_id",
                sa.String(length=36),
                sa.ForeignKey("jobs.id"),
                nullable=False,
            ),
            sa.Column(
                "ts",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("level", sa.String(length=32), nullable=False),
            sa.Column("event_type", sa.String(length=64), nullable=False),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column(
                "data_json",
                postgresql.JSONB(astext_type=sa.Text()),
                server_default="{}",
                nullable=False,
            ),
        )
    if "ix_job_events_job_id_ts" not in _index_names("job_events"):
        op.create_index("ix_job_events_job_id_ts", "job_events", ["job_id", "ts"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("job_events"):
        if "ix_job_events_job_id_ts" in _index_names("job_events"):
            op.drop_index("ix_job_events_job_id_ts", table_name="job_events")
        op.drop_table("job_events")

    inspector = sa.inspect(bind)
    if inspector.has_table("jobs"):
        job_indexes = _index_names("jobs")
        if "ix_jobs_dedupe_key" in job_indexes:
            op.drop_index("ix_jobs_dedupe_key", table_name="jobs")
        if "ix_jobs_kind_created_at" in job_indexes:
            op.drop_index("ix_jobs_kind_created_at", table_name="jobs")
        if "ix_jobs_status_priority_created_at" in job_indexes:
            op.drop_index("ix_jobs_status_priority_created_at", table_name="jobs")
        op.drop_table("jobs")


def _index_names(table_name: str) -> set[str]:
    return {
        index["name"]
        for index in sa.inspect(op.get_bind()).get_indexes(table_name)
        if index["name"] is not None
    }
