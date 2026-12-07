"""Test doubles: a clock that moves when slept on, and an in-memory Riot API."""

from datetime import datetime

from highlights.riot import NotFoundError, RiotAccount


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class FakeRiot:
    """Answers like RiotClient from dictionaries; counts calls."""

    def __init__(self) -> None:
        self.accounts: dict[str, tuple[RiotAccount, str]] = {}  # "name#tag" lower -> (acc, region)
        self.matches: dict[str, dict] = {}
        self.timelines: dict[str, dict] = {}
        self.history: dict[str, list[str]] = {}  # puuid -> match ids, newest first
        self.calls: list[str] = []

    def add_account(self, puuid: str, name: str, tag: str, region: str = "euw1") -> None:
        self.accounts[f"{name}#{tag}".lower()] = (RiotAccount(puuid, name, tag), region)

    def add_match(self, details: dict, timeline: dict | None = None) -> None:
        mid = details["metadata"]["matchId"]
        self.matches[mid] = details
        if timeline:
            self.timelines[mid] = timeline
        for p in details["info"]["participants"]:
            self.history.setdefault(p["puuid"], []).insert(0, mid)

    def account_by_riot_id(self, name: str, tag: str) -> RiotAccount:
        self.calls.append("account")
        try:
            return self.accounts[f"{name}#{tag}".lower()][0]
        except KeyError:
            raise NotFoundError(404, "Data not found", "fake") from None

    def lol_region(self, puuid: str) -> str:
        self.calls.append("region")
        return next(r for a, r in self.accounts.values() if a.puuid == puuid)

    def match_ids(
        self, puuid: str, platform: str, *, since: datetime | None = None, **_
    ) -> list[str]:
        self.calls.append("ids")
        ids = self.history.get(puuid, [])
        if since:
            ids = [
                m
                for m in ids
                if self.matches[m]["info"]["gameStartTimestamp"] / 1000 >= since.timestamp()
            ]
        return list(ids)

    def match(self, match_id: str) -> dict:
        self.calls.append("match")
        return self.matches[match_id]

    def timeline(self, match_id: str) -> dict:
        self.calls.append("timeline")
        return self.timelines[match_id]
