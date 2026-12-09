"""YouTube: connect the channel, follow the uploads, and see how the videos do.

Connecting: the panel sends the browser to Google, which sends it back to
/youtube/callback with a code; the code becomes a refresh token kept in the database.
The redirect URI must be listed in the Google Cloud OAuth client, exactly as this page
shows it (localhost and 127.0.0.1 are different addresses to Google).
"""

import secrets
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from highlights.config import get_settings
from highlights.models import (
    Job,
    JobStatus,
    PlayerGame,
    Render,
    RiotAccount,
    Short,
    UploadStatus,
    YouTubeVideo,
)
from highlights.services import youtube as yt
from highlights.services.jobs import enqueue
from highlights.web.charts import daily_columns
from highlights.web.deps import SessionDep, get_or_404
from highlights.web.templating import POSITION_NAMES, back, champion_name, ddragon, redirect, render
from highlights.youtube import YouTubeAuthError, YouTubeClient, YouTubeError, new_pkce, revoke

router = APIRouter(prefix="/youtube")

COOKIE = "yt_signin"
CHART_DAYS = 28
SORTS = {
    "published": "Newest",
    "views": "Views",
    "ctr": "Click rate",
    "retention": "Avg % viewed",
    "watch": "Watch time",
}
LENGTHS = [(8 * 60, "Under 8 min"), (12 * 60, "8 to 12 min"), (16 * 60, "12 to 16 min")]


def callback_url(request: Request) -> str:
    return str(request.url_for("youtube_callback"))


# -- data for the page -----------------------------------------------------------------


def length_bucket(seconds: float | None) -> str:
    for limit, name in LENGTHS:
        if (seconds or 0) < limit:
            return name
    return "16 min and more"


def first_week(v: YouTubeVideo, today: date) -> int | None:
    """Views in the first 7 days, for videos old enough (and with YouTube Analytics two
    or three days behind): the fair way to compare new and old videos."""
    if v.published_at is None:
        return None
    start = v.published_at.astimezone(yt.PACIFIC).date()
    if (today - start).days < 10:
        return None
    return sum(d.views or 0 for d in v.days if start <= d.day < start + timedelta(days=7))


@dataclass
class Group:
    name: str
    videos: int = 0
    views: int = 0
    weeks: list[int] = field(default_factory=list)
    minutes: float = 0.0
    pct_sum: float = 0.0
    pct_views: int = 0
    impressions: int = 0
    clicks: float = 0.0
    subs: int = 0

    def add(self, v: YouTubeVideo, today: date) -> None:
        self.videos += 1
        self.views += v.views or 0
        week = first_week(v, today)
        if week is not None:
            self.weeks.append(week)
        self.minutes += v.minutes_watched or 0.0
        analytics_views = sum(d.views or 0 for d in v.days)
        if v.avg_view_pct is not None and analytics_views:
            self.pct_sum += v.avg_view_pct * analytics_views
            self.pct_views += analytics_views
        if v.impressions and v.ctr is not None:
            self.impressions += v.impressions
            self.clicks += v.ctr * v.impressions
        self.subs += v.subscribers_gained or 0

    @property
    def per_video(self) -> float:
        return self.views / self.videos if self.videos else 0.0

    @property
    def week(self) -> float | None:
        return sum(self.weeks) / len(self.weeks) if self.weeks else None

    @property
    def avg_pct(self) -> float | None:
        return self.pct_sum / self.pct_views if self.pct_views else None

    @property
    def ctr(self) -> float | None:
        return self.clicks / self.impressions if self.impressions else None


def compare(videos: list[YouTubeVideo], key, today: date) -> list[Group]:
    groups: dict[str, Group] = {}
    for v in videos:
        name = key(v)
        groups.setdefault(name, Group(name)).add(v, today)
    return sorted(groups.values(), key=lambda g: (-(g.week or 0), -g.per_video, g.name))


def _game(v: YouTubeVideo) -> PlayerGame | None:
    source = v.render or v.short
    return source.player_game if source else None


def _length(v: YouTubeVideo) -> float | None:
    source = v.render or v.short
    return source.duration_s if source else None


COMPARISONS = [
    ("Kind", lambda v: "Short" if v.short_id else "Video"),
    ("Streamer", lambda v: _game(v).account.streamer.display_name if _game(v) else "?"),
    ("Champion", lambda v: champion_name(_game(v).champion) if _game(v) else "?"),
    ("Role", lambda v: POSITION_NAMES.get(_game(v).position, "?") if _game(v) else "?"),
    ("Length", lambda v: length_bucket(_length(v))),
]


def daily_views(videos: list[YouTubeVideo]) -> tuple[list[tuple[date, int]], date | None]:
    """Views per day over the last weeks, up to the newest day YouTube Analytics has."""
    per_day: dict[date, int] = {}
    for v in videos:
        for d in v.days:
            if d.views is not None:
                per_day[d.day] = per_day.get(d.day, 0) + d.views
    if not per_day:
        return [], None
    last = max(per_day)
    first = max(min(per_day), last - timedelta(days=CHART_DAYS - 1))
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    return [(d, per_day.get(d, 0)) for d in days], last


def sort_key(sort: str):
    if sort == "views":
        return lambda v: -(v.views or 0)
    if sort == "ctr":
        return lambda v: -(v.ctr or -1)
    if sort == "retention":
        return lambda v: -(v.avg_view_pct or -1)
    if sort == "watch":
        return lambda v: -(v.minutes_watched or 0)
    return lambda v: -(v.published_at or v.uploaded_at or v.queued_at).timestamp()


@router.get("", response_class=HTMLResponse)
def youtube_page(request: Request, session: SessionDep, sort: str = "published"):
    settings = get_settings()
    account = yt.current_account(session)
    videos = list(
        session.scalars(
            select(YouTubeVideo)
            .options(
                selectinload(YouTubeVideo.render)
                .selectinload(Render.player_game)
                .selectinload(PlayerGame.match),
                selectinload(YouTubeVideo.render)
                .selectinload(Render.player_game)
                .selectinload(PlayerGame.account)
                .selectinload(RiotAccount.streamer),
                selectinload(YouTubeVideo.short)
                .selectinload(Short.player_game)
                .selectinload(PlayerGame.account)
                .selectinload(RiotAccount.streamer),
                selectinload(YouTubeVideo.days),
            )
            .order_by(YouTubeVideo.queued_at.desc())
        )
    )
    queue = sorted(
        (v for v in videos if v.status != UploadStatus.UPLOADED),
        key=lambda v: (v.status != UploadStatus.UPLOADING, v.publish_at or v.queued_at),
    )
    uploaded = [v for v in videos if v.status == UploadStatus.UPLOADED]
    scheduled = sorted((v for v in uploaded if v.scheduled), key=lambda v: v.publish_at)
    sort = sort if sort in SORTS else "published"
    listed = sorted(uploaded, key=sort_key(sort))
    today = datetime.now(yt.PACIFIC).date()
    live = [v for v in uploaded if v.yt_status != "missing"]
    days, last_day = daily_views(live)
    jobs = {
        cmd: session.scalar(
            select(Job)
            .where(Job.command == cmd, Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]))
            .order_by(Job.id.desc())
            .limit(1)
        )
        for cmd in ("youtube upload", "youtube stats")
    }
    times = yt.Schedule.from_settings(settings).summary()
    analytics_views = sum(d.views or 0 for v in live for d in v.days)
    totals = Group("All")
    for v in live:
        totals.add(v, today)
    return render(
        request,
        "youtube.html",
        title="YouTube",
        settings=settings,
        configured=yt.oauth_app(settings) is not None,
        account=account,
        redirect_uri=callback_url(request),
        queue=queue,
        ready=yt.approved_not_uploaded(session),
        scheduled=scheduled,
        videos=listed,
        sort=sort,
        sorts=SORTS,
        chart=daily_columns(days),
        chart_days=days,
        last_day=last_day,
        comparisons=[(name, compare(live, key, today)) for name, key in COMPARISONS],
        totals=totals,
        analytics_views=analytics_views,
        first_week=lambda v: first_week(v, today),
        upload_job=jobs["youtube upload"],
        stats_job=jobs["youtube stats"],
        times=times,
    )


# -- connecting ------------------------------------------------------------------------


@router.post("/connect")
def connect(request: Request) -> Response:
    app = yt.oauth_app(get_settings())
    if app is None:
        return redirect(request, "/youtube", err="Set the client id and secret first")
    state, verifier = new_pkce()
    response = RedirectResponse(
        app.authorize_url(callback_url(request), state, verifier), status_code=303
    )
    response.set_cookie(
        COOKIE, f"{state}.{verifier}", max_age=900, httponly=True, samesite="lax", path="/youtube"
    )
    return response


@router.get("/callback", name="youtube_callback")
def callback(
    request: Request,
    session: SessionDep,
    code: str = "",
    state: str = "",
    error: str = "",
) -> Response:
    saved_state, _, verifier = request.cookies.get(COOKIE, "").partition(".")

    def done(**message: str) -> Response:
        response = redirect(request, "/youtube", **message)
        response.delete_cookie(COOKIE, path="/youtube")
        return response

    if error:
        why = "you didn't give access" if error == "access_denied" else error
        return done(err=f"Not connected: {why}")
    if not code or not saved_state or not secrets.compare_digest(state, saved_state):
        return done(err="The sign-in expired or didn't start here: connect again")
    app = yt.oauth_app(get_settings())
    if app is None:
        return done(err="Set the client id and secret first")
    try:
        with httpx.Client(timeout=30) as http:
            tokens = app.exchange(http, code, callback_url(request), verifier)
            missing = yt.missing_scopes(tokens)
            if missing or not tokens.refresh_token:
                revoke(http, tokens.access_token)
                what = ", ".join(missing) if missing else "no refresh token"
                return done(
                    err=f"Google gave only part of the access ({what}): connect again "
                    "and tick every box"
                )
            with YouTubeClient(app, tokens.refresh_token) as client:
                channel = client.my_channel()
            if channel is None:
                revoke(http, tokens.refresh_token)
                return done(
                    err="That Google account has no YouTube channel: when Google asks, pick "
                    "the account or brand account that owns the channel"
                )
            old = yt.current_account(session)
            if old is not None and old.channel_id != channel.id:
                revoke(http, old.refresh_token)
    except YouTubeError as exc:
        return done(err=str(exc))
    yt.save_account(session, tokens, channel)
    session.commit()
    return done(ok=f"Connected {channel.title}")


@router.post("/disconnect")
def disconnect(request: Request, session: SessionDep) -> Response:
    account = yt.current_account(session)
    if account is None:
        return redirect(request, "/youtube", ok="Not connected")
    with httpx.Client(timeout=15) as http:
        revoke(http, account.refresh_token)
    title = account.title
    session.delete(account)
    session.commit()
    return redirect(
        request, "/youtube", ok=f"Disconnected {title}: its videos and statistics stay here"
    )


# -- uploads ---------------------------------------------------------------------------


@router.post("/upload/{render_id}")
def upload(request: Request, session: SessionDep, render_id: int) -> Response:
    r = get_or_404(session, Render, render_id)
    try:
        v, message = yt.queue_with_job(session, r, get_settings())
    except (yt.UploadProblem, ValueError) as exc:
        return redirect(request, back(request, "/youtube"), err=str(exc))
    if v is None:
        return redirect(request, back(request, "/youtube"), err=message)
    session.commit()
    return redirect(request, back(request, "/youtube"), ok=message[0].upper() + message[1:])


@router.post("/upload-all")
def upload_all(request: Request, session: SessionDep) -> Response:
    settings = get_settings()
    account = yt.current_account(session)
    if account is None or account.auth_error:
        return redirect(request, "/youtube", err="Connect the channel first")
    try:
        queued = yt.queue_approved(session, settings, account)
    except ValueError as exc:
        return redirect(request, "/youtube", err=str(exc))
    yt.ensure_upload_job(session)
    session.commit()
    return redirect(request, "/youtube", ok=f"Queued {len(queued)} video(s)")


def _upload_404(session: Session, video_id: int) -> YouTubeVideo:
    return get_or_404(session, YouTubeVideo, video_id)


@router.post("/uploads/{video_id}/retry")
def retry(request: Request, session: SessionDep, video_id: int) -> Response:
    v = _upload_404(session, video_id)
    if v.status == UploadStatus.FAILED:
        v.status = UploadStatus.QUEUED
        v.error = None
    yt.ensure_upload_job(session, v.render.player_game.match_id if v.render else None)
    session.commit()
    return redirect(request, back(request, "/youtube"), ok="Queued again")


@router.post("/uploads/{video_id}/cancel")
def cancel(request: Request, session: SessionDep, video_id: int) -> Response:
    v = _upload_404(session, video_id)
    if v.status == UploadStatus.UPLOADING:
        return redirect(
            request, back(request, "/youtube"), err="It's being sent: cancel its job first"
        )
    if v.video_id:
        return redirect(request, back(request, "/youtube"), err="It's on YouTube already")
    session.delete(v)
    session.commit()
    return redirect(request, back(request, "/youtube"), ok="Upload cancelled")


def _with_client(request: Request, session: Session, action) -> Response:
    """Run something against YouTube now, from the panel."""
    settings = get_settings()
    try:
        account, client = yt.open_client(session, settings)
    except yt.NotConnected as exc:
        return redirect(request, back(request, "/youtube"), err=str(exc))
    try:
        with client:
            message = action(account, client, settings)
    except YouTubeAuthError as exc:
        session.rollback()
        yt.lost_access(session, account, exc)
        return redirect(request, back(request, "/youtube"), err=str(exc))
    except (YouTubeError, yt.UploadProblem) as exc:
        session.rollback()
        return redirect(request, back(request, "/youtube"), err=yt.explain(exc))
    session.commit()
    return redirect(request, back(request, "/youtube"), ok=message)


@router.post("/uploads/{video_id}/thumbnail")
def thumbnail(request: Request, session: SessionDep, video_id: int) -> Response:
    v = _upload_404(session, video_id)

    def send(account, client, settings) -> str:
        if yt.send_thumbnail(client, v, settings):
            return "Thumbnail set on YouTube"
        raise yt.UploadProblem(v.thumbnail_error or "Thumbnail not set")

    return _with_client(request, session, send)


@router.post("/uploads/{video_id}/text")
def update_text(request: Request, session: SessionDep, video_id: int) -> Response:
    v = _upload_404(session, video_id)

    def send(account, client, settings) -> str:
        yt.update_text(client, v, ddragon())
        return "Title, description and tags updated on YouTube"

    return _with_client(request, session, send)


@router.post("/stats")
def stats(request: Request, session: SessionDep) -> Response:
    job = enqueue(session, "youtube stats")
    session.commit()
    return redirect(request, back(request, "/youtube"), ok=f"Reading the statistics (job {job.id})")
