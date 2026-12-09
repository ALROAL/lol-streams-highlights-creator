"""Templates, their helpers, and small response helpers shared by the routes."""

import contextlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from highlights.config import get_settings
from highlights.ddragon import BASE as DDRAGON
from highlights.ddragon import DataDragon
from highlights.services.discovery import queue_name, twitch_link
from highlights.web.charts import compact

HERE = Path(__file__).parent

NAV = [
    ("/", "Dashboard"),
    ("/jobs", "Jobs"),
    ("/videos", "Videos"),
    ("/shorts", "Shorts"),
    ("/games", "Games"),
    ("/broadcasts", "Broadcasts"),
    ("/unknown", "Unknown games"),
    ("/streamers", "Streamers"),
    ("/settings", "Settings"),
    ("/db", "Database"),
    ("/youtube", "YouTube"),
]

POSITION_NAMES = {
    "TOP": "Top",
    "JUNGLE": "Jungle",
    "MIDDLE": "Mid",
    "BOTTOM": "ADC",
    "UTILITY": "Support",
}

templates = Jinja2Templates(directory=HERE / "templates")


def hms(seconds: float | None) -> str:
    if seconds is None:
        return ""
    s = max(0, round(seconds))
    if s >= 3600:
        return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"
    return f"{s // 60}:{s % 60:02d}"


def size(n: float | None) -> str:
    if n is None:
        return ""
    n = float(n)  # sums come back from Postgres as Decimal
    if n >= 1e12:
        return f"{n / 1e12:.2f} TB"
    if n >= 1e9:
        return f"{n / 1e9:.1f} GB"
    if n >= 1e6:
        return f"{n / 1e6:.0f} MB"
    return f"{n / 1e3:.0f} kB"


def iso(dt: datetime | None) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


def pretty_json(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


_dd: DataDragon | None = None


def ddragon() -> DataDragon:
    global _dd
    if _dd is None:
        _dd = DataDragon(get_settings().data_dir / "ddragon")
    return _dd


def champion_icon(riot_name: str | None) -> str:
    """URL of a champion's square icon on Riot's CDN ("" if Data Dragon is unreachable)."""
    if not riot_name:
        return ""
    try:
        dd = ddragon()
        return f"{DDRAGON}/cdn/{dd.version}/img/champion/{dd.champion_id(riot_name)}.png"
    except Exception:
        return ""


def item_icon(item_id: int | None) -> str:
    if not item_id:
        return ""
    try:
        return f"{DDRAGON}/cdn/{ddragon().version}/img/item/{item_id}.png"
    except Exception:
        return ""


def champion_name(riot_name: str | None) -> str:
    if not riot_name:
        return ""
    try:
        return ddragon().display_name(riot_name)
    except Exception:
        return riot_name


def media(path: str | None, stamp: bool = False) -> str:
    """URL of a file in the data directory. stamp adds its modification time, so a
    remade thumbnail isn't served from the browser's cache."""
    if not path:
        return ""
    url = "/media/" + path.lstrip("/")
    if stamp:
        with contextlib.suppress(OSError):
            url += f"?v={int((get_settings().data_dir / path).stat().st_mtime)}"
    return url


def query(request: Request, **changes: Any) -> str:
    """The current URL's query string with some parameters changed (None removes)."""
    params = dict(request.query_params)
    params.pop("ok", None)
    params.pop("err", None)
    for k, v in changes.items():
        if v is None or v == "":
            params.pop(k, None)
        else:
            params[k] = str(v)
    return "?" + urlencode(params) if params else "?"


env = templates.env
env.filters.update(
    hms=hms, size=size, iso=iso, pretty_json=pretty_json, media=media, compact=compact
)
env.globals.update(
    NAV=NAV,
    POSITION_NAMES=POSITION_NAMES,
    twitch_link=twitch_link,
    queue_name=queue_name,
    champion_icon=champion_icon,
    champion_name=champion_name,
    item_icon=item_icon,
    query=query,
    hms=hms,
    size=size,
)


def render(request: Request, template: str, /, **context: Any) -> HTMLResponse:
    return templates.TemplateResponse(request, template, context)


def redirect(
    request: Request, url: str, *, ok: str | None = None, err: str | None = None
) -> Response:
    """Back to a page, with a message for it to show. HTMX requests get HX-Redirect."""
    params = {k: v for k, v in (("ok", ok), ("err", err)) if v}
    if params:
        url, hash_, fragment = url.partition("#")
        url += ("&" if "?" in url else "?") + urlencode(params) + hash_ + fragment
    if request.headers.get("hx-request"):
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def back(request: Request, fallback: str) -> str:
    """The page a form was sent from, if it's ours."""
    referer = request.headers.get("referer", "")
    host = request.headers.get("host", "")
    if referer and host and f"//{host}/" in referer:
        path = referer.split(host, 1)[1]
        # Drop an old message from the page we go back to.
        base, _, qs = path.partition("?")
        kept = [p for p in qs.split("&") if p and not p.startswith(("ok=", "err="))]
        return base + ("?" + "&".join(kept) if kept else "")
    return fallback
