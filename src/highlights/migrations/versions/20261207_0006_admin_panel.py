"""admin panel: jobs, app_settings, video review

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-07 20:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

review_status = sa.Enum("pending", "approved", "rejected", name="reviewstatus")
job_status = sa.Enum("queued", "running", "done", "failed", "cancelled", name="jobstatus")


def upgrade() -> None:
    review_status.create(op.get_bind(), checkfirst=True)
    op.add_column(
        "renders",
        sa.Column("review_status", review_status, server_default="pending", nullable=False),
    )
    op.add_column("renders", sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("renders", sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "jobs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("command", sa.String(length=32), nullable=False),
        sa.Column("args", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("lane", sa.String(length=16), nullable=False),
        sa.Column("status", job_status, nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("after_id", sa.Integer(), nullable=True),
        sa.Column("progress", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("log", sa.Text(), nullable=False),
        sa.Column("exit_code", sa.Integer(), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["after_id"], ["jobs.id"], name=op.f("fk_jobs_after_id_jobs"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_jobs")),
    )
    op.create_index(op.f("ix_jobs_status"), "jobs", ["status", "lane"])

    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_app_settings")),
    )


def downgrade() -> None:
    op.drop_table("app_settings")
    op.drop_index(op.f("ix_jobs_status"), table_name="jobs")
    op.drop_table("jobs")
    job_status.drop(op.get_bind(), checkfirst=True)
    op.drop_column("renders", "edited_at")
    op.drop_column("renders", "reviewed_at")
    op.drop_column("renders", "review_status")
    review_status.drop(op.get_bind(), checkfirst=True)
