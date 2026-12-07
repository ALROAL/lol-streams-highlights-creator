"""Games: every tracked player's game, how far it got in the pipeline, and its details."""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from highlights.config import get_settings
from highlights.models import (
    Download,
    DownloadStatus,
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
from highlights.web.deps import SessionDep, get_or_404, streamer_logins
from highlights.web.templating import redirect, render

router = APIRouter(prefix="/games")

PAGE = 50
STATES = {
    "all": "All",
    "worth": "Worth a video",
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
        groups = to_groups([Moment.from_dict(d) for d in pg.moments]) if pg.moments else []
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
    moments = [Moment.from_dict(d) for d in pg.moments or []]
    groups = to_groups(moments)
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
    )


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
