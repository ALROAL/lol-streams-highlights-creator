"""Find each game in the streamer's broadcasts.

1. Store the streamer's past broadcasts (Twitch "archives", or Kick's videos).
2. Place each game in a broadcast using timestamps: Riot's game start minus the broadcast
   start. That is only off by the stream delay (a few seconds to a few minutes).
3. Read the in-game clock in two or three frames to get the exact position and the delay.
4. A candidate account whose games keep matching the clock, with a steady delay in each
   broadcast, is confirmed: a stranger's games would not line up with what is on screen.
"""

import logging
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from highlights.config import Settings
from highlights.kick import KickClient, KickError, KickVideo
from highlights.models import (
    AccountStatus,
    Match,
    OffsetSource,
    PlayerGame,
    RiotAccount,
    Streamer,
    Vod,
)
from highlights.platforms import KICK
from highlights.services.sync import worth_a_short, worth_a_video
from highlights.twitch import TwitchClient, TwitchError, TwitchVideo
from highlights.video.frames import ClockReader, FrameError

log = logging.getLogger(__name__)

MIN_GAMES_TO_CONFIRM = 3
DELAY_AGREEMENT_S = 5.0  # a confirmed candidate's delays agree within this
CANDIDATE_CHECKS_PER_RUN = 5
RETRY_FAILED_AFTER = timedelta(hours=6)


@dataclass
class VodReport:
    streamer: str
    new_vods: int = 0
    on_stream: int = 0
    off_stream: int = 0
    verified: int = 0
    problems: list[str] = field(default_factory=list)
    confirmed: list[str] = field(default_factory=list)


# -- broadcasts -----------------------------------------------------------------


def sync_vods(
    session: Session,
    streamer: Streamer,
    since: datetime,
    twitch: TwitchClient | None = None,
    kick: KickClient | None = None,
) -> int:
    """Store or update the streamer's broadcasts that ended after `since`, from their
    platform. Returns how many are new. Raises TwitchError or KickError."""
    videos: list[TwitchVideo] | list[KickVideo]
    if streamer.platform == KICK:
        if kick is None:
            raise KickError("No Kick client")
        videos = kick.videos(streamer.twitch_login, since=since)
    else:
        if twitch is None:
            raise TwitchError("No Twitch credentials")
        if not streamer.twitch_user_id:
            users = twitch.users([streamer.twitch_login])
            if not users:
                raise TwitchError(f"No Twitch user {streamer.twitch_login!r}")
            streamer.twitch_user_id = users[0].id
        videos = list(twitch.archives(streamer.twitch_user_id, since=since))

    now = datetime.now(UTC)
    new = 0
    for video in videos:
        vod = session.get(Vod, video.id)
        if vod is None:
            vod = Vod(id=video.id, streamer=streamer)
            session.add(vod)
            new += 1
        _copy_video(vod, video, now)
    session.commit()
    return new


def _copy_video(vod: Vod, v: TwitchVideo | KickVideo, now: datetime) -> None:
    vod.stream_id = v.stream_id
    vod.title = v.title[:300]
    vod.started_at = v.created_at
    vod.duration_s = v.duration_s  # grows while the stream is live
    vod.url = v.url
    vod.thumbnail_url = v.thumbnail_url
    vod.muted_segments = v.muted_segments
    if isinstance(v, KickVideo) and len(v.categories) == 1:  # Kick has no chapters
        vod.chapters = [{"start": 0, "end": v.duration_s, "title": v.categories[0]}]
    vod.last_seen_at = now


# -- placing games by timestamps --------------------------------------------------------


def streamer_games(session: Session, streamer: Streamer, since: datetime) -> list[PlayerGame]:
    """Games of the streamer's accounts (not rejected) since a date, oldest first."""
    return list(
        session.scalars(
            select(PlayerGame)
            .join(RiotAccount)
            .join(Match)
            .where(
                RiotAccount.streamer_id == streamer.id,
                RiotAccount.status != AccountStatus.REJECTED,
                Match.started_at >= since,
            )
            .order_by(Match.started_at)
        )
    )


def typical_delay(games: list[PlayerGame], status: AccountStatus | None = None) -> float | None:
    """Median stream delay of clock-checked games (optionally of accounts with one status)."""
    delays = [
        g.stream_delay_s
        for g in games
        if g.offset_source == OffsetSource.CLOCK
        and g.stream_delay_s is not None
        and (status is None or g.account.status == status)
    ]
    return statistics.median(delays) if delays else None


def find_vod(vods: list[Vod], start: datetime, end: datetime, delay_s: float) -> Vod | None:
    """The broadcast that shows the whole game, given the stream delay."""
    delay = timedelta(seconds=delay_s)
    for vod in vods:
        if vod.started_at <= start + delay and end + delay <= vod.ended_at:
            return vod
    return None


def place_games(session: Session, streamer: Streamer, since: datetime, report: VodReport) -> None:
    vods = list(
        session.scalars(
            select(Vod).where(
                Vod.streamer_id == streamer.id, Vod.started_at >= since - timedelta(days=2)
            )
        )
    )
    games = streamer_games(session, streamer, since)
    delay = typical_delay(games, AccountStatus.CONFIRMED) or typical_delay(games) or 0.0
    vod_delays = delays_by_vod(games)
    now = datetime.now(UTC)
    for pg in games:
        if pg.offset_source == OffsetSource.CLOCK:
            report.on_stream += 1
            continue
        pg.placed_at = now
        vod = find_vod(vods, pg.match.started_at, pg.match.ended_at, delay)
        if vod is None:
            pg.vod, pg.vod_offset_s, pg.offset_source = None, None, None
            report.off_stream += 1
            continue
        pg.vod = vod
        pg.vod_offset_s = (pg.match.started_at - vod.started_at).total_seconds() + vod_delays.get(
            vod.id, delay
        )
        pg.offset_source = OffsetSource.TIMESTAMPS
        report.on_stream += 1
    session.commit()


# -- checking against the in-game clock ---------------------------------------------------


def offset_from_clock(
    samples: list[tuple[float, int | None]], tolerance: float = 2.0
) -> float | None:
    """Broadcast position of in-game 0:00, from (position, clock reading) samples.

    Needs at least two readings that agree. The clock shows whole seconds, so each reading
    is off by up to one second; the median of the agreeing ones is used.
    """
    offsets = [t - clock for t, clock in samples if clock is not None]
    best: list[float] = []
    for o in offsets:
        group = [x for x in offsets if abs(x - o) <= tolerance]
        if len(group) > len(best):
            best = group
    return round(statistics.median(best), 1) if len(best) >= 2 else None


def sample_points(duration_s: int) -> list[float]:
    """In-game times to look at. Late enough that even a long stream delay has passed."""
    if duration_s >= 15 * 60:
        return [300.0, 600.0, 840.0]
    return [round(duration_s * f) for f in (0.35, 0.6, 0.8)]


def check_game(pg: PlayerGame, reader: ClockReader, settings: Settings) -> bool:
    """Correct a game's broadcast position by reading the in-game clock. True if it matched."""
    vod, estimate = pg.vod, pg.vod_offset_s
    assert vod is not None and estimate is not None
    pg.vod_checked_at = datetime.now(UTC)

    samples: list[tuple[float, int | None]] = []
    try:
        for game_t in sample_points(pg.match.duration_s):
            t = estimate + game_t
            if t >= vod.duration_s:
                break
            samples.append((t, reader.clock_at(vod.id, t)))
            if len(samples) >= 2 and offset_from_clock(samples) is not None:
                break
    except FrameError as exc:
        pg.vod_error = str(exc)[:200]
        return False

    offset = offset_from_clock(samples)
    if offset is None:
        readings = ", ".join("-" if c is None else f"{c // 60}:{c % 60:02d}" for _, c in samples)
        pg.vod_error = f"In-game clock not readable or inconsistent ({readings})"
        return False

    delay = offset - (pg.match.started_at - vod.started_at).total_seconds()
    if not -30 <= delay <= settings.max_stream_delay_s:
        pg.vod_error = f"Clock implies a {delay:.0f}s stream delay: another game is on screen"
        return False

    pg.vod_offset_s = offset
    pg.stream_delay_s = round(delay, 1)
    pg.offset_source = OffsetSource.CLOCK
    pg.vod_error = None
    return True


def _due(g: PlayerGame, now: datetime) -> bool:
    """Never checked, or the last check failed long enough ago to try again."""
    if g.offset_source != OffsetSource.TIMESTAMPS:
        return False
    return g.vod_checked_at is None or (
        g.vod_error is not None and g.vod_checked_at < now - RETRY_FAILED_AFTER
    )


def games_to_check(games: list[PlayerGame], settings: Settings) -> list[PlayerGame]:
    """Games on stream worth checking: video candidates, games with a play for a Short,
    and a few per candidate account."""
    now = datetime.now(UTC)
    unchecked = [g for g in games if _due(g, now)]
    chosen = [
        g
        for g in unchecked
        if g.account.status == AccountStatus.CONFIRMED
        and (worth_a_video(g, settings) or worth_a_short(g))
    ]
    per_candidate: dict[int, int] = {}
    for g in reversed(unchecked):  # newest first
        if g.account.status != AccountStatus.CANDIDATE:
            continue
        if per_candidate.get(g.account_id, 0) < CANDIDATE_CHECKS_PER_RUN:
            per_candidate[g.account_id] = per_candidate.get(g.account_id, 0) + 1
            chosen.append(g)
    return chosen


def check_games(
    session: Session,
    streamer: Streamer,
    since: datetime,
    reader: ClockReader,
    settings: Settings,
    report: VodReport,
) -> None:
    games = streamer_games(session, streamer, since)
    for pg in games_to_check(games, settings):
        if check_game(pg, reader, settings):
            report.verified += 1
        else:
            report.problems.append(f"{pg.match_id} ({pg.account.riot_id}): {pg.vod_error}")
        session.commit()
    report.confirmed += confirm_candidates(session, streamer, since)


def _clocked(g: PlayerGame) -> bool:
    return g.offset_source == OffsetSource.CLOCK and g.stream_delay_s is not None


def delays_by_vod(games: list[PlayerGame]) -> dict[str, float]:
    """Median clock-checked stream delay in each broadcast. Streamers change it between
    streams (tyler1: 4 s one day, 12 s the next), but it holds within one."""
    delays: dict[str, list[float]] = defaultdict(list)
    for g in games:
        if _clocked(g) and g.vod_id is not None:
            delays[g.vod_id].append(g.stream_delay_s)
    return {vod_id: statistics.median(d) for vod_id, d in delays.items()}


def confirm_candidates(session: Session, streamer: Streamer, since: datetime) -> list[str]:
    """Confirm candidate accounts whose games keep matching the clock on stream.

    Evidence is a clock-checked game in a match without any other of the streamer's
    accounts: a duo partner's game shows the very same clock. Within each broadcast the
    delays must agree with each other and with the confirmed accounts' games.
    """
    games = streamer_games(session, streamer, since)
    accounts_in_match: dict[str, int] = defaultdict(int)
    for g in games:
        accounts_in_match[g.match_id] += 1
    reference = delays_by_vod([g for g in games if g.account.status == AccountStatus.CONFIRMED])

    confirmed = []
    for account in {g.account for g in games if g.account.status == AccountStatus.CANDIDATE}:
        evidence = [
            g
            for g in games
            if g.account_id == account.id and _clocked(g) and accounts_in_match[g.match_id] == 1
        ]
        if len(evidence) < MIN_GAMES_TO_CONFIRM:
            continue
        own = delays_by_vod(evidence)
        if any(abs(g.stream_delay_s - own[g.vod_id]) > DELAY_AGREEMENT_S for g in evidence):
            continue
        if any(
            abs(delay - reference[vod_id]) > 2 * DELAY_AGREEMENT_S
            for vod_id, delay in own.items()
            if vod_id in reference
        ):
            continue
        account.status = AccountStatus.CONFIRMED
        lo, hi = min(own.values()), max(own.values())
        delay = f"{lo:.0f}s" if round(lo) == round(hi) else f"{lo:.0f}-{hi:.0f}s"
        note = (
            f"Confirmed automatically on {datetime.now(UTC):%Y-%m-%d}: {len(evidence)} games in "
            f"{len(own)} broadcasts matched the in-game clock (delay {delay})."
        )
        account.notes = f"{account.notes}\n{note}" if account.notes else note
        confirmed.append(account.riot_id)
    session.commit()
    return confirmed
