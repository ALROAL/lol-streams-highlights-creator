"""How good a game is for a highlights video, from match-v5 details: points for the
win, kills, assists and multi-kills (minus some for deaths), set in the panel (Settings ->
Game score). The defaults are the 2022 version's formula.
"""

from typing import Protocol

SCORE_FIELDS = [
    "score_win",
    "score_kill",
    "score_assist",
    "score_death",
    "score_double",
    "score_triple",
    "score_quadra",
    "score_penta",
]


class Weights(Protocol):
    score_win: float
    score_kill: float
    score_assist: float
    score_death: float
    score_double: float
    score_triple: float
    score_quadra: float
    score_penta: float


def find_participant(match: dict, puuid: str) -> dict | None:
    for p in match["info"]["participants"]:
        if p["puuid"] == puuid:
            return p
    return None


def game_score(p: dict, w: Weights) -> float:
    score = w.score_win if p["win"] else 0.0
    score += (
        p["kills"] * w.score_kill
        + p["assists"] * w.score_assist
        - p["deaths"] * w.score_death
        + p.get("doubleKills", 0) * w.score_double
        + p.get("tripleKills", 0) * w.score_triple
        + p.get("quadraKills", 0) * w.score_quadra
        + p.get("pentaKills", 0) * w.score_penta
    )
    return round(score, 4)


def skip_reason(
    match: dict,
    p: dict,
    *,
    min_duration_s: int,
    excluded_positions: list[str],
) -> str | None:
    """Why this game should not become a video, or None if it can."""
    info = match["info"]
    if p.get("gameEndedInEarlySurrender"):
        return "remake"
    if info["gameDuration"] < min_duration_s:
        return "too short"
    position = p.get("teamPosition") or ""
    if position in excluded_positions:
        return f"position {position.lower()}"
    return None
