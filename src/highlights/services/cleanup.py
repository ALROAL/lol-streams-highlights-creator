"""Keep the disk from filling up: delete the files nothing needs any more.

- A downloaded game, once its video is uploaded (videos aren't made again).
- A video, once it's public on YouTube. Its thumbnail stays (it's small, and the panel
  shows it). The same for Shorts.
- Downloads, and videos and Shorts that never made it to YouTube, delete_after_days after
  the game: they're too old to be picked by then.
- Previews (render --preview) older than that, and scratch folders an interrupted render
  left behind.

The rows stay, marked with deleted_at, so the panel can tell what happened.
"""

import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from highlights.config import Settings
from highlights.models import (
    Download,
    DownloadStatus,
    PlayerGame,
    Render,
    RenderStatus,
    Short,
    ShortStatus,
    UploadStatus,
    YouTubeVideo,
)
from highlights.services.youtube import now

SCRATCH_AGE = timedelta(days=1)  # a render takes minutes: older scratch was left behind
BROKEN = ("failed", "rejected")  # YouTube couldn't process it: the file may be needed again


@dataclass
class Removal:
    path: Path
    size: int  # bytes, 0 if the file is already gone
    reason: str
    row: Download | Render | Short | None = None


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    if path.is_dir():
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return 0


def public_on_youtube(v: YouTubeVideo | None, at: datetime) -> bool:
    return (
        v is not None
        and v.status == UploadStatus.UPLOADED
        and v.video_id is not None
        and v.yt_status not in BROKEN
        and (v.publish_at is None or v.publish_at <= at)
    )


def _wanted_by_youtube(v: YouTubeVideo | None) -> bool:
    """Queued, being sent, or sent and not public yet: the file may still be needed."""
    return v is not None and v.status != UploadStatus.FAILED


def plan_cleanup(session: Session, settings: Settings, at: datetime | None = None) -> list[Removal]:
    at = at or now()
    old = at - timedelta(days=settings.delete_after_days)
    data = settings.data_dir
    found: list[Removal] = []

    downloads = session.scalars(
        select(Download)
        .where(Download.status == DownloadStatus.DONE, Download.deleted_at.is_(None))
        .options(
            selectinload(Download.player_game).selectinload(PlayerGame.match),
            selectinload(Download.player_game)
            .selectinload(PlayerGame.render)
            .selectinload(Render.youtube),
        )
    )
    for d in downloads:
        pg = d.player_game
        r = pg.render
        v = r.youtube if r is not None else None
        if r is not None and r.status == RenderStatus.RUNNING:
            continue
        if r is not None and r.status == RenderStatus.DONE and v is not None and v.video_id:
            reason = "its video is uploaded"
        elif pg.match.started_at < old:
            reason = f"too old (game of {pg.match.started_at:%b %d})"
        else:
            continue
        path = data / d.path
        found.append(Removal(path, _size(path), reason, d))

    renders = session.scalars(
        select(Render)
        .where(Render.status == RenderStatus.DONE, Render.deleted_at.is_(None))
        .options(
            selectinload(Render.player_game).selectinload(PlayerGame.match),
            selectinload(Render.youtube),
        )
    )
    for r in renders:
        v = r.youtube
        if public_on_youtube(v, at):
            reason = "public on YouTube"
        elif r.player_game.match.started_at < old and not _wanted_by_youtube(v):
            reason = f"too old and not on YouTube (game of {r.player_game.match.started_at:%b %d})"
        else:
            continue
        path = data / r.path
        found.append(Removal(path, _size(path), reason, r))

    shorts = session.scalars(
        select(Short)
        .where(
            Short.status == ShortStatus.DONE,
            Short.deleted_at.is_(None),
            Short.path.is_not(None),
        )
        .options(
            selectinload(Short.player_game).selectinload(PlayerGame.match),
            selectinload(Short.youtube),
        )
    )
    for s in shorts:
        v = s.youtube
        game = s.player_game.match.started_at
        if public_on_youtube(v, at):
            reason = "Short public on YouTube"
        elif game < old and not _wanted_by_youtube(v):
            reason = f"Short too old and not on YouTube (game of {game:%b %d})"
        else:
            continue
        path = data / s.path
        found.append(Removal(path, _size(path), reason, s))

    previews = data / "previews"
    if previews.is_dir():
        for f in sorted(previews.iterdir()):
            if f.is_file() and datetime.fromtimestamp(f.stat().st_mtime, at.tzinfo) < old:
                found.append(Removal(f, f.stat().st_size, "old preview"))
    scratch = data / "tmp"
    if scratch.is_dir():
        for f in sorted(scratch.iterdir()):
            if datetime.fromtimestamp(f.stat().st_mtime, at.tzinfo) < at - SCRATCH_AGE:
                found.append(Removal(f, _size(f), "left behind by an interrupted render"))
    return found


def delete(removal: Removal, at: datetime) -> None:
    """Delete the file (or folder) and mark its row. A file already gone is fine."""
    path = removal.path
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)
    if removal.row is not None:
        removal.row.deleted_at = at
