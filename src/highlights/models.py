"""Database tables.

streamers ─< riot_accounts ─< player_games >─ matches
streamers ─< vods ─< player_games ─ downloads
                         player_games ─ renders (the highlight video)
                         player_games ─< shorts (YouTube Shorts of its best plays)
             vods ─< unknown_games (games on stream no known account explains)
                renders, shorts ─ youtube_videos ─< youtube_video_days
youtube_accounts (the connected channel)
jobs (commands run by the worker for the admin panel), app_settings (the panel's settings)

A streamer can have many Riot accounts, each on its own platform (euw1, kr, ...).
A match can involve several tracked accounts, e.g. two streamers in the same game, so each
tracked player in a match gets its own player_games row, placed in that streamer's
broadcast (vod) and possibly downloaded.
"""

import enum
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import (
    BigInteger,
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

from highlights.platforms import NAMES as PLATFORM_NAMES
from highlights.platforms import TWITCH, channel_url, vod_link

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


class OffsetSource(enum.StrEnum):
    TIMESTAMPS = "timestamps"  # estimated from Riot and Twitch start times
    CLOCK = "clock"  # checked against the in-game clock on screen


class DownloadStatus(enum.StrEnum):
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class RenderStatus(enum.StrEnum):
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class ReviewStatus(enum.StrEnum):
    PENDING = "pending"  # rendered, not looked at yet
    APPROVED = "approved"  # ready to upload
    REJECTED = "rejected"  # not to be uploaded


class JobStatus(enum.StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class UnknownStatus(enum.StrEnum):
    OPEN = "open"  # no known account explains it yet
    RESOLVED = "resolved"  # matched to a game of one of the streamer's accounts
    IGNORED = "ignored"  # e.g. a replay or someone else's game on screen


class ShortStatus(enum.StrEnum):
    PICKED = "picked"  # chosen for a publish time, not made yet
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class ShortKind(enum.StrEnum):
    PLAY = "play"
    RECAP = "recap"


class UploadStatus(enum.StrEnum):
    QUEUED = "queued"  # waiting for the upload job
    UPLOADING = "uploading"  # being sent; a new job resumes where it stopped
    UPLOADED = "uploaded"  # on YouTube
    FAILED = "failed"


def _enum(cls: type[enum.Enum]) -> Enum:
    return Enum(cls, name=cls.__name__.lower(), values_callable=lambda e: [m.value for m in e])


class Streamer(Base):
    __tablename__ = "streamers"

    id: Mapped[int] = mapped_column(primary_key=True)
    # The channel's login on its platform (Twitch, or Kick's channel name), despite the name.
    twitch_login: Mapped[str] = mapped_column(String(64), unique=True)
    platform: Mapped[str] = mapped_column(String(16), default=TWITCH, server_default=TWITCH)
    display_name: Mapped[str] = mapped_column(String(64))
    twitch_user_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    active: Mapped[bool] = mapped_column(default=True)
    # The language they speak on stream ("en", "es"), for captions: the channel's if None.
    language: Mapped[str | None] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    accounts: Mapped[list["RiotAccount"]] = relationship(
        back_populates="streamer", order_by="RiotAccount.id"
    )

    def __repr__(self) -> str:
        return f"<Streamer {self.twitch_login}>"

    @property
    def platform_name(self) -> str:
        return PLATFORM_NAMES.get(self.platform, self.platform)

    @property
    def channel_url(self) -> str:
        return channel_url(self.platform, self.twitch_login)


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
    largest_multi_kill: Mapped[int | None]  # 2 = a double kill (Riot's largestMultiKill)
    skip_reason: Mapped[str | None] = mapped_column(String(64))
    # [{"kind": "KILL", "t": 312.5, "detail": null}, ...]; null until the timeline is read.
    moments: Mapped[list[dict[str, Any]] | None]

    # Where the game is in the streamer's broadcast. vod_offset_s is the broadcast position
    # (seconds) of in-game 0:00: first estimated from timestamps, then corrected by reading
    # the in-game clock. stream_delay_s is how far the broadcast lags the real game.
    vod_id: Mapped[str | None] = mapped_column(ForeignKey("vods.id", ondelete="SET NULL"))
    # When the broadcasts were last searched for this game: null means never, so a game
    # without a vod_id is only "off stream" once this is set.
    placed_at: Mapped[datetime | None]
    vod_offset_s: Mapped[float | None]
    offset_source: Mapped[OffsetSource | None] = mapped_column(_enum(OffsetSource))
    stream_delay_s: Mapped[float | None]
    vod_checked_at: Mapped[datetime | None]
    vod_error: Mapped[str | None] = mapped_column(String(200))

    # Chosen to become a video (services/picking.py), for the publish time slot_at: it
    # keeps that time free until the video is uploaded with it.
    picked_at: Mapped[datetime | None]
    slot_at: Mapped[datetime | None]

    match: Mapped[Match] = relationship(back_populates="players")
    account: Mapped[RiotAccount] = relationship(back_populates="games")
    vod: Mapped["Vod | None"] = relationship(back_populates="games")
    download: Mapped["Download | None"] = relationship(
        back_populates="player_game", passive_deletes=True
    )
    render: Mapped["Render | None"] = relationship(
        back_populates="player_game", passive_deletes=True
    )
    shorts: Mapped[list["Short"]] = relationship(back_populates="player_game", passive_deletes=True)

    __table_args__ = (
        UniqueConstraint("match_id", "account_id"),
        Index(None, "account_id"),
        Index(None, "vod_id"),
        Index(None, "picked_at"),
    )


class Vod(Base):
    """A past broadcast on Twitch (an "archive" video) or Kick."""

    __tablename__ = "vods"

    # Twitch's video id, or "kick-" + Kick's video uuid (platforms.py).
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    streamer_id: Mapped[int] = mapped_column(ForeignKey("streamers.id", ondelete="CASCADE"))
    stream_id: Mapped[str | None] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(300))
    started_at: Mapped[datetime]
    duration_s: Mapped[int]
    url: Mapped[str] = mapped_column(String(200))
    thumbnail_url: Mapped[str | None] = mapped_column(String(300))
    # Parts Twitch muted for copyrighted music: [{"offset": s, "duration": s}, ...]
    muted_segments: Mapped[list[dict[str, Any]]] = mapped_column(default=list)
    # Twitch chapters (the category shown): [{"start": s, "end": s, "title": "League of ..."}]
    chapters: Mapped[list[dict[str, Any]] | None]
    # Discovery has looked for unknown games up to this position.
    scanned_until_s: Mapped[float | None]
    last_seen_at: Mapped[datetime]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    streamer: Mapped[Streamer] = relationship()
    games: Mapped[list[PlayerGame]] = relationship(back_populates="vod")

    __table_args__ = (Index(None, "streamer_id", "started_at"),)

    @property
    def ended_at(self) -> datetime:
        return self.started_at + timedelta(seconds=self.duration_s)

    def link(self, t: float) -> str:
        """The broadcast at position t, for people."""
        return vod_link(self.id, t, self.streamer.twitch_login)

    def muted_overlap(self, start_s: float, end_s: float) -> float:
        """Seconds of [start_s, end_s] (broadcast positions) that Twitch muted."""
        total = 0.0
        for seg in self.muted_segments or []:
            a, b = seg["offset"], seg["offset"] + seg["duration"]
            total += max(0.0, min(b, end_s) - max(a, start_s))
        return total


class Download(Base):
    """A game cut from a broadcast and saved as an MP4 under the data directory."""

    __tablename__ = "downloads"

    id: Mapped[int] = mapped_column(primary_key=True)
    player_game_id: Mapped[int] = mapped_column(
        ForeignKey("player_games.id", ondelete="CASCADE"), unique=True
    )
    vod_id: Mapped[str] = mapped_column(ForeignKey("vods.id", ondelete="CASCADE"))
    status: Mapped[DownloadStatus] = mapped_column(_enum(DownloadStatus))
    path: Mapped[str] = mapped_column(String(300))  # relative to the data directory
    # Broadcast positions (seconds) the file covers.
    vod_start_s: Mapped[float | None]
    vod_end_s: Mapped[float | None]
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    # Position of in-game 0:00 in the file, and whether the clock in the file confirmed it.
    game_zero_s: Mapped[float | None]
    zero_checked: Mapped[bool] = mapped_column(default=False)
    muted_s: Mapped[float] = mapped_column(default=0.0)  # seconds Twitch muted in the file
    attempts: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(String(300))
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # The file was deleted to save space (services/cleanup.py); the row stays.
    deleted_at: Mapped[datetime | None]

    player_game: Mapped[PlayerGame] = relationship(back_populates="download")
    vod: Mapped[Vod] = relationship()

    __table_args__ = (Index(None, "vod_id"),)

    @property
    def duration_s(self) -> float | None:
        if self.vod_start_s is None or self.vod_end_s is None:
            return None
        return self.vod_end_s - self.vod_start_s


class Render(Base):
    """A game's highlight video, ready to upload: the video, its thumbnail and its text."""

    __tablename__ = "renders"

    id: Mapped[int] = mapped_column(primary_key=True)
    player_game_id: Mapped[int] = mapped_column(
        ForeignKey("player_games.id", ondelete="CASCADE"), unique=True
    )
    status: Mapped[RenderStatus] = mapped_column(_enum(RenderStatus))
    # Paths relative to the data directory.
    path: Mapped[str] = mapped_column(String(300))
    thumbnail_path: Mapped[str | None] = mapped_column(String(300))
    title: Mapped[str] = mapped_column(String(100))  # YouTube allows 100 characters
    description: Mapped[str] = mapped_column(Text)
    # The cuts, in positions of the downloaded file:
    # [{"start": s, "end": s, "moments": ["KILL", ...], "shift": s}, ...]
    clips: Mapped[list[dict[str, Any]]] = mapped_column(default=list)
    duration_s: Mapped[float | None]
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    encode_s: Mapped[float | None]  # how long encoding took
    attempts: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(String(300))
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # Review in the admin panel, before upload.
    review_status: Mapped[ReviewStatus] = mapped_column(
        _enum(ReviewStatus), default=ReviewStatus.PENDING, server_default=ReviewStatus.PENDING
    )
    reviewed_at: Mapped[datetime | None]
    # Set when the title or description was edited by hand: rendering again keeps them.
    edited_at: Mapped[datetime | None]
    # The video file was deleted to save space (services/cleanup.py); the thumbnail stays.
    deleted_at: Mapped[datetime | None]

    player_game: Mapped[PlayerGame] = relationship(back_populates="render")
    youtube: Mapped["YouTubeVideo | None"] = relationship(back_populates="render")


class Short(Base):
    """A YouTube Short of one of a game's plays (services/shorts.py), from its pick for a
    publish time to the video, ready to upload."""

    __tablename__ = "shorts"

    id: Mapped[int] = mapped_column(primary_key=True)
    player_game_id: Mapped[int] = mapped_column(ForeignKey("player_games.id", ondelete="CASCADE"))
    kind: Mapped[ShortKind] = mapped_column(_enum(ShortKind), default=ShortKind.PLAY)
    intervals: Mapped[list[dict[str, float]] | None] = mapped_column(JSONB)
    # The play: its last kill and how many, and the part of the game shown (in-game s).
    t: Mapped[float]
    kills: Mapped[int]
    start_s: Mapped[float]
    end_s: Mapped[float]
    # Picked for the publish time slot_at, which it keeps until it's uploaded with it;
    # null once given up.
    picked_at: Mapped[datetime]
    slot_at: Mapped[datetime | None]
    status: Mapped[ShortStatus] = mapped_column(_enum(ShortStatus))
    path: Mapped[str | None] = mapped_column(String(300))  # relative to the data directory
    title: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text)
    # Where the webcam, its face, the HUD and the score panel are on the screen (1080p):
    # {"cam": [x, y, w, h], "face": [...], "hud": [...] or null, "score": ..., "share": 0.9}
    layout: Mapped[dict[str, Any] | None]
    transcript: Mapped[str | None] = mapped_column(Text)  # the captions' words
    duration_s: Mapped[float | None]
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    make_s: Mapped[float | None]  # how long making it took
    attempts: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(String(300))
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    review_status: Mapped[ReviewStatus] = mapped_column(
        _enum(ReviewStatus), default=ReviewStatus.PENDING, server_default=ReviewStatus.PENDING
    )
    reviewed_at: Mapped[datetime | None]
    # The file was deleted to save space (services/cleanup.py).
    deleted_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    player_game: Mapped[PlayerGame] = relationship(back_populates="shorts")
    youtube: Mapped["YouTubeVideo | None"] = relationship(back_populates="short")

    __table_args__ = (
        UniqueConstraint("player_game_id", "kind", "t", name="uq_shorts_player_game_kind_t"),
        Index(None, "slot_at"),
    )


class YouTubeAccount(Base):
    """The YouTube channel the panel uploads to, and the access Google gave for it."""

    __tablename__ = "youtube_accounts"

    channel_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    title: Mapped[str] = mapped_column(String(100))
    handle: Mapped[str | None] = mapped_column(String(100))  # "@shimmeraddict"
    thumbnail_url: Mapped[str | None] = mapped_column(String(300))
    # Makes the hour-long access tokens; hidden in the panel's Database pages.
    refresh_token: Mapped[str] = mapped_column(Text)
    scopes: Mapped[str] = mapped_column(Text)
    # Set when Google refuses the refresh token: the channel must be connected again.
    auth_error: Mapped[str | None] = mapped_column(String(300))
    subscriber_count: Mapped[int | None] = mapped_column(BigInteger)
    view_count: Mapped[int | None] = mapped_column(BigInteger)
    video_count: Mapped[int | None]
    # Playlists made for the streamers: {"loltyler1": "PL..."}
    playlists: Mapped[dict[str, Any]] = mapped_column(default=dict)
    # The Reporting API job making the daily reach reports (impressions, click rate), and
    # when the newest report read was made.
    reach_job_id: Mapped[str | None] = mapped_column(String(64))
    reach_seen_at: Mapped[datetime | None]
    stats_at: Mapped[datetime | None]
    connected_at: Mapped[datetime] = mapped_column(server_default=func.now())


class YouTubeVideo(Base):
    """A video queued for, being sent to, or on YouTube, and how it does there."""

    __tablename__ = "youtube_videos"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Kept when the render is deleted: the video stays on YouTube.
    render_id: Mapped[int | None] = mapped_column(
        ForeignKey("renders.id", ondelete="SET NULL"), unique=True
    )
    # ...or the Short it is (one of the two).
    short_id: Mapped[int | None] = mapped_column(
        ForeignKey("shorts.id", ondelete="SET NULL"), unique=True
    )
    channel_id: Mapped[str] = mapped_column(String(32))
    video_id: Mapped[str | None] = mapped_column(String(16), unique=True)  # YouTube's id
    status: Mapped[UploadStatus] = mapped_column(_enum(UploadStatus))
    # private, unlisted or public: as asked, then as YouTube reports it. A private video
    # with publish_at is scheduled: YouTube makes it public then.
    privacy: Mapped[str] = mapped_column(String(16))
    publish_at: Mapped[datetime | None]
    # The text sent (the render's, when the upload started).
    title: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[list[str]] = mapped_column(JSONB, default=list)
    # Resumable upload: where the rest goes, and how far it got.
    session_url: Mapped[str | None] = mapped_column(Text)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    sent_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    attempts: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(String(300))
    thumbnail_error: Mapped[str | None] = mapped_column(String(300))
    thumbnail_set_at: Mapped[datetime | None]
    playlist_id: Mapped[str | None] = mapped_column(String(64))
    queued_at: Mapped[datetime] = mapped_column(server_default=func.now())
    started_at: Mapped[datetime | None]
    uploaded_at: Mapped[datetime | None]

    # As YouTube reports it (`highlights youtube stats`).
    # uploaded, processed, failed, rejected or deleted; "missing" once it's gone.
    yt_status: Mapped[str | None] = mapped_column(String(16))
    yt_problem: Mapped[str | None] = mapped_column(String(100))  # why it failed / was rejected
    published_at: Mapped[datetime | None]
    views: Mapped[int | None] = mapped_column(BigInteger)
    likes: Mapped[int | None]
    comments: Mapped[int | None]
    # Totals of the daily rows (YouTube Analytics runs 2-3 days behind).
    minutes_watched: Mapped[float | None]
    avg_view_s: Mapped[float | None]
    avg_view_pct: Mapped[float | None]
    subscribers_gained: Mapped[int | None]
    shares: Mapped[int | None]
    impressions: Mapped[int | None] = mapped_column(BigInteger)
    ctr: Mapped[float | None]  # thumbnail click-through rate, 0-1
    # Audience retention: [[position 0-1, share still watching, vs similar videos 0-1], ...]
    retention: Mapped[list[Any] | None] = mapped_column(JSONB)
    retention_at: Mapped[datetime | None]
    analytics_until: Mapped[date | None]  # the last day read from YouTube Analytics
    stats_at: Mapped[datetime | None]

    render: Mapped[Render | None] = relationship(back_populates="youtube")
    short: Mapped[Short | None] = relationship(back_populates="youtube")
    days: Mapped[list["YouTubeVideoDay"]] = relationship(
        back_populates="video", order_by="YouTubeVideoDay.day", passive_deletes=True
    )

    @property
    def url(self) -> str | None:
        return f"https://youtu.be/{self.video_id}" if self.video_id else None

    @property
    def studio_url(self) -> str | None:
        if not self.video_id:
            return None
        return f"https://studio.youtube.com/video/{self.video_id}/edit"

    @property
    def scheduled(self) -> bool:
        """Private until publish_at, when YouTube makes it public."""
        return (
            self.privacy == "private"
            and self.publish_at is not None
            and self.publish_at > datetime.now(self.publish_at.tzinfo)
        )


class YouTubeVideoDay(Base):
    """One day of a video's statistics: YouTube Analytics, and the reach report's
    thumbnail impressions and click rate. Days are Pacific time, as YouTube counts them."""

    __tablename__ = "youtube_video_days"

    youtube_video_id: Mapped[int] = mapped_column(
        ForeignKey("youtube_videos.id", ondelete="CASCADE"), primary_key=True
    )
    day: Mapped[date] = mapped_column(primary_key=True)
    views: Mapped[int | None]
    minutes_watched: Mapped[float | None]
    avg_view_s: Mapped[float | None]
    avg_view_pct: Mapped[float | None]
    likes: Mapped[int | None]
    subscribers_gained: Mapped[int | None]
    shares: Mapped[int | None]
    comments: Mapped[int | None]
    impressions: Mapped[int | None]
    ctr: Mapped[float | None]

    video: Mapped[YouTubeVideo] = relationship(back_populates="days")


class UnknownGame(Base):
    """A game seen on stream (its in-game clock) that none of the streamer's known
    accounts explains: a sign of an account we don't know about yet."""

    __tablename__ = "unknown_games"

    id: Mapped[int] = mapped_column(primary_key=True)
    vod_id: Mapped[str] = mapped_column(ForeignKey("vods.id", ondelete="CASCADE"))
    zero_s: Mapped[float]  # broadcast position of in-game 0:00
    last_seen_s: Mapped[float]  # last position where its clock was read
    readings: Mapped[int]
    # Estimated real start (as Riot reports it): broadcast start + zero_s - stream delay.
    started_at: Mapped[datetime]
    # Frames saved under the data directory: loading screen (players' names) and in game.
    screenshots: Mapped[list[str]] = mapped_column(JSONB, default=list)
    status: Mapped[UnknownStatus] = mapped_column(_enum(UnknownStatus), default=UnknownStatus.OPEN)
    # Once resolved: the match and the account that played it.
    match_id: Mapped[str | None] = mapped_column(String(32))
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("riot_accounts.id", ondelete="SET NULL")
    )
    notes: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    vod: Mapped[Vod] = relationship()
    account: Mapped[RiotAccount | None] = relationship()

    __table_args__ = (Index(None, "vod_id"),)

    @property
    def game_seen_s(self) -> float:
        """How long the game went on at least (in-game time at the last reading)."""
        return self.last_seen_s - self.zero_s


class Job(Base):
    """A command run by the worker for the admin panel: `highlights <args>`."""

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    command: Mapped[str] = mapped_column(String(32))  # "sync", "account guess", ...
    args: Mapped[list[str]] = mapped_column(JSONB, default=list)  # after `highlights`
    # Jobs of the same lane run one at a time (e.g. one render at a time).
    lane: Mapped[str] = mapped_column(String(16))
    status: Mapped[JobStatus] = mapped_column(_enum(JobStatus), default=JobStatus.QUEUED)
    source: Mapped[str] = mapped_column(String(16), default="panel")  # panel or schedule
    # Waits for this job to finish first (steps of a pipeline).
    after_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"))
    progress: Mapped[dict[str, Any] | None]  # {"label": ..., "done": n, "total": n}
    log: Mapped[str] = mapped_column(Text, default="")
    exit_code: Mapped[int | None]
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]

    after: Mapped["Job | None"] = relationship(remote_side=[id])

    __table_args__ = (Index(None, "status", "lane"),)

    @property
    def finished(self) -> bool:
        return self.status in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED)

    @property
    def duration_s(self) -> float | None:
        if self.started_at is None:
            return None
        return (
            (self.finished_at or datetime.now(self.started_at.tzinfo)) - self.started_at
        ).total_seconds()


class AppSetting(Base):
    """A setting saved in the admin panel (overrides .env), or internal state whose key
    starts with an underscore (the worker's heartbeat)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
