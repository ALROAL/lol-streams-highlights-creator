"""Dashboard: what the pipeline holds, what's running, what needs a look."""

import shutil
import time
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from highlights.config import get_settings
from highlights.models import (
    AccountStatus,
    AppSetting,
    Download,
    DownloadStatus,
    Job,
    JobStatus,
    OffsetSource,
    PlayerGame,
    Render,
    RenderStatus,
    ReviewStatus,
    RiotAccount,
    Streamer,
    UnknownGame,
    UnknownStatus,
    UploadStatus,
    YouTubeVideo,
)
from highlights.riot import AuthError, RiotClient
from highlights.riot.client import RiotAPIError
from highlights.services import youtube as yt
from highlights.services.jobs import COMMANDS
from highlights.twitch import TwitchAuthError, TwitchClient, TwitchError
from highlights.web.deps import SessionDep, streamer_logins
from highlights.web.templating import render
from highlights.worker import HEARTBEAT_KEY

router = APIRouter()

WORKER_TIMEOUT = timedelta(seconds=20)
CHECK_CACHE_S = 120
_checks: dict[str, tuple[float, str, str]] = {}  # key -> (when, css class, text)


def _count(session: Session, query) -> int:
    return session.scalar(select(func.count()).select_from(query.subquery())) or 0


def worker_state(session: Session) -> dict:
    hb = session.get(AppSetting, HEARTBEAT_KEY)
    if hb is None:
        return {"online": False, "seen": None, "running": []}
    seen = datetime.fromisoformat(hb.value["at"])
    return {
        "online": datetime.now(UTC) - seen < WORKER_TIMEOUT,
        "seen": seen,
        "running": hb.value.get("running", []),
    }


def next_scheduled(session: Session) -> datetime | None:
    s = get_settings()
    if s.schedule_hours <= 0:
        return None
    last = session.scalar(select(func.max(Job.created_at)).where(Job.source == "schedule"))
    if last is None:
        return datetime.now(UTC)
    return last + timedelta(hours=s.schedule_hours)


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, session: SessionDep):
    s = get_settings()
    pg = select(PlayerGame)
    worth = pg.where(PlayerGame.skip_reason.is_(None), PlayerGame.score >= s.min_score)
    downloads = select(Download).where(Download.status == DownloadStatus.DONE)
    renders = select(Render).where(Render.status == RenderStatus.DONE)
    funnel = [
        ("Games", _count(session, pg), "/games"),
        ("Worth a video", _count(session, worth), "/games?state=worth"),
        (
            "On stream",
            _count(session, pg.where(PlayerGame.vod_offset_s.is_not(None))),
            "/games?state=on_stream",
        ),
        (
            "Checked on stream",
            _count(session, pg.where(PlayerGame.offset_source == OffsetSource.CLOCK)),
            "/games?state=checked",
        ),
        ("Downloaded", _count(session, downloads), "/games?state=downloaded"),
        ("Rendered", _count(session, renders), "/videos?review=all"),
        (
            "Approved",
            _count(session, renders.where(Render.review_status == ReviewStatus.APPROVED)),
            "/videos?review=approved",
        ),
    ]
    to_review = list(
        session.scalars(
            renders.where(Render.review_status == ReviewStatus.PENDING)
            .options(selectinload(Render.player_game).selectinload(PlayerGame.match))
            .order_by(Render.finished_at.desc())
            .limit(4)
        )
    )
    accounts = dict(
        session.execute(select(RiotAccount.status, func.count()).group_by(RiotAccount.status)).all()
    )
    disk = None
    if s.data_dir.exists():
        usage = shutil.disk_usage(s.data_dir)
        disk = {
            "free": usage.free,
            "total": usage.total,
            "raw": session.scalar(select(func.sum(Download.size_bytes))) or 0,
            "videos": session.scalar(select(func.sum(Render.size_bytes))) or 0,
            "low": usage.free < s.min_free_disk_gb * 1e9 * 2,
        }
    jobs = list(session.scalars(select(Job).order_by(Job.id.desc()).limit(8)))
    return render(
        request,
        "dashboard.html",
        title="Dashboard",
        funnel=funnel,
        to_review=to_review,
        pending_reviews=_count(
            session, renders.where(Render.review_status == ReviewStatus.PENDING)
        ),
        streamers=_count(session, select(Streamer).where(Streamer.active)),
        accounts=accounts,
        AccountStatus=AccountStatus,
        unknown_open=_count(
            session, select(UnknownGame).where(UnknownGame.status == UnknownStatus.OPEN)
        ),
        failed_downloads=_count(
            session, select(Download).where(Download.status == DownloadStatus.FAILED)
        ),
        failed_renders=_count(session, select(Render).where(Render.status == RenderStatus.FAILED)),
        disk=disk,
        jobs=jobs,
        any_active=any(j.status in (JobStatus.QUEUED, JobStatus.RUNNING) for j in jobs),
        worker=worker_state(session),
        next_run=next_scheduled(session),
        settings=s,
        commands=COMMANDS,
        logins=streamer_logins(session),
        yt_account=yt.current_account(session),
        on_youtube=_count(
            session, select(YouTubeVideo).where(YouTubeVideo.status == UploadStatus.UPLOADED)
        ),
        uploads_queued=_count(
            session,
            select(YouTubeVideo).where(
                YouTubeVideo.status.in_([UploadStatus.QUEUED, UploadStatus.UPLOADING])
            ),
        ),
        uploads_failed=_count(
            session, select(YouTubeVideo).where(YouTubeVideo.status == UploadStatus.FAILED)
        ),
    )


@router.get("/status/worker", response_class=HTMLResponse)
def worker_status(request: Request, session: SessionDep):
    state = worker_state(session)
    active = dict(
        session.execute(
            select(Job.status, func.count())
            .where(Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]))
            .group_by(Job.status)
        ).all()
    )
    return render(request, "partials/worker_status.html", worker=state, active=active)


@router.get("/status/jobs-count", response_class=HTMLResponse)
def jobs_count(session: SessionDep):
    n = session.scalar(
        select(func.count()).where(Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]))
    )
    return HTMLResponse(f'<span class="count">{n}</span>' if n else "")


def _cached(key: str, check) -> tuple[str, str]:
    hit = _checks.get(key)
    if hit and time.monotonic() - hit[0] < CHECK_CACHE_S:
        return hit[1], hit[2]
    css, text = check()
    _checks[key] = (time.monotonic(), css, text)
    return css, text


def check_riot() -> tuple[str, str]:
    key = get_settings().riot_api_key.get_secret_value()
    if not key:
        return "red", "No key set"

    def run() -> tuple[str, str]:
        try:
            with RiotClient(key, max_retries=1) as client:
                client.check_key()
        except AuthError:
            return "red", "Rejected: expired? Paste a new one in Settings"
        except (RiotAPIError, OSError) as exc:
            return "amber", f"Couldn't check: {str(exc)[:80]}"
        return "green", "Valid"

    return _cached("riot:" + key[-8:], run)


def check_twitch() -> tuple[str, str]:
    s = get_settings()
    secret = s.twitch_client_secret.get_secret_value()

    def run() -> tuple[str, str]:
        try:
            with TwitchClient(s.twitch_client_id, secret) as client:
                client.check()
        except TwitchAuthError as exc:
            return "red", str(exc)[:90]
        except (TwitchError, OSError) as exc:
            return "amber", f"Couldn't check: {str(exc)[:80]}"
        return "green", "Valid"

    return _cached(f"twitch:{s.twitch_client_id}:{secret[-6:]}", run)


@router.get("/status/checks", response_class=HTMLResponse)
def checks(request: Request, session: SessionDep, fresh: bool = False):
    if fresh:
        _checks.clear()
    saved = session.get(AppSetting, "riot_api_key")
    return render(
        request,
        "partials/checks.html",
        riot=check_riot(),
        twitch=check_twitch(),
        riot_saved_at=saved.updated_at if saved else None,
    )
