"""The admin panel: FastAPI, Jinja templates and HTMX.

Run it with `highlights web` or the `web` service of docker compose. It only listens on
this machine; set ADMIN_PASSWORD in .env to also ask for a password.
"""

import base64
import binascii
import secrets
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles

from highlights.config import get_settings
from highlights.web.routes import (
    dashboard,
    database,
    games,
    jobs,
    settings,
    shorts,
    streamers,
    unknown,
    videos,
    vods,
    youtube,
)
from highlights.web.templating import HERE

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _password_ok(request: Request, password: str) -> bool:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:]).decode()
    except (binascii.Error, UnicodeDecodeError):
        return False
    return secrets.compare_digest(decoded.partition(":")[2], password)


async def guard(request: Request, call_next):
    password = get_settings().admin_password.get_secret_value()
    if password and not _password_ok(request, password):
        return PlainTextResponse(
            "Password needed", 401, headers={"WWW-Authenticate": 'Basic realm="highlights"'}
        )
    # Another site open in the browser could otherwise send forms to the panel.
    if request.method not in SAFE_METHODS:
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            return PlainTextResponse("Cross-site request refused", 403)
    return await call_next(request)


def create_app() -> FastAPI:
    app = FastAPI(title="LoL highlights", docs_url=None, redoc_url=None, openapi_url=None)
    app.middleware("http")(guard)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    # Videos, thumbnails and screenshots (supports seeking in videos).
    data_dir = get_settings().data_dir
    app.mount("/media", StaticFiles(directory=data_dir, check_dir=False), name="media")
    for module in (
        dashboard,
        jobs,
        videos,
        shorts,
        games,
        vods,
        unknown,
        streamers,
        settings,
        database,
        youtube,
    ):
        app.include_router(module.router)
    return app


app = create_app()
