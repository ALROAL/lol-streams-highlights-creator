"""youtube: the connected channel, uploads and their daily statistics

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-08 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

upload_status = sa.Enum("queued", "uploading", "uploaded", "failed", name="uploadstatus")
NOW = sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "youtube_accounts",
        sa.Column("channel_id", sa.String(length=32), nullable=False),
        sa.Column("title", sa.String(length=100), nullable=False),
        sa.Column("handle", sa.String(length=100), nullable=True),
        sa.Column("thumbnail_url", sa.String(length=300), nullable=True),
        sa.Column("refresh_token", sa.Text(), nullable=False),
        sa.Column("scopes", sa.Text(), nullable=False),
        sa.Column("auth_error", sa.String(length=300), nullable=True),
        sa.Column("subscriber_count", sa.BigInteger(), nullable=True),
        sa.Column("view_count", sa.BigInteger(), nullable=True),
        sa.Column("video_count", sa.Integer(), nullable=True),
        sa.Column("playlists", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("reach_job_id", sa.String(length=64), nullable=True),
        sa.Column("reach_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stats_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("connected_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.PrimaryKeyConstraint("channel_id", name=op.f("pk_youtube_accounts")),
    )

    op.create_table(
        "youtube_videos",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("render_id", sa.Integer(), nullable=True),
        sa.Column("channel_id", sa.String(length=32), nullable=False),
        sa.Column("video_id", sa.String(length=16), nullable=True),
        sa.Column("status", upload_status, nullable=False),
        sa.Column("privacy", sa.String(length=16), nullable=False),
        sa.Column("publish_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("title", sa.String(length=100), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("tags", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("session_url", sa.Text(), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("sent_bytes", sa.BigInteger(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error", sa.String(length=300), nullable=True),
        sa.Column("thumbnail_error", sa.String(length=300), nullable=True),
        sa.Column("thumbnail_set_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("playlist_id", sa.String(length=64), nullable=True),
        sa.Column("queued_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("yt_status", sa.String(length=16), nullable=True),
        sa.Column("yt_problem", sa.String(length=100), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("views", sa.BigInteger(), nullable=True),
        sa.Column("likes", sa.Integer(), nullable=True),
        sa.Column("comments", sa.Integer(), nullable=True),
        sa.Column("minutes_watched", sa.Float(), nullable=True),
        sa.Column("avg_view_s", sa.Float(), nullable=True),
        sa.Column("avg_view_pct", sa.Float(), nullable=True),
        sa.Column("subscribers_gained", sa.Integer(), nullable=True),
        sa.Column("shares", sa.Integer(), nullable=True),
        sa.Column("impressions", sa.BigInteger(), nullable=True),
        sa.Column("ctr", sa.Float(), nullable=True),
        sa.Column("retention", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("retention_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("analytics_until", sa.Date(), nullable=True),
        sa.Column("stats_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["render_id"],
            ["renders.id"],
            name=op.f("fk_youtube_videos_render_id_renders"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_youtube_videos")),
        sa.UniqueConstraint("render_id", name=op.f("uq_youtube_videos_render_id")),
        sa.UniqueConstraint("video_id", name=op.f("uq_youtube_videos_video_id")),
    )

    op.create_table(
        "youtube_video_days",
        sa.Column("youtube_video_id", sa.Integer(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("views", sa.Integer(), nullable=True),
        sa.Column("minutes_watched", sa.Float(), nullable=True),
        sa.Column("avg_view_s", sa.Float(), nullable=True),
        sa.Column("avg_view_pct", sa.Float(), nullable=True),
        sa.Column("likes", sa.Integer(), nullable=True),
        sa.Column("subscribers_gained", sa.Integer(), nullable=True),
        sa.Column("shares", sa.Integer(), nullable=True),
        sa.Column("comments", sa.Integer(), nullable=True),
        sa.Column("impressions", sa.Integer(), nullable=True),
        sa.Column("ctr", sa.Float(), nullable=True),
        sa.ForeignKeyConstraint(
            ["youtube_video_id"],
            ["youtube_videos.id"],
            name=op.f("fk_youtube_video_days_youtube_video_id_youtube_videos"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("youtube_video_id", "day", name=op.f("pk_youtube_video_days")),
    )


def downgrade() -> None:
    op.drop_table("youtube_video_days")
    op.drop_table("youtube_videos")
    upload_status.drop(op.get_bind(), checkfirst=True)
    op.drop_table("youtube_accounts")
