"""Find games on stream that no known account explains, to discover a streamer's other
accounts.

1. In each broadcast, take the parts in the League of Legends category (Twitch chapters)
   and leave out the games already known to be there.
2. Read the in-game clock every few minutes in what is left. Two readings that agree on
   where in-game 0:00 was are a game.
3. Estimate when that game started (broadcast start + position - stream delay) and look
   for it among the streamer's accounts' games of any queue: sync only fetches ranked
   games, so normals and ARAMs on known accounts turn up here first.
4. What is still unexplained is an unknown game. A screenshot of its loading screen shows
   the players' names, and `highlights account guess` checks a name against the game.
"""

import logging
import statistics
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from highlights.config import Settings
from highlights.models import (
    AccountStatus,
    Match,
    OffsetSource,
    PlayerGame,
    RiotAccount,
    Streamer,
    UnknownGame,
    UnknownStatus,
    Vod,
)
from highlights.riot import NotFoundError, RiotClient
from highlights.riot.client import RiotAccount as RiotAccountInfo
from highlights.services.vods import delays_by_vod, streamer_games, typical_delay
from highlights.video.frames import BroadcastReader, FrameError

log = logging.getLogger(__name__)

SCAN_STEP_S = 180.0  # a clock reading every 3 minutes: 3+ readings in any real game
SCAN_WORKERS = 4
ZERO_TOLERANCE_S = 3.0  # readings of one game agree on its 0:00 within this
START_TOLERANCE_S = 30.0  # an estimated start matches Riot's game start within this
SEARCH_WINDOW = timedelta(minutes=15)  # Riot match history searched from before a start
MAX_GAME_LENGTH = timedelta(hours=2)
DEFAULT_DELAY_S = 4.0
LIVE_RESCAN_S = 45 * 60  # a live broadcast's last part is scanned again next time
LEAGUE = "League of Legends"

QUEUES = {
    400: "normal draft",
    420: "ranked solo",
    430: "normal blind",
    440: "ranked flex",
    450: "ARAM",
    480: "swiftplay",
    490: "quickplay",
    700: "Clash",
    900: "URF",
    1700: "Arena",
    1710: "Arena",
    1900: "URF",
}

# Riot's default tags (the old server names). Many players keep them.
DEFAULT_TAGS = [
    "NA1",
    "EUW",
    "EUNE",
    "KR1",
    "BR1",
    "LAN",
    "LAS",
    "OCE",
    "TR1",
    "RU",
    "JP1",
    "ME1",
    "SG2",
    "TW2",
    "VN2",
    "PH2",
    "TH2",
]

Span = tuple[float, float]


def queue_name(queue_id: int) -> str:
    return QUEUES.get(queue_id, f"queue {queue_id}")


def twitch_link(vod_id: str, t: float) -> str:
    s = max(0, round(t))
    return f"https://www.twitch.tv/videos/{vod_id}?t={s // 3600}h{s % 3600 // 60}m{s % 60}s"


@dataclass
class DiscoveryReport:
    streamer: str
    vods: int = 0
    scanned_s: float = 0.0
    readings: int = 0
    new: list[UnknownGame] = field(default_factory=list)
    resolved: list[UnknownGame] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


# -- where to look ------------------------------------------------------------------


def subtract(spans: list[Span], holes: list[Span]) -> list[Span]:
    """The parts of `spans` that none of `holes` covers."""
    result: list[Span] = []
    for span in spans:
        pieces = [span]
        for ha, hb in holes:
            remaining: list[Span] = []
            for a, b in pieces:
                if hb <= a or ha >= b:
                    remaining.append((a, b))
                    continue
                if ha > a:
                    remaining.append((a, ha))
                if hb < b:
                    remaining.append((hb, b))
            pieces = remaining
        result.extend(pieces)
    return result


def scan_positions(spans: list[Span], step: float) -> list[float]:
    """Every `step` seconds in each span, starting half a step in (short gaps between
    known games get no readings)."""
    positions = []
    for a, b in spans:
        t = a + step / 2
        while t < b:
            positions.append(round(t, 1))
            t += step
    return positions


def league_spans(chapters: list[dict], start: float, end: float) -> list[Span]:
    """Parts of [start, end] in the League category; all of it if there are no chapters."""
    if not chapters:
        return [(start, end)] if end > start else []
    spans = []
    for c in chapters:
        if c["title"] != LEAGUE:
            continue
        a, b = max(c["start"], start), min(c["end"], end)
        if b > a:
            spans.append((a, b))
    return spans


def known_spans(session: Session, vod: Vod) -> list[Span]:
    """Parts of a broadcast already explained: known games (checked against the clock, or
    of confirmed accounts) and unknown games found before. Includes the loading screen."""
    spans = []
    games = session.scalars(
        select(PlayerGame).where(PlayerGame.vod_id == vod.id, PlayerGame.vod_offset_s.is_not(None))
    )
    for pg in games:
        if pg.offset_source == OffsetSource.CLOCK or pg.account.status == AccountStatus.CONFIRMED:
            spans.append((pg.vod_offset_s - 90, pg.vod_offset_s + pg.match.duration_s + 30))
    for ug in session.scalars(select(UnknownGame).where(UnknownGame.vod_id == vod.id)):
        spans.append((ug.zero_s - 90, ug.last_seen_s + 30))
    return spans


# -- reading the clock ------------------------------------------------------------------


@dataclass(frozen=True)
class SeenGame:
    zero_s: float  # broadcast position of in-game 0:00
    first_s: float
    last_s: float
    readings: int


def group_readings(samples: list[tuple[float, int | None]]) -> list[SeenGame]:
    """Readings that agree on where in-game 0:00 was belong to one game. Only games read
    at least twice count: a single reading may be a misread."""
    points = sorted((t - clock, t) for t, clock in samples if clock is not None)
    groups: list[list[tuple[float, float]]] = []
    for zero, t in points:
        if groups and zero - groups[-1][-1][0] <= ZERO_TOLERANCE_S:
            groups[-1].append((zero, t))
        else:
            groups.append([(zero, t)])
    games = []
    for g in groups:
        if len(g) < 2:
            continue
        times = [t for _, t in g]
        games.append(
            SeenGame(
                zero_s=round(statistics.median(z for z, _ in g), 1),
                first_s=min(times),
                last_s=max(times),
                readings=len(g),
            )
        )
    return sorted(games, key=lambda s: s.zero_s)


def read_clocks(
    reader: BroadcastReader, vod_id: str, positions: list[float], workers: int
) -> tuple[list[tuple[float, int | None]], list[str]]:
    errors: list[str] = []

    def one(t: float) -> tuple[float, int | None]:
        try:
            return t, reader.clock_at(vod_id, t)
        except FrameError as exc:
            errors.append(str(exc))
            return t, None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, positions)), errors


def loading_screen_at(reader: BroadcastReader, vod_id: str, zero_s: float) -> float | None:
    """A position just before the game appears: the loading screen, if it lasts a while.

    The first ~25 s of a game can show an earlier clock than the rest (the game pauses
    briefly after loading), so this steps back from 0:00 until no clock is on screen.
    """
    for back in (10, 20, 30, 40, 50, 60, 75, 90):
        t = zero_s - back
        if t < 0:
            return None
        try:
            if reader.clock_at(vod_id, t) is None:
                return t
        except FrameError:
            return None
    return None


def save_screenshots(
    reader: BroadcastReader, vod: Vod, seen: SeenGame, data_dir: Path
) -> list[str]:
    """Frames that help tell whose game it is: the loading screen (all players' names,
    unless streamer mode hides them) and two in-game frames, where the streamer's name is
    above their champion and in the chat log ("NAME (Champion): ..."). Paths are relative
    to the data directory."""
    folder = Path("discovery") / vod.streamer.twitch_login
    (data_dir / folder).mkdir(parents=True, exist_ok=True)
    moments = [("loading", loading_screen_at(reader, vod.id, seen.zero_s))]
    moments.append(("1m30", seen.zero_s + 90))
    if seen.last_s >= seen.zero_s + 600:
        moments.append(("10m", seen.zero_s + 600))
    saved = []
    for label, t in moments:
        if t is None or t < 0:
            continue
        try:
            frame = reader.frame_at(vod.id, t)
        except FrameError as exc:
            log.warning("No %s screenshot for %s at %.0fs: %s", label, vod.id, t, exc)
            continue
        relative = folder / f"{vod.id}_{round(seen.zero_s)}_{label}.jpg"
        frame.save(data_dir / relative, quality=85)
        saved.append(relative.as_posix())
    return saved


def vod_delay(session: Session, vod: Vod, streamer: Streamer) -> float:
    """Stream delay in a broadcast, from its clock-checked games, else the streamer's usual."""
    games = list(session.scalars(select(PlayerGame).where(PlayerGame.vod_id == vod.id)))
    by_vod = delays_by_vod(games)
    if vod.id in by_vod:
        return by_vod[vod.id]
    since = vod.started_at - timedelta(days=30)
    usual = typical_delay(streamer_games(session, streamer, since))
    return usual if usual is not None else DEFAULT_DELAY_S


def scan_vod(
    session: Session,
    vod: Vod,
    reader: BroadcastReader,
    settings: Settings,
    report: DiscoveryReport,
    step: float = SCAN_STEP_S,
) -> None:
    """Look for unknown games in the part of a broadcast not scanned yet."""
    try:
        vod.chapters = reader.chapters(vod.id)
        live = reader.is_live(vod.id)
        end = reader.playlist(vod.id, refresh=True).duration
    except FrameError as exc:
        report.problems.append(f"Broadcast {vod.id}: {exc}")
        return
    start = vod.scanned_until_s or 0.0
    spans = subtract(league_spans(vod.chapters, start, end), known_spans(session, vod))
    positions = scan_positions(spans, step)
    samples, errors = read_clocks(reader, vod.id, positions, SCAN_WORKERS)
    if errors:
        report.problems.append(f"Broadcast {vod.id}: {len(errors)} frames failed ({errors[0]})")
    report.vods += 1
    report.scanned_s += sum(b - a for a, b in spans)
    report.readings += sum(clock is not None for _, clock in samples)

    delay = vod_delay(session, vod, vod.streamer)
    existing = list(session.scalars(select(UnknownGame).where(UnknownGame.vod_id == vod.id)))
    for seen in group_readings(samples):
        ug = next((u for u in existing if abs(u.zero_s - seen.zero_s) <= 5), None)
        if ug is not None:  # seen again further on (the end of a live broadcast)
            ug.last_seen_s = max(ug.last_seen_s, seen.last_s)
            ug.readings += seen.readings
            continue
        ug = UnknownGame(
            vod=vod,
            zero_s=seen.zero_s,
            last_seen_s=seen.last_s,
            readings=seen.readings,
            started_at=vod.started_at + timedelta(seconds=seen.zero_s - delay),
            screenshots=save_screenshots(reader, vod, seen, settings.data_dir),
            status=UnknownStatus.OPEN,
        )
        session.add(ug)
        existing.append(ug)
        report.new.append(ug)
    vod.scanned_until_s = max(start, end - LIVE_RESCAN_S) if live else end
    session.commit()


# -- explaining what was found -------------------------------------------------------


def _ms(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, UTC)


def riot_game_near(
    session: Session, client: RiotClient, puuid: str, platform: str, when: datetime
) -> tuple[str, int, datetime] | None:
    """The account's game (any queue) that started at `when`: (match id, queue, start)."""
    # Riot filters startTime on the game's start but endTime on its *end*, so the window
    # has to reach past the end of the longest game.
    ids = client.match_ids(
        puuid,
        platform,
        since=when - SEARCH_WINDOW,
        until=when + MAX_GAME_LENGTH,
        match_type=None,
        limit=10,
    )
    for match_id in ids:
        stored = session.get(Match, match_id)
        if stored is not None:
            start, queue = stored.started_at, stored.queue_id
        else:
            try:
                info = client.match(match_id)["info"]
            except NotFoundError:
                continue
            start, queue = _ms(info["gameStartTimestamp"]), info["queueId"]
        if abs((start - when).total_seconds()) <= START_TOLERANCE_S:
            return match_id, queue, start
    return None


def mark_resolved(ug: UnknownGame, match_id: str, account: RiotAccount, note: str) -> None:
    ug.status = UnknownStatus.RESOLVED
    ug.match_id = match_id
    ug.account = account
    ug.notes = note
    ug.resolved_at = datetime.now(UTC)


def resolve_open(
    session: Session, client: RiotClient, streamer: Streamer, report: DiscoveryReport
) -> None:
    """Match open unknown games with the streamer's accounts' games of any queue."""
    open_games = list(
        session.scalars(
            select(UnknownGame)
            .join(Vod)
            .where(Vod.streamer_id == streamer.id, UnknownGame.status == UnknownStatus.OPEN)
            .order_by(UnknownGame.started_at)
        )
    )
    accounts = [a for a in streamer.accounts if a.status != AccountStatus.REJECTED]
    tolerance = timedelta(seconds=START_TOLERANCE_S)
    for ug in open_games:
        # A stored game (e.g. one placed in another broadcast, or outside the sync window).
        pg = session.scalar(
            select(PlayerGame)
            .join(Match)
            .join(RiotAccount)
            .where(
                RiotAccount.streamer_id == streamer.id,
                Match.started_at.between(ug.started_at - tolerance, ug.started_at + tolerance),
            )
        )
        if pg is not None:
            note = f"{queue_name(pg.match.queue_id)} game on {pg.account.riot_id}"
            mark_resolved(ug, pg.match_id, pg.account, note)
            report.resolved.append(ug)
            continue
        for account in accounts:
            hit = riot_game_near(session, client, account.puuid, account.platform, ug.started_at)
            if hit is not None:
                match_id, queue, _ = hit
                mark_resolved(
                    ug, match_id, account, f"{queue_name(queue)} game on {account.riot_id}"
                )
                report.resolved.append(ug)
                break
        session.commit()


def discover(
    session: Session,
    client: RiotClient,
    reader: BroadcastReader,
    streamer: Streamer,
    since: datetime,
    settings: Settings,
    step: float = SCAN_STEP_S,
    rescan: bool = False,
) -> DiscoveryReport:
    report = DiscoveryReport(streamer.twitch_login)
    vods = session.scalars(
        select(Vod).where(Vod.streamer_id == streamer.id).order_by(Vod.started_at)
    )
    for vod in vods:
        if vod.ended_at < since:
            continue
        if rescan:
            vod.scanned_until_s = None
        elif vod.scanned_until_s is not None and vod.scanned_until_s >= vod.duration_s:
            continue  # scanned to the end, and it hasn't grown since the last sync
        scan_vod(session, vod, reader, settings, report, step)
    resolve_open(session, client, streamer, report)
    return report


# -- guessing an account from a name seen on stream ----------------------------------------


def guess_riot_ids(client: RiotClient, name: str, tags: list[str]) -> list[RiotAccountInfo]:
    """Riot accounts called `name` with any of these tags."""
    found = []
    seen: set[str] = set()
    for tag in tags:
        if tag.lower() in seen:
            continue
        seen.add(tag.lower())
        try:
            found.append(client.account_by_riot_id(name, tag))
        except NotFoundError:
            continue
    return found


def tags_to_try(streamer: Streamer) -> list[str]:
    """The streamer's own tags first (people reuse them), then Riot's default ones."""
    return [a.tag_line for a in streamer.accounts] + DEFAULT_TAGS
