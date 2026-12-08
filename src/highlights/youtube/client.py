"""Google sign-in and the YouTube APIs the panel uses, over httpx.

- OAuth 2.0 for a web application: the panel sends the browser to Google, Google sends it
  back with a code, and the code becomes a refresh token kept in the database. Access
  tokens (valid an hour) are made from it when needed.
- Data API v3: the channel, resumable uploads, thumbnails, playlists, video statistics.
  Uploads have their own quota (100 a day); the rest share 10,000 units a day
  (a thumbnail or a playlist item costs 50, reading up to 50 videos costs 1).
- Analytics API v2: daily views, watch time and audience retention per video.
- Reporting API v1: daily bulk reports. The reach report has thumbnail impressions and
  click-through rates, which the Analytics API doesn't offer.
"""

import base64
import csv
import hashlib
import io
import logging
import secrets
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
DATA_API = "https://www.googleapis.com/youtube/v3"
UPLOAD_API = "https://www.googleapis.com/upload/youtube/v3"
ANALYTICS_API = "https://youtubeanalytics.googleapis.com/v2/reports"
REPORTING_API = "https://youtubereporting.googleapis.com/v1"

# youtube: upload, thumbnails, playlists, edit videos. yt-analytics.readonly: Analytics
# and Reporting APIs (no revenue figures).
SCOPES = (
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
)
CHUNK = 16 * 1024 * 1024  # upload chunk: a multiple of 256 KiB
RETRIES = 6  # tries per request when Google or the network fails
QUOTA_REASONS = {
    "quotaExceeded",
    "dailyLimitExceeded",
    "rateLimitExceeded",
    "userRateLimitExceeded",
    "uploadLimitExceeded",
}


class YouTubeError(Exception):
    def __init__(self, message: str, status: int | None = None, reason: str | None = None):
        super().__init__(message)
        self.status = status
        self.reason = reason


class YouTubeAuthError(YouTubeError):
    """No usable access: the app isn't set up, or Google refused the saved refresh token
    (revoked, or expired: apps left in "Testing" lose it after 7 days)."""


class QuotaError(YouTubeError):
    """Out of quota for today (it resets at midnight Pacific time)."""


class UploadSessionGone(YouTubeError):
    """The resumable upload session expired: the upload has to start again."""


class _Retry(Exception):
    """A failure worth trying again (server error, dropped connection)."""


def _google_error(response: httpx.Response) -> tuple[str, str | None]:
    """The message and reason of a Google API error response."""
    try:
        data = response.json()
    except ValueError:
        return response.text[:200] or response.reason_phrase, None
    err = data.get("error")
    if isinstance(err, dict):
        reason = next((e.get("reason") for e in err.get("errors") or [] if e.get("reason")), None)
        return str(err.get("message") or response.reason_phrase), reason
    if isinstance(err, str):  # OAuth endpoints: {"error": "invalid_grant", ...}
        return str(data.get("error_description") or err), err
    return response.text[:200], None


def _raise_for(response: httpx.Response, what: str) -> None:
    if response.status_code < 400:
        return
    message, reason = _google_error(response)
    text = f"{what}: {message} ({response.status_code}{', ' + reason if reason else ''})"
    if response.status_code == 403 and reason in QUOTA_REASONS:
        raise QuotaError(text, response.status_code, reason)
    if response.status_code == 400 and reason == "uploadLimitExceeded":
        raise QuotaError(text, response.status_code, reason)
    raise YouTubeError(text, response.status_code, reason)


# -- sign-in ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Tokens:
    access_token: str
    expires_in: float
    refresh_token: str | None
    scope: str


@dataclass(frozen=True)
class OAuthApp:
    """The OAuth client made in Google Cloud (type "Web application")."""

    client_id: str
    client_secret: str

    def authorize_url(self, redirect_uri: str, state: str, verifier: str) -> str:
        """Where to send the browser. access_type=offline and prompt=consent make Google
        return a refresh token every time, even when access was given before."""
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        params = {
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    def exchange(self, http: httpx.Client, code: str, redirect_uri: str, verifier: str) -> Tokens:
        response = http.post(
            TOKEN_URL,
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "code": code,
                "code_verifier": verifier,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            },
        )
        if response.status_code >= 400:
            message, _ = _google_error(response)
            raise YouTubeAuthError(f"Google refused the sign-in: {message}", response.status_code)
        data = response.json()
        return Tokens(
            data["access_token"],
            float(data.get("expires_in", 3600)),
            data.get("refresh_token"),
            data.get("scope", ""),
        )

    def refresh(self, http: httpx.Client, refresh_token: str) -> Tokens:
        response = http.post(
            TOKEN_URL,
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        if response.status_code in (400, 401):
            message, reason = _google_error(response)
            raise YouTubeAuthError(
                f"Google refused the saved access ({reason or response.status_code}): "
                f"{message}. Connect the channel again.",
                response.status_code,
                reason,
            )
        if response.status_code >= 500:
            raise _Retry(f"Google token endpoint {response.status_code}")
        response.raise_for_status()
        data = response.json()
        return Tokens(
            data["access_token"],
            float(data.get("expires_in", 3600)),
            None,
            data.get("scope", ""),
        )


def new_pkce() -> tuple[str, str]:
    """A random state and PKCE verifier for one sign-in."""
    return secrets.token_urlsafe(24), secrets.token_urlsafe(48)


def revoke(http: httpx.Client, token: str) -> None:
    """Withdraw the access (Google forgets the refresh token). Errors are ignored: the
    token may already be invalid."""
    try:
        http.post(REVOKE_URL, data={"token": token})
    except httpx.HTTPError as exc:
        log.warning("Couldn't revoke the Google token: %s", exc)


# -- the APIs --------------------------------------------------------------------------


@dataclass(frozen=True)
class Channel:
    id: str
    title: str
    handle: str | None
    thumbnail_url: str | None
    subscribers: int | None  # None if the channel hides it
    views: int
    videos: int

    @classmethod
    def from_api(cls, item: dict[str, Any]) -> "Channel":
        snippet, stats = item.get("snippet", {}), item.get("statistics", {})
        thumbs = snippet.get("thumbnails", {})
        thumb = (thumbs.get("medium") or thumbs.get("default") or {}).get("url")
        hidden = stats.get("hiddenSubscriberCount")
        return cls(
            id=item["id"],
            title=snippet.get("title", ""),
            handle=snippet.get("customUrl"),
            thumbnail_url=thumb,
            subscribers=None if hidden else int(stats.get("subscriberCount", 0)),
            views=int(stats.get("viewCount", 0)),
            videos=int(stats.get("videoCount", 0)),
        )


class YouTubeClient:
    """The Data, Analytics and Reporting APIs for one channel's refresh token."""

    def __init__(
        self,
        app: OAuthApp,
        refresh_token: str,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = 60.0,
    ) -> None:
        if not app.client_id or not app.client_secret:
            raise YouTubeAuthError("Set the YouTube client id and secret in Settings")
        self.app = app
        self._refresh_token = refresh_token
        self._clock = clock
        self._sleep = sleep
        self._token: str | None = None
        self._token_expires = 0.0
        # Uploads send 16 MB per request: allow slow connections time to write it.
        self._http = httpx.Client(transport=transport, timeout=httpx.Timeout(timeout, write=600.0))

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "YouTubeClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def http(self) -> httpx.Client:
        return self._http

    # -- plumbing ------------------------------------------------------------------------

    def _access_token(self, force: bool = False) -> str:
        if force or not self._token or self._clock() >= self._token_expires - 60:
            tokens = self._with_retries(
                lambda: self.app.refresh(self._http, self._refresh_token), "token"
            )
            self._token = tokens.access_token
            self._token_expires = self._clock() + tokens.expires_in
        return self._token

    def _with_retries[T](self, call: Callable[[], T], what: str) -> T:
        for attempt in range(RETRIES):
            try:
                return call()
            except (_Retry, httpx.TransportError) as exc:
                if attempt == RETRIES - 1:
                    raise YouTubeError(f"{what}: kept failing ({exc})") from exc
                wait = min(60.0, 2.0**attempt)
                log.warning("%s failed (%s); trying again in %.0fs", what, exc, wait)
                self._sleep(wait)
        raise AssertionError("unreachable")

    def _send(self, method: str, url: str, what: str, **kw: Any) -> httpx.Response:
        """A request with the access token: a new token once on 401, retries on server
        errors and dropped connections, errors raised as YouTubeError."""

        extra_headers = kw.pop("headers", None) or {}

        def once() -> httpx.Response:
            for attempt in range(2):
                token = self._access_token(force=attempt > 0)
                headers = {**extra_headers, "Authorization": f"Bearer {token}"}
                response = self._http.request(method, url, headers=headers, **kw)
                if response.status_code == 401 and attempt == 0:
                    continue
                if response.status_code >= 500 or response.status_code == 429:
                    raise _Retry(f"{response.status_code} {response.reason_phrase}")
                _raise_for(response, what)
                return response
            raise YouTubeAuthError(f"{what}: Google refused the access token")

        return self._with_retries(once, what)

    def _get(self, url: str, what: str, params: dict[str, Any]) -> dict[str, Any]:
        return self._send("GET", url, what, params=params).json()

    # -- channel -------------------------------------------------------------------------

    def my_channel(self) -> Channel | None:
        data = self._get(
            f"{DATA_API}/channels",
            "Reading the channel",
            {"part": "snippet,statistics", "mine": "true"},
        )
        items = data.get("items") or []
        return Channel.from_api(items[0]) if items else None

    # -- uploads ---------------------------------------------------------------------------

    def start_upload(self, metadata: dict[str, Any], size: int, mime: str = "video/mp4") -> str:
        """Open a resumable upload session: returns its URL (valid about a week)."""
        response = self._send(
            "POST",
            f"{UPLOAD_API}/videos",
            "Starting the upload",
            params={"uploadType": "resumable", "part": ",".join(metadata)},
            json=metadata,
            headers={"X-Upload-Content-Length": str(size), "X-Upload-Content-Type": mime},
        )
        location = response.headers.get("location")
        if not location:
            raise YouTubeError("Starting the upload: YouTube gave no upload address")
        return location

    def _put(self, session_url: str, data: bytes, content_range: str) -> int | dict[str, Any]:
        """One request of a resumable upload: the next offset YouTube expects, or the
        video once it has everything."""
        for attempt in range(2):
            response = self._http.put(
                session_url,
                content=data,
                headers={
                    "Authorization": f"Bearer {self._access_token(force=attempt > 0)}",
                    "Content-Range": content_range,
                },
            )
            if response.status_code == 401 and attempt == 0:
                continue
            break
        if response.status_code == 308:  # Resume Incomplete
            got = response.headers.get("range")  # "bytes=0-1234"
            return int(got.rsplit("-", 1)[1]) + 1 if got else 0
        if response.status_code in (200, 201):
            return response.json()
        if response.status_code in (404, 410):
            raise UploadSessionGone("The upload session expired", response.status_code)
        if response.status_code >= 500 or response.status_code == 429:
            raise _Retry(f"{response.status_code} {response.reason_phrase}")
        _raise_for(response, "Uploading")
        raise YouTubeError(f"Uploading: unexpected {response.status_code}")

    def upload_file(
        self,
        session_url: str,
        path: Path,
        size: int,
        *,
        on_progress: Callable[[int], None] | None = None,
        chunk: int = CHUNK,
    ) -> dict[str, Any]:
        """Send the file to an upload session, starting where YouTube says it is, and
        resuming after errors. Returns the video resource."""
        offset: int | None = None  # None: ask YouTube how much it has
        failures = 0
        with path.open("rb") as f:
            while True:
                try:
                    if offset is None or offset >= size:
                        result = self._put(session_url, b"", f"bytes */{size}")
                    else:
                        f.seek(offset)
                        data = f.read(chunk)
                        end = offset + len(data) - 1
                        result = self._put(session_url, data, f"bytes {offset}-{end}/{size}")
                except (_Retry, httpx.TransportError) as exc:
                    failures += 1
                    if failures >= RETRIES:
                        raise YouTubeError(f"Uploading kept failing ({exc})") from exc
                    wait = min(60.0, 2.0**failures)
                    log.warning("Upload interrupted (%s); resuming in %.0fs", exc, wait)
                    self._sleep(wait)
                    offset = None
                    continue
                if isinstance(result, dict):
                    if on_progress:
                        on_progress(size)
                    return result
                if offset is not None and result > offset:
                    failures = 0
                elif offset is not None and offset >= size:
                    failures += 1  # everything sent, YouTube still waiting: ask again
                    if failures >= RETRIES:
                        raise YouTubeError("YouTube never confirmed the finished upload")
                    self._sleep(min(30.0, 2.0**failures))
                offset = result
                if on_progress:
                    on_progress(offset)

    def set_thumbnail(self, video_id: str, path: Path) -> None:
        mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        self._send(
            "POST",
            f"{UPLOAD_API}/thumbnails/set",
            "Setting the thumbnail",
            params={"videoId": video_id},
            content=path.read_bytes(),
            headers={"Content-Type": mime},
        )

    def update_snippet(self, video_id: str, snippet: dict[str, Any]) -> None:
        """Replace a video's title, description, tags and category (all of them: the
        snippet is replaced whole)."""
        self._send(
            "PUT",
            f"{DATA_API}/videos",
            "Updating the video",
            params={"part": "snippet"},
            json={"id": video_id, "snippet": snippet},
        )

    # -- playlists ---------------------------------------------------------------------

    def my_playlists(self) -> Iterator[dict[str, Any]]:
        token = None
        while True:
            params = {"part": "snippet", "mine": "true", "maxResults": 50}
            if token:
                params["pageToken"] = token
            data = self._get(f"{DATA_API}/playlists", "Reading the playlists", params)
            yield from data.get("items") or []
            token = data.get("nextPageToken")
            if not token:
                return

    def create_playlist(self, title: str, description: str) -> str:
        response = self._send(
            "POST",
            f"{DATA_API}/playlists",
            "Making a playlist",
            params={"part": "snippet,status"},
            json={
                "snippet": {"title": title, "description": description},
                "status": {"privacyStatus": "public"},
            },
        )
        return response.json()["id"]

    def add_to_playlist(self, playlist_id: str, video_id: str) -> None:
        self._send(
            "POST",
            f"{DATA_API}/playlistItems",
            "Adding to the playlist",
            params={"part": "snippet"},
            json={
                "snippet": {
                    "playlistId": playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": video_id},
                }
            },
        )

    # -- statistics ----------------------------------------------------------------------

    def videos(self, ids: list[str]) -> list[dict[str, Any]]:
        """Status, statistics and processing of the channel's videos (missing ones were
        deleted)."""
        found: list[dict[str, Any]] = []
        for i in range(0, len(ids), 50):
            data = self._get(
                f"{DATA_API}/videos",
                "Reading the videos",
                {
                    "part": "snippet,status,statistics,processingDetails",
                    "id": ",".join(ids[i : i + 50]),
                    "maxResults": 50,
                },
            )
            found += data.get("items") or []
        return found

    def analytics(self, **params: Any) -> list[dict[str, Any]]:
        """A YouTube Analytics report for the channel, as one dict per row."""
        data = self._get(
            ANALYTICS_API, "Reading YouTube Analytics", {"ids": "channel==MINE", **params}
        )
        names = [h["name"] for h in data.get("columnHeaders") or []]
        return [dict(zip(names, row, strict=True)) for row in data.get("rows") or []]

    def reporting_jobs(self) -> list[dict[str, Any]]:
        return (
            self._get(f"{REPORTING_API}/jobs", "Reading the reporting jobs", {}).get("jobs") or []
        )

    def create_reporting_job(self, report_type: str, name: str) -> dict[str, Any]:
        return self._send(
            "POST",
            f"{REPORTING_API}/jobs",
            "Starting the daily reports",
            json={"reportTypeId": report_type, "name": name},
        ).json()

    def reports(self, job_id: str, created_after: str | None = None) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        token = None
        while True:
            params: dict[str, Any] = {"pageSize": 100}
            if created_after:
                params["createdAfter"] = created_after
            if token:
                params["pageToken"] = token
            data = self._get(
                f"{REPORTING_API}/jobs/{job_id}/reports", "Listing the daily reports", params
            )
            found += data.get("reports") or []
            token = data.get("nextPageToken")
            if not token:
                return found

    def download_report(self, url: str) -> list[dict[str, str]]:
        """A report's rows (CSV with a header row)."""
        text = self._send("GET", url, "Downloading a report").text
        return list(csv.DictReader(io.StringIO(text)))
