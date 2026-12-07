"""Settings, read from environment variables or a `.env` file."""

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    riot_api_key: SecretStr = SecretStr("")
    # Same format as Riot's X-App-Rate-Limit header: "count:seconds,count:seconds".
    # Development keys: 20 per second and 100 per 2 minutes, per routing value.
    riot_rate_limits: str = "20:1,100:120"
    # Cluster used for account-v1 lookups. Any of americas, asia or europe can find any account.
    riot_account_cluster: str = "europe"

    # Twitch app (client credentials): only public data is read.
    twitch_client_id: str = ""
    twitch_client_secret: SecretStr = SecretStr("")
    # Frames are grabbed from this quality, straight from Twitch.
    vod_max_height: int = 1080
    # Stream delays outside this range (seconds) mean the clock read is wrong.
    max_stream_delay_s: float = 600

    database_url: str = "postgresql+psycopg://highlights:highlights@localhost:5432/highlights"

    data_dir: Path = Path("data")

    # Which games are worth a video. These carry over the 2022 rules.
    match_type: str = "ranked"
    sync_lookback_days: int = 3
    min_game_duration_s: int = 12 * 60
    excluded_positions: list[str] = ["JUNGLE"]
    min_score: float = 0.5


@lru_cache
def get_settings() -> Settings:
    return Settings()
