"""YouTube: connecting the channel, uploads and analytics come in phase 5. For now the
page shows what is ready to upload."""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from highlights.models import PlayerGame, Render, RenderStatus, ReviewStatus
from highlights.web.deps import SessionDep
from highlights.web.templating import render

router = APIRouter(prefix="/youtube")


@router.get("", response_class=HTMLResponse)
def youtube_page(request: Request, session: SessionDep):
    approved = list(
        session.scalars(
            select(Render)
            .where(
                Render.status == RenderStatus.DONE,
                Render.review_status == ReviewStatus.APPROVED,
            )
            .options(selectinload(Render.player_game).selectinload(PlayerGame.match))
            .order_by(Render.reviewed_at.desc())
        )
    )
    return render(request, "youtube.html", title="YouTube", approved=approved)
