"""downloads

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-07 16:40:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "downloads",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("player_game_id", sa.Integer(), nullable=False),
        sa.Column("vod_id", sa.String(length=20), nullable=False),
        sa.Column(
            "status",
            sa.Enum("running", "done", "failed", name="downloadstatus"),
            nullable=False,
        ),
        sa.Column("path", sa.String(length=300), nullable=False),
        sa.Column("vod_start_s", sa.Double(), nullable=True),
        sa.Column("vod_end_s", sa.Double(), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("game_zero_s", sa.Double(), nullable=True),
        sa.Column("zero_checked", sa.Boolean(), nullable=False),
        sa.Column("muted_s", sa.Double(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error", sa.String(length=300), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["player_game_id"],
            ["player_games.id"],
            name=op.f("fk_downloads_player_game_id_player_games"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["vod_id"],
            ["vods.id"],
            name=op.f("fk_downloads_vod_id_vods"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_downloads")),
        sa.UniqueConstraint("player_game_id", name=op.f("uq_downloads_player_game_id")),
    )
    op.create_index(op.f("ix_downloads_vod_id"), "downloads", ["vod_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_downloads_vod_id"), table_name="downloads")
    op.drop_table("downloads")
    sa.Enum(name="downloadstatus").drop(op.get_bind(), checkfirst=True)
