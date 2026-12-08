"""Settings: defaults, overridden by environment variables or `.env`, overridden in turn by
values saved in the admin panel (the `app_settings` table).

Each field carries what the panel needs to show it: a group, a help text and, where it
applies, the allowed choices. Fields marked env_only (paths inside the container, the
database address, the panel password) can only be set in `.env`.
"""

import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import Field, SecretStr, ValidationError, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger(__name__)

GROUPS = ["Riot API", "Twitch", "Choosing games", "Downloads", "Rendering", "Automation", "Panel"]
POSITIONS = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
X264_PRESETS = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower"]
PIPELINE_STEPS = ["sync", "discover", "download", "render"]
INTRO_STYLES = ["moment+card", "card", "file", "none"]
OUTRO_STYLES = ["card", "file", "none"]


def _field(default: Any, group: str, help: str, *, extra: dict | None = None, **kw: Any) -> Any:
    return Field(
        default, description=help, json_schema_extra={"group": group, **(extra or {})}, **kw
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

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
        ["JUNGLE"],
        "Choosing games",
        "Games in these roles don't get a video.",
        extra={"choices": POSITIONS},
    )
    min_score: float = _field(
        0.5, "Choosing games", "Games scoring below this (0-1) don't get a video.", ge=0, le=1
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
        "Downloads",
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
        "How videos end. card: a 9-second end card with the final numbers and build, and room "
        "for YouTube's end screen; the game's sound fades out over its first 3 seconds. file: "
        "assets/outro.mp4. none: they end with the last clip.",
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

    schedule_hours: float = _field(
        0,
        "Automation",
        "Run the pipeline steps below every this many hours (0 = never). Needs the worker.",
        ge=0,
    )
    schedule_steps: list[str] = _field(
        ["sync", "download", "render"],
        "Automation",
        "What a scheduled run does, in this order.",
        extra={"choices": PIPELINE_STEPS},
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
