"""Dependencies shared by the routes."""

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from highlights.db import session_scope
from highlights.models import Streamer


def db() -> Iterator[Session]:
    """A session per request. Routes that change data commit before they respond."""
    with session_scope() as session:
        yield session


SessionDep = Annotated[Session, Depends(db)]


def get_or_404[T](session: Session, model: type[T], key: object) -> T:
    obj = session.get(model, key)
    if obj is None:
        raise HTTPException(404, f"No {model.__name__} {key}")
    return obj


def streamer_logins(session: Session) -> list[str]:
    return list(session.scalars(select(Streamer.twitch_login).order_by(Streamer.twitch_login)))
