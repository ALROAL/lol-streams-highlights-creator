"""discovery: broadcast chapters and unknown games

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-07 17:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "vods", sa.Column("chapters", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    op.add_column("vods", sa.Column("scanned_until_s", sa.Double(), nullable=True))
    op.create_table(
        "unknown_games",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("vod_id", sa.String(length=20), nullable=False),
        sa.Column("zero_s", sa.Double(), nullable=False),
        sa.Column("last_seen_s", sa.Double(), nullable=False),
        sa.Column("readings", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("screenshots", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "status",
            sa.Enum("open", "resolved", "ignored", name="unknownstatus"),
            nullable=False,
        ),
        sa.Column("match_id", sa.String(length=32), nullable=True),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["riot_accounts.id"],
            name=op.f("fk_unknown_games_account_id_riot_accounts"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["vod_id"],
            ["vods.id"],
            name=op.f("fk_unknown_games_vod_id_vods"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_unknown_games")),
    )
    op.create_index(op.f("ix_unknown_games_vod_id"), "unknown_games", ["vod_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_unknown_games_vod_id"), table_name="unknown_games")
    op.drop_table("unknown_games")
    sa.Enum(name="unknownstatus").drop(op.get_bind(), checkfirst=True)
    op.drop_column("vods", "scanned_until_s")
    op.drop_column("vods", "chapters")
