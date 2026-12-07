"""Services against a real Postgres (needs TEST_DATABASE_URL) and a fake Riot API."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from highlights.models import AccountSource, AccountStatus, Match, PlayerGame
from highlights.riot import NotFoundError
from highlights.services.accounts import (
    AccountConflictError,
    add_account,
    find_account,
    get_or_create_streamer,
    tracked_accounts,
)
from highlights.services.seed import seed_from_file
from highlights.services.sync import sync_account
from tests.factories import GAME_START_MS, ev, match_details, puuid, timeline
from tests.fakes import FakeRiot

SINCE = datetime.fromtimestamp(GAME_START_MS / 1000, UTC) - timedelta(days=1)

# In the shared match, streamer A is participant 3 (mid, great game) and B is 8 (lost).
GOOD_GAME = {3: {"kills": 12, "assists": 6, "tripleKills": 1}, 8: {"teamPosition": "TOP"}}
GOOD_TIMELINE = [
    ev("PAUSE_END", 0),
    ev("CHAMPION_KILL", 300, killerId=3, victimId=8),
    ev("ELITE_MONSTER_KILL", 600, killerId=3, monsterType="DRAGON", monsterSubType="FIRE_DRAGON"),
    ev("GAME_END", 1584),
]


@pytest.fixture
def riot() -> FakeRiot:
    r = FakeRiot()
    r.add_account(puuid(3), "Streamer A", "EUW")
    r.add_account(puuid(8), "Streamer B", "KR1", region="kr")
    r.add_account(puuid(5), "Somebody", "EUW")
    r.add_match(match_details("EUW1_1", players=GOOD_GAME), timeline("EUW1_1", GOOD_TIMELINE))
    return r


@pytest.fixture
def two_streamers(session, riot):
    a, _ = get_or_create_streamer(session, "StreamerA")
    b, _ = get_or_create_streamer(session, "streamerb")
    acc_a, _ = add_account(session, riot, a, "Streamer A#EUW", status=AccountStatus.CONFIRMED)
    acc_b, _ = add_account(session, riot, b, "streamer b#kr1")
    session.commit()
    return acc_a, acc_b


def test_add_account_looks_up_region(two_streamers):
    acc_a, acc_b = two_streamers
    assert (acc_a.platform, acc_a.status) == ("euw1", AccountStatus.CONFIRMED)
    assert (acc_b.platform, acc_b.status, acc_b.source) == (
        "kr",
        AccountStatus.CANDIDATE,
        AccountSource.MANUAL,
    )
    assert acc_a.streamer.twitch_login == "streamera"


def test_add_account_twice_is_a_no_op(session, riot, two_streamers):
    acc_a, _ = two_streamers
    again, created = add_account(session, riot, acc_a.streamer, "STREAMER A#euw")
    assert (again.id, created) == (acc_a.id, False)


def test_one_account_cannot_belong_to_two_streamers(session, riot, two_streamers):
    _, acc_b = two_streamers
    with pytest.raises(AccountConflictError, match="streamerb"):
        add_account(session, riot, get_or_create_streamer(session, "x")[0], "Streamer B#KR1")
    assert acc_b.streamer.twitch_login == "streamerb"


def test_unknown_riot_id(session, riot):
    s, _ = get_or_create_streamer(session, "x")
    with pytest.raises(NotFoundError):
        add_account(session, riot, s, "Nobody#000")


def test_find_account_ignores_case(session, two_streamers):
    assert find_account(session, "streamer a#euw").id == two_streamers[0].id


def test_sync_links_every_tracked_player_in_the_match(session, riot, settings, two_streamers):
    acc_a, acc_b = two_streamers
    report = sync_account(session, riot, acc_a, settings, since=SINCE)

    assert (report.new_matches, report.new_games, report.timelines) == (1, 2, 1)
    games = {pg.account_id: pg for pg in session.scalars(select(PlayerGame))}
    a, b = games[acc_a.id], games[acc_b.id]
    assert (a.champion, a.position, a.win, a.kills) == ("Ahri", "MIDDLE", True, 12)
    assert a.score >= settings.min_score and a.skip_reason is None
    assert [m["kind"] for m in a.moments] == ["GAME_START", "KILL", "OBJECTIVE", "GAME_END"]
    assert b.moments is None  # B lost with no kills: not worth a video
    assert acc_a.last_synced_at is not None


def test_sync_again_fetches_nothing_new(session, riot, settings, two_streamers):
    acc_a, acc_b = two_streamers
    sync_account(session, riot, acc_a, settings, since=SINCE)
    riot.calls.clear()

    report = sync_account(session, riot, acc_a, settings, since=SINCE)
    assert (report.new_matches, report.new_games, report.timelines) == (0, 0, 0)
    assert riot.calls == ["ids"]

    # B's sync reuses the stored match instead of fetching it again.
    riot.calls.clear()
    sync_account(session, riot, acc_b, settings, since=SINCE)
    assert riot.calls == ["ids"]
    assert session.scalar(select(func.count()).select_from(Match)) == 1


def test_skipped_games_do_not_fetch_timelines(session, riot, settings, two_streamers):
    acc_a, _ = two_streamers
    later = GAME_START_MS + 3_600_000
    riot.add_match(
        match_details(
            "EUW1_2", start_ms=later, players={3: {"teamPosition": "JUNGLE", "kills": 20}}
        )
    )
    riot.add_match(
        match_details(
            "EUW1_3",
            start_ms=later + 3_600_000,
            duration_s=200,
            players={3: {"gameEndedInEarlySurrender": True}},
        )
    )
    report = sync_account(session, riot, acc_a, settings, since=SINCE)

    assert report.timelines == 1  # only EUW1_1
    reasons = dict(
        session.execute(
            select(PlayerGame.match_id, PlayerGame.skip_reason).where(
                PlayerGame.account_id == acc_a.id
            )
        ).all()
    )
    assert reasons["EUW1_2"] == "position jungle"
    assert reasons["EUW1_3"] == "remake"


def test_rejected_accounts_are_ignored(session, riot, settings, two_streamers):
    acc_a, acc_b = two_streamers
    acc_b.status = AccountStatus.REJECTED
    session.commit()

    report = sync_account(session, riot, acc_a, settings, since=SINCE)
    assert report.new_games == 1
    assert acc_b not in tracked_accounts(session)


def test_sync_follows_riot_id_changes_from_newer_games_only(session, riot, settings, two_streamers):
    acc_a, _ = two_streamers
    # Pretend the name was last checked just before EUW1_1.
    acc_a.name_seen_at = datetime.fromtimestamp(GAME_START_MS / 1000 - 60, UTC)
    riot.add_match(
        match_details(
            "EUW1_9",
            start_ms=GAME_START_MS + 7_200_000,
            players={3: {"riotIdGameName": "New Name", "riotIdTagline": "XYZ"}},
        )
    )
    sync_account(session, riot, acc_a, settings, since=SINCE)
    assert acc_a.riot_id == "New Name#XYZ"
    assert acc_a.name_seen_at == datetime.fromtimestamp((GAME_START_MS + 7_200_000) / 1000, UTC)


def test_sync_keeps_current_name_when_games_are_older(session, riot, settings, two_streamers):
    acc_a, _ = two_streamers  # added "now"; EUW1_1 shows the old name "Player3"
    sync_account(session, riot, acc_a, settings, since=SINCE)
    assert acc_a.riot_id == "Streamer A#EUW"


def test_seed_file(session, riot, tmp_path):
    path = tmp_path / "streamers.toml"
    path.write_text(
        """
[[streamers]]
twitch = "StreamerA"
name = "Streamer A"
[[streamers.accounts]]
riot_id = "Streamer A#EUW"
source = "web"
[[streamers.accounts]]
riot_id = "Missing#000"

[[streamers]]
twitch = "empty"
""",
        encoding="utf-8",
    )
    report = seed_from_file(session, riot, path)
    assert report.streamers_added == ["streamera", "empty"]
    assert report.accounts_added == ["streamera: Streamer A#EUW"]
    assert report.problems == ["Missing#000: no such Riot ID"]

    again = seed_from_file(session, riot, path)
    assert (again.streamers_added, again.accounts_added) == ([], [])
