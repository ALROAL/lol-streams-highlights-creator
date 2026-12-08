"""picks and cleanup: the games chosen for a video and their publish time, and when files
were deleted to save space

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-08 22:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("player_games", sa.Column("picked_at", TS, nullable=True))
    op.add_column("player_games", sa.Column("slot_at", TS, nullable=True))
    op.create_index(op.f("ix_player_games_picked_at"), "player_games", ["picked_at"])
    op.add_column("downloads", sa.Column("deleted_at", TS, nullable=True))
    op.add_column("renders", sa.Column("deleted_at", TS, nullable=True))
    # Videos approved before picking existed count as picks (for the streamer and role mix).
    op.execute(
        """
        update player_games pg set picked_at = r.created_at, slot_at = y.publish_at
        from renders r left join youtube_videos y on y.render_id = r.id
        where r.player_game_id = pg.id and r.review_status = 'approved'
        """
    )


def downgrade() -> None:
    op.drop_column("renders", "deleted_at")
    op.drop_column("downloads", "deleted_at")
    op.drop_index(op.f("ix_player_games_picked_at"), table_name="player_games")
    op.drop_column("player_games", "slot_at")
    op.drop_column("player_games", "picked_at")
