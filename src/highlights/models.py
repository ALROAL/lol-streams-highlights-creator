"""Database tables.

streamers ─< riot_accounts ─< player_games >─ matches

A streamer can have many Riot accounts, each on its own platform (euw1, kr, ...).
A match can involve several tracked accounts, e.g. two streamers in the same game, so each
tracked player in a match gets its own player_games row.
"""

import enum
from datetime import datetime
from typing import Any

from sqlalchemy import (
    DateTime,
    Enum,
    ForeignKey,
    Index,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)
    type_annotation_map = {  # noqa: RUF012
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
        list[dict[str, Any]]: JSONB,
    }


class AccountStatus(enum.StrEnum):
    CANDIDATE = "candidate"  # might be theirs; not yet seen on stream
    CONFIRMED = "confirmed"  # their games line up with their streams
    REJECTED = "rejected"  # not theirs; ignored by sync


class AccountSource(enum.StrEnum):
    MANUAL = "manual"  # added by hand
    WEB = "web"  # found on a stats site
    STREAM = "stream"  # spotted on their stream


def _enum(cls: type[enum.Enum]) -> Enum:
    return Enum(cls, name=cls.__name__.lower(), values_callable=lambda e: [m.value for m in e])


class Streamer(Base):
    __tablename__ = "streamers"

    id: Mapped[int] = mapped_column(primary_key=True)
    twitch_login: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str] = mapped_column(String(64))
    twitch_user_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    accounts: Mapped[list["RiotAccount"]] = relationship(
        back_populates="streamer", order_by="RiotAccount.id"
    )

    def __repr__(self) -> str:
        return f"<Streamer {self.twitch_login}>"


class RiotAccount(Base):
    __tablename__ = "riot_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    streamer_id: Mapped[int] = mapped_column(ForeignKey("streamers.id", ondelete="CASCADE"))
    puuid: Mapped[str] = mapped_column(String(78), unique=True)
    game_name: Mapped[str] = mapped_column(String(64))
    tag_line: Mapped[str] = mapped_column(String(16))
    # When game_name/tag_line were last known to be current. Riot IDs can be renamed, and only
    # a newer game may update them.
    name_seen_at: Mapped[datetime] = mapped_column(server_default=func.now())
    platform: Mapped[str] = mapped_column(String(8))
    status: Mapped[AccountStatus] = mapped_column(
        _enum(AccountStatus), default=AccountStatus.CANDIDATE
    )
    source: Mapped[AccountSource] = mapped_column(
        _enum(AccountSource), default=AccountSource.MANUAL
    )
    notes: Mapped[str | None] = mapped_column(Text)
    last_synced_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    streamer: Mapped[Streamer] = relationship(back_populates="accounts")
    games: Mapped[list["PlayerGame"]] = relationship(back_populates="account")

    __table_args__ = (Index(None, "streamer_id"),)

    @property
    def riot_id(self) -> str:
        return f"{self.game_name}#{self.tag_line}"

    def __repr__(self) -> str:
        return f"<RiotAccount {self.riot_id} {self.platform} {self.status}>"


class Match(Base):
    __tablename__ = "matches"

    match_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    platform: Mapped[str] = mapped_column(String(8))
    queue_id: Mapped[int]
    game_version: Mapped[str] = mapped_column(String(32))
    started_at: Mapped[datetime]
    ended_at: Mapped[datetime]
    duration_s: Mapped[int]
    # Raw Riot JSON, loaded only when accessed (details ~80 KB, timeline ~700 KB).
    details: Mapped[dict[str, Any]] = mapped_column(deferred=True)
    # Only fetched for games that may become videos.
    timeline: Mapped[dict[str, Any] | None] = mapped_column(deferred=True)
    fetched_at: Mapped[datetime] = mapped_column(server_default=func.now())

    players: Mapped[list["PlayerGame"]] = relationship(back_populates="match")

    __table_args__ = (Index(None, "started_at"),)


class PlayerGame(Base):
    """One tracked account's side of a match: what they played and how it went."""

    __tablename__ = "player_games"

    id: Mapped[int] = mapped_column(primary_key=True)
    match_id: Mapped[str] = mapped_column(ForeignKey("matches.match_id", ondelete="CASCADE"))
    account_id: Mapped[int] = mapped_column(ForeignKey("riot_accounts.id", ondelete="CASCADE"))
    participant_id: Mapped[int]
    champion: Mapped[str] = mapped_column(String(32))
    position: Mapped[str] = mapped_column(String(16))
    win: Mapped[bool]
    kills: Mapped[int]
    deaths: Mapped[int]
    assists: Mapped[int]
    score: Mapped[float]
    skip_reason: Mapped[str | None] = mapped_column(String(64))
    # [{"kind": "KILL", "t": 312.5, "detail": null}, ...]; null until the timeline is read.
    moments: Mapped[list[dict[str, Any]] | None]

    match: Mapped[Match] = relationship(back_populates="players")
    account: Mapped[RiotAccount] = relationship(back_populates="games")

    __table_args__ = (
        UniqueConstraint("match_id", "account_id"),
        Index(None, "account_id"),
    )
