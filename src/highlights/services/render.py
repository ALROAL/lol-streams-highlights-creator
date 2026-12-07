"""Turn a downloaded game into a highlights video: plan the clips, write the title,
description and thumbnail, and encode intro + clips + outro in one ffmpeg run.

Clips come from the game's moments (see moments.py), placed in the file through the
position of in-game 0:00 that was read after the download. Each clip's own position is
checked against the in-game clock too, in case the broadcast skipped or the game paused,
and its edges are moved to the quietest moment nearby, so cuts don't land mid-word.
"""

import logging
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from highlights.config import Settings
from highlights.ddragon import DataDragon
from highlights.models import (
    Download,
    DownloadStatus,
    Match,
    PlayerGame,
    Render,
    RenderStatus,
    ReviewStatus,
    RiotAccount,
    Streamer,
)
from highlights.moments import Moment, to_groups
from highlights.services.discovery import queue_name, twitch_link
from highlights.services.downloads import DownloadError, check_disk
from highlights.services.vods import offset_from_clock
from highlights.video.audio import Loudness
from highlights.video.clock import read_clock
from highlights.video.frames import FrameError, grab_frame
from highlights.video.render import Piece, RenderError, probe, render, timeline
from highlights.video.thumbnail import ThumbnailInfo, make_thumbnail

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RETRY_AFTER = timedelta(hours=1)
STALE_AFTER = timedelta(hours=3)  # a render still "running" after this was interrupted
BYTES_PER_SECOND = 1.5e6  # 1080p60 at CRF 20 is ~10 Mbit/s, plus some margin

CLOCK_ANCHOR_S = 5.0  # a clip's clock is read this far in (in-game seconds)...
CLOCK_GAP_S = 3.0  # ...and again this much later; both readings must agree
CLOCK_MIN_GAME_S = 60.0  # before this the loading screen may still be up
MIN_SHIFT_S = 1.5  # the clock reads whole seconds: smaller differences are rounding
MAX_SHIFT_S = 30.0  # larger ones are misreads
EDGE_SEARCH_S = 2.5  # clip edges move to the quietest moment within this
MERGE_GAP_S = 1.0  # clips closer than this become one
MIN_CLIP_S = 8.0
CLOCK_WORKERS = 4
FONT = "Friz Quadrata Bold BT.ttf"

POSITIONS = {
    "TOP": "TOP",
    "JUNGLE": "JUNGLE",
    "MIDDLE": "MID",
    "BOTTOM": "ADC",
    "UTILITY": "SUPPORT",
}
MULTI_KILLS = {2: "Double kill", 3: "Triple kill", 4: "Quadra kill", 5: "Penta kill"}
MONSTERS = {
    "BARON_NASHOR": "Baron",
    "RIFTHERALD": "Rift Herald",
    "ATAKHAN": "Atakhan",
    "ELDER_DRAGON": "Elder dragon",
    "FIRE_DRAGON": "Infernal drake",
    "AIR_DRAGON": "Cloud drake",
    "WATER_DRAGON": "Ocean drake",
    "EARTH_DRAGON": "Mountain drake",
    "HEXTECH_DRAGON": "Hextech drake",
    "CHEMTECH_DRAGON": "Chemtech drake",
}


class RenderFailed(Exception):
    pass


def video_path(pg: PlayerGame) -> Path:
    """Where a game's video goes, relative to the data directory."""
    return Path("videos") / pg.account.streamer.twitch_login / f"{pg.match_id}.mp4"


def thumbnail_path(pg: PlayerGame) -> Path:
    return video_path(pg).with_suffix(".jpg")


def games_to_render(
    session: Session, streamer: Streamer | None = None, limit: int | None = None
) -> list[PlayerGame]:
    """Downloaded games without a video yet (or due a retry), newest first."""
    now = datetime.now(UTC)
    query = (
        select(PlayerGame)
        .join(PlayerGame.download)
        .join(PlayerGame.match)
        .join(PlayerGame.account)
        .outerjoin(PlayerGame.render)
        .where(
            Download.status == DownloadStatus.DONE,
            PlayerGame.moments.is_not(None),
            or_(
                Render.id.is_(None),
                and_(
                    Render.status == RenderStatus.FAILED,
                    Render.attempts < MAX_ATTEMPTS,
                    Render.finished_at < now - RETRY_AFTER,
                ),
                and_(
                    Render.status == RenderStatus.RUNNING,
                    Render.started_at < now - STALE_AFTER,
                ),
            ),
        )
        .order_by(Match.started_at.desc())
    )
    if streamer is not None:
        query = query.where(RiotAccount.streamer_id == streamer.id)
    if limit:
        query = query.limit(limit)
    return list(session.scalars(query))


# -- the game at a glance ------------------------------------------------------------


@dataclass(frozen=True)
class GameFacts:
    streamer: str  # display name
    login: str
    champion: str  # display name
    position: str  # "ADC"
    enemy: str | None  # lane opponent's champion, display name
    day: date
    kda: str
    win: bool
    patch: str
    queue: str
    me: dict[str, Any]  # match-v5 participant
    opponent: dict[str, Any] | None


def patch_name(game_version: str) -> str:
    """ "16.23.841.8428" -> "26.23": since 2025 patches are named after the year."""
    major, minor = (int(x) for x in game_version.split(".")[:2])
    return f"{major + 10 if major >= 15 else major}.{minor}"


def game_facts(pg: PlayerGame, dd: DataDragon) -> GameFacts:
    participants = pg.match.details["info"]["participants"]
    me = next(p for p in participants if p["participantId"] == pg.participant_id)
    lane = me.get("teamPosition") or pg.position
    opponent = next(
        (
            p
            for p in participants
            if lane and p["teamId"] != me["teamId"] and p.get("teamPosition") == lane
        ),
        None,
    )
    streamer = pg.account.streamer
    return GameFacts(
        streamer=streamer.display_name,
        login=streamer.twitch_login,
        champion=dd.display_name(pg.champion),
        position=POSITIONS.get(lane, lane),
        enemy=dd.display_name(opponent["championName"]) if opponent else None,
        day=pg.match.started_at.astimezone(UTC).date(),
        kda=f"{pg.kills} / {pg.deaths} / {pg.assists}",
        win=pg.win,
        patch=patch_name(pg.match.game_version),
        queue=queue_name(pg.match.queue_id),
        me=me,
        opponent=opponent,
    )


def _runes(me: dict[str, Any]) -> tuple[int | None, int | None, int | None]:
    """(keystone, primary tree, secondary tree)."""
    styles = me.get("perks", {}).get("styles", [])
    primary = styles[0] if styles else {}
    selections = primary.get("selections") or [{}]
    secondary = styles[1] if len(styles) > 1 else {}
    return selections[0].get("perk"), primary.get("style"), secondary.get("style")


def _items(me: dict[str, Any]) -> list[int]:
    """The final build: items in slot order (empty slots last), then the trinket."""
    items = [me.get(f"item{i}", 0) for i in range(6)]
    return [i for i in items if i] + [0] * items.count(0) + [me.get("item6", 0)]


def thumbnail_info(facts: GameFacts, dd: DataDragon) -> ThumbnailInfo:
    me = facts.me
    keystone, _, secondary = _runes(me)
    spells = (dd.spell_icon(me.get("summoner1Id", 0)), dd.spell_icon(me.get("summoner2Id", 0)))
    return ThumbnailInfo(
        streamer=facts.streamer,
        champion=facts.champion,
        splash=dd.splash(me["championName"]),
        day=facts.day,
        kda=facts.kda,
        win=facts.win,
        position=facts.position,
        position_icon=dd.position_icon(me.get("teamPosition", "")),
        enemy=facts.enemy,
        enemy_icon=dd.champion_icon(facts.opponent["championName"]) if facts.opponent else None,
        keystone=dd.rune_icon(keystone) if keystone else None,
        secondary_tree=dd.rune_icon(secondary) if secondary else None,
        spells=tuple(s for s in spells if s is not None),
        items=tuple(dd.item_icon(i) for i in _items(me)),
        patch=facts.patch,
    )


def make_title(facts: GameFacts) -> str:
    """YouTube allows 100 characters."""
    matchup = f"{facts.champion} {facts.position}"
    if facts.enemy:
        matchup += f" vs {facts.enemy}"
    day = f"[{facts.day:%d/%m/%Y}]"
    title = f"{facts.streamer} | {matchup} | Stream Highlights {day}"
    if len(title) > 100:
        title = f"{facts.streamer} | {matchup} {day}"
    return title[:100]


def _clock(seconds: float) -> str:
    s = max(0, round(seconds))
    if s >= 3600:
        return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"
    return f"{s // 60}:{s % 60:02d}"


def _hashtag(text: str) -> str:
    return "#" + re.sub(r"[^0-9A-Za-z]", "", text)


def make_description(
    facts: GameFacts,
    pg: PlayerGame,
    chapters: list[tuple[float, str]],
    dd: DataDragon,
) -> str:
    me = facts.me
    against = f" against {facts.enemy}" if facts.enemy else ""
    result = "victory" if facts.win else "defeat"
    lines = [
        f"{facts.streamer} plays {facts.champion} {facts.position}{against} "
        f"({facts.queue}, {facts.day.day} {facts.day:%B %Y}): {result}, "
        f"{facts.kda.replace(' ', '')}.",
        "",
    ]
    if chapters:
        lines += [f"{_clock(at)} {label}" for at, label in chapters] + [""]

    keystone, primary, secondary = _runes(me)
    names = [dd.rune_name(r) if r else None for r in (keystone, primary, secondary)]
    if names[0]:
        tree = f" ({names[1]})" if names[1] else ""
        rest = f" / {names[2]}" if names[2] else ""
        lines.append(f"Runes: {names[0]}{tree}{rest}")
    spells = [dd.spell_name(me.get(k, 0)) for k in ("summoner1Id", "summoner2Id")]
    if any(spells):
        lines.append("Summoner spells: " + ", ".join(s for s in spells if s))
    build = [dd.item_name(i) for i in _items(me)[:6] if i]
    if build:
        lines.append("Final build: " + ", ".join(b for b in build if b))
    region = re.sub(r"\d", "", pg.account.platform).upper()
    lines += [f"Account: {pg.account.riot_id} ({region})", f"Patch {facts.patch}", ""]

    if pg.vod_id and pg.vod_offset_s is not None:
        lines.append(f"The game on stream: {twitch_link(pg.vod_id, pg.vod_offset_s - 30)}")
    lines += [f"{facts.streamer} on Twitch: https://www.twitch.tv/{facts.login}", ""]
    lines.append(" ".join(_hashtag(t) for t in ("LeagueOfLegends", facts.streamer, facts.champion)))
    return "\n".join(lines)


# -- clips ----------------------------------------------------------------------------


@dataclass
class Clip:
    start: float  # position in the downloaded file
    end: float
    zero: float  # position of in-game 0:00 used for this clip
    moments: list[Moment] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return self.end - self.start

    def label(self, win: bool) -> str:
        """A chapter title: the most notable thing in the clip, and when it happens on the
        in-game clock."""
        ms = self.moments

        def first(kind: str) -> Moment | None:
            return next((m for m in ms if m.kind == kind), None)

        multis = [m for m in ms if m.kind == "MULTI_KILL" and (m.detail or "").isdigit()]
        kills = [m for m in ms if m.kind == "KILL"]
        objective = first("OBJECTIVE")
        objective_name = MONSTERS.get(objective.detail or "", "Dragon") if objective else ""
        key: Moment | None
        if multis:
            key = max(multis, key=lambda m: int(m.detail or 0))
            what = MULTI_KILLS.get(int(key.detail or 0), "Penta kill")
        elif key := first("GAME_END"):
            what = "Victory" if win else "Defeat"
        elif key := first("ACE"):
            what = "Ace"
        elif key := first("FIRST_BLOOD"):
            what = "First blood"
        elif kills:
            key = kills[0]
            what = f"{len(kills)} kills" if len(kills) > 1 else "Kill"
        elif objective:
            key, what = objective, objective_name
        elif key := first("ASSIST"):
            what = "Assist"
        elif key := first("DEATH"):
            what = "Death"
        elif key := first("BUILDING"):
            what = "Inhibitor" if "INHIBITOR" in (key.detail or "") else "Tower"
        elif key := first("GAME_START"):
            what = "Game start"
        else:
            what = "Highlight"
        if objective and key is not objective and key.kind != "GAME_END":
            what += f" + {objective_name}"
        t = key.t if key else self.start - self.zero
        return f"{what} ({_clock(t)})"

    def to_dict(self, win: bool) -> dict[str, Any]:
        return {
            "start": round(self.start, 2),
            "end": round(self.end, 2),
            "zero": round(self.zero, 2),
            "label": self.label(win),
            "moments": [m.to_dict() for m in self.moments],
        }


def zero_near(path: Path, position: float) -> float | None:
    """The position of in-game 0:00 according to the clock at `position` in the file."""
    samples = []
    for t in (position, position + CLOCK_GAP_S):
        try:
            samples.append((t, read_clock(grab_frame(str(path), t))))
        except FrameError:
            return None
    return offset_from_clock(samples)


def plan_clips(
    moments: list[Moment],
    path: Path,
    zero: float,
    duration: float,
    loudness: Loudness | None,
) -> list[Clip]:
    """Clips (positions in the file at `path`, whose in-game 0:00 is at `zero`)."""
    groups = to_groups(moments)

    def local_zero(group) -> float:
        anchor = group.start + CLOCK_ANCHOR_S
        if anchor < CLOCK_MIN_GAME_S:
            return zero
        found = zero_near(path, zero + anchor)
        if found is None:
            return zero
        shift = found - zero
        if abs(shift) <= MIN_SHIFT_S:
            return zero
        if abs(shift) > MAX_SHIFT_S:
            log.warning("%s: clock at %.0fs says %+.1fs; ignored", path.name, zero + anchor, shift)
            return zero
        log.info("%s: clip at %.0fs moved %+.1fs by the clock", path.name, zero + anchor, shift)
        return found

    with ThreadPoolExecutor(CLOCK_WORKERS) as pool:
        zeros = list(pool.map(local_zero, groups))

    clips: list[Clip] = []
    for group, z in zip(groups, zeros, strict=True):
        start, end = z + group.start, z + group.end
        if loudness is not None:
            start = loudness.quietest(start - EDGE_SEARCH_S, start + EDGE_SEARCH_S)
            end = loudness.quietest(end - EDGE_SEARCH_S, end + EDGE_SEARCH_S)
        start, end = max(0.0, start), min(duration, end)
        if end - start < MIN_CLIP_S:
            continue
        if clips and start <= clips[-1].end + MERGE_GAP_S:
            clips[-1].end = max(clips[-1].end, end)
            clips[-1].moments += group.moments
        else:
            clips.append(Clip(start, end, z, list(group.moments)))
    return clips


# -- rendering ------------------------------------------------------------------------


def _asset(settings: Settings, name: str, wanted: bool) -> Piece | None:
    path = settings.assets_dir / name
    if not wanted or not path.exists():
        return None
    duration, has_audio = probe(path)
    return Piece(path, duration, has_audio=has_audio)


def describe(pg: PlayerGame, dd: DataDragon) -> tuple[str, str]:
    """The generated title and description of a rendered game (its chapters come from the
    clips saved with the render)."""
    facts = game_facts(pg, dd)
    clips = pg.render.clips if pg.render else []
    chapters = [(c["at"], c["label"]) for c in clips if "at" in c and "label" in c]
    return make_title(facts), make_description(facts, pg, chapters, dd)


def write_thumbnail(pg: PlayerGame, settings: Settings, dd: DataDragon) -> Path:
    """Make (or remake) a game's thumbnail. Returns its path relative to the data dir."""
    relative = thumbnail_path(pg)
    info = thumbnail_info(game_facts(pg, dd), dd)
    make_thumbnail(info, settings.assets_dir / FONT, settings.data_dir / relative)
    return relative


def render_game(
    session: Session,
    pg: PlayerGame,
    settings: Settings,
    dd: DataDragon,
    on_progress: Callable[[float, float], None] | None = None,
) -> Render:
    """Render one downloaded game. Records the outcome either way."""
    d = pg.download
    if d is None or d.status != DownloadStatus.DONE or d.game_zero_s is None:
        raise RenderFailed(f"{pg.match_id} hasn't been downloaded")
    relative = video_path(pg)
    out = settings.data_dir / relative

    r = pg.render or Render(player_game=pg, title="", description="", clips=[])
    r.path = relative.as_posix()
    r.status = RenderStatus.RUNNING
    r.attempts = (r.attempts or 0) + 1
    r.error = None
    r.started_at = datetime.now(UTC)
    r.finished_at = None
    session.add(r)
    session.commit()

    try:
        src = settings.data_dir / d.path
        if not src.exists():
            raise RenderFailed(f"{d.path} is missing")
        if not pg.moments:
            raise RenderFailed("The game has no moments (no timeline?)")
        facts = game_facts(pg, dd)
        source_duration, has_audio = probe(src)
        loudness = Loudness.of(src) if has_audio else None
        moments = [Moment.from_dict(m) for m in pg.moments]
        clips = plan_clips(moments, src, d.game_zero_s, source_duration, loudness)
        if not clips:
            raise RenderFailed("No clips")

        intro = _asset(settings, "intro.mp4", settings.render_intro)
        outro = _asset(settings, "outro.mp4", settings.render_outro)
        pieces = [Piece(src, c.duration, c.start, has_audio) for c in clips]
        pieces = [p for p in (intro, *pieces, outro) if p is not None]
        starts, length = timeline(pieces, settings.render_transition_s)
        first = 1 if intro else 0
        # YouTube chapters must start at 0:00, so the first one takes in the intro.
        chapters = [
            (0.0 if i == 0 else starts[first + i], c.label(pg.win)) for i, c in enumerate(clips)
        ]

        r.clips = [
            c.to_dict(pg.win) | {"at": round(at, 2)}
            for c, (at, _) in zip(clips, chapters, strict=True)
        ]
        if r.edited_at is None:  # edited by hand in the panel: keep them
            r.title = make_title(facts)
            r.description = make_description(facts, pg, chapters, dd)
        r.thumbnail_path = write_thumbnail(pg, settings, dd).as_posix()
        session.commit()

        out.parent.mkdir(parents=True, exist_ok=True)
        check_disk(out.parent, length * BYTES_PER_SECOND, settings.min_free_disk_gb)
        began = time.monotonic()
        render(
            pieces,
            out,
            transition=settings.render_transition_s,
            preset=settings.render_preset,
            crf=settings.render_crf,
            on_progress=on_progress,
        )
        r.encode_s = round(time.monotonic() - began, 1)
        r.duration_s = round(probe(out)[0], 2)
        r.size_bytes = out.stat().st_size
        r.status = RenderStatus.DONE
        r.review_status = ReviewStatus.PENDING  # a new video: look at it again
        r.reviewed_at = None
    except (RenderFailed, RenderError, DownloadError, FrameError, httpx.HTTPError, OSError) as exc:
        r.status = RenderStatus.FAILED
        r.error = str(exc)[:300]
    except BaseException:
        r.status = RenderStatus.FAILED
        r.error = "Interrupted"
        raise
    finally:
        r.finished_at = datetime.now(UTC)
        session.commit()
    return r
