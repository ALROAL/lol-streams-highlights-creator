"""Add game recap Shorts alongside play Shorts.

Revision ID: 0010
Revises: 0009
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    short_kind = postgresql.ENUM("play", "recap", name="shortkind")
    short_kind.create(op.get_bind(), checkfirst=True)
    op.add_column(
        "shorts",
        sa.Column("kind", short_kind, nullable=False, server_default="play"),
    )
    op.add_column(
        "shorts",
        sa.Column("intervals", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.drop_constraint("uq_shorts_player_game_id", "shorts", type_="unique")
    op.create_unique_constraint(
        "uq_shorts_player_game_kind_t", "shorts", ["player_game_id", "kind", "t"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_shorts_player_game_kind_t", "shorts", type_="unique")
    op.create_unique_constraint("uq_shorts_player_game_id", "shorts", ["player_game_id", "t"])
    op.drop_column("shorts", "intervals")
    op.drop_column("shorts", "kind")
    postgresql.ENUM(name="shortkind").drop(op.get_bind(), checkfirst=True)
