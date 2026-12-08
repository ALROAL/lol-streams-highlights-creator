"""Choosing which games become videos, so the channel gets its videos every day without
anyone choosing them.

There are more good games than publish times, so the pick step makes only as many videos
as the free publish times of the next 12 hours need (from 2 hours on, the time a video
takes to download, render and upload). Each pick keeps its publish time (slot_at) until
the video is uploaded with it, and download and render only make picked games.

Which games: those that ended in the last pick_max_age_h hours, checked on stream, worth a
video, in a role of the mix. Newest first, by an "effective age" in hours:

    hours since the game ended
    - 24 x (score - min_score)               a better game counts as newer
    + variety x the streamer's videos over their share of the last 7 days (as little as -1)
    + variety x the streamer's videos picked in the last 24 hours
    + variety x the role's videos over its share of the last 7 days (as little as -1)

so a streamer or role that had many videos lately waits, and one that had few goes ahead,
but a burst of games from one of them is spread over the days.

Extra publish times (in brackets) are filled only when there are more games to pick from
than regular times to fill. One of the best games (see youtube.is_standout) takes the next
free weekend or holiday time instead, and the pick goes on for the time it leaves.
"""

import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from highlights.config import ROLE_NAMES, Settings, parse_role_mix
from highlights.models import (
    AccountStatus,
    Download,
    DownloadStatus,
    Match,
    OffsetSource,
    PlayerGame,
    Render,
    RenderStatus,
    ReviewStatus,
    RiotAccount,
    Streamer,
    UploadStatus,
)
from highlights.services import downloads, render
from highlights.services import youtube as yt

log = logging.getLogger(__name__)

HORIZON = timedelta(hours=12)  # publish times filled ahead
LEAD = timedelta(hours=2)  # a pick needs this long to be downloaded, rendered and uploaded
STUCK_AFTER = timedelta(days=1)  # a pick not rendered by then is given up
MIX_WINDOW = timedelta(days=7)  # the streamer and role mix is kept over this period
BURST_WINDOW = timedelta(hours=24)  # a streamer's picks in this period count again
QUALITY_H = 24.0  # hours newer per 1.0 of score above min_score
MIN_EXCESS = -1.0  # being under one's share helps this much at most

WAITING = "waiting"  # on its way to YouTube
MADE = "made"  # its upload is queued, or done


def pick_state(pg: PlayerGame, at: datetime) -> str:
    """What became of a pick: waiting, made, or why it was given up."""
    r, d = pg.render, pg.download
    v = r.youtube if r is not None else None
    if v is not None:
        return "upload failed" if v.status == UploadStatus.FAILED else MADE
    if r is not None and r.review_status == ReviewStatus.REJECTED:
        return "rejected"
    if r is not None and r.deleted_at is not None:
        return "video deleted"
    if r is not None and r.status == RenderStatus.DONE:
        return WAITING  # waiting for its upload (or your approval)
    if r is not None and r.status == RenderStatus.FAILED and r.attempts >= render.MAX_ATTEMPTS:
        return "render failed"
    if d is not None and d.status == DownloadStatus.FAILED and d.attempts >= downloads.MAX_ATTEMPTS:
        return "download failed"
    if d is not None and d.deleted_at is not None:
        return "download deleted"
    if pg.picked_at is not None and pg.picked_at < at - STUCK_AFTER:
        return "not made in time"
    return WAITING


def role_name(position: str) -> str:
    return ROLE_NAMES.get(position, position or "?")


@dataclass
class Pick:
    game: PlayerGame
    slot: datetime
    age_h: float
    effective_h: float
    weekend: bool = False  # one of the best, kept for a weekend or holiday

    def describe(self, tz) -> str:
        pg = self.game
        when = self.slot.astimezone(tz).strftime("%a %b %d %H:%M")
        note = " (one of the best: kept for the weekend)" if self.weekend else ""
        return (
            f"{when}  {pg.account.streamer.display_name} {role_name(pg.position)} "
            f"{pg.champion}: ended {self.age_h:.0f} h ago, score {pg.score:.2f}, "
            f"counts as {self.effective_h:.0f} h{note}"
        )


@dataclass
class PickReport:
    picks: list[Pick] = field(default_factory=list)
    replanned: list[tuple[PlayerGame, datetime]] = field(default_factory=list)
    dropped: list[tuple[PlayerGame, str]] = field(default_factory=list)
    free_regular: int = 0
    free_extra: int = 0
    candidates: int = 0
    extras_used: bool = False


class Mix:
    """Videos per streamer and role over the last 7 days, and their fair shares."""

    def __init__(
        self,
        recent: list[PlayerGame],
        streamers: set[int],
        roles: dict[str, float],
        at: datetime,
    ) -> None:
        self.by_streamer = Counter(pg.account.streamer_id for pg in recent)
        self.burst = Counter(
            pg.account.streamer_id
            for pg in recent
            if pg.picked_at is not None and pg.picked_at >= at - BURST_WINDOW
        )
        self.by_role = Counter(pg.position for pg in recent)
        self.total = len(recent)
        self.streamers = streamers | set(self.by_streamer)
        weight = sum(roles.values())
        self.role_share = {role: w / weight for role, w in roles.items()}

    def penalty(self, pg: PlayerGame) -> float:
        """In units of pick_variety_h."""
        s = pg.account.streamer_id
        fair = self.total / len(self.streamers) if self.streamers else 0.0
        streamer = max(MIN_EXCESS, self.by_streamer[s] - fair)
        role = max(
            MIN_EXCESS,
            self.by_role[pg.position] - self.total * self.role_share.get(pg.position, 0.0),
        )
        return streamer + self.burst[s] + role

    def add(self, pg: PlayerGame) -> None:
        self.by_streamer[pg.account.streamer_id] += 1
        self.burst[pg.account.streamer_id] += 1
        self.by_role[pg.position] += 1
        self.total += 1


def _loaded(query):
    return query.options(
        selectinload(PlayerGame.account).selectinload(RiotAccount.streamer),
        selectinload(PlayerGame.match),
        selectinload(PlayerGame.download),
        selectinload(PlayerGame.render).selectinload(Render.youtube),
    )


def candidates(session: Session, settings: Settings, at: datetime) -> list[PlayerGame]:
    """Games that could be picked: recent, checked on stream, worth a video, in the mix,
    not picked, rendered or given up yet."""
    roles = parse_role_mix(settings.pick_role_mix)
    query = _loaded(
        select(PlayerGame)
        .join(RiotAccount)
        .join(Streamer)
        .join(Match)
        .outerjoin(Download)
        .outerjoin(Render)
        .where(
            Streamer.active,
            RiotAccount.status == AccountStatus.CONFIRMED,
            PlayerGame.offset_source == OffsetSource.CLOCK,
            PlayerGame.skip_reason.is_(None),
            PlayerGame.score >= settings.min_score,
            PlayerGame.moments.is_not(None),
            PlayerGame.position.in_(list(roles)),
            PlayerGame.picked_at.is_(None),
            Match.ended_at >= at - timedelta(hours=settings.pick_max_age_h),
            Render.id.is_(None),
            or_(
                Download.id.is_(None),
                Download.deleted_at.is_(None)
                & (
                    (Download.status != DownloadStatus.FAILED)
                    | (Download.attempts < downloads.MAX_ATTEMPTS)
                ),
            ),
        )
        .order_by(Match.ended_at.desc())
    )
    games = list(session.scalars(query))
    # Two tracked players in one game: one video of it is enough.
    picked_matches = set(
        session.scalars(select(PlayerGame.match_id).where(PlayerGame.picked_at >= at - MIX_WINDOW))
    )
    return [pg for pg in games if pg.match_id not in picked_matches]


def plan_picks(session: Session, settings: Settings, at: datetime | None = None) -> PickReport:
    """Work out the picks (and new times for late ones) without saving anything."""
    at = at or yt.now()
    report = PickReport()
    schedule = yt.Schedule.from_settings(settings)
    roles = parse_role_mix(settings.pick_role_mix)

    # Picks still holding a publish time: give up the dead ones, find the late ones.
    held = list(
        session.scalars(
            _loaded(
                select(PlayerGame).where(
                    PlayerGame.slot_at.is_not(None),
                    or_(PlayerGame.picked_at >= at - MIX_WINDOW, PlayerGame.slot_at >= at),
                )
            )
        )
    )
    dead = set()
    late: list[PlayerGame] = []
    for pg in held:
        state = pick_state(pg, at)
        if state not in (WAITING, MADE):
            dead.add(pg.id)
            report.dropped.append((pg, state))
        elif state == WAITING and pg.slot_at < at + yt.MIN_LEAD:  # can't make its time
            late.append(pg)
    late_ids = {pg.id for pg in late}

    taken = yt.taken_slots(session, include_picks=False) | {
        pg.slot_at for pg in held if pg.id not in dead and pg.id not in late_ids
    }
    start, end = at + LEAD, at + HORIZON
    free = [
        (t, extra) for t, extra, _ in schedule.slots(start, days=3) if t <= end and t not in taken
    ]
    # Late picks go first, into the earliest free times.
    for pg, (t, _) in zip(sorted(late, key=lambda g: g.picked_at), free, strict=False):
        report.replanned.append((pg, t))
        taken.add(t)
    free = [(t, extra) for t, extra in free if t not in taken]
    report.free_regular = sum(not extra for _, extra in free)
    report.free_extra = sum(extra for _, extra in free)

    pool = candidates(session, settings, at)
    report.candidates = len(pool)
    report.extras_used = len(pool) > report.free_regular
    recent = [
        pg
        for pg in session.scalars(
            _loaded(select(PlayerGame).where(PlayerGame.picked_at >= at - MIX_WINDOW))
        )
        if pg.id not in dead and pick_state(pg, at) in (WAITING, MADE)
    ]
    mix = Mix(recent, {pg.account.streamer_id for pg in pool}, roles, at)

    def age_h(pg: PlayerGame) -> float:
        return max(0.0, (at - pg.match.ended_at).total_seconds() / 3600)

    def effective_h(pg: PlayerGame) -> float:
        return (
            age_h(pg)
            - QUALITY_H * (pg.score - settings.min_score)
            + settings.pick_variety_h * mix.penalty(pg)
        )

    for slot, extra in free:
        if slot in taken or (extra and not report.extras_used):
            continue
        while pool:
            best = min(pool, key=lambda g: (effective_h(g), g.id))
            pick = Pick(best, slot, age_h(best), effective_h(best))
            pool = [g for g in pool if g.match_id != best.match_id]
            mix.add(best)
            if yt.is_standout(session, best.score, settings):
                weekend = yt.weekend_slot(taken, start, schedule)
                if weekend is not None and weekend != slot:
                    pick.slot, pick.weekend = weekend, True
                    report.picks.append(pick)
                    taken.add(weekend)
                    continue  # this time still needs a video
            report.picks.append(pick)
            taken.add(slot)
            break
    return report


def apply_picks(report: PickReport, at: datetime) -> None:
    for pg, _ in report.dropped:
        pg.slot_at = None
    for pg, t in report.replanned:
        pg.slot_at = t
    for p in report.picks:
        p.game.picked_at = at
        p.game.slot_at = p.slot
