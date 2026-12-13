"""Shorts: the plays picked for the Shorts times, the Shorts made of them and what became
of them. Approve or reject one (they're approved on their own unless review_videos is on),
or make one again."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from highlights.config import get_settings
from highlights.models import (
    PlayerGame,
    ReviewStatus,
    RiotAccount,
    Short,
    ShortStatus,
    UploadStatus,
    YouTubeVideo,
)
from highlights.services import youtube as yt
from highlights.services.jobs import enqueue
from highlights.services.shorts import play_name, short_state
from highlights.web.deps import SessionDep, get_or_404
from highlights.web.templating import back, redirect, render

router = APIRouter(prefix="/shorts")

PAGE = 24
TABS = {
    "upcoming": "Upcoming",
    "pending": "Waiting for review",
    "youtube": "On YouTube",
    "failed": "Failed",
    "all": "All",
}


@router.get("", response_class=HTMLResponse)
def shorts_page(request: Request, session: SessionDep, tab: str = "upcoming", page: int = 1):
    at = yt.now()
    query = select(Short).options(
        selectinload(Short.player_game).selectinload(PlayerGame.match),
        selectinload(Short.player_game)
        .selectinload(PlayerGame.account)
        .selectinload(RiotAccount.streamer),
        selectinload(Short.youtube),
    )
    if tab == "upcoming":
        query = query.where(Short.slot_at >= at).order_by(Short.slot_at)
    elif tab == "pending":
        query = query.where(
            Short.status == ShortStatus.DONE, Short.review_status == ReviewStatus.PENDING
        ).order_by(Short.slot_at.asc().nulls_last())
    elif tab == "youtube":
        query = (
            query.join(YouTubeVideo, YouTubeVideo.short_id == Short.id)
            .where(YouTubeVideo.video_id.is_not(None))
            .order_by(YouTubeVideo.publish_at.desc().nulls_last(), Short.id.desc())
        )
    elif tab == "failed":
        query = query.where(Short.status == ShortStatus.FAILED).order_by(Short.id.desc())
    else:
        tab = "all"
        query = query.order_by(Short.picked_at.desc(), Short.id.desc())
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = max(1, page)
    shorts = list(session.scalars(query.limit(PAGE).offset((page - 1) * PAGE)))
    settings = get_settings()
    return render(
        request,
        "shorts/list.html",
        title="Shorts",
        shorts=shorts,
        state={s.id: short_state(s, at) for s in shorts},
        play_name=play_name,
        tz=yt.Schedule.for_shorts(settings).tz,
        schedule=yt.Schedule.for_shorts(settings).summary(),
        recap_schedule=yt.Schedule.for_recaps(settings).summary(),
        tab=tab,
        tabs=TABS,
        page=page,
        pages=max(1, -(-total // PAGE)),
        total=total,
    )


@router.post("/{short_id}/review")
def set_review(
    request: Request,
    session: SessionDep,
    short_id: int,
    status: Annotated[ReviewStatus, Form()],
):
    s = get_or_404(session, Short, short_id)
    v = s.youtube
    if v is not None and v.status == UploadStatus.UPLOADING and status != s.review_status:
        return redirect(request, "/shorts", err="It's being uploaded: cancel the upload job first")
    s.review_status = status
    s.reviewed_at = datetime.now(UTC) if status != ReviewStatus.PENDING else None
    note = ""
    settings = get_settings()
    if status == ReviewStatus.APPROVED and s.status == ShortStatus.DONE:
        account = yt.current_account(session)
        if settings.youtube_auto_upload and account is not None and not account.auth_error:
            v = yt.queue_short(session, s, settings, account)
            yt.ensure_upload_job(session)
            when = f"public at {v.publish_at:%b %d %H:%M} UTC" if v.publish_at else v.privacy
            note = f" (upload queued, {when})"
    elif (
        status != ReviewStatus.APPROVED
        and v is not None
        and v.status in (UploadStatus.QUEUED, UploadStatus.FAILED)
        and not v.video_id
    ):
        session.delete(v)
        note = " (upload cancelled)"
    session.commit()
    return redirect(request, back(request, "/shorts"), ok=f"{status.value.capitalize()}{note}")


@router.post("/{short_id}/remake")
def remake(request: Request, session: SessionDep, short_id: int):
    s = get_or_404(session, Short, short_id)
    if s.youtube is not None and s.youtube.status == UploadStatus.UPLOADING:
        return redirect(request, "/shorts", err="It's being uploaded: cancel the upload job first")
    job = enqueue(session, "shorts make", {"id": s.id})
    session.commit()
    return redirect(request, f"/jobs/{job.id}", ok="Queued: making the Short again")
