"""Find the moments of a game worth showing, from a match-v5 timeline.

Times are seconds on the in-game clock (0 = the moment the game starts). Turning them into
positions in a stream recording happens later, once the game has been lined up with the
recording.
"""

from dataclasses import asdict, dataclass

# Seconds to show before and after each kind of moment.
WINDOWS: dict[str, tuple[float, float]] = {
    "GAME_START": (5, 10),
    "KILL": (20, 10),
    "DEATH": (20, 10),
    "ASSIST": (20, 10),
    "MULTI_KILL": (25, 10),
    "FIRST_BLOOD": (20, 10),
    "ACE": (20, 10),
    "BUILDING": (15, 10),
    "OBJECTIVE": (20, 10),
    "GAME_END": (20, 25),
}

# Voidgrubs (HORDE) spawn in groups and rarely make good clips.
OBJECTIVE_MONSTERS = {"DRAGON", "BARON_NASHOR", "RIFTHERALD", "ATAKHAN"}

SPECIAL_KILLS = {
    "KILL_MULTI": "MULTI_KILL",
    "KILL_FIRST_BLOOD": "FIRST_BLOOD",
    "KILL_ACE": "ACE",
}


@dataclass(frozen=True)
class Moment:
    kind: str
    t: float  # seconds since game start
    detail: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Moment":
        return cls(d["kind"], d["t"], d.get("detail"))


class ParticipantNotFoundError(LookupError):
    pass


def participant_id(timeline: dict, puuid: str) -> int:
    for p in timeline["info"]["participants"]:
        if p["puuid"] == puuid:
            return p["participantId"]
    raise ParticipantNotFoundError(f"{puuid[:12]}… is not in {timeline['metadata']['matchId']}")


def _involved(event: dict, pid: int) -> bool:
    return event.get("killerId") == pid or pid in event.get("assistingParticipantIds", [])


def extract_moments(timeline: dict, pid: int) -> list[Moment]:
    """The moments involving one player, in game order."""
    moments: list[Moment] = []
    for frame in timeline["info"]["frames"]:
        for e in frame["events"]:
            t = e["timestamp"] / 1000
            kind = e["type"]

            if kind == "PAUSE_END" and t < 1 and not moments:
                moments.append(Moment("GAME_START", t))

            elif kind == "CHAMPION_KILL":
                if e.get("killerId") == pid:
                    moments.append(Moment("KILL", t))
                elif e.get("victimId") == pid:
                    moments.append(Moment("DEATH", t))
                elif pid in e.get("assistingParticipantIds", []):
                    moments.append(Moment("ASSIST", t))

            elif kind == "CHAMPION_SPECIAL_KILL" and e.get("killerId") == pid:
                label = SPECIAL_KILLS.get(e.get("killType", ""))
                if label:
                    detail = str(e["multiKillLength"]) if "multiKillLength" in e else None
                    moments.append(Moment(label, t, detail))

            elif kind == "BUILDING_KILL" and _involved(e, pid):
                building = e.get("towerType") or e.get("buildingType", "")
                moments.append(Moment("BUILDING", t, f"{building}/{e.get('laneType', '')}"))

            elif (
                kind == "ELITE_MONSTER_KILL"
                and e.get("monsterType") in OBJECTIVE_MONSTERS
                and _involved(e, pid)
            ):
                detail = e.get("monsterSubType") or e["monsterType"]
                moments.append(Moment("OBJECTIVE", t, detail))

            elif kind == "GAME_END":
                moments.append(Moment("GAME_END", t))

    return sorted(moments, key=lambda m: m.t)


@dataclass
class Group:
    """One clip: moments whose windows overlap or touch, in-game seconds."""

    start: float
    end: float
    moments: list[Moment]


def to_groups(
    moments: list[Moment],
    windows: dict[str, tuple[float, float]] = WINDOWS,
    merge_gap: float = 1.0,
) -> list[Group]:
    """Turn moments into clips, merging the ones whose windows overlap or touch."""
    groups: list[Group] = []
    for m in sorted(moments, key=lambda m: m.t - windows[m.kind][0]):
        start, end = m.t - windows[m.kind][0], m.t + windows[m.kind][1]
        if groups and start <= groups[-1].end + merge_gap:
            groups[-1].end = max(groups[-1].end, end)
            groups[-1].moments.append(m)
        else:
            groups.append(Group(start, end, [m]))
    return groups


def to_intervals(
    moments: list[Moment],
    windows: dict[str, tuple[float, float]] = WINDOWS,
    merge_gap: float = 1.0,
) -> list[tuple[float, float]]:
    """Clip intervals (in-game seconds), merging ones that overlap or touch."""
    return [(g.start, g.end) for g in to_groups(moments, windows, merge_gap)]


def total_duration(intervals: list[tuple[float, float]]) -> float:
    return sum(end - start for start, end in intervals)


# -- plays for YouTube Shorts ----------------------------------------------------------

SHORT_KILLS = 3  # a triple kill or more makes a Short at any time...
EARLY_DOUBLE_S = 9 * 60  # ...a double kill in the first 9 minutes
END_MARGIN_S = 60.0  # plays in the game's last minute would show who won
SHORT_BEFORE_S = 12.0  # shown before the first kill of the streak (the engage)
SHORT_AFTER_S = 5.0  # and after the last
SHORT_MIN_S = 20.0
SHORT_MAX_S = 45.0
STREAK_S = 31.0  # Riot counts a multi-kill's kills within 10 s (30 s for a penta)


@dataclass(frozen=True)
class Play:
    """A multi-kill worth a Short, and the part of the game the Short shows (in-game s)."""

    t: float  # the last kill
    kills: int
    start: float
    end: float


def short_plays(moments: list[Moment], duration_s: float | None = None) -> list[Play]:
    """Multi-kills worth a Short, in game order. Riot reports each step of a streak (the
    double, then the triple): only the streak's biggest counts."""
    end_t = next((m.t for m in moments if m.kind == "GAME_END"), duration_s)
    kills = sorted(m.t for m in moments if m.kind == "KILL")
    multis = [
        (m.t, int(m.detail))
        for m in moments
        if m.kind == "MULTI_KILL" and (m.detail or "").isdigit() and int(m.detail) >= 2
    ]
    plays = []
    for t, n in multis:
        if any(n2 > n and 0 < t2 - t <= STREAK_S for t2, n2 in multis):
            continue  # the streak went on
        if n < SHORT_KILLS and t >= EARLY_DOUBLE_S:
            continue
        if end_t is not None and end_t - t < END_MARGIN_S:
            continue
        streak = [k for k in kills if k <= t + 0.5][-n:]
        end = t + SHORT_AFTER_S
        start = (streak[0] if streak else t) - SHORT_BEFORE_S
        start = min(max(start, end - SHORT_MAX_S), end - SHORT_MIN_S)
        plays.append(Play(t, n, round(max(start, 0.0), 1), round(end, 1)))
    return plays
