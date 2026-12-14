"""Find the moments of a game worth showing, from a match-v5 timeline.

Times are seconds on the in-game clock (0 = the moment the game starts). Turning them into
positions in a stream recording happens later, once the game has been lined up with the
recording.
"""

from collections.abc import Callable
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

# A jungler's clips. A gank in the laning phase is shown from the walk into the lane, and an
# objective nobody fought over only from just before the smite: its last hits are the
# moment, the 20 seconds before it are the jungler hitting it alone.
GANK_UNTIL_S = 14 * 60.0
GANK_BEFORE_S = 28.0
GANK_KINDS = {"KILL", "DEATH", "ASSIST", "MULTI_KILL", "FIRST_BLOOD"}
SECURE_WINDOW = (6.0, 4.0)
CONTEST_S = 30.0  # an objective with a fight of the player's this close was fought over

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
    """The player's moments and all champion kills, in game order."""
    moments: list[Moment] = []
    for frame in timeline["info"]["frames"]:
        for e in frame["events"]:
            t = e["timestamp"] / 1000
            kind = e["type"]

            if kind == "PAUSE_END" and t < 1 and not moments:
                moments.append(Moment("GAME_START", t))

            elif kind == "CHAMPION_KILL":
                # Kept for whole-game recaps, but deliberately excluded from normal video
                # clip grouping below: those clips still focus on the tracked player.
                moments.append(Moment("RECAP_KILL", t))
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


def window_of(
    m: Moment,
    windows: dict[str, tuple[float, float]],
    position: str | None,
    kills: list[float],
) -> tuple[float, float]:
    """Seconds shown before and after a moment, for a player in this role. `kills`: the
    champion kills the player was in (theirs, their deaths and assists)."""
    before, after = windows[m.kind]
    if position == "JUNGLE":
        if m.kind in GANK_KINDS and m.t < GANK_UNTIL_S:
            before = max(before, GANK_BEFORE_S)
        elif m.kind == "OBJECTIVE" and not any(abs(k - m.t) <= CONTEST_S for k in kills):
            before, after = SECURE_WINDOW
    return before, after


def to_groups(
    moments: list[Moment],
    windows: dict[str, tuple[float, float]] = WINDOWS,
    merge_gap: float = 1.0,
    position: str | None = None,
) -> list[Group]:
    """Turn moments into clips, merging the ones whose windows overlap or touch. The
    player's role (Riot's teamPosition) changes some windows: see window_of."""
    kills = sorted(m.t for m in moments if m.kind in ("KILL", "DEATH", "ASSIST"))
    shown = [(m, window_of(m, windows, position, kills)) for m in moments if m.kind in windows]
    groups: list[Group] = []
    for m, (before, after) in sorted(shown, key=lambda x: x[0].t - x[1][0]):
        start, end = m.t - before, m.t + after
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
    position: str | None = None,
) -> list[tuple[float, float]]:
    """Clip intervals (in-game seconds), merging ones that overlap or touch."""
    return [(g.start, g.end) for g in to_groups(moments, windows, merge_gap, position)]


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


# -- whole-game recaps for YouTube Shorts ---------------------------------------------

RECAP_MIN_S = 60.0  # a recap is 1 to 2.5 minutes long
RECAP_MAX_S = 150.0
RECAP_EARLY_S = 14 * 60.0  # the laning phase; fights after it are the mid and late game
RECAP_EARLY_SHARE = 0.4  # of the recap kept for the laning phase, if it has that much
FIGHT_GAP_S = 20.0  # kills this close together (anyone's) are one fight
RECAP_BEFORE_S = 8.0  # shown before a part's first kill (the engage)...
RECAP_AFTER_S = 4.0  # ...and after its last
RECAP_PART_MAX_S = 30.0  # one part at most this long (the streamer's part of a long fight)
RECAP_PAD_S = 10.0  # a short recap shows up to this much more build-up before each part
RECAP_JOIN_S = 2.0  # parts closer than this are shown in one go, without a cut
ENDING_BEFORE_S = 20.0  # a recap ends with the nexus falling and this much before it...
ENDING_AFTER_S = 4.0  # ...and after (the victory or defeat banner)...
ENDING_MAX_S = 40.0  # ...or with the game's last fight, if it's just before: this long at most
# How much a part is worth: the streamer's kills, assists and deaths in it, and the size of
# the fight (all the kills in it, the streamer's included).
OWN_WORTH = {"KILL": 3.0, "ASSIST": 1.5, "DEATH": 0.5}
FIGHT_WORTH = 0.75


@dataclass
class RecapPart:
    start: float
    end: float
    worth: float
    kills: int  # the streamer's...
    assists: int  # ...and their assists: a part with neither is only them dying

    @property
    def length(self) -> float:
        return self.end - self.start


def recap_parts(
    moments: list[Moment],
    duration_s: float | None = None,
    usable: Callable[[float, float], bool] | None = None,
) -> list[RecapPart]:
    """A 1 to 2.5 minute recap of a game from the streamer's screen, in game order: kills
    from the laning phase, then the mid and late game's fights, then the end of the game.
    Empty if the game hasn't enough of them, or its end can't be shown.

    Only kills the streamer is in (their kills, assists and deaths) are on their screen.
    Kills close together, anyone's, are a fight: a part shows the streamer's moments in it,
    from a few seconds before to a few after. The end (the nexus falling, with the fight
    just before it) is always in; the best parts of the laning phase get up to 40% of the
    recap, the best later fights the rest. `usable(start, end)` can rule out parts (muted
    on Twitch)."""
    end_t = next((m.t for m in moments if m.kind == "GAME_END"), duration_s)
    if end_t is None:
        return []
    every_own = sorted((m.t, m.kind) for m in moments if m.kind in OWN_WORTH)
    everyone = sorted(m.t for m in moments if m.kind == "RECAP_KILL") or [t for t, _ in every_own]

    # The end: the nexus falling, and the game's last fight if it's just before.
    last_fight: list[float] = []
    for k in reversed(sorted(set(everyone) | {t for t, _ in every_own})):
        if k < (last_fight[-1] if last_fight else end_t) - FIGHT_GAP_S:
            break
        last_fight.append(k)
    finish = end_t + ENDING_AFTER_S
    begin = min([end_t - ENDING_BEFORE_S] + [k - RECAP_BEFORE_S for k in last_fight[-1:]])
    begin = max(0.0, begin, finish - ENDING_MAX_S)
    if usable and not usable(begin, finish):
        return []
    in_end = [kind for t, kind in every_own if begin <= t <= finish]
    ending = RecapPart(begin, finish, 0.0, in_end.count("KILL"), in_end.count("ASSIST"))
    limit = begin  # the other parts are all before it
    own = [(t, kind) for t, kind in every_own if t < limit]

    fights: list[list[float]] = []
    for k in sorted(set(everyone) | {t for t, _ in own}):
        if fights and k - fights[-1][-1] <= FIGHT_GAP_S:
            fights[-1].append(k)
        else:
            fights.append([k])
    parts: list[RecapPart] = []
    for fight in fights:
        mine = [(t, kind) for t, kind in own if fight[0] - 0.5 <= t <= fight[-1] + 0.5]
        if not mine:
            continue  # elsewhere on the map: not on the streamer's screen
        start = max(0.0, mine[0][0] - RECAP_BEFORE_S)
        end = min(limit, mine[-1][0] + RECAP_AFTER_S)
        if end - start > RECAP_PART_MAX_S:  # the start of the streamer's part of it
            end = start + RECAP_PART_MAX_S
        if end - start < RECAP_AFTER_S or (usable and not usable(start, end)):
            continue
        shown = [(t, kind) for t, kind in mine if start <= t <= end]
        worth = sum(OWN_WORTH[kind] for _, kind in shown)
        worth += FIGHT_WORTH * sum(start <= k <= end for k in fight)
        kills = sum(kind == "KILL" for _, kind in shown)
        assists = sum(kind == "ASSIST" for _, kind in shown)
        parts.append(RecapPart(start, end, worth, kills, assists))

    def best(
        pool: list[RecapPart], budget: float, chosen: list[RecapPart], deaths: bool = False
    ) -> None:
        used = 0.0
        for p in sorted(pool, key=lambda p: (-p.worth, p.start)):
            if p in chosen or (not deaths and not (p.kills or p.assists)):
                continue
            total = sum(c.length for c in chosen)
            if used + p.length <= budget and total + p.length <= RECAP_MAX_S:
                chosen.append(p)
                used += p.length

    early = [p for p in parts if p.end <= RECAP_EARLY_S]
    later = [p for p in parts if p.end > RECAP_EARLY_S]
    chosen: list[RecapPart] = [ending]
    best(early, RECAP_EARLY_SHARE * RECAP_MAX_S, chosen)  # the laning phase...
    best(later, RECAP_MAX_S, chosen)  # ...the fights after it...
    best(early, RECAP_MAX_S, chosen)  # ...and more of the laning phase if there's room
    if sum(p.length for p in chosen) < RECAP_MIN_S:  # the streamer's deaths, if it's short
        best(parts, RECAP_MIN_S - sum(p.length for p in chosen), chosen, deaths=True)
    chosen.sort(key=lambda p: p.start)

    # Too short: more of the build-up before each part, without showing anything twice.
    room = RECAP_MIN_S - sum(p.length for p in chosen)
    previous = 0.0
    for p in chosen:
        if room <= 0:
            break
        pad = min(RECAP_PAD_S, room, max(0.0, p.start - previous))
        if usable is None or usable(p.start - pad, p.end):
            p.start -= pad
            room -= pad
        previous = p.end

    joined: list[RecapPart] = []
    for p in chosen:
        if joined and p.start - joined[-1].end <= RECAP_JOIN_S:
            last = joined[-1]
            last.end, last.worth = p.end, last.worth + p.worth
            last.kills, last.assists = last.kills + p.kills, last.assists + p.assists
        else:
            joined.append(p)
    total = sum(p.length for p in joined)
    if not RECAP_MIN_S <= total <= RECAP_MAX_S + RECAP_JOIN_S * len(joined):
        return []
    for p in joined:
        p.start, p.end = round(p.start, 1), round(p.end, 1)
    return joined
