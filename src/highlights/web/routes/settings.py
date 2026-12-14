"""Settings: edit them in the panel. Saved values override .env and apply to the next
job (the worker reads the schedule again every minute). Only values that differ from
.env (or the default) are stored, so "Reset" goes back to them."""

import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from pydantic import SecretStr, ValidationError
from sqlalchemy import select
from sqlalchemy.engine import make_url

from highlights.config import ENV_ONLY, GROUPS, Settings, field_info, get_settings
from highlights.models import AppSetting
from highlights.scoring import SCORE_FIELDS
from highlights.services.sync import rescore
from highlights.web.deps import SessionDep
from highlights.web.templating import redirect, render

router = APIRouter(prefix="/settings")

# Settings that change games' scores or whether they may have a video.
RESCORE_FIELDS = {*SCORE_FIELDS, "excluded_positions", "min_game_duration_s"}

LABELS = {
    "riot_api_key": "API key",
    "riot_rate_limits": "Rate limits",
    "riot_account_cluster": "Account cluster",
    "twitch_client_id": "Client id",
    "twitch_client_secret": "Client secret",
    "vod_max_height": "Video quality",
    "max_stream_delay_s": "Longest stream delay (s)",
    "database_url": "Database",
    "data_dir": "Data folder",
    "assets_dir": "Assets folder",
    "admin_password": "Panel password",
    "match_type": "Game type",
    "sync_lookback_days": "Days to look back",
    "min_game_duration_s": "Shortest game (s)",
    "excluded_positions": "Skip these roles",
    "min_score": "Lowest score",
    "score_win": "Win",
    "score_kill": "Per kill",
    "score_assist": "Per assist",
    "score_death": "Per death (taken off)",
    "score_double": "Per double kill",
    "score_triple": "Per triple kill",
    "score_quadra": "Per quadra kill",
    "score_penta": "Per penta kill",
    "pick_fresh_h": "Fresh games (hours before publishing)",
    "pick_max_age_h": "Oldest games (hours)",
    "pick_role_mix": "Role mix",
    "pick_variety_h": "Variety (hours)",
    "download_before_s": "Before 0:00 (s)",
    "download_after_s": "After the end (s)",
    "download_workers": "Parallel segments",
    "min_free_disk_gb": "Keep free (GB)",
    "intro_style": "Intro",
    "outro_style": "Outro",
    "render_transition_s": "Crossfade (s)",
    "render_preset": "x264 preset",
    "render_crf": "x264 CRF",
    "youtube_client_id": "Client id",
    "youtube_client_secret": "Client secret",
    "youtube_privacy": "Uploads go up",
    "youtube_times_weekdays": "Weekday times",
    "youtube_times_weekends": "Weekend times",
    "youtube_times_holidays": "Holiday times",
    "shorts_times_weekdays": "Best plays: weekday times",
    "shorts_times_weekends": "Best plays: weekend times",
    "shorts_times_holidays": "Best plays: holiday times",
    "recap_times_weekdays": "Game recaps: weekday times",
    "recap_times_weekends": "Game recaps: weekend times",
    "recap_times_holidays": "Game recaps: holiday times",
    "youtube_holidays": "Holidays",
    "youtube_timezone": "Time zone",
    "youtube_auto_upload": "Upload on approval",
    "youtube_playlists": "Streamer playlists",
    "schedule_hours": "Every (hours)",
    "schedule_steps": "Steps",
    "review_videos": "Review before upload",
    "delete_after_days": "Delete after (days)",
}


def slug(group: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", group.lower()).strip("-")


def kind(name: str) -> str:
    annotation = Settings.model_fields[name].annotation
    if annotation is SecretStr:
        return "secret"
    if annotation is bool:
        return "bool"
    if annotation is int:
        return "int"
    if annotation is float:
        return "float"
    if annotation is Path:
        return "path"
    if annotation == list[str]:
        return "multi"
    return "choice" if field_info(name).get("choices") else "str"


def plain(value: Any) -> Any:
    """A setting's value as stored (JSON)."""
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, Path):
        return str(value)
    return value


def shown(name: str, value: Any) -> str:
    """How an env-only or secret value is displayed."""
    v = plain(value)
    if kind(name) == "secret":
        return f"set, ends in …{v[-4:]}" if v else "not set"
    if name == "database_url":
        return make_url(v).render_as_string(hide_password=True)
    return str(v)


def overrides(session) -> dict[str, AppSetting]:
    return {
        row.key: row for row in session.scalars(select(AppSetting)) if not row.key.startswith("_")
    }


@router.get("", response_class=HTMLResponse)
def settings_page(request: Request, session: SessionDep):
    effective = get_settings()
    base = Settings()  # .env, the environment and defaults
    saved = overrides(session)
    groups = []
    for group in GROUPS:
        fields = []
        for name, f in Settings.model_fields.items():
            info = field_info(name)
            if info.get("group") != group:
                continue
            default = f.get_default(call_default_factory=True)
            if name in saved:
                source = "panel"
            elif plain(getattr(base, name)) != plain(default):
                source = ".env"
            else:
                source = "default"
            value = getattr(effective, name)
            fields.append(
                {
                    "name": name,
                    "label": LABELS.get(name, name.replace("_", " ").capitalize()),
                    "help": f.description or "",
                    "kind": kind(name),
                    "choices": info.get("choices", []),
                    "value": plain(value),
                    "shown": shown(name, value),
                    "env_only": name in ENV_ONLY,
                    "source": source,
                    "saved_at": saved[name].updated_at if name in saved else None,
                    "env_value": shown(name, getattr(base, name)),
                }
            )
        groups.append(
            {
                "name": group,
                "slug": slug(group),
                "fields": fields,
                "editable": any(not f["env_only"] for f in fields),
            }
        )
    return render(request, "settings.html", title="Settings", groups=groups)


@router.post("/{group_slug}")
async def save(request: Request, session: SessionDep, group_slug: str):
    form = await request.form()
    names = [
        n
        for n in Settings.model_fields
        if slug(field_info(n).get("group", "")) == group_slug and n not in ENV_ONLY
    ]
    if not names:
        return redirect(request, "/settings", err="Nothing to save there")
    saved = overrides(session)
    current = {k: row.value for k, row in saved.items()}
    updates: dict[str, Any] = {}
    removals: set[str] = set()
    for name in names:
        k = kind(name)
        if k == "secret":
            if form.get(f"clear_{name}"):
                removals.add(name)
            elif str(form.get(name, "")).strip():
                updates[name] = str(form.get(name)).strip()
        elif k == "bool":
            updates[name] = form.get(name) is not None
        elif k == "multi":
            updates[name] = [str(v) for v in form.getlist(name)]
        else:
            updates[name] = str(form.get(name, "")).strip()
    kept = {k: v for k, v in current.items() if k not in removals and k in Settings.model_fields}
    try:
        candidate = Settings(**(kept | updates))
    except ValidationError as exc:
        problems = [
            f"{LABELS.get(str(e['loc'][0]), e['loc'][0])}: {e['msg'].removeprefix('Value error, ')}"
            for e in exc.errors()
        ]
        return redirect(request, f"/settings#{group_slug}", err="; ".join(problems))

    base = Settings()
    changed = 0
    for name in updates:
        value = plain(getattr(candidate, name))
        if value == plain(getattr(base, name)):
            removals.add(name)  # same as .env / default: nothing to override
        elif name not in saved or saved[name].value != value:
            session.merge(AppSetting(key=name, value=value))
            changed += 1
    for name in removals:
        if name in saved:
            session.delete(saved[name])
            changed += 1
    session.commit()
    get_settings.cache_clear()
    msg = f"Saved {changed} setting{'s' if changed != 1 else ''}" if changed else "No changes"
    if changed and any(n in RESCORE_FIELDS for n in names):
        msg += f"; {rescore(session, get_settings())} games rescored"
    return redirect(request, f"/settings#{group_slug}", ok=msg)


@router.post("/reset/{name}")
def reset(request: Request, session: SessionDep, name: str):
    row = session.get(AppSetting, name)
    group = slug(field_info(name).get("group", "")) if name in Settings.model_fields else ""
    if row is not None and not name.startswith("_"):
        session.delete(row)
        session.commit()
        get_settings.cache_clear()
        if name in RESCORE_FIELDS:
            rescore(session, get_settings())
    label = LABELS.get(name, name)
    return redirect(request, f"/settings#{group}", ok=f"{label}: back to the .env value")
