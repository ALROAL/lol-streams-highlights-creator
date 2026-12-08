"""Download the picked games (see services/picking.py): the game's part of the broadcast,
saved as an MP4.

Only games of confirmed accounts whose position was checked against the in-game clock are
picked and downloaded, so the file is known to show the right game. After the download the clock is
read again in the file itself, which gives the exact position of in-game 0:00 for editing.
"""

import logging
import shutil
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from highlights.config import Settings
from highlights.models import (
    AccountStatus,
    Download,
    DownloadStatus,
    Match,
    OffsetSource,
    PlayerGame,
    RiotAccount,
    Streamer,
)
from highlights.services.vods import offset_from_clock, sample_points
from highlights.video.clock import read_clock
from highlights.video.frames import BroadcastReader, FrameError, grab_frame
from highlights.video.hls import HLSError, download_section

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RETRY_AFTER = timedelta(hours=1)
STALE_AFTER = timedelta(hours=2)  # a download still "running" after this was interrupted
BYTES_PER_SECOND = 1.2e6  # Twitch source quality is ~8 Mbit/s (1 MB/s), plus some margin


class DownloadError(Exception):
    pass


def download_path(pg: PlayerGame) -> Path:
    """Where a game's file goes, relative to the data directory."""
    return Path("raw") / pg.account.streamer.twitch_login / f"{pg.match_id}.mp4"


def games_to_download(
    session: Session,
    settings: Settings,
    streamer: Streamer | None = None,
    limit: int | None = None,
) -> list[PlayerGame]:
    """Picked games (see services/picking.py), checked on stream, not downloaded yet (or
    due a retry). The soonest to be published first."""
    now = datetime.now(UTC)
    query = (
        select(PlayerGame)
        .join(RiotAccount)
        .join(Match)
        .outerjoin(Download)
        .where(
            RiotAccount.status == AccountStatus.CONFIRMED,
            PlayerGame.offset_source == OffsetSource.CLOCK,
            PlayerGame.skip_reason.is_(None),
            PlayerGame.slot_at.is_not(None),  # picked, and not given up
            or_(
                Download.id.is_(None),
                and_(
                    Download.status == DownloadStatus.FAILED,
                    Download.attempts < MAX_ATTEMPTS,
                    Download.finished_at < now - RETRY_AFTER,
                ),
                and_(
                    Download.status == DownloadStatus.RUNNING,
                    Download.started_at < now - STALE_AFTER,
                ),
            ),
        )
        .order_by(PlayerGame.slot_at, Match.started_at.desc())
    )
    if streamer is not None:
        query = query.where(RiotAccount.streamer_id == streamer.id)
    if limit:
        query = query.limit(limit)
    return list(session.scalars(query))


def check_disk(directory: Path, needed_bytes: float, min_free_gb: float) -> None:
    free = shutil.disk_usage(directory).free
    if free - needed_bytes < min_free_gb * 1e9:
        raise DownloadError(
            f"Not enough disk space: {free / 1e9:.0f} GB free, the download needs about "
            f"{needed_bytes / 1e9:.1f} GB and {min_free_gb:.0f} GB must stay free"
        )


def zero_in_file(path: Path, expected: float, duration_s: int) -> tuple[float, bool]:
    """Position of in-game 0:00 in a downloaded file, read from the clock in the file.
    Falls back to `expected` (from the broadcast check) if the clock can't be read."""
    samples: list[tuple[float, int | None]] = []
    for game_t in sample_points(duration_s):
        t = expected + game_t
        try:
            samples.append((t, read_clock(grab_frame(str(path), t))))
        except FrameError as exc:
            log.warning("%s: %s", path.name, exc)
            break
        if len(samples) >= 2 and offset_from_clock(samples) is not None:
            break
    zero = offset_from_clock(samples)
    if zero is None:
        return round(expected, 1), False
    if abs(zero - expected) > 3:
        log.warning(
            "%s: in-game 0:00 is at %.1fs in the file, %.1fs expected", path.name, zero, expected
        )
    return zero, True


def download_game(
    session: Session,
    pg: PlayerGame,
    reader: BroadcastReader,
    settings: Settings,
    on_progress: Callable[[int, int, int], None] | None = None,
) -> Download:
    """Download one game (its broadcast must be known). Records the outcome either way."""
    vod, zero = pg.vod, pg.vod_offset_s
    if vod is None or zero is None:
        raise DownloadError(f"{pg.match_id} hasn't been found in a broadcast")
    game_end = zero + pg.match.duration_s
    start = max(0.0, zero - settings.download_before_s)
    end = game_end + settings.download_after_s
    relative = download_path(pg)
    dest = settings.data_dir / relative

    d = pg.download or Download(player_game=pg)
    d.vod_id = vod.id
    d.path = relative.as_posix()
    d.deleted_at = None
    d.status = DownloadStatus.RUNNING
    d.attempts = (d.attempts or 0) + 1
    d.error = None
    d.started_at = datetime.now(UTC)
    d.finished_at = None
    session.add(d)
    session.commit()

    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        check_disk(dest.parent, (end - start) * BYTES_PER_SECOND * 2, settings.min_free_disk_gb)
        playlist = reader.playlist(vod.id, refresh=True)  # live broadcasts keep growing
        if playlist.duration < game_end + 5:
            raise DownloadError(
                f"The broadcast is {playlist.duration:.0f}s long and doesn't reach the end of "
                f"the game ({game_end:.0f}s) yet"
            )
        first, last = download_section(
            reader.client,
            playlist,
            start,
            end,
            dest,
            workers=settings.download_workers,
            on_progress=on_progress,
        )
        d.vod_start_s, d.vod_end_s = first, last
        d.size_bytes = dest.stat().st_size
        d.muted_s = round(vod.muted_overlap(first, last), 1)
        d.game_zero_s, d.zero_checked = zero_in_file(dest, zero - first, pg.match.duration_s)
        d.status = DownloadStatus.DONE
    except (DownloadError, HLSError, FrameError, OSError) as exc:
        d.status = DownloadStatus.FAILED
        d.error = str(exc)[:300]
    except BaseException:
        d.status = DownloadStatus.FAILED
        d.error = "Interrupted"
        raise
    finally:
        d.finished_at = datetime.now(UTC)
        session.commit()
    return d
