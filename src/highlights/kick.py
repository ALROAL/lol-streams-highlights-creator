"""Kick channels' past broadcasts.

Kick's public API doesn't list past broadcasts, so this reads the JSON its own website
uses (kick.com/api/v2/channels/<channel>/videos). It needs no key, but it isn't a
documented API: if Kick changes it, sync reports a KickError for Kick streamers and
carries on with the others.
"""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from highlights.platforms import kick_vod_id

log = logging.getLogger(__name__)

VIDEOS_URL = "https://kick.com/api/v2/channels/{channel}/videos"
# Kick sits behind Cloudflare, which turns away some clients that don't look like browsers.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


class KickError(Exception):
    pass


@dataclass(frozen=True)
class KickVideo:
    """A past broadcast, with the fields sync stores (the same as TwitchVideo's)."""

    id: str  # "kick-<uuid>"
    stream_id: str | None
    title: str
    created_at: datetime
    duration_s: int
    url: str
    thumbnail_url: str | None
    is_live: bool = False
    categories: list[str] = field(default_factory=list)
    muted_segments: list[dict] = field(default_factory=list)  # Kick doesn't mute

    @property
    def ended_at(self) -> datetime:
        return self.created_at + timedelta(seconds=self.duration_s)


def parse_video(channel: str, v: dict, now: datetime) -> KickVideo | None:
    """One entry of the videos list, or None if it can't be watched."""
    video = v.get("video") or {}
    uuid = video.get("uuid")
    if (
        not uuid
        or video.get("deleted_at")
        or video.get("is_pruned")
        or video.get("is_private")
        or video.get("status", "public") != "public"
    ):
        return None
    started = datetime.fromisoformat(v["start_time"]).replace(tzinfo=UTC)
    live = bool(v.get("is_live"))
    duration = round((v.get("duration") or 0) / 1000)
    if live:  # still going: as long as it has run so far
        duration = max(duration, round((now - started).total_seconds()))
    return KickVideo(
        id=kick_vod_id(uuid),
        stream_id=str(v["id"]) if v.get("id") is not None else None,
        title=v.get("session_title") or "",
        created_at=started,
        duration_s=duration,
        url=f"https://kick.com/{channel}/videos/{uuid}",
        thumbnail_url=(v.get("thumbnail") or {}).get("src"),
        is_live=live,
        categories=[c.get("name", "") for c in v.get("categories") or []],
    )


class KickClient:
    def __init__(
        self, *, transport: httpx.BaseTransport | None = None, timeout: float = 30.0
    ) -> None:
        self._http = httpx.Client(
            timeout=timeout, transport=transport, headers=HEADERS, follow_redirects=True
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "KickClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def videos(self, channel: str, *, since: datetime | None = None) -> list[KickVideo]:
        """The channel's past broadcasts (the live one included), newest first, down to
        the first one that ended before `since`."""
        try:
            response = self._http.get(VIDEOS_URL.format(channel=channel))
        except httpx.HTTPError as exc:
            raise KickError(f"Kick didn't answer: {exc}") from exc
        if response.status_code == 404:
            raise KickError(f"No Kick channel {channel!r}")
        if response.status_code >= 400:
            raise KickError(f"Kick {response.status_code} for {channel}: {response.text[:200]}")
        try:
            data = response.json()
        except ValueError as exc:
            raise KickError(f"Kick sent something else than JSON for {channel}") from exc
        now = datetime.now(UTC)
        videos = [x for x in (parse_video(channel, v, now) for v in data) if x is not None]
        videos.sort(key=lambda x: x.created_at, reverse=True)
        if since is not None:
            videos = [x for x in videos if x.ended_at >= since]
        return videos
