import pytest

from highlights.moments import (
    Moment,
    ParticipantNotFoundError,
    extract_moments,
    participant_id,
    to_intervals,
    total_duration,
)
from tests.factories import ev, puuid, timeline

ME = 3


def kinds(moments):
    return [(m.kind, m.t) for m in moments]


def test_participant_id_by_puuid():
    assert participant_id(timeline(), puuid(7)) == 7


def test_participant_id_missing():
    with pytest.raises(ParticipantNotFoundError):
        participant_id(timeline(), "nobody")


def test_extracts_only_moments_involving_the_player():
    tl = timeline(
        events=[
            ev("PAUSE_END", 0),
            ev("CHAMPION_KILL", 100, killerId=ME, victimId=8),
            ev("CHAMPION_KILL", 200, killerId=8, victimId=ME),
            ev("CHAMPION_KILL", 300, killerId=2, victimId=9, assistingParticipantIds=[ME]),
            ev("CHAMPION_KILL", 400, killerId=2, victimId=9),  # not involved
            ev("ITEM_PURCHASED", 410, participantId=ME),  # not a highlight
            ev("GAME_END", 1584.6, winningTeam=100),
        ]
    )
    assert kinds(extract_moments(tl, ME)) == [
        ("GAME_START", 0),
        ("KILL", 100),
        ("DEATH", 200),
        ("ASSIST", 300),
        ("GAME_END", 1584.6),
    ]


def test_objectives_are_kept():
    """The 2022 version tagged these by monster type and then never clipped them."""
    tl = timeline(
        events=[
            ev(
                "ELITE_MONSTER_KILL",
                466,
                killerId=ME,
                monsterType="DRAGON",
                monsterSubType="HEXTECH_DRAGON",
            ),
            ev(
                "ELITE_MONSTER_KILL",
                1300,
                killerId=1,
                monsterType="BARON_NASHOR",
                assistingParticipantIds=[ME],
            ),
            ev("ELITE_MONSTER_KILL", 360, killerId=ME, monsterType="HORDE"),  # voidgrubs: skipped
            ev("ELITE_MONSTER_KILL", 900, killerId=7, monsterType="DRAGON"),  # enemy: skipped
        ]
    )
    moments = extract_moments(tl, ME)
    assert [(m.kind, m.detail) for m in moments] == [
        ("OBJECTIVE", "HEXTECH_DRAGON"),
        ("OBJECTIVE", "BARON_NASHOR"),
    ]
    assert to_intervals(moments) == [(446, 476), (1280, 1310)]


def test_special_kills_and_buildings():
    tl = timeline(
        events=[
            ev("CHAMPION_SPECIAL_KILL", 246, killerId=ME, killType="KILL_FIRST_BLOOD"),
            ev("CHAMPION_SPECIAL_KILL", 700, killerId=ME, killType="KILL_MULTI", multiKillLength=3),
            ev("CHAMPION_SPECIAL_KILL", 800, killerId=4, killType="KILL_MULTI", multiKillLength=2),
            ev(
                "BUILDING_KILL",
                875,
                killerId=8,
                assistingParticipantIds=[ME],
                buildingType="TOWER_BUILDING",
                towerType="OUTER_TURRET",
                laneType="MID_LANE",
            ),
            ev(
                "BUILDING_KILL",
                1200,
                killerId=ME,
                buildingType="INHIBITOR_BUILDING",
                laneType="BOT_LANE",
            ),
        ]
    )
    assert [(m.kind, m.detail) for m in extract_moments(tl, ME)] == [
        ("FIRST_BLOOD", None),
        ("MULTI_KILL", "3"),
        ("BUILDING", "OUTER_TURRET/MID_LANE"),
        ("BUILDING", "INHIBITOR_BUILDING/BOT_LANE"),
    ]


def test_intervals_merge_when_overlapping_or_touching():
    moments = [
        Moment("KILL", 100),  # 80..110
        Moment("KILL", 125),  # 105..135 overlaps
        Moment("KILL", 156),  # 136..166 touches (1 s gap)
        Moment("DEATH", 300),  # 280..310 separate
    ]
    intervals = to_intervals(moments)
    assert intervals == [(80, 166), (280, 310)]
    assert total_duration(intervals) == 116


def test_intervals_are_sorted_even_if_moments_are_not():
    assert to_intervals([Moment("KILL", 500), Moment("GAME_START", 0)]) == [(-5, 10), (480, 510)]


def test_no_moments_no_intervals():
    assert to_intervals([]) == []


def test_moment_round_trip():
    m = Moment("OBJECTIVE", 466.2, "HEXTECH_DRAGON")
    assert Moment.from_dict(m.to_dict()) == m
