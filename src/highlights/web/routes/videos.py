"""Videos: watch the rendered videos, fix their title and description, approve them for
upload (approving queues the upload, see the YouTube settings), remake thumbnails,
render again. An uploaded video's page shows how it does on YouTube."""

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
    UploadStatus,
)
from highlights.services import youtube as yt
from highlights.services.jobs import enqueue
from highlights.services.render import describe, write_thumbnail
from highlights.web.charts import retention_line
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
            selectinload(Render.youtube),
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
    settings = get_settings()
    v = r.youtube
    chapters = [
        (c["at"] if i else 0.0, c["label"])
        for i, c in enumerate(r.clips or [])
        if "label" in c and ("at" in c or i == 0)
    ]
    account = yt.current_account(session)
    return render(
        request,
        "videos/detail.html",
        title=r.title or pg.match_id,
        r=r,
        pg=pg,
        v=v,
        retention=(
            retention_line(v.retention, r.duration_s or 0, chapters) if v and v.retention else None
        ),
        text_differs=bool(
            v and v.video_id and (v.title, v.description) != (r.title, r.description)
        ),
        can_upload=bool(account and not account.auth_error and yt.oauth_app(settings)),
        title_max=TITLE_MAX,
        description_max=DESCRIPTION_MAX,
        exists=(settings.data_dir / r.path).exists(),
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
    if r.youtube and r.youtube.status == UploadStatus.UPLOADING and status != r.review_status:
        return redirect(
            request, f"/videos/{render_id}", err="It's being uploaded: cancel the upload job first"
        )
    r.review_status = status
    r.reviewed_at = datetime.now(UTC) if status != ReviewStatus.PENDING else None
    note = ""
    settings = get_settings()
    if status == ReviewStatus.APPROVED and settings.youtube_auto_upload:
        try:
            v, message = yt.queue_with_job(session, r, settings)
        except (yt.UploadProblem, ValueError) as exc:
            v, message = None, f"upload not queued: {exc}"
        if v is not None or "not queued" in message:
            note = f" ({message})"
    elif status != ReviewStatus.APPROVED and yt.unqueue(session, r):
        note = " (upload cancelled)"
    session.commit()
    if status == ReviewStatus.PENDING:
        return redirect(request, back(request, f"/videos/{render_id}"), ok=f"Back to pending{note}")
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
    return redirect(request, url, ok=f"{status.value.capitalize()}: {r.title}{note}")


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
    if r.youtube and r.youtube.status == UploadStatus.UPLOADING:
        return redirect(
            request, f"/videos/{render_id}", err="It's being uploaded: cancel the upload job first"
        )
    job = enqueue(session, "render", {"match": r.player_game.match_id})
    session.commit()
    return redirect(request, f"/jobs/{job.id}", ok="Queued a new render")


@router.post("/{render_id}/delete")
def delete_video(request: Request, session: SessionDep, render_id: int):
    """Delete the video and thumbnail files and the render, so the game can be rendered
    again from scratch."""
    r = get_or_404(session, Render, render_id)
    if r.youtube and r.youtube.status == UploadStatus.UPLOADING:
        return redirect(
            request, f"/videos/{render_id}", err="It's being uploaded: cancel the upload job first"
        )
    yt.unqueue(session, r)  # an upload not sent yet goes; one on YouTube stays listed
    data_dir = get_settings().data_dir
    for path in (r.path, r.thumbnail_path):
        if path:
            with contextlib.suppress(FileNotFoundError):
                (data_dir / path).unlink()
    match_id = r.player_game.match_id
    session.delete(r)
    session.commit()
    return redirect(request, "/videos", ok=f"Deleted the video of {match_id}")
