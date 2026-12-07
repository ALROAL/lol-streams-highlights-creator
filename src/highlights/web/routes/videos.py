"""Videos: watch the rendered videos, fix their title and description, approve them for
upload (phase 5), remake thumbnails, render again."""

import contextlib
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from highlights.config import get_settings
from highlights.models import (
    Match,
    PlayerGame,
    Render,
    RenderStatus,
    ReviewStatus,
    RiotAccount,
    Streamer,
)
from highlights.services.jobs import enqueue
from highlights.services.render import describe, write_thumbnail
from highlights.web.deps import SessionDep, get_or_404, streamer_logins
from highlights.web.templating import back, ddragon, redirect, render

router = APIRouter(prefix="/videos")

PAGE = 24
TITLE_MAX, DESCRIPTION_MAX = 100, 5000
TABS = ["pending", "approved", "rejected", "all"]


@router.get("", response_class=HTMLResponse)
def videos_page(
    request: Request,
    session: SessionDep,
    review: str = "pending",
    streamer: str = "",
    status: str = "",
    page: int = 1,
):
    query = (
        select(Render)
        .join(Render.player_game)
        .join(PlayerGame.match)
        .join(PlayerGame.account)
        .join(RiotAccount.streamer)
        .options(
            selectinload(Render.player_game).selectinload(PlayerGame.match),
            selectinload(Render.player_game)
            .selectinload(PlayerGame.account)
            .selectinload(RiotAccount.streamer),
        )
    )
    if status in {s.value for s in RenderStatus}:
        query = query.where(Render.status == status)
    elif review != "all":
        query = query.where(Render.status == RenderStatus.DONE)
    if review in {s.value for s in ReviewStatus}:
        query = query.where(Render.review_status == review)
    if streamer:
        query = query.where(Streamer.twitch_login == streamer)
    counts = dict(
        session.execute(
            select(Render.review_status, func.count())
            .where(Render.status == RenderStatus.DONE)
            .group_by(Render.review_status)
        ).all()
    )
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = max(1, page)
    renders = list(
        session.scalars(
            query.order_by(Match.started_at.desc()).limit(PAGE).offset((page - 1) * PAGE)
        )
    )
    return render(
        request,
        "videos/list.html",
        title="Videos",
        renders=renders,
        review=review,
        tabs=TABS,
        counts=counts,
        streamer=streamer,
        logins=streamer_logins(session),
        page=page,
        pages=max(1, -(-total // PAGE)),
        total=total,
    )


@router.get("/{render_id}", response_class=HTMLResponse)
def video_page(request: Request, session: SessionDep, render_id: int):
    r = get_or_404(session, Render, render_id)
    pg = r.player_game
    return render(
        request,
        "videos/detail.html",
        title=r.title or pg.match_id,
        r=r,
        pg=pg,
        title_max=TITLE_MAX,
        description_max=DESCRIPTION_MAX,
        exists=(get_settings().data_dir / r.path).exists(),
    )


def _check_text(title: str, description: str) -> str | None:
    if not title.strip():
        return "The title can't be empty"
    if len(title) > TITLE_MAX:
        return f"The title is {len(title)} characters; YouTube allows {TITLE_MAX}"
    if len(description) > DESCRIPTION_MAX:
        return f"The description is {len(description)} characters; YouTube allows 5000"
    if any(c in title + description for c in "<>"):
        return "YouTube doesn't allow < or > in titles and descriptions"
    return None


@router.post("/{render_id}/text")
def save_text(
    request: Request,
    session: SessionDep,
    render_id: int,
    title: Annotated[str, Form()],
    description: Annotated[str, Form()] = "",
):
    r = get_or_404(session, Render, render_id)
    description = description.replace("\r\n", "\n")
    problem = _check_text(title, description)
    if problem:
        return redirect(request, f"/videos/{render_id}", err=problem)
    if (title, description) != (r.title, r.description):
        r.title, r.description = title.strip(), description
        r.edited_at = datetime.now(UTC)
        session.commit()
    return redirect(request, f"/videos/{render_id}", ok="Saved")


@router.post("/{render_id}/text/reset")
def reset_text(request: Request, session: SessionDep, render_id: int):
    r = get_or_404(session, Render, render_id)
    r.title, r.description = describe(r.player_game, ddragon())
    r.edited_at = None
    session.commit()
    return redirect(request, f"/videos/{render_id}", ok="Title and description made again")


@router.post("/{render_id}/review")
def set_review(
    request: Request,
    session: SessionDep,
    render_id: int,
    status: Annotated[ReviewStatus, Form()],
):
    r = get_or_404(session, Render, render_id)
    r.review_status = status
    r.reviewed_at = datetime.now(UTC) if status != ReviewStatus.PENDING else None
    session.commit()
    if status == ReviewStatus.PENDING:
        return redirect(request, back(request, f"/videos/{render_id}"), ok="Back to pending")
    # After a decision, go on to the next video waiting for one.
    nxt = session.scalar(
        select(Render.id)
        .where(
            Render.status == RenderStatus.DONE,
            Render.review_status == ReviewStatus.PENDING,
            Render.id != render_id,
        )
        .order_by(Render.finished_at.desc())
        .limit(1)
    )
    url = f"/videos/{nxt}" if nxt else "/videos"
    return redirect(request, url, ok=f"{status.value.capitalize()}: {r.title}")


@router.post("/{render_id}/thumbnail")
def remake_thumbnail(request: Request, session: SessionDep, render_id: int):
    r = get_or_404(session, Render, render_id)
    try:
        r.thumbnail_path = write_thumbnail(r.player_game, get_settings(), ddragon()).as_posix()
    except Exception as exc:  # network, missing font: show it rather than a 500
        return redirect(request, f"/videos/{render_id}", err=f"Thumbnail failed: {exc}")
    session.commit()
    return redirect(request, f"/videos/{render_id}", ok="Thumbnail made again")


@router.post("/{render_id}/rerender")
def rerender(request: Request, session: SessionDep, render_id: int):
    r = get_or_404(session, Render, render_id)
    job = enqueue(session, "render", {"match": r.player_game.match_id})
    session.commit()
    return redirect(request, f"/jobs/{job.id}", ok="Queued a new render")


@router.post("/{render_id}/delete")
def delete_video(request: Request, session: SessionDep, render_id: int):
    """Delete the video and thumbnail files and the render, so the game can be rendered
    again from scratch."""
    r = get_or_404(session, Render, render_id)
    data_dir = get_settings().data_dir
    for path in (r.path, r.thumbnail_path):
        if path:
            with contextlib.suppress(FileNotFoundError):
                (data_dir / path).unlink()
    match_id = r.player_game.match_id
    session.delete(r)
    session.commit()
    return redirect(request, "/videos", ok=f"Deleted the video of {match_id}")
