"""Read Twitch broadcasts straight from their HLS playlists.

A broadcast's playlist lists ~10 s segments. Positions in the broadcast are counted along
the playlist, the same way Twitch's player counts them (and its ?t= links). Everything in
this project uses these positions: single frames come from the one segment that holds
them, and downloads fetch only the segments they need, several at a time, which is much
faster than letting ffmpeg read the stream one segment after another.
"""

import contextlib
import logging
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

import httpx

log = logging.getLogger(__name__)


class HLSError(Exception):
    pass


@dataclass(frozen=True)
class Segment:
    url: str
    start: float  # broadcast position, seconds
    duration: float

    @property
    def end(self) -> float:
        return self.start + self.duration


@dataclass(frozen=True)
class Playlist:
    segments: list[Segment]
    init_url: str | None = None  # fragmented MP4 streams start with an init section

    @property
    def duration(self) -> float:
        return self.segments[-1].end if self.segments else 0.0

    def at(self, t: float) -> Segment | None:
        """The segment that holds broadcast position t."""
        for seg in self.segments:
            if seg.start <= t < seg.end:
                return seg
        return None

    def between(self, start_s: float, end_s: float) -> list[Segment]:
        """Segments that overlap [start_s, end_s]."""
        return [s for s in self.segments if s.end > start_s and s.start < end_s]


def http_client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(30, connect=10), follow_redirects=True)


def parse_playlist(text: str, base_url: str) -> Playlist:
    """A media playlist (not a master playlist) to segments with their positions."""
    segments: list[Segment] = []
    init_url = None
    position = 0.0
    duration: float | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF:"):
            duration = float(line[len("#EXTINF:") :].split(",")[0])
        elif line.startswith("#EXT-X-MAP:"):
            uri = line.split('URI="', 1)[1].split('"', 1)[0]
            init_url = urljoin(base_url, uri)
        elif line and not line.startswith("#"):
            if duration is None:
                raise HLSError(f"Segment without duration: {line}")
            segments.append(Segment(urljoin(base_url, line), position, duration))
            position += duration
            duration = None
    if not segments:
        raise HLSError("Playlist has no segments (is it a master playlist?)")
    return Playlist(segments, init_url)


def fetch_playlist(client: httpx.Client, url: str) -> Playlist:
    try:
        response = client.get(url)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise HLSError(f"Could not fetch the playlist: {exc}") from exc
    return parse_playlist(response.text, str(response.url))


def _segment_urls(url: str) -> list[str]:
    # Twitch lists muted parts as "123-unmuted.ts", but only "123-muted.ts" can be fetched.
    if url.endswith("-unmuted.ts"):
        return [url.replace("-unmuted.ts", "-muted.ts"), url]
    return [url]


def fetch_segment(client: httpx.Client, url: str, dest: Path, attempts: int = 4) -> int:
    """One segment to a file, with retries. Returns its size."""
    last: Exception | None = None
    for attempt in range(attempts):
        for candidate in _segment_urls(url):
            try:
                with client.stream("GET", candidate) as response:
                    if response.status_code in (403, 404):
                        last = HLSError(f"HTTP {response.status_code}")
                        continue
                    response.raise_for_status()
                    with dest.open("wb") as f:
                        for chunk in response.iter_bytes(1 << 20):
                            f.write(chunk)
                return dest.stat().st_size
            except (httpx.HTTPError, OSError) as exc:
                last = exc
        if attempt + 1 < attempts:
            time.sleep(min(2**attempt, 10))
    raise HLSError(f"Could not fetch segment {url.rsplit('/', 1)[-1]}: {last}")


def download_section(
    client: httpx.Client,
    playlist: Playlist,
    start_s: float,
    end_s: float,
    dest: Path,
    workers: int = 8,
    on_progress: Callable[[int, int, int], None] | None = None,
) -> tuple[float, float]:
    """Save broadcast positions [start_s, end_s] to `dest` (MP4).

    The file starts at the beginning of the first segment, so a little before start_s.
    Returns the broadcast positions where the file starts and ends.
    on_progress(segments done, segments total, bytes so far) is called as segments arrive.
    """
    segments = playlist.between(start_s, end_s)
    if not segments:
        raise HLSError(
            f"Broadcast is {playlist.duration:.0f}s long; nothing at {start_s:.0f}-{end_s:.0f}s"
        )
    # Segments are fetched in parallel into local temporary storage and fed to ffmpeg in
    # order as they arrive, so writing the MP4 overlaps with downloading. (In Docker `dest`
    # is a folder shared with the host, where writing is the slow part.)
    tmp = Path(tempfile.mkdtemp(prefix="segments-"))
    part = dest.with_name(f".{dest.name}.part")
    try:
        with _Joiner(part, tmp / "ffmpeg.log") as joiner:
            if playlist.init_url:
                init = tmp / "init.seg"
                fetch_segment(client, playlist.init_url, init)
                joiner.feed(init)

            files = [tmp / f"{i:05d}.seg" for i in range(len(segments))]
            done, total_bytes = 0, 0
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(fetch_segment, client, seg.url, path)
                    for seg, path in zip(segments, files, strict=True)
                ]
                try:
                    for future, path in zip(futures, files, strict=True):
                        total_bytes += future.result()
                        joiner.feed(path)
                        done += 1
                        if on_progress:
                            on_progress(done, len(segments), total_bytes)
                except BaseException:
                    for f in futures:
                        f.cancel()
                    raise
        part.replace(dest)
        return segments[0].start, segments[-1].end
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        with contextlib.suppress(FileNotFoundError):
            part.unlink()


class _Joiner:
    """ffmpeg joining segments fed in order into one MP4, without re-encoding.
    Keeps video and audio and drops Twitch's ID3 metadata stream."""

    def __init__(self, out: Path, log_path: Path) -> None:
        self._log_path = log_path
        self._log = log_path.open("wb")
        cmd = [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-i",
            "pipe:0",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c",
            "copy",
            "-f",
            "mp4",
            str(out),
        ]
        self._proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self._log
        )

    def feed(self, path: Path) -> None:
        try:
            with path.open("rb") as f:
                shutil.copyfileobj(f, self._proc.stdin, 1 << 20)
        except BrokenPipeError:
            self._proc.wait()
            raise HLSError(f"ffmpeg stopped while joining: {self._errors()}") from None
        path.unlink()

    def _errors(self) -> str:
        if not self._log.closed:
            self._log.flush()
        return self._log_path.read_text(errors="replace")[-300:]

    def __enter__(self) -> "_Joiner":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        with contextlib.suppress(BrokenPipeError):
            self._proc.stdin.close()
        if exc_type is not None:
            self._proc.kill()
            self._proc.wait()
            self._log.close()
            return
        code = self._proc.wait()
        self._log.close()
        if code != 0:
            raise HLSError(f"ffmpeg could not join the segments: {self._errors()}")
