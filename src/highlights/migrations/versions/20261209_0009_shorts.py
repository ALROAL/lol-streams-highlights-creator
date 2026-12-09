"""shorts: YouTube Shorts of games' best plays, and each game's biggest multi-kill

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-09 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("player_games", sa.Column("largest_multi_kill", sa.Integer(), nullable=True))
    op.execute(
        """
        update player_games pg set largest_multi_kill = (p->>'largestMultiKill')::int
        from matches m, jsonb_array_elements(m.details->'info'->'participants') p
        where m.match_id = pg.match_id and (p->>'participantId')::int = pg.participant_id
        """
    )
    op.create_table(
        "shorts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("player_game_id", sa.Integer(), nullable=False),
        sa.Column("t", sa.Double(), nullable=False),
        sa.Column("kills", sa.Integer(), nullable=False),
        sa.Column("start_s", sa.Double(), nullable=False),
        sa.Column("end_s", sa.Double(), nullable=False),
        sa.Column("picked_at", TS, nullable=False),
        sa.Column("slot_at", TS, nullable=True),
        sa.Column(
            "status",
            sa.Enum("picked", "running", "done", "failed", name="shortstatus"),
            nullable=False,
        ),
        sa.Column("path", sa.String(length=300), nullable=True),
        sa.Column("title", sa.String(length=100), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("layout", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("transcript", sa.Text(), nullable=True),
        sa.Column("duration_s", sa.Double(), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("make_s", sa.Double(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error", sa.String(length=300), nullable=True),
        sa.Column("started_at", TS, nullable=True),
        sa.Column("finished_at", TS, nullable=True),
        sa.Column(
            "review_status",
            postgresql.ENUM(name="reviewstatus", create_type=False),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("reviewed_at", TS, nullable=True),
        sa.Column("deleted_at", TS, nullable=True),
        sa.Column("created_at", TS, server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["player_game_id"],
            ["player_games.id"],
            name=op.f("fk_shorts_player_game_id_player_games"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_shorts")),
        sa.UniqueConstraint("player_game_id", "t", name=op.f("uq_shorts_player_game_id")),
    )
    op.create_index(op.f("ix_shorts_slot_at"), "shorts", ["slot_at"])
    op.add_column("youtube_videos", sa.Column("short_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        op.f("fk_youtube_videos_short_id_shorts"),
        "youtube_videos",
        "shorts",
        ["short_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_unique_constraint(op.f("uq_youtube_videos_short_id"), "youtube_videos", ["short_id"])


def downgrade() -> None:
    op.drop_constraint(op.f("uq_youtube_videos_short_id"), "youtube_videos", type_="unique")
    op.drop_constraint(
        op.f("fk_youtube_videos_short_id_shorts"), "youtube_videos", type_="foreignkey"
    )
    op.drop_column("youtube_videos", "short_id")
    op.drop_index(op.f("ix_shorts_slot_at"), table_name="shorts")
    op.drop_table("shorts")
    sa.Enum(name="shortstatus").drop(op.get_bind(), checkfirst=True)
    op.drop_column("player_games", "largest_multi_kill")
