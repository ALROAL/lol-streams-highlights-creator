"""Single frames from Twitch and Kick broadcasts (without downloading them) and from local files."""

import io
import logging
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Protocol

import httpx
from PIL import Image
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from highlights.platforms import vod_page
from highlights.video.clock import read_clock
from highlights.video.hls import HLSError, Playlist, fetch_playlist, fetch_segment, http_client

log = logging.getLogger(__name__)


class FrameError(Exception):
    pass


class ClockReader(Protocol):
    def clock_at(self, vod_id: str, t: float) -> int | None:
        """The in-game clock (seconds) shown at broadcast position t, or None."""


def broadcast_info(vod_id: str, max_height: int = 1080) -> dict[str, Any]:
    """yt-dlp's view of a broadcast: "url" is its HLS playlist (it expires after some
    hours, so don't store it), plus "chapters" and "is_live"."""
    options = {"quiet": True, "no_warnings": True, "format": f"best[height<={max_height}]"}
    try:
        with YoutubeDL(options) as ydl:
            return ydl.extract_info(vod_page(vod_id), download=False)
    except DownloadError as exc:
        raise FrameError(f"Can't open broadcast {vod_id}: {exc}") from exc


def stream_url(vod_id: str, max_height: int = 1080) -> str:
    return broadcast_info(vod_id, max_height)["url"]


def grab_frame(source: str, t: float, seek: bool = True, timeout: float = 60) -> Image.Image:
    """The frame at t seconds into a video file.

    seek=True jumps to the keyframe before t and decodes from there: right for MP4 files.
    In a raw .ts segment that jump can land on the keyframe *after* t (1-2 s late), so
    segments use seek=False, which decodes from the start (~0.5 s for a 10 s segment).
    """
    position = ["-ss", f"{t:.3f}"]
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                *(position if seek else []),
                "-i",
                source,
                *([] if seek else position),
                "-frames:v",
                "1",
                "-f",
                "image2pipe",
                "-vcodec",
                "png",
                "-",
            ],
            capture_output=True,
            timeout=timeout,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise FrameError(f"ffmpeg failed at {t:.0f}s: {exc.stderr.decode()[-200:]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise FrameError(f"ffmpeg timed out at {t:.0f}s") from exc
    if not result.stdout:
        raise FrameError(f"No frame at {t:.0f}s (past the end?)")
    return Image.open(io.BytesIO(result.stdout)).convert("RGB")


class BroadcastReader:
    """Frames and the in-game clock from Twitch and Kick broadcasts.

    Each broadcast's playlist is fetched once per reader; a frame costs one segment
    (~10 MB at 1080p60).
    """

    def __init__(self, max_height: int = 1080, client: httpx.Client | None = None) -> None:
        self._max_height = max_height
        self.client = client or http_client()
        self._info: dict[str, dict[str, Any]] = {}
        self._playlists: dict[str, Playlist] = {}

    def __enter__(self) -> "BroadcastReader":
        return self

    def __exit__(self, *exc: object) -> None:
        self.client.close()

    def info(self, vod_id: str) -> dict[str, Any]:
        if vod_id not in self._info:
            self._info[vod_id] = broadcast_info(vod_id, self._max_height)
        return self._info[vod_id]

    def chapters(self, vod_id: str) -> list[dict[str, Any]]:
        """[{"start": s, "end": s, "title": "League of Legends"}, ...]; may be empty."""
        return [
            {"start": c["start_time"], "end": c["end_time"], "title": c.get("title") or ""}
            for c in self.info(vod_id).get("chapters") or []
        ]

    def is_live(self, vod_id: str) -> bool:
        return bool(self.info(vod_id).get("is_live"))

    def playlist(self, vod_id: str, refresh: bool = False) -> Playlist:
        if refresh or vod_id not in self._playlists:
            try:
                self._playlists[vod_id] = fetch_playlist(self.client, self.info(vod_id)["url"])
            except HLSError as exc:
                raise FrameError(f"Broadcast {vod_id}: {exc}") from exc
        return self._playlists[vod_id]

    def frame_at(self, vod_id: str, t: float) -> Image.Image:
        playlist = self.playlist(vod_id)
        if t >= playlist.duration:  # a live broadcast keeps growing
            playlist = self.playlist(vod_id, refresh=True)
        seg = playlist.at(t)
        if seg is None:
            raise FrameError(
                f"Broadcast {vod_id} is {playlist.duration:.0f}s long: no frame at {t:.0f}s"
            )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "segment"
            try:
                fetch_segment(self.client, seg.url, path)
                if playlist.init_url:
                    init = Path(tmp) / "init"
                    fetch_segment(self.client, playlist.init_url, init)
                    path.write_bytes(init.read_bytes() + path.read_bytes())
            except HLSError as exc:
                raise FrameError(f"Broadcast {vod_id} at {t:.0f}s: {exc}") from exc
            offset = min(t - seg.start, max(seg.duration - 0.1, 0))
            return grab_frame(str(path), offset, seek=False)

    def clock_at(self, vod_id: str, t: float) -> int | None:
        return read_clock(self.frame_at(vod_id, t))
