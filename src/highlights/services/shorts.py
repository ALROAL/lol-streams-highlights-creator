"""YouTube Shorts: a game's best play or 1 to 2 minute game recap, 1080x1920, with the
streamer's webcam on top and their words as captions (video/short.py).

The plays (moments.short_plays): a triple kill or more at any time, or a double kill in
the first 9 minutes, from any recent game checked on stream, not only the ones that get a
video. Plays in a game's last minute are left out: they'd show who won.

Both kinds go out at their own publish times (the Shorts settings, between the videos').
The shorts pick step fills each slot as late as it can, 1 to 2 hours before it when the
pipeline runs every hour (youtube.pick_window), with a play from a game that ended at most
pick_fresh_h hours before it (an older one only when there's none): newest plays first, a
bigger play counting as newer (a recap counts as a double kill) and a streamer who just had
one waiting, one Short of each kind per game; each pick keeps its time (slot_at) until it's
uploaded with it. shorts make downloads the play's minute (or each part of a recap, joined)
from the broadcast, finds the webcam, HUD and score panel on frames taken across the game,
and renders it. It's approved as the videos are (review_videos), and the youtube upload
step sends it, scheduled for its time.

The recaps (moments.recap_parts), of games worth a video: the laning phase's kills, the
later fights the streamer is in and the end of the game, 1 to 2.5 minutes in all.
"""

import logging
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from PIL import Image
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, selectinload

from highlights.config import Settings
from highlights.ddragon import DataDragon
from highlights.i18n import HASHTAGS, SHORT_TAGS, lang, long_date, tr
from highlights.i18n import tags as fill_tags
from highlights.models import (
    AccountStatus,
    Match,
    OffsetSource,
    PlayerGame,
    Render,
    ReviewStatus,
    RiotAccount,
    Short,
    ShortKind,
    ShortStatus,
    Streamer,
    UploadStatus,
    YouTubeAccount,
    YouTubeVideo,
)
from highlights.moments import RECAP_MIN_S, Moment, Play, recap_parts, short_plays
from highlights.platforms import channel_url
from highlights.services import youtube as yt
from highlights.services.downloads import DownloadError, check_disk
from highlights.services.render import (
    MULTI_KILLS,
    GameFacts,
    channel_logo,
    game_facts,
    zero_near,
)
from highlights.video.cards import CardError, Fonts
from highlights.video.facecam import Box, Facecam, facecam_in
from highlights.video.frames import BroadcastReader, FrameError
from highlights.video.hls import HLSError, download_section
from highlights.video.render import probe, silences, sounding
from highlights.video.short import SRC_H, SRC_W, ShortError, render_short, ui_until
from highlights.video.speech import follow_speech
from highlights.voicelines import VoiceLines

log = logging.getLogger(__name__)

STUCK_AFTER = timedelta(days=1)  # a pick not made by then is given up
MIX_WINDOW = timedelta(days=7)  # the streamer mix is kept over this period
BURST_WINDOW = timedelta(hours=24)  # a streamer's Shorts in this period count again
KILL_H = 12.0  # hours newer per kill above a double
WITH_VIDEO_H = 12.0  # a recap of a game with a long video counts as this much older
SAME_GAME_GAP = timedelta(hours=12)  # a game's recap and best play go public this far apart
MIN_EXCESS = -1.0  # being under one's share helps this much at most
MAX_ATTEMPTS = 3
RETRY_AFTER = timedelta(minutes=30)
STALE_AFTER = timedelta(hours=1)  # a Short still "running" after this was interrupted
MARGIN_S = 15.0  # broadcast downloaded around the Short, for the clock check and...
SPEECH_BACK_S = 3.0  # ...for the streamer: it starts up to this much earlier if they're
SPEECH_AHEAD_S = 12.0  # talking, and goes on up to this much longer while they react...
LONGEST_S = 60.0  # ...but is never longer than this
MAX_DRIFT_S = 5.0  # a clock reading further off than this from the broadcast's is a misread
SHORT_SLACK_S = 2.0  # a made Short shorter than its cut by more than this is broken
MIN_PART_S = 4.0  # a recap's part left this short by silence on stream is left out
NO_SOUND = "No sound on stream"
LAYOUT_HEIGHT = 720  # frames for the layout are taken at this quality (smaller segments)
LAYOUT_EDGE_S = 60.0  # ...from this far into the game to this far from its end
LAYOUT_WORKERS = 4
BYTES_PER_SECOND = 2e6  # the broadcast and the Short, with some margin
TRANSCRIPT_MAX = 2000
NO_WEBCAM = "No webcam on stream"
NO_WEBCAM_WAIT = timedelta(days=3)  # a streamer without one is left out this long...
WEBCAM_SEEN = timedelta(days=7)  # ...unless a Short showed theirs this recently
# A webcam found wider or taller than this share of the screen is its frame not found (a
# camera without one, over a busy game): the streamer's last one is used, if the face is in it.
MAX_CAM_W, MAX_CAM_H = 0.5, 0.6
REUSE_WINDOW = timedelta(days=14)
TAGS_MAX = 450

WAITING = "waiting"  # on its way to YouTube
MADE = "made"  # its upload is queued, or done


class ShortFailed(Exception):
    """`final`: trying again won't help (no webcam on stream)."""

    def __init__(self, message: str, final: bool = False) -> None:
        super().__init__(message)
        self.final = final


def models_dir(settings: Settings) -> Path:
    return settings.data_dir / "models"


def short_path(s: Short) -> Path:
    """Where a Short goes, relative to the data directory."""
    pg = s.player_game
    suffix = "_recap" if s.kind == ShortKind.RECAP else ""
    return (
        Path("shorts") / pg.account.streamer.twitch_login / f"{pg.match_id}_{s.t:.0f}{suffix}.mp4"
    )


def play_name(kills: int) -> str:
    """ "triple kill", for the panel and the logs."""
    return MULTI_KILLS.get(kills, MULTI_KILLS[5]).lower()


def viewer_play_name(kills: int) -> str:
    """As play_name, in the channel's language ("doble kill", "pentakill")."""
    return tr(MULTI_KILLS.get(kills, MULTI_KILLS[5])).lower()


# -- picking ---------------------------------------------------------------------------


def short_state(s: Short, at: datetime) -> str:
    """What became of a picked Short: waiting, made, or why it was given up."""
    v = s.youtube
    if v is not None:
        return "upload failed" if v.status == UploadStatus.FAILED else MADE
    if s.review_status == ReviewStatus.REJECTED:
        return "rejected"
    if s.deleted_at is not None:
        return "deleted"
    if s.status == ShortStatus.DONE:
        return WAITING  # waiting for its upload (or your approval)
    if s.status == ShortStatus.FAILED and s.attempts >= MAX_ATTEMPTS:
        return f"failed: {s.error}" if s.error else "failed"
    if s.picked_at < at - STUCK_AFTER:
        return "not made in time"
    return WAITING


@dataclass
class ShortPick:
    game: PlayerGame
    play: Play
    slot: datetime
    age_h: float
    effective_h: float
    stale: bool = False  # older than pick_fresh_h at its time: there was nothing newer
    kind: ShortKind = ShortKind.PLAY
    intervals: list[tuple[float, float]] | None = None

    def describe(self, tz) -> str:
        pg = self.game
        note = " (nothing fresher to pick)" if self.stale else ""
        if self.kind == ShortKind.RECAP and self.intervals:
            seconds = sum(b - a for a, b in self.intervals)
            what = (
                f"{pg.champion} game recap ({len(self.intervals)} parts, {seconds:.0f} s, "
                f"{self.play.kills} kills)"
            )
        else:
            what = f"{play_name(self.play.kills)} on {pg.champion} at {_clock(self.play.t)}"
        return (
            f"{self.slot.astimezone(tz):%a %b %d %H:%M}  {pg.account.streamer.display_name}'s "
            f"{what}: game ended {self.age_h:.0f} h ago, counts as {self.effective_h:.0f} h{note}"
        )


@dataclass
class ShortPickReport:
    picks: list[ShortPick] = field(default_factory=list)
    replanned: list[tuple[Short, datetime]] = field(default_factory=list)
    dropped: list[tuple[Short, str]] = field(default_factory=list)
    window: tuple[datetime, datetime] | None = None  # the publish times this run fills
    free_regular: int = 0
    free_extra: int = 0
    candidates: int = 0
    extras_used: bool = False


def _clock(seconds: float) -> str:
    s = max(0, round(seconds))
    return f"{s // 60}:{s % 60:02d}"


def best_play(pg: PlayerGame) -> Play | None:
    """The game's biggest play worth a Short (the earliest of equals), leaving out those
    Twitch muted (for music): without the streamer's voice there's no Short."""
    plays = short_plays([Moment.from_dict(m) for m in pg.moments or []], float(pg.match.duration_s))
    zero = pg.vod_offset_s
    if pg.vod is not None and zero is not None:
        plays = [p for p in plays if not pg.vod.muted_overlap(zero + p.start, zero + p.end)]
    return max(plays, key=lambda p: (p.kills, -p.t), default=None)


@dataclass
class NoWebcam:
    """Where a Short can't be made for want of a face on stream."""

    streamers: set[int] = field(default_factory=set)  # never on camera lately
    vods: set[str] = field(default_factory=set)  # off camera in this broadcast only

    def skips(self, pg: PlayerGame) -> bool:
        return pg.account.streamer_id in self.streamers or pg.vod_id in self.vods


def no_webcam(session: Session, at: datetime) -> NoWebcam:
    """Streamers whose last Short, in the last days, failed for want of a face on stream
    are left out for a while rather than failing again. One who had a webcam in a Short
    lately just had it off: only the broadcasts where it was off are left out."""
    last: dict[int, Short] = {}
    off: dict[int, set[str]] = defaultdict(set)
    seen = set()
    for s in session.scalars(
        select(Short)
        .where(Short.finished_at >= at - WEBCAM_SEEN)
        .options(selectinload(Short.player_game).selectinload(PlayerGame.account))
        .order_by(Short.finished_at)
    ):
        streamer = s.player_game.account.streamer_id
        if s.status == ShortStatus.DONE and s.layout is not None:
            seen.add(streamer)
        if s.finished_at < at - NO_WEBCAM_WAIT:
            continue
        last[streamer] = s
        if s.status == ShortStatus.FAILED and (s.error or "").startswith(NO_WEBCAM):
            off[streamer].add(s.player_game.vod_id)
    result = NoWebcam()
    for streamer, s in last.items():
        if streamer in seen:
            result.vods |= off[streamer]
        elif s.status == ShortStatus.FAILED and (s.error or "").startswith(NO_WEBCAM):
            result.streamers.add(streamer)
    return result


# A game, its play (for a recap: its last part and the streamer's kills), the kind of
# Short and, for a recap, its parts.
Candidate = tuple[PlayerGame, Play, ShortKind, list[tuple[float, float]] | None]


def candidates(session: Session, settings: Settings, at: datetime) -> list[Candidate]:
    """Recent checked games with an unmade best-play Short or game recap."""
    query = (
        select(PlayerGame)
        .join(RiotAccount)
        .join(Streamer)
        .join(Match)
        .where(
            Streamer.active,
            RiotAccount.status == AccountStatus.CONFIRMED,
            PlayerGame.offset_source == OffsetSource.CLOCK,
            PlayerGame.vod_id.is_not(None),
            PlayerGame.moments.is_not(None),
            or_(PlayerGame.skip_reason.is_(None), PlayerGame.skip_reason != "remake"),
            Match.ended_at >= at - timedelta(hours=settings.pick_max_age_h),
        )
        .options(
            selectinload(PlayerGame.account).selectinload(RiotAccount.streamer),
            selectinload(PlayerGame.match),
            selectinload(PlayerGame.vod),
        )
        .order_by(Match.ended_at.desc())
    )
    done = {
        (match_id, ShortKind(kind))
        for match_id, kind in session.execute(select(PlayerGame.match_id, Short.kind).join(Short))
    }
    skip = no_webcam(session, at)
    found = []
    for pg in session.scalars(query):
        if skip.skips(pg):
            continue
        if (pg.match_id, ShortKind.PLAY) not in done:
            play = best_play(pg)
            if play is not None:
                found.append((pg, play, ShortKind.PLAY, None))
                done.add((pg.match_id, ShortKind.PLAY))
        if (pg.match_id, ShortKind.RECAP) not in done and pg.score >= settings.min_score:
            vod, zero = pg.vod, pg.vod_offset_s  # a recap only of a game worth a video

            def usable(a: float, b: float, vod=vod, zero=zero) -> bool:
                return not vod.muted_overlap(zero + a, zero + b)

            parts = recap_parts(
                [Moment.from_dict(m) for m in pg.moments or []], pg.match.duration_s, usable
            )
            if parts:
                play = Play(
                    parts[-1].end, sum(p.kills for p in parts), parts[0].start, parts[-1].end
                )
                found.append((pg, play, ShortKind.RECAP, [(p.start, p.end) for p in parts]))
                done.add((pg.match_id, ShortKind.RECAP))
    return found


class StreamerMix:
    """Shorts per streamer over the last 7 days, and in the last 24 hours."""

    def __init__(self, recent: list[Short], streamers: set[int], at: datetime) -> None:
        self.by_streamer = Counter(s.player_game.account.streamer_id for s in recent)
        self.burst = Counter(
            s.player_game.account.streamer_id for s in recent if s.picked_at >= at - BURST_WINDOW
        )
        self.total = len(recent)
        self.streamers = streamers | set(self.by_streamer)

    def penalty(self, pg: PlayerGame) -> float:
        s = pg.account.streamer_id
        fair = self.total / len(self.streamers) if self.streamers else 0.0
        return max(MIN_EXCESS, self.by_streamer[s] - fair) + self.burst[s]

    def add(self, pg: PlayerGame) -> None:
        self.by_streamer[pg.account.streamer_id] += 1
        self.burst[pg.account.streamer_id] += 1
        self.total += 1


def _loaded(query):
    return query.options(
        selectinload(Short.player_game).selectinload(PlayerGame.account),
        selectinload(Short.player_game).selectinload(PlayerGame.match),
        selectinload(Short.youtube),
    )


def plan_short_picks(
    session: Session, settings: Settings, at: datetime | None = None
) -> ShortPickReport:
    """Work out the picks (and new times for late ones) without saving anything."""
    at = at or yt.now()
    report = ShortPickReport()
    held = list(
        session.scalars(
            _loaded(
                select(Short).where(
                    Short.slot_at.is_not(None),
                    or_(Short.picked_at >= at - MIX_WINDOW, Short.slot_at >= at),
                )
            )
        )
    )
    dead: set[int] = set()
    late: list[Short] = []
    for s in held:
        state = short_state(s, at)
        if state not in (WAITING, MADE):
            dead.add(s.id)
            report.dropped.append((s, state))
        elif state == WAITING and s.slot_at < at + yt.MIN_LEAD:  # can't make its time
            late.append(s)
    late_ids = {s.id for s in late}

    taken = yt.short_slots_taken(session, include_picks=False) | {
        s.slot_at for s in held if s.id not in dead and s.id not in late_ids
    }
    start, end = yt.pick_window(settings, at)
    report.window = (start, end)

    pool = candidates(session, settings, at)
    report.candidates = len(pool)
    recent = [
        s
        for s in session.scalars(_loaded(select(Short).where(Short.picked_at >= at - MIX_WINDOW)))
        if s.id not in dead and short_state(s, at) in (WAITING, MADE)
    ]
    mix = StreamerMix(recent, {c[0].account.streamer_id for c in pool}, at)
    # When each game's Shorts go public, to keep a game's recap and best play apart.
    game_times: dict[str, list[datetime]] = {}
    for s in recent:
        v = s.youtube
        when = v.publish_at if v is not None and v.publish_at else s.slot_at
        if when is not None and s.id not in late_ids:
            game_times.setdefault(s.player_game.match_id, []).append(when)

    def age_h(pg: PlayerGame) -> float:
        return max(0.0, (at - pg.match.ended_at).total_seconds() / 3600)

    def effective_h(pg: PlayerGame, play: Play, kind: ShortKind = ShortKind.PLAY) -> float:
        """A recap counts as a double kill (its kills are spread over the game), and as
        older if the game has a long video: it would show the same game again."""
        if kind == ShortKind.PLAY:
            bonus = KILL_H * (play.kills - 2)
        else:
            bonus = -WITH_VIDEO_H if pg.slot_at is not None else 0.0
        return age_h(pg) - bonus + settings.pick_variety_h * mix.penalty(pg)

    def allowed(c: Candidate, slot: datetime) -> bool:
        pg, _, kind, _ = c
        if any(abs(slot - t) < SAME_GAME_GAP for t in game_times.get(pg.match_id, [])):
            return False
        # A recap goes public after the game's long video, whose description it links to.
        return kind == ShortKind.PLAY or pg.slot_at is None or slot > pg.slot_at

    for kind in (ShortKind.PLAY, ShortKind.RECAP):
        schedule = yt.Schedule.for_short(settings, kind == ShortKind.RECAP)
        ahead = [(t, extra) for t, extra, _ in schedule.slots(start, days=3)]
        free = [(t, extra) for t, extra in ahead if t <= end and t not in taken]
        mine = sorted((s for s in late if s.kind == kind), key=lambda s: s.picked_at)
        for s, (t, _) in zip(mine, free, strict=False):
            report.replanned.append((s, t))
            taken.add(t)
            game_times.setdefault(s.player_game.match_id, []).append(t)
        free = [(t, extra) for t, extra in free if t not in taken]
        report.free_regular += sum(not extra for _, extra in free)
        report.free_extra += sum(extra for _, extra in free)
        coming = sum(
            1 for t, extra in ahead if not extra and t <= at + yt.LOOKAHEAD and t not in taken
        )
        extras = sum(c[2] == kind and yt.is_fresh(c[0], start, settings) for c in pool) > coming
        report.extras_used = report.extras_used or extras

        for slot, extra in free:
            ok = [c for c in pool if c[2] == kind and allowed(c, slot)]
            fresh = [c for c in ok if yt.is_fresh(c[0], slot, settings)]
            if not ok or (extra and (not extras or not fresh)):
                continue
            pg, play, _, intervals = min(
                fresh or ok, key=lambda c: (effective_h(c[0], c[1], kind), c[0].id)
            )
            report.picks.append(
                ShortPick(
                    pg,
                    play,
                    slot,
                    age_h(pg),
                    effective_h(pg, play, kind),
                    stale=not fresh,
                    kind=kind,
                    intervals=intervals,
                )
            )
            pool = [c for c in pool if not (c[0].id == pg.id and c[2] == kind)]
            mix.add(pg)
            taken.add(slot)
            game_times.setdefault(pg.match_id, []).append(slot)
    return report


def apply_short_picks(session: Session, report: ShortPickReport, at: datetime) -> list[Short]:
    for s, _ in report.dropped:
        s.slot_at = None
    for s, t in report.replanned:
        s.slot_at = t
    made = []
    for p in report.picks:
        s = Short(
            player_game=p.game,
            kind=p.kind,
            intervals=[{"start": a, "end": b} for a, b in p.intervals] if p.intervals else None,
            t=p.play.t,
            kills=p.play.kills,
            start_s=p.intervals[0][0] if p.intervals else p.play.start,
            end_s=p.intervals[-1][1] if p.intervals else p.play.end,
            picked_at=at,
            slot_at=p.slot,
            status=ShortStatus.PICKED,
            title="",
            description="",
            attempts=0,
            review_status=ReviewStatus.PENDING,
        )
        session.add(s)
        made.append(s)
    return made


# -- making ----------------------------------------------------------------------------


def shorts_to_make(session: Session, limit: int | None = None) -> list[Short]:
    """Picked Shorts not made yet (or due a retry), the soonest to be published first."""
    now = datetime.now(UTC)
    query = (
        select(Short)
        .where(
            Short.slot_at.is_not(None),
            or_(
                Short.status == ShortStatus.PICKED,
                and_(
                    Short.status == ShortStatus.FAILED,
                    Short.attempts < MAX_ATTEMPTS,
                    Short.finished_at < now - RETRY_AFTER,
                ),
                and_(Short.status == ShortStatus.RUNNING, Short.started_at < now - STALE_AFTER),
            ),
        )
        .order_by(Short.slot_at)
    )
    if limit:
        query = query.limit(limit)
    return list(session.scalars(query))


def layout_to_dict(cam: Facecam) -> dict[str, Any]:
    def box(b: Box | None) -> list[int] | None:
        return [b.x, b.y, b.w, b.h] if b is not None else None

    return {
        "cam": box(cam.box),
        "face": box(cam.face),
        "hud": box(cam.hud),
        "score": box(cam.score),
        "share": round(cam.share, 2),
    }


def layout_from_dict(d: dict[str, Any]) -> Facecam:
    def box(v: list[int] | None) -> Box | None:
        return Box(*v) if v else None

    return Facecam(box(d["cam"]), box(d["face"]), d.get("share", 1.0), box(d.get("hud")),
                   box(d.get("score")))  # fmt: skip


def find_layout(reader: BroadcastReader, pg: PlayerGame, models: Path) -> Facecam | None:
    """The webcam, HUD and score panel, from frames taken across the game on the broadcast
    (a Short's own minute is too short to tell the screen's still parts from the game's)."""
    zero, duration = pg.vod_offset_s, float(pg.match.duration_s)
    assert pg.vod_id is not None and zero is not None
    span = max(duration - 2 * LAYOUT_EDGE_S, 60.0)
    first = min(LAYOUT_EDGE_S, duration / 4)
    n = 24
    times = [zero + first + span * (i + 0.5) / n for i in range(n)]
    reader.playlist(pg.vod_id)  # fetched once, before the threads share it

    def frame(t: float) -> Image.Image | None:
        try:
            return reader.frame_at(pg.vod_id, t)
        except FrameError as exc:
            log.warning("%s: %s", pg.match_id, exc)
            return None

    with ThreadPoolExecutor(LAYOUT_WORKERS) as pool:
        frames = [f for f in pool.map(frame, times) if f is not None]
    return facecam_in(frames, models, samples=n)


def credible(box: Box) -> bool:
    return box.w <= MAX_CAM_W * SRC_W and box.h <= MAX_CAM_H * SRC_H


def earlier_webcam(session: Session, pg: PlayerGame, face: Box) -> Box | None:
    """The webcam of the streamer's latest Short whose box holds this face."""
    cx, cy = face.x + face.w / 2, face.y + face.h / 2
    for s in session.scalars(
        select(Short)
        .join(PlayerGame)
        .join(RiotAccount)
        .where(
            RiotAccount.streamer_id == pg.account.streamer_id,
            Short.status == ShortStatus.DONE,
            Short.layout.is_not(None),
            Short.finished_at >= yt.now() - REUSE_WINDOW,
        )
        .order_by(Short.finished_at.desc())
    ):
        box = Box(*s.layout["cam"])
        if credible(box) and box.x <= cx <= box.right and box.y <= cy <= box.bottom:
            return box
    return None


def caption_words(pg: PlayerGame, facts: GameFacts, dd: DataDragon) -> list[str]:
    """The names the streamer is likely to say: the game's champions and their own."""
    names = [dd.display_name(p["championName"]) for p in pg.match.details["info"]["participants"]]
    return [facts.streamer, *dict.fromkeys(names)]


def game_voice_lines(
    pg: PlayerGame, settings: Settings, dd: DataDragon, language: str
) -> list[str]:
    """The voice lines of the game's champions: in English (most streamers play with the
    game in English) and in the streamer's language."""
    english = DataDragon(dd.cache_dir, dd._client, locale="en_US")
    names = {
        english.display_name(p["championName"]) for p in pg.match.details["info"]["participants"]
    }
    with VoiceLines(settings.data_dir / "voicelines") as vl:
        return [
            line
            for name in sorted(names)
            for lang_ in dict.fromkeys(["en", language])
            for line in vl.lines(name, lang_)
        ]


def game_end_in(
    pg: PlayerGame, intervals: list[tuple[float, float]], at0: float | None
) -> float | None:
    """Where the game ends in a Short's clip: a play's, whose in-game 0:00 is at `at0`, or
    (`at0` None) a recap's, its parts (game times) joined. None if a recap doesn't get there."""
    end_t = next(
        (m["t"] for m in pg.moments or [] if m["kind"] == "GAME_END"), float(pg.match.duration_s)
    )
    if at0 is not None:
        return at0 + end_t
    done = 0.0  # a recap: the parts before
    for a, b in intervals:
        if a <= end_t <= b:
            return done + end_t - a
        done += b - a
    return None


def _workdir(settings: Settings) -> tempfile.TemporaryDirectory:
    base = settings.data_dir / "tmp"
    base.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=base)


def make_short(
    session: Session,
    s: Short,
    settings: Settings,
    dd: DataDragon,
    reader: BroadcastReader,
    layout_reader: BroadcastReader,
    on_step: Callable[[str], None] | None = None,
) -> Short:
    """Make one picked Short. Records the outcome either way."""
    pg = s.player_game
    step = on_step or (lambda _: None)
    relative = short_path(s)
    out = settings.data_dir / relative

    s.path = relative.as_posix()
    s.status = ShortStatus.RUNNING
    s.attempts = (s.attempts or 0) + 1
    s.error = None
    s.started_at = datetime.now(UTC)
    s.finished_at = None
    session.commit()

    began = time.monotonic()
    try:
        vod, zero = pg.vod, pg.vod_offset_s
        if vod is None or zero is None:
            raise ShortFailed("The game isn't placed in a broadcast", final=True)
        facts = game_facts(pg, dd)
        recap = s.kind == ShortKind.RECAP
        s.title = recap_title(facts) if recap else short_title(facts, s.kills)
        s.description = short_description(facts, s.kills, recap=recap)
        intervals = (
            [(float(i["start"]), float(i["end"])) for i in s.intervals or []]
            if recap
            else [(s.start_s, s.end_s)]
        )
        length = sum(b - a for a, b in intervals)
        with _workdir(settings) as tmp:
            work = Path(tmp)
            check_disk(work, (length + 2 * MARGIN_S) * BYTES_PER_SECOND, settings.min_free_disk_gb)
            step("Downloading the recap" if recap else "Downloading the play")
            playlist = reader.playlist(vod.id, refresh=True)
            if recap:
                parts = []
                inputs: list[str] = []
                filters = []
                kept = []  # the parts, without the broadcast's silences
                for begin_s, finish_s in intervals:
                    a, b = zero + begin_s - MARGIN_S, zero + finish_s + MARGIN_S
                    if playlist.duration < b:
                        raise ShortFailed(
                            f"The broadcast is {playlist.duration:.0f}s long: recap incomplete"
                        )
                    source = work / f"recap_{len(parts)}.mp4"
                    first, _ = download_section(
                        reader.client,
                        playlist,
                        max(0.0, a),
                        b,
                        source,
                        workers=settings.download_workers,
                    )
                    expected = zero - first  # in-game 0:00 in this part's file
                    read = zero_near(source, expected + begin_s)
                    if read is not None and abs(read - expected) > MAX_DRIFT_S:
                        read = None  # a misread
                    offset = max(0.0, (read if read is not None else expected) + begin_s)
                    # No sound there on stream (muted by Twitch, or lost): only the rest.
                    silent = silences(source, offset, offset + finish_s - begin_s)
                    if silent:
                        a, b = sounding(offset, offset + finish_s - begin_s, silent)
                        log.warning(
                            "%s: no sound in %s of the recap's part at %.0fs",
                            pg.match_id,
                            ", ".join(f"{x - offset:.0f}-{y - offset:.0f}s" for x, y in silent),
                            begin_s,
                        )
                        begin_s, finish_s, offset = begin_s + a - offset, begin_s + b - offset, a
                        if finish_s - begin_s < MIN_PART_S:
                            continue
                    kept.append((begin_s, finish_s))
                    n = len(parts)
                    dur = finish_s - begin_s
                    inputs += ["-i", str(source)]
                    filters.append(
                        f"[{n}:v]trim=start={offset:.3f}:duration={dur:.3f},setpts=PTS-STARTPTS[v{n}];"
                        f"[{n}:a]atrim=start={offset:.3f}:duration={dur:.3f},asetpts=PTS-STARTPTS[a{n}]"
                    )
                    parts.append(f"[v{n}][a{n}]")
                if kept != intervals:
                    if sum(b - a for a, b in kept) < RECAP_MIN_S:
                        raise ShortFailed(f"{NO_SOUND}: too little of the recap left", final=True)
                    intervals = kept
                    s.intervals = [{"start": round(a, 1), "end": round(b, 1)} for a, b in kept]
                concat = work / "recap.mp4"
                graph = (
                    ";".join(filters)
                    + ";"
                    + "".join(parts)
                    + f"concat=n={len(parts)}:v=1:a=1[v][a]"
                )
                result = subprocess.run(
                    [
                        "ffmpeg",
                        "-v",
                        "error",
                        "-y",
                        *inputs,
                        "-filter_complex",
                        graph,
                        "-map",
                        "[v]",
                        "-map",
                        "[a]",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "veryfast",
                        "-crf",
                        "12",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "192k",
                        "-ar",
                        "48000",
                        str(concat),
                    ],
                    capture_output=True,
                    text=True,
                )
                if result.returncode:
                    raise ShortError(result.stderr.strip()[-500:] or "Could not join recap clips")
                clip = concat
                at0 = 0.0
            else:
                a, b = zero + s.start_s - MARGIN_S, zero + s.end_s + MARGIN_S
                if playlist.duration < b:
                    raise ShortFailed(
                        f"The broadcast is {playlist.duration:.0f}s long: no play yet"
                    )
                clip = work / "play.mp4"
                first, _ = download_section(
                    reader.client, playlist, max(0.0, a), b, clip, workers=settings.download_workers
                )
                expected = zero - first
                read = zero_near(clip, expected + s.start_s)
                if read is not None and abs(read - expected) > MAX_DRIFT_S:
                    log.warning(
                        "%s: the clock says 0:00 is at %.1fs, not %.1fs: a misread",
                        pg.match_id,
                        read,
                        expected,
                    )
                    read = None
                at0 = read if read is not None else expected
                if silences(clip, at0 + s.start_s, at0 + s.end_s):
                    raise ShortFailed(f"{NO_SOUND} during the play", final=True)

            if s.layout is None:
                step("Finding the webcam")
                cam = find_layout(layout_reader, pg, models_dir(settings))
                if cam is None:
                    raise ShortFailed(f"{NO_WEBCAM} (no face found)", final=True)
                layout = layout_to_dict(cam)
                if not credible(cam.box):
                    box = earlier_webcam(session, pg, cam.face)
                    if box is None:
                        raise ShortFailed("The webcam's frame wasn't found", final=True)
                    layout |= {"cam": [box.x, box.y, box.w, box.h], "reused": True}
                s.layout = layout
                session.commit()
            cam = layout_from_dict(s.layout)

            # Not cut off mid-sentence: on while the streamer reacts to the play.
            if recap:
                begin = 0.0
                length = probe(clip)[0] - 0.5
            else:
                begin, finish = follow_speech(
                    clip,
                    at0 + s.start_s,
                    at0 + s.end_s,
                    SPEECH_BACK_S,
                    SPEECH_AHEAD_S,
                    probe(clip)[0] - 0.5,
                )
                length = min(finish - begin, LONGEST_S)

            # The score panel and HUD go with the game's end, if the Short shows it.
            end_at = game_end_in(pg, intervals, None if recap else at0)
            ui_for = None
            if (cam.score or cam.hud) is not None and end_at is not None:
                step("Finding the game's end")
                ui_for = ui_until(clip, begin, length, end_at)

            step("Rendering")
            language = pg.account.streamer.language or lang()
            part = work / "short.mp4"
            words = render_short(
                clip, begin, length, cam.box, cam.face, facts.streamer,
                Fonts.in_assets(settings.assets_dir), models_dir(settings), part, work,
                hud=cam.hud, score=cam.score, preset=settings.render_preset,
                crf=settings.render_crf, logo=channel_logo(settings), ui_for=ui_for,
                language=language, vocabulary=caption_words(pg, facts, dd),
                voice_lines=game_voice_lines(pg, settings, dd, language),
            )  # fmt: skip
            # A broadcast still being written can serve segments whose video breaks off
            # while the sound goes on: the Short then comes out a couple of seconds long.
            made = probe(part)[0]
            if made < length - SHORT_SLACK_S:
                raise ShortError(
                    f"Came out {made:.0f}s long instead of {length:.0f}s (a broken download)"
                )
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(part, out)
        s.transcript = " ".join(w.text for w in words)[:TRANSCRIPT_MAX] or None
        s.duration_s = round(probe(out)[0], 2)
        s.size_bytes = out.stat().st_size
        s.make_s = round(time.monotonic() - began, 1)
        s.status = ShortStatus.DONE
        s.deleted_at = None
        if settings.review_videos:
            s.review_status, s.reviewed_at = ReviewStatus.PENDING, None
        elif s.review_status != ReviewStatus.REJECTED:
            s.review_status, s.reviewed_at = ReviewStatus.APPROVED, datetime.now(UTC)
    except (
        ShortFailed,
        ShortError,
        CardError,
        DownloadError,
        HLSError,
        FrameError,
        httpx.HTTPError,
        OSError,
    ) as exc:
        s.status = ShortStatus.FAILED
        s.error = str(exc)[:300]
        if isinstance(exc, ShortFailed) and exc.final:
            s.attempts = MAX_ATTEMPTS
    except BaseException:
        s.status = ShortStatus.FAILED
        s.error = "Interrupted"
        raise
    finally:
        s.finished_at = datetime.now(UTC)
        session.commit()
    return s


# -- text ------------------------------------------------------------------------------


def short_title(facts: GameFacts, kills: int) -> str:
    """ "tyler1's triple kill on Draven #shorts". Nothing about who won."""
    play = viewer_play_name(kills)
    return tr("{streamer}'s {play} on {champion} #shorts").format(
        streamer=facts.streamer,
        play=play,
        Play=play[:1].upper() + play[1:],
        champion=facts.champion,
    )[:100]


def recap_title(facts: GameFacts) -> str:
    return tr("{streamer}'s {champion} full game recap #shorts").format(
        streamer=facts.streamer, champion=facts.champion
    )[:100]


def _hashtag(text: str) -> str:
    return "#" + re.sub(r"[\W_]", "", text)  # letters (ñ, é too) and digits


def short_description(
    facts: GameFacts,
    kills: int,
    full_game: str | None = None,
    more: str | None = None,
    recap: bool = False,
) -> str:
    """No result and no K/D/A, as for the videos. `full_game`: the game's video, if it's
    public by the time the Short is; `more`: the streamer's playlist."""
    play = viewer_play_name(kills)
    first = (
        "{streamer}'s full game recap on {champion} {position} ({queue}, {day})."
        if recap
        else "{streamer}'s {play} on {champion} {position} ({queue}, {day})."
    )
    lines = [
        tr(first).format(
            streamer=facts.streamer,
            play=play,
            Play=play[:1].upper() + play[1:],
            champion=facts.champion,
            position=facts.position,
            queue=facts.queue,
            day=long_date(facts.day),
        ),
        "",
    ]
    if full_game:
        lines.append(tr("The whole game: {url}").format(url=full_game))
    if more:
        lines.append(
            tr("More {streamer} highlights: {url}").format(streamer=facts.streamer, url=more)
        )
    url = channel_url(facts.platform.lower(), facts.login)
    lines += [
        tr("{streamer} on {platform}: {url}").format(
            streamer=facts.streamer, platform=facts.platform, url=url
        ),
        "",
    ]
    tags = ("shorts", *HASHTAGS.get(lang(), HASHTAGS["en"]), facts.streamer, facts.champion)
    lines.append(" ".join(_hashtag(t) for t in tags))
    return "\n".join(lines)


def short_tags(facts: GameFacts, kills: int, recap: bool = False) -> list[str]:
    play = tr("game recap") if recap else viewer_play_name(kills)
    candidates = fill_tags(
        SHORT_TAGS.get(lang(), SHORT_TAGS["en"]),
        streamer=facts.streamer,
        login=facts.login,
        champion=facts.champion,
        play=play,
    )
    tags: list[str] = []
    seen: set[str] = set()
    used = 0
    for tag in candidates:
        key = tag.lower()
        cost = len(tag) + 1 + (2 if " " in tag else 0)
        if not tag or key in seen or used + cost > TAGS_MAX:
            continue
        seen.add(key)
        tags.append(tag)
        used += cost
    return tags


def full_game_url(session: Session, s: Short, when: datetime | None) -> str | None:
    """The game's video on YouTube, if it's public by `when` (the Short's publish time;
    None: now)."""
    when = when or yt.now()
    for v in session.scalars(
        select(YouTubeVideo)
        .join(YouTubeVideo.render)
        .join(Render.player_game)
        .where(
            PlayerGame.match_id == s.player_game.match_id,
            YouTubeVideo.status == UploadStatus.UPLOADED,
            YouTubeVideo.video_id.is_not(None),
        )
    ):
        if v.yt_status in ("failed", "rejected", "deleted", "missing"):
            continue
        public = v.privacy == "public" or (
            v.privacy == "private" and v.publish_at is not None and v.publish_at <= when
        )
        if public:
            return v.url
    return None


def upload_text(
    session: Session, s: Short, account: YouTubeAccount, dd: DataDragon, when: datetime | None
) -> tuple[str, str, list[str]]:
    """Title, description and tags as they're sent: with the links known at upload."""
    facts = game_facts(s.player_game, dd)
    playlist = (account.playlists or {}).get(facts.login)
    more = f"https://www.youtube.com/playlist?list={playlist}" if playlist else None
    recap = s.kind == ShortKind.RECAP
    title = s.title or (recap_title(facts) if recap else short_title(facts, s.kills))
    description = short_description(
        facts, s.kills, full_game_url(session, s, when), more, recap=recap
    )
    return title, description, short_tags(facts, s.kills, recap)
