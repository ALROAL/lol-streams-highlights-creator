import os

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from highlights.config import Settings, get_settings
from highlights.db import get_engine

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture(scope="session")
def engine():
    if not TEST_DATABASE_URL:
        pytest.skip("Set TEST_DATABASE_URL to run database tests")
    os.environ["DATABASE_URL"] = TEST_DATABASE_URL
    get_settings.cache_clear()
    get_engine.cache_clear()

    from alembic import command
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", "highlights:migrations")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")  # the migration can be undone...
    command.upgrade(cfg, "head")  # ...and applied again
    yield get_engine()


@pytest.fixture
def session(engine):
    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE player_games, matches, riot_accounts, streamers RESTART IDENTITY CASCADE"
            )
        )
    with Session(engine, expire_on_commit=False) as s:
        yield s


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, riot_api_key="test")
