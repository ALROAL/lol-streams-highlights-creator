"""How good a game is for a highlights video, from match-v5 details.

The formula is the one from the 2022 version.
"""


def find_participant(match: dict, puuid: str) -> dict | None:
    for p in match["info"]["participants"]:
        if p["puuid"] == puuid:
            return p
    return None


def game_score(p: dict) -> float:
    score = 0.20 if p["win"] else 0.0
    score += (
        p["kills"] * 0.025
        + p["assists"] * 0.01
        + p.get("doubleKills", 0) * 0.01
        + p.get("tripleKills", 0) * 0.0625
        + p.get("quadraKills", 0) * 0.125
        + p.get("pentaKills", 0) * 0.25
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
