"""Small match-v5 payloads shaped like the real ones (checked against EUW1 data, Dec 2026)."""

GAME_START_MS = 1_796_312_277_548  # 2026-12-03 13:37:57 UTC


def puuid(n: int) -> str:
    return f"puuid-{n:02d}".ljust(78, "x")


def participant(n: int, **overrides) -> dict:
    p = {
        "participantId": n,
        "puuid": puuid(n),
        "riotIdGameName": f"Player{n}",
        "riotIdTagline": "EUW",
        "championName": "Ahri",
        "teamPosition": "MIDDLE",
        "win": n <= 5,
        "kills": 0,
        "deaths": 0,
        "assists": 0,
        "doubleKills": 0,
        "tripleKills": 0,
        "quadraKills": 0,
        "pentaKills": 0,
        "gameEndedInEarlySurrender": False,
    }
    p.update(overrides)
    return p


def match_details(
    match_id: str = "EUW1_1000",
    *,
    start_ms: int = GAME_START_MS,
    duration_s: int = 1584,
    players: dict[int, dict] | None = None,
) -> dict:
    players = players or {}
    return {
        "metadata": {"matchId": match_id, "participants": [puuid(n) for n in range(1, 11)]},
        "info": {
            "gameStartTimestamp": start_ms,
            "gameEndTimestamp": start_ms + duration_s * 1000,
            "gameDuration": duration_s,
            "queueId": 420,
            "gameVersion": "16.23.841.8428",
            "platformId": match_id.split("_")[0],
            "participants": [participant(n, **players.get(n, {})) for n in range(1, 11)],
        },
    }


def timeline(match_id: str = "EUW1_1000", events: list[dict] | None = None) -> dict:
    """Events are placed in one-minute frames by timestamp, like the real API."""
    events = sorted(events or [], key=lambda e: e["timestamp"])
    frames: dict[int, list[dict]] = {}
    for e in events:
        frames.setdefault(e["timestamp"] // 60_000, []).append(e)
    last = max(frames, default=0)
    return {
        "metadata": {"matchId": match_id, "participants": [puuid(n) for n in range(1, 11)]},
        "info": {
            "frameInterval": 60000,
            "participants": [{"participantId": n, "puuid": puuid(n)} for n in range(1, 11)],
            "frames": [
                {"timestamp": i * 60_000, "events": frames.get(i, [])} for i in range(last + 1)
            ],
        },
    }


def ev(type_: str, t_s: float, **fields) -> dict:
    return {"type": type_, "timestamp": int(t_s * 1000), **fields}
