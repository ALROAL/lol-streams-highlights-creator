"""YouTube: the connected channel, uploading approved videos on a schedule, and reading
how they do.

Uploads: approving a video (by hand, or as soon as it's rendered) queues it with a publish
time: the one its game was picked for (services/picking.py), else the next free one of the
YouTube settings, which has its own times for weekdays, weekends and holidays; the best
videos wait for a weekend. Private until then, then YouTube makes it public. The upload job
sends it in resumable chunks, so a job that stops leaves the next one to carry on, then
sets the thumbnail and adds the video to the streamer's playlist.

Shorts (services/shorts.py) go the same way at their own times (the Shorts settings),
without a thumbnail or a playlist: YouTube shows a frame of them.

Statistics (the youtube stats job):
- the Data API: live views, likes and comments, and the video's state (processed,
  scheduled, public, rejected...);
- YouTube Analytics, one row a day (2-3 days behind): watch time, average view, likes,
  subscribers gained; and audience retention, where viewers leave;
- the Reporting API's daily reach report: thumbnail impressions and click rate.
"""

import logging
import math
import time as clock
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, selectinload

from highlights import progress
from highlights.config import Holidays, Settings, Slot, parse_holidays, parse_slots
from highlights.ddragon import DataDragon
from highlights.models import (
    Job,
    JobStatus,
    PlayerGame,
    Render,
    RenderStatus,
    ReviewStatus,
    RiotAccount,
    Short,
    ShortStatus,
    UploadStatus,
    YouTubeAccount,
    YouTubeVideo,
    YouTubeVideoDay,
)
from highlights.services.jobs import enqueue
from highlights.services.render import GameFacts, game_facts
from highlights.youtube import (
    SCOPES,
    Channel,
    OAuthApp,
    Tokens,
    YouTubeAuthError,
    YouTubeClient,
    YouTubeError,
)

log = logging.getLogger(__name__)

CATEGORY_GAMING = "20"
LANGUAGE = "en"
PACIFIC = ZoneInfo("America/Los_Angeles")  # YouTube's days and quota run on Pacific time
SLOT_LEAD = timedelta(hours=1)  # a new publish time is at least this far ahead
MIN_LEAD = timedelta(minutes=20)  # closer than this when the upload starts: the next one
EXTRA_AFTER = timedelta(days=1)  # extra times are used when the next regular one is further
BEST_WAIT = timedelta(days=7)  # how long one of the best videos may wait for a weekend
SCORE_WINDOW = timedelta(days=60)  # the best videos: compared with this period's videos...
MIN_SCORES = 8  # ...if there are at least this many
THUMBNAIL_MAX = 2 * 1024 * 1024
TAGS_MAX = 450  # YouTube allows 500 characters of tags in all
SAVE_EVERY_S = 10.0  # how often the upload's progress is saved
REACH_REPORT = "channel_reach_basic_a1"
DAILY_METRICS = (
    "views",
    "estimatedMinutesWatched",
    "averageViewDuration",
    "averageViewPercentage",
    "likes",
    "subscribersGained",
    "shares",
    "comments",
)
REREAD_DAYS = 3  # YouTube revises the last days' figures: read them again
RETENTION_EVERY = timedelta(hours=20)
ACTIVE = (UploadStatus.QUEUED, UploadStatus.UPLOADING)


class NotConnected(Exception):
    """No OAuth client set, no channel connected, or the access was refused."""


class UploadProblem(Exception):
    """Something on our side prevents the upload (no file, not approved...)."""


def now() -> datetime:
    return datetime.now(UTC)


# -- the connection --------------------------------------------------------------------


def oauth_app(settings: Settings) -> OAuthApp | None:
    client_id = settings.youtube_client_id.strip()
    secret = settings.youtube_client_secret.get_secret_value().strip()
    return OAuthApp(client_id, secret) if client_id and secret else None


def current_account(session: Session) -> YouTubeAccount | None:
    """The connected channel (one at a time)."""
    return session.scalar(
        select(YouTubeAccount).order_by(YouTubeAccount.connected_at.desc()).limit(1)
    )


def missing_scopes(tokens: Tokens) -> list[str]:
    """Google lets people untick some of the access asked for."""
    granted = set(tokens.scope.split())
    return [s.rsplit("/", 1)[1] for s in SCOPES if s not in granted]


def update_channel(account: YouTubeAccount, channel: Channel) -> None:
    account.title = channel.title[:100]
    account.handle = channel.handle
    account.thumbnail_url = channel.thumbnail_url
    account.subscriber_count = channel.subscribers
    account.view_count = channel.views
    account.video_count = channel.videos
    account.stats_at = now()


def save_account(session: Session, tokens: Tokens, channel: Channel) -> YouTubeAccount:
    """Keep the access Google gave for a channel. Another channel connected before is
    forgotten (its videos stay, with their statistics)."""
    if not tokens.refresh_token:
        raise YouTubeAuthError("Google gave no refresh token: try connecting again")
    for old in session.scalars(
        select(YouTubeAccount).where(YouTubeAccount.channel_id != channel.id)
    ):
        session.delete(old)
    account = session.get(YouTubeAccount, channel.id)
    if account is None:
        account = YouTubeAccount(channel_id=channel.id, playlists={})
        session.add(account)
    account.refresh_token = tokens.refresh_token
    account.scopes = tokens.scope
    account.auth_error = None
    account.connected_at = now()
    update_channel(account, channel)
    return account


def open_client(
    session: Session, settings: Settings, **kw: Any
) -> tuple[YouTubeAccount, YouTubeClient]:
    app = oauth_app(settings)
    if app is None:
        raise NotConnected("Set the YouTube client id and secret in Settings first")
    account = current_account(session)
    if account is None:
        raise NotConnected("No channel connected: connect one on the panel's YouTube page")
    if account.auth_error:
        raise NotConnected(account.auth_error)
    return account, YouTubeClient(app, account.refresh_token, **kw)


def lost_access(session: Session, account: YouTubeAccount, exc: Exception) -> None:
    """Google refused the refresh token: remember it, so the panel asks to connect again."""
    account.auth_error = str(exc)[:300]
    session.commit()


# -- publish times ---------------------------------------------------------------------


@dataclass(frozen=True)
class Schedule:
    """When videos go public: publish times for weekdays, weekends and holidays."""

    weekdays: list[Slot]
    weekends: list[Slot]
    holidays: list[Slot]
    holiday_days: Holidays
    tz: ZoneInfo

    @classmethod
    def from_settings(cls, settings: Settings) -> "Schedule":
        return cls(
            parse_slots(settings.youtube_times_weekdays),
            parse_slots(settings.youtube_times_weekends),
            parse_slots(settings.youtube_times_holidays),
            parse_holidays(settings.youtube_holidays),
            ZoneInfo(settings.youtube_timezone),
        )

    @classmethod
    def for_shorts(cls, settings: Settings) -> "Schedule":
        return cls(
            parse_slots(settings.shorts_times_weekdays),
            parse_slots(settings.shorts_times_weekends),
            parse_slots(settings.shorts_times_holidays),
            parse_holidays(settings.youtube_holidays),
            ZoneInfo(settings.youtube_timezone),
        )

    def kind(self, day: date) -> str:
        if day in self.holiday_days:
            return "holiday"
        return "weekend" if day.weekday() >= 5 else "weekday"

    def slots(self, after: datetime, days: int = 400) -> Iterator[tuple[datetime, bool, str]]:
        """(publish time in UTC, extra, kind of day) from `after` on, in order."""
        day = after.astimezone(self.tz).date()
        for _ in range(days):
            kind = self.kind(day)
            times = {"holiday": self.holidays, "weekend": self.weekends}.get(kind, self.weekdays)
            for slot in times:
                at = datetime.combine(day, slot.at, tzinfo=self.tz).astimezone(UTC)
                if at >= after:
                    yield at, slot.extra, kind
            day += timedelta(days=1)

    def summary(self) -> str:
        """ "weekdays 5 to 7 a day, weekends 7, holidays 7"."""

        def count(slots: list[Slot]) -> str:
            regular = sum(not s.extra for s in slots)
            return str(regular) if regular == len(slots) else f"{regular} to {len(slots)}"

        return (
            f"weekdays {count(self.weekdays)} a day, weekends {count(self.weekends)}, "
            f"holidays {count(self.holidays)}"
        )


def _first_free(
    slots: Iterator[tuple[datetime, bool, str]],
    taken: set[datetime],
    ok: Callable[[datetime, bool, str], bool],
) -> datetime | None:
    return next((at for at, extra, kind in slots if at not in taken and ok(at, extra, kind)), None)


def next_slot(taken: set[datetime], after: datetime, schedule: Schedule) -> datetime:
    """The first free publish time at or after `after`. Extra times count only while
    videos are waiting: when the next free regular time is more than a day away."""
    regular = _first_free(schedule.slots(after), taken, lambda at, extra, kind: not extra)
    if regular is None or regular - after > EXTRA_AFTER:
        extra = _first_free(schedule.slots(after), taken, lambda at, extra, kind: extra)
        if extra is not None and (regular is None or extra < regular):
            return extra
    if regular is None:
        raise ValueError("No free publish time in the next year")
    return regular


def weekend_slot(taken: set[datetime], after: datetime, schedule: Schedule) -> datetime | None:
    """The first free weekend or holiday time within a week, if there's one."""
    return _first_free(
        schedule.slots(after, days=BEST_WAIT.days + 1),
        taken,
        lambda at, extra, kind: kind != "weekday" and not extra and at - after <= BEST_WAIT,
    )


def is_standout(session: Session, score: float, settings: Settings) -> bool:
    """Whether a game's score is among the best of the last 60 days' videos."""
    share = settings.youtube_weekend_best
    if share <= 0:
        return False
    scores = sorted(
        session.scalars(
            select(PlayerGame.score)
            .join(Render, Render.player_game_id == PlayerGame.id)
            .where(Render.status == RenderStatus.DONE, Render.finished_at >= now() - SCORE_WINDOW)
        ),
        reverse=True,
    )
    if len(scores) < MIN_SCORES:
        return False
    cut = scores[max(0, math.ceil(len(scores) * share / 100) - 1)]
    return score >= cut


def standout(session: Session, render: Render, settings: Settings) -> bool:
    return is_standout(session, render.player_game.score, settings)


def taken_slots(
    session: Session,
    but: YouTubeVideo | None = None,
    but_game: PlayerGame | None = None,
    include_picks: bool = True,
) -> set[datetime]:
    """Publish times in use: those of scheduled uploads, and those kept by picked games
    (see services/picking.py) unless `include_picks` is off. Shorts have their own."""
    query = select(YouTubeVideo.publish_at).where(
        YouTubeVideo.publish_at >= now(),
        YouTubeVideo.status != UploadStatus.FAILED,
        YouTubeVideo.privacy == "private",
        YouTubeVideo.short_id.is_(None),
    )
    if but is not None and but.id is not None:
        query = query.where(YouTubeVideo.id != but.id)
    taken = {t for t in session.scalars(query) if t is not None}
    if include_picks:
        picks = select(PlayerGame.slot_at).where(PlayerGame.slot_at >= now())
        if but_game is not None and but_game.id is not None:
            picks = picks.where(PlayerGame.id != but_game.id)
        taken |= set(session.scalars(picks))
    return taken


def plan_privacy(
    session: Session, settings: Settings, render: Render, video: YouTubeVideo | None = None
) -> tuple[str, datetime | None]:
    """The privacy to ask for, and the publish time of a scheduled upload: the one its
    game was picked for, else the next free one, or the next weekend or holiday one for
    the best videos."""
    if settings.youtube_privacy != "scheduled":
        return settings.youtube_privacy, None
    schedule = Schedule.from_settings(settings)
    pg = render.player_game
    taken = taken_slots(session, video, pg)
    if pg.slot_at is not None and pg.slot_at >= now() + MIN_LEAD and pg.slot_at not in taken:
        return "private", pg.slot_at
    after = now() + SLOT_LEAD
    if standout(session, render, settings):
        at = weekend_slot(taken, after, schedule)
        if at is not None:
            return "private", at
    return "private", next_slot(taken, after, schedule)


def short_slots_taken(
    session: Session,
    but: YouTubeVideo | None = None,
    but_short: Short | None = None,
    include_picks: bool = True,
) -> set[datetime]:
    """The Shorts' publish times in use: of scheduled Shorts, and kept by picked ones."""
    query = select(YouTubeVideo.publish_at).where(
        YouTubeVideo.publish_at >= now(),
        YouTubeVideo.status != UploadStatus.FAILED,
        YouTubeVideo.privacy == "private",
        YouTubeVideo.short_id.is_not(None),
    )
    if but is not None and but.id is not None:
        query = query.where(YouTubeVideo.id != but.id)
    taken = {t for t in session.scalars(query) if t is not None}
    if include_picks:
        picks = select(Short.slot_at).where(Short.slot_at >= now())
        if but_short is not None and but_short.id is not None:
            picks = picks.where(Short.id != but_short.id)
        taken |= set(session.scalars(picks))
    return taken


def plan_short_privacy(
    session: Session, settings: Settings, s: Short, video: YouTubeVideo | None = None
) -> tuple[str, datetime | None]:
    """As plan_privacy, for a Short: the time it was picked for, else the next free one."""
    if settings.youtube_privacy != "scheduled":
        return settings.youtube_privacy, None
    taken = short_slots_taken(session, video, s)
    if s.slot_at is not None and s.slot_at >= now() + MIN_LEAD and s.slot_at not in taken:
        return "private", s.slot_at
    return "private", next_slot(taken, now() + SLOT_LEAD, Schedule.for_shorts(settings))


def keep_slot(render: Render, v: YouTubeVideo) -> None:
    """A picked game keeps the publish time its video got, so no other pick takes it."""
    pg = render.player_game
    if pg.picked_at is not None and v.publish_at is not None:
        pg.slot_at = v.publish_at


# -- queueing --------------------------------------------------------------------------


def queue_upload(
    session: Session, render: Render, settings: Settings, account: YouTubeAccount
) -> YouTubeVideo:
    """Queue an approved video. One already queued or uploaded stays as it is; a failed
    one is queued again (resuming what it sent)."""
    if render.status != RenderStatus.DONE or render.review_status != ReviewStatus.APPROVED:
        raise UploadProblem("Only approved videos are uploaded")
    v = render.youtube
    if v is not None:
        if v.status == UploadStatus.FAILED:
            v.status = UploadStatus.QUEUED
            v.error = None
        return v
    privacy, publish_at = plan_privacy(session, settings, render)
    v = YouTubeVideo(
        render=render,
        channel_id=account.channel_id,
        status=UploadStatus.QUEUED,
        privacy=privacy,
        publish_at=publish_at,
        title=render.title,
        description=render.description,
        tags=[],
        sent_bytes=0,
        attempts=0,
    )
    session.add(v)
    keep_slot(render, v)
    session.flush()
    return v


def queue_short(
    session: Session, s: Short, settings: Settings, account: YouTubeAccount
) -> YouTubeVideo:
    """Queue an approved Short (as queue_upload)."""
    if s.status != ShortStatus.DONE or s.review_status != ReviewStatus.APPROVED:
        raise UploadProblem("Only approved Shorts are uploaded")
    v = s.youtube
    if v is not None:
        if v.status == UploadStatus.FAILED:
            v.status = UploadStatus.QUEUED
            v.error = None
        return v
    privacy, publish_at = plan_short_privacy(session, settings, s)
    v = YouTubeVideo(
        short=s,
        channel_id=account.channel_id,
        status=UploadStatus.QUEUED,
        privacy=privacy,
        publish_at=publish_at,
        title=s.title,
        description=s.description,
        tags=[],
        sent_bytes=0,
        attempts=0,
    )
    session.add(v)
    if publish_at is not None:
        s.slot_at = publish_at
    session.flush()
    return v


def approved_shorts_not_uploaded(session: Session) -> list[Short]:
    return list(
        session.scalars(
            select(Short)
            .outerjoin(YouTubeVideo, YouTubeVideo.short_id == Short.id)
            .where(
                Short.status == ShortStatus.DONE,
                Short.review_status == ReviewStatus.APPROVED,
                Short.deleted_at.is_(None),
                YouTubeVideo.id.is_(None),
            )
            .order_by(Short.slot_at.asc().nulls_last(), Short.id)
        )
    )


def queue_approved_shorts(
    session: Session, settings: Settings, account: YouTubeAccount
) -> list[YouTubeVideo]:
    ready = approved_shorts_not_uploaded(session)
    return [queue_short(session, s, settings, account) for s in ready]


def approved_not_uploaded(session: Session, match: str | None = None) -> list[Render]:
    query = (
        select(Render)
        .join(Render.player_game)
        .outerjoin(YouTubeVideo, YouTubeVideo.render_id == Render.id)
        .where(
            Render.status == RenderStatus.DONE,
            Render.review_status == ReviewStatus.APPROVED,
            YouTubeVideo.id.is_(None),
        )
        .order_by(Render.reviewed_at, Render.id)
    )
    if match:
        query = query.where(PlayerGame.match_id == match)
    return list(session.scalars(query))


def queue_approved(
    session: Session, settings: Settings, account: YouTubeAccount, match: str | None = None
) -> list[YouTubeVideo]:
    return [
        queue_upload(session, r, settings, account) for r in approved_not_uploaded(session, match)
    ]


def to_upload(session: Session, match: str | None = None) -> list[YouTubeVideo]:
    """Queued uploads, the ones interrupted first, then by publish time."""
    query = (
        select(YouTubeVideo)
        .where(YouTubeVideo.status.in_(ACTIVE))
        .options(
            selectinload(YouTubeVideo.render)
            .selectinload(Render.player_game)
            .selectinload(PlayerGame.account)
            .selectinload(RiotAccount.streamer),
            selectinload(YouTubeVideo.short)
            .selectinload(Short.player_game)
            .selectinload(PlayerGame.account)
            .selectinload(RiotAccount.streamer),
        )
        .order_by(
            (YouTubeVideo.status == UploadStatus.UPLOADING).desc(),
            YouTubeVideo.publish_at.asc().nulls_last(),
            YouTubeVideo.queued_at,
        )
    )
    if match:
        query = (
            query.join(YouTubeVideo.render)
            .join(Render.player_game)
            .where(PlayerGame.match_id == match)
        )
    return list(session.scalars(query))


def ensure_upload_job(session: Session, match: str | None = None) -> Job:
    """A queued upload job that will send what's queued: an existing one if it covers
    it, else a new one (a running job only sends what was queued when it started)."""
    queued = session.scalars(
        select(Job).where(Job.command == "youtube upload", Job.status == JobStatus.QUEUED)
    )
    for job in queued:
        if "--match" not in job.args or (match and match in job.args):
            return job
    return enqueue(session, "youtube upload", {"match": match} if match else {})


def queue_with_job(
    session: Session, render: Render, settings: Settings
) -> tuple[YouTubeVideo | None, str]:
    """Queue an approved video's upload and the job sending it (for the panel). Returns
    the upload, None if no channel is connected, and a message."""
    account = current_account(session)
    if oauth_app(settings) is None or account is None:
        return None, "Connect a YouTube channel to upload"
    if account.auth_error:
        return None, "Connect the YouTube channel again to upload"
    v = queue_upload(session, render, settings, account)
    ensure_upload_job(session, render.player_game.match_id)
    when = f"public at {v.publish_at:%b %d %H:%M} UTC" if v.publish_at else f"as {v.privacy}"
    return v, f"upload queued, {when}"


def unqueue(session: Session, render: Render) -> bool:
    """Drop a queued upload that hasn't started (e.g. the video is no longer approved)."""
    v = render.youtube
    if v is not None and v.status in (UploadStatus.QUEUED, UploadStatus.FAILED) and not v.video_id:
        session.delete(v)
        return True
    return False


# -- uploading -------------------------------------------------------------------------


def video_tags(facts: GameFacts) -> list[str]:
    candidates = [
        facts.streamer,
        facts.login,
        f"{facts.streamer} highlights",
        facts.champion,
        f"{facts.champion} {facts.position}",
        f"{facts.champion} vs {facts.enemy}" if facts.enemy else "",
        "League of Legends",
        "LoL",
        "stream highlights",
        "League of Legends highlights",
        f"{facts.champion} gameplay",
    ]
    tags: list[str] = []
    seen: set[str] = set()
    used = 0
    for tag in candidates:
        key = tag.lower()
        if not tag or key in seen:
            continue
        cost = len(tag) + 1 + (2 if " " in tag else 0)  # YouTube counts quotes and commas
        if used + cost > TAGS_MAX:
            break
        seen.add(key)
        tags.append(tag)
        used += cost
    return tags


def snippet(v: YouTubeVideo) -> dict[str, Any]:
    return {
        "title": v.title,
        "description": v.description,
        "tags": list(v.tags or []),
        "categoryId": CATEGORY_GAMING,
        "defaultLanguage": LANGUAGE,
        "defaultAudioLanguage": LANGUAGE,
    }


def upload_metadata(v: YouTubeVideo, recorded: datetime | None) -> dict[str, Any]:
    status: dict[str, Any] = {
        "privacyStatus": v.privacy,
        "selfDeclaredMadeForKids": False,
        "embeddable": True,
        "license": "youtube",
    }
    if v.privacy == "private" and v.publish_at is not None:
        status["publishAt"] = v.publish_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta: dict[str, Any] = {"snippet": snippet(v), "status": status}
    if recorded is not None:
        meta["recordingDetails"] = {
            "recordingDate": recorded.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        }
    return meta


def _check_text(title: str, description: str) -> None:
    if not title.strip():
        raise UploadProblem("The video has no title")
    if len(title) > 100 or len(description) > 5000:
        raise UploadProblem("The title or description is too long for YouTube")
    if any(c in title + description for c in "<>"):
        raise UploadProblem("YouTube doesn't allow < or > in titles and descriptions")


def _prepare(
    session: Session,
    client: YouTubeClient,
    v: YouTubeVideo,
    settings: Settings,
    dd: DataDragon,
    size: int,
) -> None:
    """Fix the text, tags and publish time, and open the upload session."""
    r = v.render
    assert r is not None
    _check_text(r.title, r.description)
    v.title, v.description = r.title, r.description
    v.tags = video_tags(game_facts(r.player_game, dd))
    if settings.youtube_privacy != "scheduled":
        v.privacy, v.publish_at = settings.youtube_privacy, None
    elif v.publish_at is None or v.publish_at < now() + MIN_LEAD:
        v.privacy, v.publish_at = plan_privacy(session, settings, r, v)
        keep_slot(r, v)
    v.size_bytes, v.sent_bytes = size, 0
    v.session_url = None
    v.session_url = client.start_upload(upload_metadata(v, r.player_game.match.started_at), size)


def _prepare_short(
    session: Session,
    client: YouTubeClient,
    account: YouTubeAccount,
    v: YouTubeVideo,
    settings: Settings,
    dd: DataDragon,
    size: int,
) -> None:
    """As _prepare, for a Short: the description links the game's video if it's public by
    the Short's publish time."""
    from highlights.services.shorts import upload_text

    s = v.short
    assert s is not None
    if settings.youtube_privacy != "scheduled":
        v.privacy, v.publish_at = settings.youtube_privacy, None
    elif v.publish_at is None or v.publish_at < now() + MIN_LEAD:
        v.privacy, v.publish_at = plan_short_privacy(session, settings, s, v)
        s.slot_at = v.publish_at
    title, description, tags = upload_text(session, s, account, dd, v.publish_at)
    _check_text(title, description)
    s.description = description
    v.title, v.description, v.tags = title, description, tags
    v.size_bytes, v.sent_bytes = size, 0
    v.session_url = None
    v.session_url = client.start_upload(upload_metadata(v, s.player_game.match.started_at), size)


def upload_one(
    session: Session,
    client: YouTubeClient,
    account: YouTubeAccount,
    v: YouTubeVideo,
    settings: Settings,
    dd: DataDragon,
) -> None:
    """Send one queued video or Short (resuming an interrupted upload), then a video's
    thumbnail and playlist. Raises on failure; the caller records it."""
    if v.short is not None:
        s = v.short
        if s.status != ShortStatus.DONE or s.deleted_at is not None or not s.path:
            raise UploadProblem("The Short was deleted, or making it again failed")
        if s.review_status != ReviewStatus.APPROVED:
            raise UploadProblem("The Short isn't approved any more")
        path = settings.data_dir / s.path
        if not path.exists():
            raise UploadProblem(f"The Short's file is missing: {s.path}")
        _send(
            session, client, v, path, s.title or s.player_game.match_id,
            lambda size: _prepare_short(session, client, account, v, settings, dd, size),
        )  # fmt: skip
        return

    r = v.render
    if r is None or r.status != RenderStatus.DONE:
        raise UploadProblem("The video was deleted, or rendering it again failed")
    if r.review_status != ReviewStatus.APPROVED:
        raise UploadProblem("The video isn't approved any more")
    path = settings.data_dir / r.path
    if not path.exists():
        raise UploadProblem(f"The video file is missing: {r.path}")
    _send(
        session, client, v, path, r.title or r.player_game.match_id,
        lambda size: _prepare(session, client, v, settings, dd, size),
    )  # fmt: skip
    label = r.title or r.player_game.match_id
    send_thumbnail(client, v, settings)
    if settings.youtube_playlists:
        try:
            add_to_playlist(client, account, v)
        except YouTubeAuthError:
            raise
        except YouTubeError as exc:
            log.warning("Couldn't add %s to its playlist: %s", label, exc)
    session.commit()


def _send(
    session: Session,
    client: YouTubeClient,
    v: YouTubeVideo,
    path: Path,
    label: str,
    prepare: Callable[[int], None],
) -> None:
    """Send the file in resumable chunks: `prepare(size)` fixes the text and publish time
    and opens the upload session (again if the file changed or the session expired)."""
    size = path.stat().st_size
    v.status = UploadStatus.UPLOADING
    v.attempts += 1
    v.started_at = now()
    v.error = None
    last_save = clock.monotonic()

    def on_progress(sent: int) -> None:
        nonlocal last_save
        progress.report(f"Uploading {label}", sent / 1e6, size / 1e6)
        if clock.monotonic() - last_save >= SAVE_EVERY_S:
            last_save = clock.monotonic()
            v.sent_bytes = sent
            session.commit()

    for attempt in range(2):
        if not v.session_url or v.size_bytes != size:  # new, or the file was remade
            prepare(size)
        else:
            log.info("Resuming the upload of %s", label)
        session.commit()
        try:
            video = client.upload_file(v.session_url, path, size, on_progress=on_progress)
            break
        except YouTubeError as exc:
            if exc.status in (404, 410) and attempt == 0:  # the session expired
                log.warning("The upload session of %s expired: starting again", label)
                v.session_url = None
                continue
            raise

    status = video.get("status") or {}
    v.video_id = video["id"]
    v.status = UploadStatus.UPLOADED
    v.uploaded_at = now()
    v.session_url = None
    v.sent_bytes = size
    v.privacy = status.get("privacyStatus", v.privacy)
    v.yt_status = status.get("uploadStatus")
    session.commit()
    log.info("Uploaded %s: %s", label, v.url)


def explain(exc: Exception) -> str:
    """An error as the panel shows it, with a hint where one helps."""
    text = str(exc)
    if isinstance(exc, YouTubeError) and exc.reason == "forbidden" and "thumbnail" in text:
        text += " Custom thumbnails need a verified channel: https://www.youtube.com/verify"
    return text[:300]


def send_thumbnail(client: YouTubeClient, v: YouTubeVideo, settings: Settings) -> bool:
    """Set (or replace) the video's thumbnail on YouTube. The outcome is kept on the
    video; only a refused access raises."""
    r = v.render
    if not v.video_id:
        return False
    if r is None or not r.thumbnail_path:
        v.thumbnail_error = "The video has no thumbnail"
        return False
    path = settings.data_dir / r.thumbnail_path
    if not path.exists():
        v.thumbnail_error = f"The thumbnail file is missing: {r.thumbnail_path}"
        return False
    if path.stat().st_size > THUMBNAIL_MAX:
        v.thumbnail_error = "The thumbnail is over YouTube's 2 MB limit"
        return False
    try:
        client.set_thumbnail(v.video_id, path)
    except YouTubeAuthError:
        raise
    except YouTubeError as exc:
        v.thumbnail_error = explain(exc)
        log.warning("Thumbnail of %s not set: %s", v.video_id, exc)
        return False
    v.thumbnail_error = None
    v.thumbnail_set_at = now()
    return True


def add_to_playlist(client: YouTubeClient, account: YouTubeAccount, v: YouTubeVideo) -> None:
    """Add the video to its streamer's playlist, found by its title or made."""
    if not v.video_id or v.render is None:
        return
    streamer = v.render.player_game.account.streamer
    title = f"{streamer.display_name} Stream Highlights"
    for attempt in range(2):
        playlist_id = (account.playlists or {}).get(streamer.twitch_login)
        if not playlist_id:
            playlist_id = next(
                (p["id"] for p in client.my_playlists() if p["snippet"].get("title") == title),
                None,
            ) or client.create_playlist(
                title,
                f"{streamer.display_name}'s League of Legends games, from the stream: "
                "the kills, the fights and the end of every game.",
            )
            account.playlists = {**(account.playlists or {}), streamer.twitch_login: playlist_id}
        try:
            client.add_to_playlist(playlist_id, v.video_id)
        except YouTubeError as exc:
            if exc.status == 404 and attempt == 0:  # deleted on YouTube: find or make anew
                account.playlists = {
                    k: p for k, p in account.playlists.items() if k != streamer.twitch_login
                }
                continue
            raise
        v.playlist_id = playlist_id
        return


def update_text(client: YouTubeClient, v: YouTubeVideo, dd: DataDragon) -> None:
    """Send the render's current title and description to the uploaded video."""
    r = v.render
    if r is None or not v.video_id:
        raise UploadProblem("Not on YouTube")
    _check_text(r.title, r.description)
    v.title, v.description = r.title, r.description
    v.tags = video_tags(game_facts(r.player_game, dd))
    client.update_snippet(v.video_id, snippet(v))


# -- statistics ------------------------------------------------------------------------


@dataclass
class StatsReport:
    videos: int = 0
    missing: int = 0
    days: int = 0
    retention: int = 0
    reach_reports: int = 0
    reach_rows: int = 0
    notes: list[str] = field(default_factory=list)


def _time(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def apply_video(v: YouTubeVideo, item: dict[str, Any]) -> None:
    """What the Data API says about an uploaded video."""
    st = item.get("status") or {}
    stats = item.get("statistics") or {}
    sn = item.get("snippet") or {}
    v.yt_status = st.get("uploadStatus", v.yt_status)
    problem = st.get("rejectionReason") or st.get("failureReason")
    v.yt_problem = problem[:100] if problem else None
    v.privacy = st.get("privacyStatus", v.privacy)
    if v.privacy == "private":
        v.publish_at = _time(st.get("publishAt"))
    elif sn.get("publishedAt"):
        v.published_at = _time(sn["publishedAt"])
    v.title = (sn.get("title") or v.title)[:100]
    v.description = sn.get("description", v.description)
    v.views = _int(stats.get("viewCount"))
    v.likes = _int(stats.get("likeCount"))
    v.comments = _int(stats.get("commentCount"))
    v.stats_at = now()


def upsert_day(session: Session, v: YouTubeVideo, day: date, values: dict[str, Any]) -> None:
    stmt = insert(YouTubeVideoDay).values(youtube_video_id=v.id, day=day, **values)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[YouTubeVideoDay.youtube_video_id, YouTubeVideoDay.day], set_=values
        )
    )


def recompute_totals(session: Session, v: YouTubeVideo) -> None:
    """The video's totals from its daily rows."""
    days = list(
        session.scalars(select(YouTubeVideoDay).where(YouTubeVideoDay.youtube_video_id == v.id))
    )
    analytics = [d for d in days if d.views is not None]
    if analytics:
        views = sum(d.views or 0 for d in analytics)
        minutes = sum(d.minutes_watched or 0.0 for d in analytics)
        v.minutes_watched = minutes
        v.avg_view_s = minutes * 60 / views if views else None
        v.avg_view_pct = (
            sum((d.avg_view_pct or 0.0) * (d.views or 0) for d in analytics) / views
            if views
            else None
        )
        v.subscribers_gained = sum(d.subscribers_gained or 0 for d in analytics)
        v.shares = sum(d.shares or 0 for d in analytics)
    reach = [d for d in days if d.impressions]
    if reach:
        impressions = sum(d.impressions or 0 for d in reach)
        v.impressions = impressions
        clicks = sum((d.ctr or 0.0) * (d.impressions or 0) for d in reach)
        v.ctr = clicks / impressions if impressions else None


def read_analytics(
    session: Session, client: YouTubeClient, v: YouTubeVideo, today: date, report: StatsReport
) -> None:
    """Daily figures since the last read (the last days again: YouTube revises them),
    and the audience retention about once a day."""
    if not v.video_id or v.published_at is None:
        return
    first = v.published_at.astimezone(PACIFIC).date()
    start = first
    if v.analytics_until is not None:
        start = max(first, v.analytics_until - timedelta(days=REREAD_DAYS))
    if start > today:
        return
    rows = client.analytics(
        startDate=start.isoformat(),
        endDate=today.isoformat(),
        metrics=",".join(DAILY_METRICS),
        dimensions="day",
        filters=f"video=={v.video_id}",
        sort="day",
    )
    for row in rows:
        day = date.fromisoformat(row["day"])
        upsert_day(
            session,
            v,
            day,
            {
                "views": _int(row.get("views")),
                "minutes_watched": float(row.get("estimatedMinutesWatched") or 0),
                "avg_view_s": float(row.get("averageViewDuration") or 0),
                "avg_view_pct": float(row.get("averageViewPercentage") or 0),
                "likes": _int(row.get("likes")),
                "subscribers_gained": _int(row.get("subscribersGained")),
                "shares": _int(row.get("shares")),
                "comments": _int(row.get("comments")),
            },
        )
        v.analytics_until = max(v.analytics_until or day, day)
        report.days += 1

    stale = v.retention_at is None or now() - v.retention_at >= RETENTION_EVERY
    if (v.views or 0) > 0 and stale:
        points = client.analytics(
            startDate=first.isoformat(),
            endDate=today.isoformat(),
            metrics="audienceWatchRatio,relativeRetentionPerformance",
            dimensions="elapsedVideoTimeRatio",
            filters=f"video=={v.video_id}",
            sort="elapsedVideoTimeRatio",
        )
        if points:
            v.retention = [
                [
                    round(float(p["elapsedVideoTimeRatio"]), 4),
                    round(float(p.get("audienceWatchRatio") or 0), 4),
                    round(float(p.get("relativeRetentionPerformance") or 0), 4),
                ]
                for p in points
            ]
            report.retention += 1
        v.retention_at = now()


def _ctr_scale(rows: list[dict[str, str]]) -> float:
    """Click rates come as a share (0.054) or a percentage (5.4): if any value in the
    report is above 1, they are percentages."""
    values = []
    for row in rows:
        try:
            values.append(float(row.get("video_thumbnail_impressions_ctr") or 0))
        except ValueError:
            continue
    return 0.01 if any(x > 1 for x in values) else 1.0


def read_reach(
    session: Session,
    client: YouTubeClient,
    account: YouTubeAccount,
    by_id: dict[str, YouTubeVideo],
    report: StatsReport,
) -> set[int]:
    """Thumbnail impressions and click rates from the daily reach reports. The first
    run asks YouTube to make them; they start a day or two later, with the 30 days
    before. Returns the ids of the videos that got new figures."""
    changed: set[int] = set()
    if not account.reach_job_id:
        job = next(
            (j for j in client.reporting_jobs() if j.get("reportTypeId") == REACH_REPORT), None
        ) or client.create_reporting_job(REACH_REPORT, "highlights reach")
        account.reach_job_id = job["id"]
        session.commit()
        report.notes.append(
            "Asked YouTube for daily reach reports (thumbnail impressions and click rate): "
            "the first ones, with the 30 days before, come within a day or two."
        )
        return changed
    created_after = (
        account.reach_seen_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        if account.reach_seen_at
        else None
    )
    try:
        reports = client.reports(account.reach_job_id, created_after)
    except YouTubeError as exc:
        if exc.status == 404:  # the reporting job is gone: make it again next time
            account.reach_job_id = None
            account.reach_seen_at = None
            session.commit()
            report.notes.append("The reach reports job was gone; it is made again next time.")
            return changed
        raise
    for rep in sorted(reports, key=lambda r: r.get("createTime", "")):
        rows = client.download_report(rep["downloadUrl"])
        scale = _ctr_scale(rows)
        for row in rows:
            v = by_id.get(row.get("video_id", ""))
            if v is None:
                continue
            try:
                day = datetime.strptime(row["date"], "%Y%m%d").date()
                impressions = int(float(row.get("video_thumbnail_impressions") or 0))
                ctr = float(row.get("video_thumbnail_impressions_ctr") or 0) * scale
            except (KeyError, ValueError):
                continue
            upsert_day(session, v, day, {"impressions": impressions, "ctr": ctr})
            changed.add(v.id)
            report.reach_rows += 1
        account.reach_seen_at = _time(rep.get("createTime")) or account.reach_seen_at
        report.reach_reports += 1
        session.commit()
    return changed


def refresh_stats(
    session: Session,
    client: YouTubeClient,
    account: YouTubeAccount,
    match: str | None = None,
) -> StatsReport:
    report = StatsReport()
    channel = client.my_channel()
    if channel is not None:
        update_channel(account, channel)

    query = select(YouTubeVideo).where(
        YouTubeVideo.video_id.is_not(None), YouTubeVideo.channel_id == account.channel_id
    )
    if match:
        query = (
            query.join(YouTubeVideo.render)
            .join(Render.player_game)
            .where(PlayerGame.match_id == match)
        )
    videos = list(session.scalars(query))
    by_id = {v.video_id: v for v in videos if v.video_id}
    found = {item["id"]: item for item in client.videos(list(by_id))}
    for vid, v in by_id.items():
        if vid in found:
            apply_video(v, found[vid])
            report.videos += 1
        else:
            v.yt_status = "missing"
            report.missing += 1
    session.commit()

    today = datetime.now(PACIFIC).date()
    for i, v in enumerate(videos):
        progress.report("Reading YouTube Analytics", i, len(videos))
        if v.yt_status == "missing":
            continue
        try:
            read_analytics(session, client, v, today, report)
        except YouTubeAuthError:
            raise
        except YouTubeError as exc:
            report.notes.append(f"Analytics of {v.video_id}: {exc}")
            continue
        recompute_totals(session, v)
        v.stats_at = now()
        session.commit()

    try:
        for vid in read_reach(session, client, account, by_id, report):
            v = session.get(YouTubeVideo, vid)
            if v is not None:
                recompute_totals(session, v)
    except YouTubeAuthError:
        raise
    except YouTubeError as exc:
        report.notes.append(f"Reach reports: {exc}")
    account.stats_at = now()
    session.commit()
    return report
