"""A small Riot API client: account-v1 and match-v5, with rate limiting and retries."""

import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx

from highlights.regions import cluster_for_match_id, cluster_for_platform, normalize_platform
from highlights.riot.ratelimit import Limit, RateLimiter, RateLimiterRegistry, parse_limits

log = logging.getLogger(__name__)

MAX_PAGE = 100  # match-v5 returns at most 100 ids per request


class RiotAPIError(Exception):
    def __init__(self, status: int, message: str, url: str) -> None:
        super().__init__(f"Riot API {status} for {url}: {message}")
        self.status = status


class NotFoundError(RiotAPIError):
    pass


class AuthError(RiotAPIError):
    """401/403: the API key is missing, wrong or expired (dev keys last 24 hours)."""


@dataclass(frozen=True)
class RiotAccount:
    puuid: str
    game_name: str
    tag_line: str

    @property
    def riot_id(self) -> str:
        return f"{self.game_name}#{self.tag_line}"


def split_riot_id(riot_id: str) -> tuple[str, str]:
    """'LR Nemesis#LRAT' -> ('LR Nemesis', 'LRAT')."""
    name, sep, tag = riot_id.strip().rpartition("#")
    if not sep or not name.strip() or not tag.strip():
        raise ValueError(f"A Riot ID looks like Name#TAG, got {riot_id!r}")
    return name.strip(), tag.strip()


class RiotClient:
    def __init__(
        self,
        api_key: str,
        *,
        limits: list[Limit] | str = "20:1,100:120",
        account_cluster: str = "europe",
        transport: httpx.BaseTransport | None = None,
        max_retries: int = 5,
        timeout: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
        limiter_kwargs: dict | None = None,
    ) -> None:
        if not api_key:
            raise AuthError(401, "No Riot API key configured (RIOT_API_KEY)", "-")
        if isinstance(limits, str):
            limits = parse_limits(limits)
        self._limiters = RateLimiterRegistry(limits, sleep=sleep, **(limiter_kwargs or {}))
        self._account_cluster = account_cluster
        self._max_retries = max_retries
        self._sleep = sleep
        self._http = httpx.Client(
            headers={"X-Riot-Token": api_key, "Accept": "application/json"},
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "RiotClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- HTTP ---------------------------------------------------------------

    def _get(self, routing: str, path: str, params: dict[str, Any] | None = None) -> Any:
        url = f"https://{routing}.api.riotgames.com{path}"
        limiter = self._limiters[routing]
        for attempt in range(self._max_retries + 1):
            limiter.acquire()
            try:
                response = self._http.get(url, params=params)
            except httpx.TransportError as exc:
                if attempt == self._max_retries:
                    raise
                delay = min(2**attempt, 30)
                log.warning("Riot request failed (%s), retrying in %ss", exc, delay)
                self._sleep(delay)
                continue

            self._learn_limits(limiter, response)
            status = response.status_code
            if status == 200:
                return response.json()
            if status == 429:
                retry_after = float(response.headers.get("Retry-After", 2**attempt))
                log.warning(
                    "Riot rate limit hit on %s (%s), waiting %ss",
                    routing,
                    response.headers.get("X-Rate-Limit-Type", "unknown"),
                    retry_after,
                )
                limiter.block_for(retry_after)
                continue
            if status >= 500 and attempt < self._max_retries:
                delay = min(2**attempt, 30)
                log.warning("Riot API %s on %s, retrying in %ss", status, path, delay)
                self._sleep(delay)
                continue
            raise self._error(response, url)
        raise RiotAPIError(429, "Still rate limited after retries", url)

    @staticmethod
    def _learn_limits(limiter: RateLimiter, response: httpx.Response) -> None:
        """Adopt the limits Riot reports, e.g. higher ones for a production key."""
        header = response.headers.get("X-App-Rate-Limit")
        if header:
            with contextlib.suppress(ValueError):
                limiter.set_limits(parse_limits(header))

    @staticmethod
    def _error(response: httpx.Response, url: str) -> RiotAPIError:
        # Safe to include the URL in errors and logs: the key is sent in a header.
        try:
            message = response.json().get("status", {}).get("message", response.text)
        except ValueError:
            message = response.text
        cls = {404: NotFoundError, 401: AuthError, 403: AuthError}.get(
            response.status_code, RiotAPIError
        )
        return cls(response.status_code, message, url)

    # -- account-v1 ---------------------------------------------------------

    def check_key(self) -> None:
        """One cheap request: raises AuthError if Riot rejects the key."""
        self._get("euw1", "/lol/status/v4/platform-data")

    def account_by_riot_id(self, game_name: str, tag_line: str) -> RiotAccount:
        path = (
            "/riot/account/v1/accounts/by-riot-id/"
            f"{quote(game_name, safe='')}/{quote(tag_line, safe='')}"
        )
        return self._account(self._get(self._account_cluster, path))

    def account_by_puuid(self, puuid: str) -> RiotAccount:
        path = f"/riot/account/v1/accounts/by-puuid/{quote(puuid, safe='')}"
        return self._account(self._get(self._account_cluster, path))

    def lol_region(self, puuid: str) -> str:
        """The platform (euw1, na1, ...) where this account plays League."""
        path = f"/riot/account/v1/region/by-game/lol/by-puuid/{quote(puuid, safe='')}"
        return normalize_platform(self._get(self._account_cluster, path)["region"])

    @staticmethod
    def _account(data: dict) -> RiotAccount:
        return RiotAccount(data["puuid"], data["gameName"], data["tagLine"])

    # -- match-v5 -----------------------------------------------------------

    def match_ids(
        self,
        puuid: str,
        platform: str,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        match_type: str | None = "ranked",
        limit: int = 500,
    ) -> list[str]:
        """Match ids for an account, newest first, following pages up to `limit`."""
        cluster = cluster_for_platform(platform)
        path = f"/lol/match/v5/matches/by-puuid/{quote(puuid, safe='')}/ids"
        ids: list[str] = []
        while len(ids) < limit:
            count = min(MAX_PAGE, limit - len(ids))
            params: dict[str, Any] = {"start": len(ids), "count": count}
            if since:
                params["startTime"] = int(since.timestamp())
            if until:
                params["endTime"] = int(until.timestamp())
            if match_type:
                params["type"] = match_type
            page = self._get(cluster, path, params)
            ids.extend(page)
            if len(page) < count:
                break
        return ids

    def match(self, match_id: str) -> dict:
        return self._get(cluster_for_match_id(match_id), f"/lol/match/v5/matches/{match_id}")

    def timeline(self, match_id: str) -> dict:
        return self._get(
            cluster_for_match_id(match_id), f"/lol/match/v5/matches/{match_id}/timeline"
        )
