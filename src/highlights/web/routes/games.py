"""Games: every tracked player's game, how far it got in the pipeline, and its details."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from highlights.config import get_settings
from highlights.models import (
    Download,
    DownloadStatus,
    Job,
    JobStatus,
    Match,
    OffsetSource,
    PlayerGame,
    Render,
    RenderStatus,
    RiotAccount,
    Streamer,
)
from highlights.moments import Moment, to_groups
from highlights.services.jobs import enqueue
from highlights.services.picking import pick_state
from highlights.web.deps import SessionDep, get_or_404, streamer_logins
from highlights.web.templating import back, redirect, render

router = APIRouter(prefix="/games")

PAGE = 50
STATES = {
    "all": "All",
    "worth": "Worth a video",
    "picked": "Picked",
    "on_stream": "On stream",
    "checked": "Checked on stream",
    "off_stream": "Off stream",
    "downloaded": "Downloaded",
    "rendered": "Rendered",
    "problems": "Problems",
}


def _filtered(query, state: str, min_score: float):
    match state:
        case "worth":
            return query.where(PlayerGame.skip_reason.is_(None), PlayerGame.score >= min_score)
        case "picked":
            return query.where(PlayerGame.picked_at.is_not(None))
        case "on_stream":
            return query.where(PlayerGame.vod_offset_s.is_not(None))
        case "checked":
            return query.where(PlayerGame.offset_source == OffsetSource.CLOCK)
        case "off_stream":
            return query.where(PlayerGame.placed_at.is_not(None), PlayerGame.vod_id.is_(None))
        case "downloaded":
            return query.where(Download.status == DownloadStatus.DONE)
        case "rendered":
            return query.where(Render.status == RenderStatus.DONE)
        case "problems":
            return query.where(
                or_(
                    PlayerGame.vod_error.is_not(None),
                    Download.status == DownloadStatus.FAILED,
                    Render.status == RenderStatus.FAILED,
                )
            )
    return query


@router.get("", response_class=HTMLResponse)
def games_page(
    request: Request,
    session: SessionDep,
    state: str = "all",
    streamer: str = "",
    vod: str = "",
    q: str = "",
    page: int = 1,
):
    settings = get_settings()
    query = (
        select(PlayerGame)
        .join(PlayerGame.match)
        .join(PlayerGame.account)
        .join(RiotAccount.streamer)
        .outerjoin(PlayerGame.download)
        .outerjoin(PlayerGame.render)
        .options(
            selectinload(PlayerGame.match),
            selectinload(PlayerGame.account).selectinload(RiotAccount.streamer),
            selectinload(PlayerGame.download),
            selectinload(PlayerGame.render),
        )
    )
    query = _filtered(query, state, settings.min_score)
    if streamer:
        query = query.where(Streamer.twitch_login == streamer)
    if vod:
        query = query.where(PlayerGame.vod_id == vod)
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.where(
            or_(
                PlayerGame.champion.ilike(like),
                PlayerGame.match_id.ilike(like),
                RiotAccount.game_name.ilike(like),
            )
        )
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = max(1, page)
    rows = list(
        session.scalars(
            query.order_by(Match.started_at.desc()).limit(PAGE).offset((page - 1) * PAGE)
        )
    )
    games = []
    for pg in rows:
        groups = (
            to_groups([Moment.from_dict(d) for d in pg.moments], position=pg.position)
            if pg.moments
            else []
        )
        games.append((pg, len(groups), sum(g.end - g.start for g in groups)))
    return render(
        request,
        "games/list.html",
        title="Games",
        games=games,
        states=STATES,
        state=state,
        streamer=streamer,
        vod=vod,
        q=q,
        logins=streamer_logins(session),
        min_score=settings.min_score,
        busy=being_made(session),
        page=page,
        pages=max(1, -(-total // PAGE)),
        total=total,
    )


@router.get("/{pg_id}", response_class=HTMLResponse)
def game_page(request: Request, session: SessionDep, pg_id: int):
    pg = get_or_404(session, PlayerGame, pg_id)
    details = pg.match.details or {}
    participants = details.get("info", {}).get("participants", [])
    teams = {}
    for p in participants:
        teams.setdefault(p.get("teamId"), []).append(p)
    # Everyone's kills (RECAP_KILL, for the recap Shorts' fights) aren't the player's moments.
    moments = [Moment.from_dict(d) for d in pg.moments or [] if d["kind"] != "RECAP_KILL"]
    groups = to_groups([Moment.from_dict(d) for d in pg.moments or []], position=pg.position)
    others = list(
        session.scalars(
            select(PlayerGame).where(PlayerGame.match_id == pg.match_id, PlayerGame.id != pg.id)
        )
    )
    return render(
        request,
        "games/detail.html",
        title=f"{pg.champion} {pg.match_id}",
        pg=pg,
        match=pg.match,
        teams=sorted(teams.items()),
        moments=moments,
        groups=groups,
        clip_s=sum(g.end - g.start for g in groups),
        others=others,
        min_score=get_settings().min_score,
        job=being_made(session).get(pg.match_id),
        pick_state=pick_state(pg, datetime.now(UTC)) if pg.picked_at else None,
    )


def in_broadcast(pg: PlayerGame) -> bool:
    return bool(pg.vod_id) and pg.vod_offset_s is not None


def being_made(session) -> dict[str, Job]:
    """Match ids with a download or render job waiting or running, and that job."""
    jobs = session.scalars(
        select(Job)
        .where(
            Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
            Job.command.in_(["download", "render"]),
        )
        .order_by(Job.id)
    )
    found: dict[str, Job] = {}
    for job in jobs:
        args = list(job.args)
        if "--match" in args[:-1]:
            found.setdefault(args[args.index("--match") + 1], job)
    return found


@router.post("/make")
def make_videos(
    request: Request, session: SessionDep, ids: Annotated[list[int] | None, Form()] = None
):
    """Make the videos of the games picked by hand, whatever their score: download each one
    (unless it is already) and render it once the download is over."""
    pgs = list(
        session.scalars(
            select(PlayerGame)
            .join(PlayerGame.match)
            .where(PlayerGame.id.in_(ids or []))
            .order_by(Match.started_at.desc())
        )
    )
    if not pgs:
        return redirect(request, back(request, "/games"), err="No games were picked")
    busy = being_made(session)
    queued: list[PlayerGame] = []
    skipped: list[str] = []
    for pg in pgs:
        if not in_broadcast(pg):
            skipped.append(f"{pg.match_id} isn't in a broadcast")
        elif pg.match_id in busy:
            skipped.append(f"{pg.match_id} is already being made (job {busy[pg.match_id].id})")
        else:
            d = pg.download
            after = None
            if d is None or d.status != DownloadStatus.DONE:
                after = enqueue(session, "download", {"match": pg.match_id})
            enqueue(session, "render", {"match": pg.match_id}, after=after)
            queued.append(pg)
    session.commit()
    ok = None
    if queued:
        n = len(queued)
        ok = (
            f"Making {n} video{'s' if n > 1 else ''}: download (if needed), then render. "
            f"Finished videos wait in Videos for review."
        )
    err = "; ".join(skipped) or None
    if len(pgs) == 1:
        return redirect(request, f"/games/{pgs[0].id}", ok=ok, err=err)
    return redirect(request, "/jobs?show=active", ok=ok, err=err)


@router.post("/{pg_id}/download")
def download(request: Request, session: SessionDep, pg_id: int):
    pg = get_or_404(session, PlayerGame, pg_id)
    job = enqueue(session, "download", {"match": pg.match_id})
    session.commit()
    return redirect(request, f"/jobs/{job.id}", ok=f"Queued the download of {pg.match_id}")


@router.post("/{pg_id}/render")
def render_video(request: Request, session: SessionDep, pg_id: int):
    pg = get_or_404(session, PlayerGame, pg_id)
    job = enqueue(session, "render", {"match": pg.match_id})
    session.commit()
    return redirect(request, f"/jobs/{job.id}", ok=f"Queued the render of {pg.match_id}")
