"""Streamers on Kick: each streamer's platform, and room for Kick's broadcast ids
("kick-" + a uuid) where broadcasts are referenced.

Revision ID: 0011
Revises: 0010
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

VOD_COLUMNS = [
    ("vods", "id"),
    ("player_games", "vod_id"),
    ("downloads", "vod_id"),
    ("unknown_games", "vod_id"),
]


def upgrade() -> None:
    op.add_column(
        "streamers",
        sa.Column("platform", sa.String(16), nullable=False, server_default="twitch"),
    )
    for table, column in VOD_COLUMNS:
        op.alter_column(table, column, type_=sa.String(64), existing_type=sa.String(20))


def downgrade() -> None:
    for table, column in VOD_COLUMNS:
        op.alter_column(table, column, type_=sa.String(20), existing_type=sa.String(64))
    op.drop_column("streamers", "platform")
