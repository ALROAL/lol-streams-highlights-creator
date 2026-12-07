"""Grab single frames from a Twitch broadcast without downloading it."""

import io
import logging
import subprocess
from typing import Protocol

from PIL import Image
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from highlights.video.clock import read_clock

log = logging.getLogger(__name__)


class FrameError(Exception):
    pass


class ClockReader(Protocol):
    def clock_at(self, vod_id: str, t: float) -> int | None:
        """The in-game clock (seconds) shown at broadcast position t, or None."""


def stream_url(vod_id: str, max_height: int = 1080) -> str:
    """The HLS playlist of a broadcast. It expires after some hours, so don't store it."""
    options = {"quiet": True, "no_warnings": True, "format": f"best[height<={max_height}]"}
    try:
        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(f"https://www.twitch.tv/videos/{vod_id}", download=False)
    except DownloadError as exc:
        raise FrameError(f"Can't open broadcast {vod_id}: {exc}") from exc
    return info["url"]


def grab_frame(url: str, t: float, timeout: float = 60) -> Image.Image:
    """The frame at t seconds. Seeking before -i makes ffmpeg fetch only one HLS segment."""
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-ss",
                f"{t:.2f}",
                "-i",
                url,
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


class TwitchClockReader:
    """Reads the in-game clock from broadcasts, resolving each stream URL once."""

    def __init__(self, max_height: int = 1080) -> None:
        self._max_height = max_height
        self._urls: dict[str, str] = {}

    def clock_at(self, vod_id: str, t: float) -> int | None:
        if vod_id not in self._urls:
            self._urls[vod_id] = stream_url(vod_id, self._max_height)
        frame = grab_frame(self._urls[vod_id], t)
        return read_clock(frame)
