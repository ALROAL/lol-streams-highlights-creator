"""Broadcasts: the streamers' Twitch and Kick recordings, with where each game sits in them."""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from highlights.models import OffsetSource, PlayerGame, Streamer, UnknownGame, Vod
from highlights.web.deps import SessionDep, streamer_logins
from highlights.web.templating import hms, render

router = APIRouter(prefix="/broadcasts")

PAGE = 30


def _span(start: float, length: float, total: float, cls: str, title: str, href: str = "") -> dict:
    left = max(0.0, min(100.0, 100 * start / total))
    width = max(0.0, min(100.0 - left, 100 * length / total))
    return {
        "left": round(left, 3),
        "width": round(width, 3),
        "cls": cls,
        "title": title,
        "href": href,
    }


def timeline(vod: Vod, unknown: list[UnknownGame]) -> list[dict]:
    total = max(vod.duration_s, 1)
    spans = []
    if vod.scanned_until_s:
        spans.append(
            _span(
                0,
                vod.scanned_until_s,
                total,
                "scanned",
                f"Scanned for unknown games up to {hms(vod.scanned_until_s)}",
            )
        )
    for pg in vod.games:
        if pg.vod_offset_s is None:
            continue
        if pg.download and pg.download.status == "done":
            cls = "g-file"
        elif pg.offset_source == OffsetSource.CLOCK:
            cls = "g-checked"
        else:
            cls = "g-estimated"
        title = (
            f"{pg.champion} {pg.kills}/{pg.deaths}/{pg.assists} at {hms(pg.vod_offset_s)} "
            f"({pg.match_id})"
        )
        spans.append(
            _span(pg.vod_offset_s, pg.match.duration_s, total, cls, title, f"/games/{pg.id}")
        )
    for ug in unknown:
        spans.append(
            _span(
                ug.zero_s,
                max(ug.last_seen_s - ug.zero_s, 60),
                total,
                "g-unknown",
                f"Unknown game at {hms(ug.zero_s)} ({ug.status})",
                "/unknown",
            )
        )
    return spans


@router.get("", response_class=HTMLResponse)
def broadcasts(request: Request, session: SessionDep, streamer: str = "", page: int = 1):
    query = select(Vod).join(Vod.streamer)
    if streamer:
        query = query.where(Streamer.twitch_login == streamer)
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = max(1, page)
    vods = list(
        session.scalars(
            query.options(
                selectinload(Vod.streamer),
                selectinload(Vod.games).selectinload(PlayerGame.match),
                selectinload(Vod.games).selectinload(PlayerGame.download),
            )
            .order_by(Vod.started_at.desc())
            .limit(PAGE)
            .offset((page - 1) * PAGE)
        )
    )
    unknown: dict[str, list[UnknownGame]] = {}
    for ug in session.scalars(
        select(UnknownGame).where(UnknownGame.vod_id.in_([v.id for v in vods]))
    ):
        unknown.setdefault(ug.vod_id, []).append(ug)
    rows = [
        {
            "vod": v,
            "spans": timeline(v, unknown.get(v.id, [])),
            "games": len([g for g in v.games if g.vod_offset_s is not None]),
            "checked": sum(g.offset_source == OffsetSource.CLOCK for g in v.games),
            "unknown": len(unknown.get(v.id, [])),
            "muted": sum(seg.get("duration", 0) for seg in v.muted_segments or []),
        }
        for v in vods
    ]
    return render(
        request,
        "vods/list.html",
        title="Broadcasts",
        rows=rows,
        streamer=streamer,
        logins=streamer_logins(session),
        page=page,
        pages=max(1, -(-total // PAGE)),
        total=total,
    )
