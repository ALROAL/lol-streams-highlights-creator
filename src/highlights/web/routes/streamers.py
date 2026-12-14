"""Streamers and their Riot accounts: add them, confirm or reject accounts, take notes."""

import re
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from highlights.config import get_settings
from highlights.models import (
    AccountSource,
    AccountStatus,
    OffsetSource,
    PlayerGame,
    RiotAccount,
    Streamer,
)
from highlights.platforms import PLATFORMS, TWITCH
from highlights.riot import AuthError, NotFoundError, RiotClient
from highlights.riot.client import RiotAPIError
from highlights.services.accounts import AccountConflictError, add_account, get_or_create_streamer
from highlights.services.jobs import LOGIN_RE
from highlights.web.deps import SessionDep, get_or_404
from highlights.web.templating import back, redirect, render

router = APIRouter()


@router.get("/streamers", response_class=HTMLResponse)
def streamers_page(request: Request, session: SessionDep):
    streamers = list(
        session.scalars(
            select(Streamer)
            .options(selectinload(Streamer.accounts))
            .order_by(Streamer.active.desc(), Streamer.twitch_login)
        )
    )
    games = dict(
        session.execute(
            select(PlayerGame.account_id, func.count()).group_by(PlayerGame.account_id)
        ).all()
    )
    on_stream = dict(
        session.execute(
            select(PlayerGame.account_id, func.count())
            .where(PlayerGame.offset_source == OffsetSource.CLOCK)
            .group_by(PlayerGame.account_id)
        ).all()
    )
    return render(
        request,
        "streamers/list.html",
        title="Streamers",
        streamers=streamers,
        games=games,
        on_stream=on_stream,
        statuses=list(AccountStatus),
        sources=list(AccountSource),
    )


@router.post("/streamers")
def add_streamer(
    request: Request,
    session: SessionDep,
    login: Annotated[str, Form()],
    name: Annotated[str, Form()] = "",
    platform: Annotated[str, Form()] = TWITCH,
):
    login = login.strip().lower()
    if platform not in PLATFORMS:
        return redirect(request, "/streamers", err=f"{platform!r} isn't Twitch or Kick")
    if not re.fullmatch(LOGIN_RE, login):
        return redirect(request, "/streamers", err=f"{login!r} isn't a channel name")
    _, created = get_or_create_streamer(session, login, name.strip() or None, platform)
    session.commit()
    if not created:
        return redirect(request, "/streamers", err=f"Already tracking {login}")
    return redirect(request, "/streamers", ok=f"Tracking {login}: add their Riot accounts")


@router.post("/streamers/{streamer_id}")
def update_streamer(
    request: Request,
    session: SessionDep,
    streamer_id: int,
    name: Annotated[str, Form()],
    active: Annotated[bool, Form()] = False,
):
    s = get_or_404(session, Streamer, streamer_id)
    s.display_name = name.strip() or s.twitch_login
    s.active = active
    session.commit()
    return redirect(request, "/streamers", ok=f"Saved {s.twitch_login}")


@router.post("/streamers/{streamer_id}/accounts")
def add_streamer_account(
    request: Request,
    session: SessionDep,
    streamer_id: int,
    riot_id: Annotated[str, Form()],
    status: Annotated[AccountStatus, Form()] = AccountStatus.CANDIDATE,
    source: Annotated[AccountSource, Form()] = AccountSource.MANUAL,
    notes: Annotated[str, Form()] = "",
):
    streamer = get_or_404(session, Streamer, streamer_id)
    s = get_settings()
    try:
        with RiotClient(
            s.riot_api_key.get_secret_value(),
            limits=s.riot_rate_limits,
            account_cluster=s.riot_account_cluster,
        ) as client:
            account, created = add_account(
                session,
                client,
                streamer,
                riot_id.strip(),
                status=status,
                source=source,
                notes=notes.strip() or None,
            )
    except AuthError:
        return redirect(
            request, "/streamers", err="Riot rejected the API key: paste a new one in Settings"
        )
    except NotFoundError:
        return redirect(request, "/streamers", err=f"Riot doesn't know {riot_id!r}")
    except (AccountConflictError, ValueError, RiotAPIError) as exc:
        return redirect(request, "/streamers", err=str(exc))
    session.commit()
    if not created:
        return redirect(request, "/streamers", err=f"{account.riot_id} was already linked")
    return redirect(
        request, "/streamers", ok=f"Added {account.riot_id} ({account.platform}) as {status}"
    )


@router.post("/accounts/{account_id}")
def update_account(
    request: Request,
    session: SessionDep,
    account_id: int,
    status: Annotated[AccountStatus, Form()],
    notes: Annotated[str, Form()] = "",
):
    a = get_or_404(session, RiotAccount, account_id)
    a.status = status
    a.notes = notes.replace("\r\n", "\n").strip() or None
    session.commit()
    return redirect(request, back(request, "/streamers"), ok=f"{a.riot_id}: {status}")
