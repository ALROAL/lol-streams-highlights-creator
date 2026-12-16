"""Turn a downloaded game into a highlights video: plan the clips, write the title,
description and thumbnail, and encode intro + clips + outro in one ffmpeg run.

Clips come from the game's moments (see moments.py), placed in the file through the
position of in-game 0:00 that was read after the download. Each clip's own position is
checked against the in-game clock too, in case the broadcast skipped or the game paused,
and its edges are moved to the quietest moment nearby, so cuts don't land mid-word.
"""

import logging
import re
import tempfile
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
from highlights.i18n import HASHTAGS, lang, long_date, tr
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
from highlights.services.discovery import queue_name
from highlights.services.downloads import DownloadError, check_disk
from highlights.services.vods import offset_from_clock
from highlights.video.audio import Loudness
from highlights.video.cards import (
    CardError,
    EndCard,
    EndCardInfo,
    Fonts,
    TitleCard,
    TitleCardInfo,
)
from highlights.video.clock import read_clock
from highlights.video.frames import FrameError, grab_frame
from highlights.video.render import (
    Piece,
    RenderError,
    probe,
    render,
    sounding,
    timeline,
    usable_length,
)
from highlights.video.speech import follow_speech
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
EDGE_SEARCH_S = 2.5  # clip edges move to the quietest moment within this...
SPEECH_BACK_S = 3.0  # ...then, if the streamer is talking there, the start up to this much
SPEECH_AHEAD_S = 10.0  # earlier and the end up to this much later, till they pause
MERGE_GAP_S = 1.0  # clips closer than this become one
MIN_CLIP_S = 8.0
CLOCK_WORKERS = 4
LOGO = "shimmeraddict_profile.jpg"  # the channel's picture, on the cards and thumbnails
END_OF_GAME = "End of the game"  # the last clip's name: never "Victory" or "Defeat"

# The opening: the game's biggest play, from this long before it to this long after.
HOOK_BEFORE_S = 6.5
HOOK_AFTER_S = 1.5
HOOK_WORTH = {"ACE": 9, "FIRST_BLOOD": 5, "KILL": 4}  # a multi-kill is worth 10 per kill
HOOK_OBJECTIVES = {"BARON_NASHOR": 7, "ELDER_DRAGON": 7, "ATAKHAN": 6}
MIN_HOOK_WORTH = 8  # e.g. a double kill, an ace, two kills in a fight; less: no opening
HOOK_FROM_S = 16 * 60  # earlier plays are too early to open with...
HOOK_ANYTIME_KILLS = 3  # ...unless they're a triple kill or more
TITLE_CARD_S = 4.0
# The end card hides the streamer talking after the game: their sound fades out over its
# first seconds.
END_CARD_S = 9.0
END_CARD_SOUND_S = 3.0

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
    """Picked, downloaded games without a video yet (or due a retry), the soonest to be
    published first."""
    now = datetime.now(UTC)
    query = (
        select(PlayerGame)
        .join(PlayerGame.download)
        .join(PlayerGame.match)
        .join(PlayerGame.account)
        .outerjoin(PlayerGame.render)
        .where(
            Download.status == DownloadStatus.DONE,
            Download.deleted_at.is_(None),
            PlayerGame.slot_at.is_not(None),  # picked, and not given up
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
        .order_by(PlayerGame.slot_at, Match.started_at.desc())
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
    platform: str  # its name: Twitch or Kick
    champion: str  # display name
    position: str  # "ADC"
    enemy: str | None  # lane opponent's champion, display name
    day: date
    win: bool  # only for the end card: the title, description and thumbnail don't tell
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
        platform=streamer.platform_name,
        champion=dd.display_name(pg.champion),
        position=tr(POSITIONS.get(lane, lane)),
        enemy=dd.display_name(opponent["championName"]) if opponent else None,
        day=pg.match.started_at.astimezone(UTC).date(),
        win=pg.win,
        patch=patch_name(pg.match.game_version),
        queue=tr(queue_name(pg.match.queue_id)),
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


def channel_logo(settings: Settings) -> Path | None:
    logo = settings.assets_dir / LOGO
    return logo if logo.exists() else None


def thumbnail_info(facts: GameFacts, dd: DataDragon, logo: Path | None) -> ThumbnailInfo:
    me = facts.me
    keystone, _, secondary = _runes(me)
    spells = (dd.spell_icon(me.get("summoner1Id", 0)), dd.spell_icon(me.get("summoner2Id", 0)))
    return ThumbnailInfo(
        streamer=facts.streamer,
        champion=facts.champion,
        splash=dd.splash(me["championName"]),
        day=facts.day,
        patch=facts.patch,
        position=facts.position,
        champion_icon=dd.champion_icon(me["championName"]),
        enemy=facts.enemy,
        enemy_icon=dd.champion_icon(facts.opponent["championName"]) if facts.opponent else None,
        logo=logo,
        keystone=dd.rune_icon(keystone) if keystone else None,
        secondary_tree=dd.rune_icon(secondary) if secondary else None,
        spells=tuple(s for s in spells if s is not None),
        items=tuple(dd.item_icon(i) for i in _items(me)),
    )


def title_card_info(facts: GameFacts, dd: DataDragon, logo: Path | None) -> TitleCardInfo:
    me = facts.me
    keystone, primary, secondary = _runes(me)
    trees = [dd.rune_name(r) for r in (primary, secondary) if r]
    spells = [dd.spell_icon(me.get(k, 0)) for k in ("summoner1Id", "summoner2Id")]
    return TitleCardInfo(
        streamer=facts.streamer,
        champion=facts.champion,
        position=facts.position,
        splash=dd.splash(me["championName"]),
        day=facts.day,
        patch=facts.patch,
        queue=facts.queue,
        champion_icon=dd.champion_icon(me["championName"]),
        enemy=facts.enemy,
        enemy_icon=dd.champion_icon(facts.opponent["championName"]) if facts.opponent else None,
        logo=logo,
        keystone=dd.rune_icon(keystone) if keystone else None,
        keystone_name=dd.rune_name(keystone) if keystone else None,
        secondary_tree=dd.rune_icon(secondary) if secondary else None,
        trees=tuple(t for t in trees if t),
        spells=tuple(s for s in spells if s is not None),
    )


def end_card_info(
    facts: GameFacts, pg: PlayerGame, dd: DataDragon, logo: Path | None
) -> EndCardInfo:
    me = facts.me
    keystone, _, secondary = _runes(me)
    spells = (dd.spell_icon(me.get("summoner1Id", 0)), dd.spell_icon(me.get("summoner2Id", 0)))
    share = (me.get("challenges") or {}).get("killParticipation")
    return EndCardInfo(
        streamer=facts.streamer,
        champion=facts.champion,
        position=facts.position,
        splash=dd.splash(me["championName"]),
        win=facts.win,
        kills=pg.kills,
        deaths=pg.deaths,
        assists=pg.assists,
        cs=me.get("totalMinionsKilled", 0) + me.get("neutralMinionsKilled", 0),
        damage=me.get("totalDamageDealtToChampions", 0),
        gold=me.get("goldEarned", 0),
        vision=me.get("visionScore", 0),
        duration_s=pg.match.duration_s,
        kill_share=float(share) if isinstance(share, (int, float)) else None,
        enemy=facts.enemy,
        items=tuple(dd.item_icon(i) for i in _items(me)),
        keystone=dd.rune_icon(keystone) if keystone else None,
        secondary_tree=dd.rune_icon(secondary) if secondary else None,
        spells=tuple(s for s in spells if s is not None),
        logo=logo,
    )


def make_title(facts: GameFacts) -> str:
    """YouTube allows 100 characters."""
    matchup = f"{facts.champion} {facts.position}"
    if facts.enemy:
        matchup += f" vs {facts.enemy}"
    title = tr("{streamer} | {matchup} | Stream Highlights").format(  # no date (user's choice)
        streamer=facts.streamer, matchup=matchup
    )
    if len(title) > 100:
        title = f"{facts.streamer} | {matchup}"
    return title[:100]


def _clock(seconds: float) -> str:
    s = max(0, round(seconds))
    if s >= 3600:
        return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"
    return f"{s // 60}:{s % 60:02d}"


def _hashtag(text: str) -> str:
    return "#" + re.sub(r"[\W_]", "", text)  # letters (ñ, é too) and digits


def make_description(facts: GameFacts, pg: PlayerGame, dd: DataDragon) -> str:
    """No result and no K/D/A: the video shouldn't be spoiled before it's watched. No
    timestamps either: YouTube would turn them into chapters, which the channel doesn't
    use."""
    me = facts.me
    against = tr(" against {enemy}").format(enemy=facts.enemy) if facts.enemy else ""
    lines = [
        tr("{streamer} plays {champion} {position}{against} ({queue}, {day}).").format(
            streamer=facts.streamer,
            champion=facts.champion,
            position=facts.position,
            against=against,
            queue=facts.queue,
            day=long_date(facts.day),
        ),
        "",
    ]

    keystone, primary, secondary = _runes(me)
    names = [dd.rune_name(r) if r else None for r in (keystone, primary, secondary)]
    if names[0]:
        tree = f" ({names[1]})" if names[1] else ""
        rest = f" / {names[2]}" if names[2] else ""
        lines.append(tr("Runes: {runes}").format(runes=f"{names[0]}{tree}{rest}"))
    spells = [dd.spell_name(me.get(k, 0)) for k in ("summoner1Id", "summoner2Id")]
    if any(spells):
        lines.append(
            tr("Summoner spells: {spells}").format(spells=", ".join(s for s in spells if s))
        )
    build = [dd.item_name(i) for i in _items(me)[:6] if i]
    if build:
        lines.append(tr("Final build: {build}").format(build=", ".join(b for b in build if b)))
    region = re.sub(r"\d", "", pg.account.platform).upper()
    lines += [
        tr("Account: {account} ({region})").format(account=pg.account.riot_id, region=region),
        tr("Patch {patch}").format(patch=facts.patch),
        "",
    ]

    if pg.vod is not None and pg.vod_offset_s is not None:
        url = pg.vod.link(pg.vod_offset_s - 30)
        lines.append(tr("The game on stream: {url}").format(url=url))
    url = pg.account.streamer.channel_url
    lines += [
        tr("{streamer} on {platform}: {url}").format(
            streamer=facts.streamer, platform=facts.platform, url=url
        ),
        "",
    ]
    hashtags = [*HASHTAGS.get(lang(), HASHTAGS["en"]), facts.streamer, facts.champion]
    lines.append(" ".join(_hashtag(t) for t in hashtags))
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

    def label(self) -> str:
        """A chapter title: the most notable thing in the clip, and when it happens on the
        in-game clock. The end of the game doesn't say who won."""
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
            what = END_OF_GAME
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": round(self.start, 2),
            "end": round(self.end, 2),
            "zero": round(self.zero, 2),
            "label": self.label(),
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
    position: str | None = None,
) -> list[Clip]:
    """Clips (positions in the file at `path`, whose in-game 0:00 is at `zero`), for a
    player in this role."""
    groups = to_groups(moments, position=position)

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
            # Not the game's end: the end card has the streamer after the game.
            if not any(m.kind == "GAME_END" for m in group.moments):
                start, end = follow_speech(
                    path, start, end, SPEECH_BACK_S, SPEECH_AHEAD_S, duration
                )
        start, end = max(0.0, start), min(duration, end)
        if end - start < MIN_CLIP_S:
            continue
        if clips and start <= clips[-1].end + MERGE_GAP_S:
            clips[-1].end = max(clips[-1].end, end)
            clips[-1].moments += group.moments
        else:
            clips.append(Clip(start, end, z, list(group.moments)))
    return without_silences(clips, loudness) if loudness is not None else clips


def without_silences(clips: list[Clip], loudness: Loudness) -> list[Clip]:
    """The clips without the broadcast's stretches of no sound at all (muted by Twitch
    without it saying so, or the stream's sound lost): each keeps its longest stretch with
    sound and the moments in it; one left too short, or with none of them, is left out."""
    kept = []
    for clip in clips:
        silent = loudness.silences(clip.start, clip.end)
        if silent:
            start, end = sounding(clip.start, clip.end, silent)
            moments = [m for m in clip.moments if start <= clip.zero + m.t <= end]
            left_out = end - start < MIN_CLIP_S or not moments
            log.warning(
                "No sound in %s of the clip at %.0fs: %s",
                ", ".join(f"{a:.0f}-{b:.0f}s" for a, b in silent),
                clip.start,
                "left out" if left_out else f"kept {start:.0f}-{end:.0f}s",
            )
            if left_out:
                continue
            clip = Clip(start, end, clip.zero, moments)
        kept.append(clip)
    return kept


# -- rendering ------------------------------------------------------------------------


def _asset(settings: Settings, name: str) -> Piece | None:
    path = settings.assets_dir / name
    if not path.exists():
        return None
    duration, has_audio = probe(path)
    return Piece(path, duration, has_audio=has_audio)


def describe(pg: PlayerGame, dd: DataDragon) -> tuple[str, str]:
    """The generated title and description of a rendered game."""
    facts = game_facts(pg, dd)
    return make_title(facts), make_description(facts, pg, dd)


def write_thumbnail(pg: PlayerGame, settings: Settings, dd: DataDragon) -> Path:
    """Make (or remake) a game's thumbnail. Returns its path relative to the data dir."""
    relative = thumbnail_path(pg)
    info = thumbnail_info(game_facts(pg, dd), dd, channel_logo(settings))
    make_thumbnail(info, Fonts.in_assets(settings.assets_dir), settings.data_dir / relative)
    return relative


def best_moment(clips: list[Clip]) -> float | None:
    """Where the game's biggest play happens in the file (a multi-kill, an ace, a fight
    with several kills, a Baron), for the opening of the video. None if nothing stands out.
    Only plays from minute 16 on count, unless they're a triple kill or more. The end of
    the game is left out: it would give the result away."""
    best: tuple[float, float] | None = None  # (worth, position)
    for c in clips:
        kills = [m.t for m in c.moments if m.kind == "KILL"]
        for m in c.moments:
            multi = int(m.detail) if m.kind == "MULTI_KILL" and (m.detail or "").isdigit() else 0
            if m.t < HOOK_FROM_S and multi < HOOK_ANYTIME_KILLS:
                continue
            if multi:
                worth = 10.0 * multi
            elif m.kind == "OBJECTIVE":
                worth = HOOK_OBJECTIVES.get(m.detail or "", 0)
            else:
                worth = HOOK_WORTH.get(m.kind, 0)
            if not worth:
                continue
            worth += 2 * sum(1 for k in kills if 0 < m.t - k <= 10)  # part of a fight
            if best is None or worth > best[0]:
                best = (worth, c.zero + m.t)
    if best is None or best[0] < MIN_HOOK_WORTH:
        return None
    return best[1]


@dataclass
class VideoPlan:
    pieces: list[Piece]
    clips: list[Clip]
    chapters: list[tuple[float, str]]  # (position in the video, title)
    length: float
    facts: GameFacts


def plan_video(
    pg: PlayerGame,
    settings: Settings,
    dd: DataDragon,
    workdir: Path,
    *,
    intro: str | None = None,
    outro: str | None = None,
    on_step: Callable[[str], None] | None = None,
) -> VideoPlan:
    """Everything that goes into a game's video, in order. Cards are made in `workdir`."""
    intro = intro or settings.intro_style
    outro = outro or settings.outro_style
    step = on_step or (lambda _: None)
    d = pg.download
    if d is None or d.status != DownloadStatus.DONE or d.game_zero_s is None:
        raise RenderFailed(f"{pg.match_id} hasn't been downloaded")
    if d.deleted_at is not None:
        raise RenderFailed(
            f"{pg.match_id}'s download was deleted to save space: download it again first"
        )
    src = settings.data_dir / d.path
    if not src.exists():
        raise RenderFailed(f"{d.path} is missing")
    if not pg.moments:
        raise RenderFailed("The game has no moments (no timeline?)")

    step("Planning the clips")
    facts = game_facts(pg, dd)
    source_duration, has_audio = probe(src)
    loudness = Loudness.of(src) if has_audio else None
    moments = [Moment.from_dict(m) for m in pg.moments]
    clips = plan_clips(moments, src, d.game_zero_s, source_duration, loudness, pg.position)
    if not clips:
        raise RenderFailed("No clips")

    transition = settings.render_transition_s
    fonts = Fonts.in_assets(settings.assets_dir)
    logo = channel_logo(settings)
    sound = src if has_audio else None
    before: list[Piece] = []
    after: list[Piece] = []

    if intro == "file":
        before += [p for p in [_asset(settings, "intro.mp4")] if p]
    elif intro in ("moment+card", "card"):
        hook = best_moment(clips) if intro == "moment+card" else None
        step("Making the title card")
        card = workdir / "title.mp4"
        TitleCard(title_card_info(facts, dd, logo), fonts, TITLE_CARD_S).write(card)
        if hook is not None:
            start = max(0.0, hook - HOOK_BEFORE_S)
            end = min(source_duration, hook + HOOK_AFTER_S)
            before.append(Piece(src, end - start, start, has_audio))
            # The fight's sound goes on under the card, without a jump in the crossfade.
            sound_at = start + usable_length(end - start) - transition
        else:
            # The first clip's sound starts under the card and runs on into the clip.
            sound_at = max(0.0, clips[0].start - usable_length(TITLE_CARD_S) + transition)
        before.append(
            Piece(card, TITLE_CARD_S, has_audio=False, audio_from=sound, audio_start=sound_at)
        )

    if outro == "file":
        after += [p for p in [_asset(settings, "outro.mp4")] if p]
    elif outro == "card":
        step("Making the end card")
        card = workdir / "end.mp4"
        EndCard(end_card_info(facts, pg, dd, logo), fonts, END_CARD_S).write(card)
        last = clips[-1]
        after.append(
            Piece(
                card,
                END_CARD_S,
                has_audio=False,
                audio_from=sound,  # the streamer after the game, fading out, then silence
                audio_start=last.start + usable_length(last.duration) - transition,
                fade_out=(0.0, END_CARD_SOUND_S),
            )
        )

    pieces = [*before, *(Piece(src, c.duration, c.start, has_audio) for c in clips), *after]
    starts, length = timeline(pieces, transition)
    first = len(before)
    # Each clip is a chapter in the panel (the video page, the retention chart); the first
    # takes in the intro.
    chapters = [(0.0 if i == 0 else starts[first + i], c.label()) for i, c in enumerate(clips)]
    return VideoPlan(pieces, clips, chapters, length, facts)


def _workdir(settings: Settings) -> tempfile.TemporaryDirectory:
    """Scratch space for the cards, on the same disk as the videos."""
    base = settings.data_dir / "tmp"
    base.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=base)


def preview_game(
    pg: PlayerGame,
    settings: Settings,
    dd: DataDragon,
    out: Path,
    *,
    intro: str | None = None,
    outro: str | None = None,
    on_step: Callable[[str], None] | None = None,
    on_progress: Callable[[float, float], None] | None = None,
) -> VideoPlan:
    """Render a game's video to `out` with the given styles, leaving its saved video and
    the database alone: to try a look before making it the default."""
    with _workdir(settings) as tmp:
        plan = plan_video(pg, settings, dd, Path(tmp), intro=intro, outro=outro, on_step=on_step)
        check_disk(out.parent, plan.length * BYTES_PER_SECOND, settings.min_free_disk_gb)
        render(
            plan.pieces,
            out,
            transition=settings.render_transition_s,
            preset=settings.render_preset,
            crf=settings.render_crf,
            on_progress=on_progress,
        )
    return plan


def render_game(
    session: Session,
    pg: PlayerGame,
    settings: Settings,
    dd: DataDragon,
    on_progress: Callable[[float, float], None] | None = None,
    on_step: Callable[[str], None] | None = None,
) -> Render:
    """Render one downloaded game. Records the outcome either way."""
    d = pg.download
    if d is None or d.status != DownloadStatus.DONE or d.game_zero_s is None:
        raise RenderFailed(f"{pg.match_id} hasn't been downloaded")
    if d.deleted_at is not None:
        raise RenderFailed(
            f"{pg.match_id}'s download was deleted to save space: download it again first"
        )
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
        with _workdir(settings) as tmp:
            plan = plan_video(pg, settings, dd, Path(tmp), on_step=on_step)
            r.clips = [
                c.to_dict() | {"at": round(at, 2)}
                for c, (at, _) in zip(plan.clips, plan.chapters, strict=True)
            ]
            if r.edited_at is None:  # edited by hand in the panel: keep them
                r.title = make_title(plan.facts)
                r.description = make_description(plan.facts, pg, dd)
            r.thumbnail_path = write_thumbnail(pg, settings, dd).as_posix()
            session.commit()

            out.parent.mkdir(parents=True, exist_ok=True)
            check_disk(out.parent, plan.length * BYTES_PER_SECOND, settings.min_free_disk_gb)
            began = time.monotonic()
            render(
                plan.pieces,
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
        r.deleted_at = None
        if settings.review_videos:
            r.review_status = ReviewStatus.PENDING  # a new video: look at it again
            r.reviewed_at = None
        elif r.review_status != ReviewStatus.REJECTED:  # yours stays yours
            r.review_status = ReviewStatus.APPROVED
            r.reviewed_at = datetime.now(UTC)
    except (
        RenderFailed,
        RenderError,
        CardError,
        DownloadError,
        FrameError,
        httpx.HTTPError,
        OSError,
    ) as exc:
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
