"""A small Twitch Helix client: users and past broadcasts, with an app access token."""

import logging
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx

log = logging.getLogger(__name__)

TOKEN_URL = "https://id.twitch.tv/oauth2/token"
HELIX = "https://api.twitch.tv/helix"


class TwitchError(Exception):
    pass


class TwitchAuthError(TwitchError):
    """The client id or secret is missing or wrong."""


@dataclass(frozen=True)
class TwitchUser:
    id: str
    login: str
    display_name: str


@dataclass(frozen=True)
class TwitchVideo:
    id: str
    user_id: str
    stream_id: str | None
    title: str
    created_at: datetime
    duration_s: int
    url: str
    thumbnail_url: str | None
    muted_segments: list[dict] = field(default_factory=list)

    @property
    def ended_at(self) -> datetime:
        return self.created_at + timedelta(seconds=self.duration_s)


def parse_duration(text: str) -> int:
    """Twitch durations look like '3h2m1s', '45m10s' or '59s'."""
    parts = {unit: int(n) for n, unit in re.findall(r"(\d+)([hms])", text)}
    if not parts:
        raise ValueError(f"Not a Twitch duration: {text!r}")
    return parts.get("h", 0) * 3600 + parts.get("m", 0) * 60 + parts.get("s", 0)


def _parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class TwitchClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = 30.0,
    ) -> None:
        if not client_id or not client_secret:
            raise TwitchAuthError("TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET must be set")
        self._client_id = client_id
        self._client_secret = client_secret
        self._clock = clock
        self._sleep = sleep
        self._token: str | None = None
        self._token_expires = 0.0
        self._http = httpx.Client(timeout=timeout, transport=transport)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "TwitchClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def check(self) -> None:
        """Get a token: raises TwitchAuthError if Twitch refuses the app credentials."""
        self._access_token()

    def _access_token(self) -> str:
        if self._token and self._clock() < self._token_expires - 60:
            return self._token
        response = self._http.post(
            TOKEN_URL,
            data={
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "grant_type": "client_credentials",
            },
        )
        if response.status_code in (400, 401, 403):
            raise TwitchAuthError(f"Twitch refused the app credentials: {response.text[:200]}")
        response.raise_for_status()
        data = response.json()
        self._token = data["access_token"]
        self._token_expires = self._clock() + data["expires_in"]
        return self._token

    def _get(self, path: str, params: list[tuple[str, str]] | dict) -> dict:
        for attempt in range(4):
            response = self._http.get(
                HELIX + path,
                params=params,
                headers={
                    "Client-Id": self._client_id,
                    "Authorization": f"Bearer {self._access_token()}",
                },
            )
            if response.status_code == 401 and attempt == 0:
                self._token = None  # expired or revoked: get a new one once
                continue
            if response.status_code == 429:
                reset = float(response.headers.get("Ratelimit-Reset", self._clock() + 5))
                wait = max(1.0, reset - self._clock())
                log.warning("Twitch rate limit hit, waiting %.0fs", wait)
                self._sleep(wait)
                continue
            if response.status_code >= 400:
                raise TwitchError(
                    f"Twitch {response.status_code} for {path}: {response.text[:200]}"
                )
            return response.json()
        raise TwitchError(f"Twitch request kept failing: {path}")

    def users(self, logins: list[str]) -> list[TwitchUser]:
        data = self._get("/users", [("login", login.lower()) for login in logins])["data"]
        return [TwitchUser(u["id"], u["login"], u["display_name"]) for u in data]

    def archives(self, user_id: str, *, since: datetime | None = None) -> Iterator[TwitchVideo]:
        """Past broadcasts, newest first, stopping at the first one that started before `since`."""
        cursor = None
        while True:
            params = {"user_id": user_id, "type": "archive", "first": "100"}
            if cursor:
                params["after"] = cursor
            page = self._get("/videos", params)
            for v in page["data"]:
                video = TwitchVideo(
                    id=v["id"],
                    user_id=v["user_id"],
                    stream_id=v.get("stream_id"),
                    title=v["title"],
                    created_at=_parse_time(v["created_at"]),
                    duration_s=parse_duration(v["duration"]),
                    url=v["url"],
                    thumbnail_url=v.get("thumbnail_url") or None,
                    muted_segments=v.get("muted_segments") or [],
                )
                if since and video.ended_at < since:
                    return
                yield video
            cursor = page.get("pagination", {}).get("cursor")
            if not cursor or not page["data"]:
                return
