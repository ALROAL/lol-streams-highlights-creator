"""Settings: defaults, overridden by environment variables or `.env`, overridden in turn by
values saved in the admin panel (the `app_settings` table).

Each field carries what the panel needs to show it: a group, a help text and, where it
applies, the allowed choices. Fields marked env_only (paths inside the container, the
database address, the panel password) can only be set in `.env`.
"""

import logging
import re
from dataclasses import dataclass
from datetime import date, time
from functools import lru_cache
from pathlib import Path
from typing import Any, NamedTuple

from pydantic import Field, SecretStr, ValidationError, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger(__name__)

GROUPS = [
    "Channel",
    "Riot API",
    "Twitch",
    "Choosing games",
    "Game score",
    "Downloads",
    "Rendering",
    "YouTube",
    "Shorts",
    "Automation",
    "Storage",
    "Panel",
]
POSITIONS = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
X264_PRESETS = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower"]
PIPELINE_STEPS = [
    "sync",
    "discover",
    "pick",
    "shorts pick",
    "download",
    "render",
    "shorts make",
    "youtube upload",
    "youtube stats",
    "cleanup",
]
# Role names as people say them -> Riot's teamPosition.
ROLES = {
    "TOP": "TOP",
    "JUNGLE": "JUNGLE",
    "JG": "JUNGLE",
    "MID": "MIDDLE",
    "MIDDLE": "MIDDLE",
    "ADC": "BOTTOM",
    "BOT": "BOTTOM",
    "BOTTOM": "BOTTOM",
    "SUPPORT": "UTILITY",
    "SUP": "UTILITY",
    "UTILITY": "UTILITY",
}
ROLE_NAMES = {
    "TOP": "TOP",
    "JUNGLE": "JUNGLE",
    "MIDDLE": "MID",
    "BOTTOM": "ADC",
    "UTILITY": "SUPPORT",
}
PRIVACY = ["scheduled", "public", "unlisted", "private"]
SLOT_RE = re.compile(r"(\()?([01]?\d|2[0-3]):([0-5]\d)(\))?")
DAY_RE = re.compile(r"(?:(\d{4})-)?(\d{1,2})-(\d{1,2})")


class Slot(NamedTuple):
    at: time
    extra: bool  # only used when videos are waiting


def parse_slots(text: str) -> list[Slot]:
    """ "09:00, (09:45), 12:00" -> publish times, sorted, without repeats. A time in
    brackets is an extra one."""
    found: dict[time, bool] = {}
    for part in re.split(r"[,;\s]+", text.strip()):
        if not part:
            continue
        m = SLOT_RE.fullmatch(part)
        if not m or bool(m[1]) != bool(m[4]):
            raise ValueError(f"{part!r} isn't a time like 18:00 or (18:45)")
        found[time(int(m[2]), int(m[3]))] = bool(m[1])
    if not any(not extra for extra in found.values()):
        raise ValueError("give at least one time without brackets, like 18:00")
    return [Slot(at, extra) for at, extra in sorted(found.items())]


def format_slots(slots: list[Slot]) -> str:
    return ", ".join(f"({s.at:%H:%M})" if s.extra else f"{s.at:%H:%M}" for s in slots)


def thanksgiving(year: int) -> date:
    """The fourth Thursday of November (in the US)."""
    first = date(year, 11, 1)
    return date(year, 11, 1 + (3 - first.weekday()) % 7 + 21)


@dataclass(frozen=True)
class Holidays:
    every_year: frozenset[tuple[int, int]]  # (month, day)
    once: frozenset[date]
    thanksgiving: bool

    def __contains__(self, day: date) -> bool:
        return (
            (day.month, day.day) in self.every_year
            or day in self.once
            or (self.thanksgiving and day == thanksgiving(day.year))
        )


def parse_holidays(text: str) -> Holidays:
    """ "12-25, 01-01, 2026-11-08, thanksgiving": MM-DD every year, YYYY-MM-DD once."""
    every_year: set[tuple[int, int]] = set()
    once: set[date] = set()
    thanks = False
    for part in re.split(r"[,;\s]+", text.strip()):
        if not part:
            continue
        if part.lower() == "thanksgiving":
            thanks = True
            continue
        m = DAY_RE.fullmatch(part)
        try:
            if not m:
                raise ValueError
            day = date(int(m[1] or 2000), int(m[2]), int(m[3]))  # 2000: Feb 29 exists
        except ValueError:
            raise ValueError(
                f"{part!r} isn't a day like 12-25 (every year) or 2026-11-08 (once)"
            ) from None
        if m[1]:
            once.add(day)
        else:
            every_year.add((day.month, day.day))
    return Holidays(frozenset(every_year), frozenset(once), thanks)


def parse_role_mix(text: str) -> dict[str, float]:
    """ "MID 3, ADC 3, TOP 3, SUPPORT 1" -> {"MIDDLE": 3, ...}: the share of the videos
    each role should get. Roles left out (or 0) aren't picked."""
    mix: dict[str, float] = {}
    for part in re.split(r"[,;]+", text.strip()):
        if not part.strip():
            continue
        m = re.fullmatch(r"\s*([A-Za-z]+)\s*[:= ]\s*(\d+(?:\.\d+)?)\s*", part)
        role = ROLES.get(m[1].upper()) if m else None
        if not m or role is None:
            raise ValueError(f"{part.strip()!r} isn't a role and a number, like MID 3")
        mix[role] = float(m[2])
    if not any(mix.values()):
        raise ValueError("give at least one role a number above 0, like MID 3")
    return {role: weight for role, weight in mix.items() if weight > 0}


def format_role_mix(mix: dict[str, float]) -> str:
    return ", ".join(f"{ROLE_NAMES[r]} {w:g}" for r, w in mix.items())


INTRO_STYLES = ["moment+card", "card", "file", "none"]
OUTRO_STYLES = ["card", "file", "none"]


def _field(default: Any, group: str, help: str, *, extra: dict | None = None, **kw: Any) -> Any:
    return Field(
        default, description=help, json_schema_extra={"group": group, **(extra or {})}, **kw
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    channel_language: str = _field(
        "en",
        "Channel",
        "The language of everything viewers see: titles, descriptions, tags, playlists, "
        "cards, thumbnails, Shorts, captions and the names of champions, items, runes and "
        "spells. The panel stays in English. One per instance (Shimmer Addict ESP runs its "
        "own, with es).",
        extra={"env_only": True, "choices": ["en", "es"]},
    )
    channel_name: str = _field(
        "Shimmer Addict",
        "Channel",
        "The channel's name on the cards, thumbnails, Shorts and banner.",
        extra={"env_only": True},
    )

    riot_api_key: SecretStr = _field(
        SecretStr(""),
        "Riot API",
        "From developer.riotgames.com. Development keys expire 24 hours after they are made.",
    )
    riot_rate_limits: str = _field(
        "20:1,100:120",
        "Riot API",
        'Requests allowed per window, like Riot\'s X-App-Rate-Limit header: "count:seconds,...".'
        " Development keys: 20 per second and 100 per 2 minutes.",
    )
    riot_account_cluster: str = _field(
        "europe",
        "Riot API",
        "Cluster used to look up Riot IDs. Any of them finds any account.",
        extra={"choices": ["americas", "asia", "europe"]},
    )

    twitch_client_id: str = _field(
        "", "Twitch", "Twitch app (client credentials) from dev.twitch.tv."
    )
    twitch_client_secret: SecretStr = _field(SecretStr(""), "Twitch", "The Twitch app's secret.")
    vod_max_height: int = _field(
        1080, "Twitch", "Quality frames are read and games downloaded at (pixels high).", ge=360
    )
    max_stream_delay_s: float = _field(
        600, "Twitch", "Stream delays above this (seconds) mean a clock reading was wrong.", gt=0
    )

    database_url: str = _field(
        "postgresql+psycopg://highlights:highlights@localhost:5432/highlights",
        "Panel",
        "Postgres address.",
        extra={"env_only": True},
    )
    data_dir: Path = _field(
        Path("data"),
        "Panel",
        "Downloads, videos, thumbnails and screenshots go here.",
        extra={"env_only": True},
    )
    assets_dir: Path = _field(
        Path("assets"), "Panel", "Intro, outro and the thumbnail font.", extra={"env_only": True}
    )
    admin_password: SecretStr = _field(
        SecretStr(""),
        "Panel",
        "If set, the panel asks for it (any user name). It only listens on this machine anyway.",
        extra={"env_only": True},
    )

    match_type: str = _field(
        "ranked",
        "Choosing games",
        "Which games are fetched from Riot.",
        extra={"choices": ["ranked", "normal", "tourney"]},
    )
    sync_lookback_days: int = _field(
        3, "Choosing games", "How many days back sync and discover look by default.", ge=1
    )
    min_game_duration_s: int = _field(
        12 * 60, "Choosing games", "Shorter games (seconds) don't get a video.", ge=0
    )
    excluded_positions: list[str] = _field(
        [],
        "Choosing games",
        "Games in these roles don't get a video. Changing it checks every game again.",
        extra={"choices": POSITIONS},
    )
    min_score: float = _field(
        0.5, "Choosing games", "Games scoring below this (0-1) don't get a video.", ge=0, le=1
    )
    score_win: float = _field(
        0.20,
        "Game score",
        "Points for a win. A game's score decides whether it gets a video "
        "(Lowest score) and how early it's picked. Changing these rescores every game.",
        ge=0,
    )
    score_kill: float = _field(0.025, "Game score", "Points for each kill.", ge=0)
    score_assist: float = _field(0.01, "Game score", "Points for each assist.", ge=0)
    score_death: float = _field(0.0, "Game score", "Points taken off for each death.", ge=0)
    score_double: float = _field(0.01, "Game score", "Points for each double kill.", ge=0)
    score_triple: float = _field(0.0625, "Game score", "Points for each triple kill.", ge=0)
    score_quadra: float = _field(0.125, "Game score", "Points for each quadra kill.", ge=0)
    score_penta: float = _field(0.25, "Game score", "Points for each penta kill.", ge=0)
    pick_fresh_h: int = _field(
        36,
        "Choosing games",
        "Games and plays are picked for a video or a Short only if they ended at most this "
        "many hours before its publish time, unless there's none: then an older one (see "
        "Oldest games). The pick step fills each publish time 1 to 2 hours before it, so the "
        "newest games get it.",
        ge=1,
    )
    pick_max_age_h: int = _field(
        48,
        "Choosing games",
        "Games older than this many hours are never picked, for a video or a Short, even "
        "when there's nothing newer.",
        ge=1,
    )
    pick_role_mix: str = _field(
        "MID 3, ADC 3, TOP 3, JUNGLE 3, SUPPORT 1",
        "Choosing games",
        "The share of the videos each role should get over a week. Roles left out aren't picked.",
    )
    pick_variety_h: float = _field(
        6,
        "Choosing games",
        "How hard the pick step keeps the mix of streamers and roles: a game counts as this "
        "many hours older for each video its streamer, and its role, has had over their share "
        "in the last 7 days (and as younger for each one under). 0 = newest first, whoever "
        "it is.",
        ge=0,
    )

    download_before_s: float = _field(
        30, "Downloads", "Seconds downloaded before in-game 0:00.", ge=0
    )
    download_after_s: float = _field(
        45, "Downloads", "Seconds downloaded after the end of the game.", ge=0
    )
    download_workers: int = _field(8, "Downloads", "Segments fetched at once.", ge=1, le=32)
    min_free_disk_gb: float = _field(
        20,
        "Storage",
        "Downloads and renders don't start if they would leave less free space (GB).",
        ge=0,
    )

    intro_style: str = _field(
        "moment+card",
        "Rendering",
        "How videos start. moment+card: the game's best play (from minute 16 on, or a triple "
        "kill or more at any time), then a title card (streamer, champion, matchup, runes, "
        "spells) with the game's sound going on underneath. card: only the title card. file: "
        "assets/intro.mp4. none: straight into the first clip.",
        extra={"choices": INTRO_STYLES},
    )
    outro_style: str = _field(
        "card",
        "Rendering",
        "How videos end. card: a 9-second end card with the result, final numbers and build; "
        "the game's sound fades out over its first 3 seconds. file: assets/outro.mp4. none: "
        "they end with the last clip.",
        extra={"choices": OUTRO_STYLES},
    )
    render_transition_s: float = _field(
        0.5, "Rendering", "Length of the crossfades between clips (seconds).", gt=0, le=3
    )
    render_preset: str = _field(
        "fast",
        "Rendering",
        "x264 speed. YouTube re-encodes everything, so faster presets lose little.",
        extra={"choices": X264_PRESETS},
    )
    render_crf: int = _field(
        20, "Rendering", "x264 quality: lower is better and bigger (18-23 is usual).", ge=0, le=51
    )

    youtube_client_id: str = _field(
        "",
        "YouTube",
        "OAuth client of type Web application, from console.cloud.google.com (the YouTube "
        "page lists the steps and the redirect URI to give it). Then connect the channel on "
        "the YouTube page.",
    )
    youtube_client_secret: SecretStr = _field(
        SecretStr(""), "YouTube", "The OAuth client's secret."
    )
    youtube_privacy: str = _field(
        "scheduled",
        "YouTube",
        "How uploads go up. scheduled: private until the next free publish time below, then "
        "YouTube makes them public. public: right away. unlisted or private: to publish by "
        "hand in YouTube Studio.",
        extra={"choices": PRIVACY},
    )
    youtube_times_weekdays: str = _field(
        "09:00, (09:45), 12:00, 15:00, 18:00, (18:45), 21:00",
        "YouTube",
        "Publish times from Monday to Friday, one video each. Times in brackets are extra: "
        "used only while videos are waiting (when the next free time without brackets is more "
        "than a day away), so a day gets 5 videos, or 7 when there are plenty.",
    )
    youtube_times_weekends: str = _field(
        "08:00, 09:00, 11:00, 13:00, 14:00, 17:00, 20:00",
        "YouTube",
        "Publish times on Saturday and Sunday (brackets: extra, as above).",
    )
    youtube_times_holidays: str = _field(
        "08:00, 09:00, 12:00, 15:00, 17:00, 19:00, 21:00",
        "YouTube",
        "Publish times on the holidays and event days below (brackets: extra, as above).",
    )
    youtube_holidays: str = _field(
        "12-24, 12-25, 12-31, 01-01, thanksgiving",
        "YouTube",
        "Holidays and big gaming days, which use the holiday times: MM-DD every year, "
        "YYYY-MM-DD once (e.g. a Worlds final), thanksgiving for the fourth Thursday of "
        "November.",
    )
    youtube_timezone: str = _field(
        "UTC",
        "YouTube",
        "Time zone of the publish times and of the days (when a weekend starts), e.g. UTC, "
        "Europe/Madrid or America/New_York.",
    )
    youtube_auto_upload: bool = _field(
        True,
        "YouTube",
        "Approving a video queues its upload (once a channel is connected). Off: upload from "
        "the YouTube page, or with the youtube upload step of the schedule.",
    )
    youtube_playlists: bool = _field(
        True,
        "YouTube",
        'Add each video to its streamer\'s playlist ("tyler1 Stream Highlights"), made when '
        "missing.",
    )

    shorts_times_weekdays: str = _field(
        "10:30, 13:30, 16:30, 19:30, 22:30",
        "Shorts",
        "When the best-play Shorts go public from Monday to Friday, one each (brackets: extra, "
        "as for the videos). A best play is a triple kill or more, or a double kill in the "
        "first 9 minutes, from any recent game on stream. The shorts pick step fills each "
        "time 1 to 2 hours before it; they use the YouTube time zone and holidays.",
    )
    shorts_times_weekends: str = _field(
        "10:00, 12:00, 15:30, 18:30, 21:30",
        "Shorts",
        "When Shorts go public on Saturday and Sunday.",
    )
    shorts_times_holidays: str = _field(
        "10:30, 13:30, 16:00, 18:00, 20:00",
        "Shorts",
        "When Shorts go public on the holidays of the YouTube settings.",
    )
    recap_times_weekdays: str = _field(
        "11:15, 14:15, 20:15",
        "Shorts",
        "When the game recaps (1 to 2.5 minute Shorts of a whole game) go public from Monday "
        "to Friday, one each. Games without a long video go first; a game's recap goes "
        "public after its video, and at least 12 hours from its best-play Short.",
    )
    recap_times_weekends: str = _field(
        "10:45, 13:30, 16:15, 19:30, 22:30",
        "Shorts",
        "When the game recaps go public on Saturday and Sunday.",
    )
    recap_times_holidays: str = _field(
        "11:15, 14:15, 16:45, 18:45, 22:00",
        "Shorts",
        "When the game recaps go public on the holidays of the YouTube settings.",
    )

    schedule_hours: float = _field(
        1,
        "Automation",
        "Run the pipeline steps below every this many hours (0 = never). Needs the worker. "
        "Each run picks the games for the publish times after the next run, so 1 hour picks "
        "them 1 to 2 hours ahead.",
        ge=0,
    )
    schedule_steps: list[str] = _field(
        [
            "sync",
            "pick",
            "shorts pick",
            "download",
            "render",
            "shorts make",
            "youtube upload",
            "youtube stats",
            "cleanup",
        ],
        "Automation",
        "What a scheduled run does, in this order. pick chooses the games for the next "
        "publish times; download and render only make the picked ones. shorts pick and "
        "shorts make do the same for the Shorts; youtube upload sends both.",
        extra={"choices": PIPELINE_STEPS},
    )
    review_videos: bool = _field(
        False,
        "Automation",
        "Rendered videos wait for your approval on the Videos page before they're uploaded. "
        "Off: they're approved as soon as they're made (a video you rejected stays rejected).",
    )

    delete_after_days: int = _field(
        4,
        "Storage",
        "Files are deleted when they aren't needed any more: a downloaded game once its video "
        "is uploaded, a video once it's public on YouTube (the thumbnails stay). Downloads, "
        "videos that never made it to YouTube and previews go this many days after the game.",
        ge=1,
    )

    @field_validator("*")
    @classmethod
    def _one_of_the_choices(cls, value: Any, info: ValidationInfo) -> Any:
        choices = field_info(info.field_name).get("choices") if info.field_name else None
        if choices:
            values = value if isinstance(value, list) else [value]
            wrong = [v for v in values if v not in choices]
            if wrong:
                raise ValueError(f"{', '.join(map(repr, wrong))} isn't one of {', '.join(choices)}")
        return value

    @field_validator(
        "youtube_times_weekdays",
        "youtube_times_weekends",
        "youtube_times_holidays",
        "shorts_times_weekdays",
        "shorts_times_weekends",
        "shorts_times_holidays",
        "recap_times_weekdays",
        "recap_times_weekends",
        "recap_times_holidays",
    )
    @classmethod
    def _times(cls, value: str) -> str:
        return format_slots(parse_slots(value))

    @field_validator("pick_role_mix")
    @classmethod
    def _role_mix(cls, value: str) -> str:
        return format_role_mix(parse_role_mix(value))

    @field_validator("youtube_holidays")
    @classmethod
    def _holidays(cls, value: str) -> str:
        parse_holidays(value)
        return ", ".join(p for p in re.split(r"[,;\s]+", value.strip()) if p)

    @field_validator("youtube_timezone")
    @classmethod
    def _timezone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value.strip())
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"{value!r} isn't a time zone like Europe/Madrid") from None
        return value.strip()


def field_info(name: str) -> dict[str, Any]:
    """The panel's metadata for a setting: group, choices, env_only."""
    extra = Settings.model_fields[name].json_schema_extra
    return extra if isinstance(extra, dict) else {}


ENV_ONLY = {name for name in Settings.model_fields if field_info(name).get("env_only")}


def saved_overrides(database_url: str) -> dict[str, Any]:
    """Values saved in the admin panel. Empty if the database can't be reached yet."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.pool import NullPool

    engine = create_engine(database_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("select key, value from app_settings")).all()
    except SQLAlchemyError:
        return {}
    finally:
        engine.dispose()
    return {k: v for k, v in rows if k in Settings.model_fields and k not in ENV_ONLY}


def load_settings() -> Settings:
    """Settings from .env and the environment, with the panel's values on top. A saved
    value that no longer validates is skipped (and logged) instead of breaking everything."""
    base = Settings()
    overrides = saved_overrides(base.database_url)
    while overrides:
        try:
            return Settings(**overrides)
        except ValidationError as exc:
            bad = {str(e["loc"][0]) for e in exc.errors() if e["loc"]}
            log.warning("Ignoring invalid saved settings: %s", ", ".join(sorted(bad)) or "?")
            if not bad:
                break
            overrides = {k: v for k, v in overrides.items() if k not in bad}
    return base


@lru_cache
def get_settings() -> Settings:
    return load_settings()
