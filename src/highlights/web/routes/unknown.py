"""Unknown games: games on stream that no known account explains, with screenshots, and
the tools to find out whose account it was."""

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from highlights.models import Streamer, UnknownGame, UnknownStatus, Vod
from highlights.services.jobs import JobError, enqueue
from highlights.web.deps import SessionDep, get_or_404, streamer_logins
from highlights.web.templating import back, redirect, render

router = APIRouter(prefix="/unknown")

TABS = ["open", "resolved", "ignored", "all"]


@router.get("", response_class=HTMLResponse)
def unknown_page(request: Request, session: SessionDep, status: str = "open", streamer: str = ""):
    query = (
        select(UnknownGame)
        .join(UnknownGame.vod)
        .join(Vod.streamer)
        .options(selectinload(UnknownGame.vod).selectinload(Vod.streamer))
        .order_by(UnknownGame.started_at.desc())
        .limit(100)
    )
    if status in {s.value for s in UnknownStatus}:
        query = query.where(UnknownGame.status == status)
    if streamer:
        query = query.where(Streamer.twitch_login == streamer)
    counts = dict(
        session.execute(select(UnknownGame.status, func.count()).group_by(UnknownGame.status)).all()
    )
    return render(
        request,
        "unknown/list.html",
        title="Unknown games",
        games=list(session.scalars(query)),
        status=status,
        tabs=TABS,
        counts=counts,
        streamer=streamer,
        logins=streamer_logins(session),
    )


@router.post("/{ug_id}/ignore")
def ignore(
    request: Request,
    session: SessionDep,
    ug_id: int,
    note: Annotated[str, Form()] = "",
):
    ug = get_or_404(session, UnknownGame, ug_id)
    ug.status = UnknownStatus.IGNORED
    ug.notes = note.strip() or ug.notes
    session.commit()
    return redirect(request, back(request, "/unknown"), ok=f"Ignoring unknown game {ug_id}")


@router.post("/{ug_id}/reopen")
def reopen(request: Request, session: SessionDep, ug_id: int):
    ug = get_or_404(session, UnknownGame, ug_id)
    ug.status = UnknownStatus.OPEN
    ug.resolved_at = None
    session.commit()
    return redirect(request, back(request, "/unknown"), ok=f"Unknown game {ug_id} is open again")


@router.post("/{ug_id}/guess")
def guess(
    request: Request,
    session: SessionDep,
    ug_id: int,
    name: Annotated[str, Form()],
    tag: Annotated[str, Form()] = "",
):
    ug = get_or_404(session, UnknownGame, ug_id)
    try:
        job = enqueue(
            session,
            "account guess",
            {"login": ug.vod.streamer.twitch_login, "name": name, "tag": tag, "unknown": ug.id},
        )
    except JobError as exc:
        return redirect(request, back(request, "/unknown"), err=str(exc))
    session.commit()
    return redirect(request, f"/jobs/{job.id}", ok=f"Looking for {name}")
