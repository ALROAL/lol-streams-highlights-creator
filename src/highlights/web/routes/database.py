"""Database: browse every table, look at one row in full, and run read-only SQL.

Big JSON and text columns (match details, timelines, logs) are cut short in lists so
pages stay light; a row's own page shows them whole. The SQL console runs one statement
in a read-only transaction with a time limit.
"""

import json
import re
import time
from typing import Annotated, Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import JSON, Text, cast, func, select, text
from sqlalchemy.dialects.postgresql import JSONB

from highlights.config import get_settings
from highlights.db import get_engine
from highlights.models import Base, YouTubeAccount
from highlights.web.deps import SessionDep
from highlights.web.templating import render

router = APIRouter(prefix="/db")

PAGE = 50
PREVIEW = 140
SQL_ROWS = 500
SQL_TIMEOUT = "15s"
# Queries only. COPY ... TO PROGRAM, for one, is allowed in a read-only transaction.
SQL_START = re.compile(r"\s*(--[^\n]*\n\s*)*\(*\s*(select|with|table|values|explain|show)\b", re.I)
SECRET_SETTINGS = {"riot_api_key", "twitch_client_secret", "youtube_client_secret"}
SECRET_COLUMNS = {("youtube_accounts", "refresh_token")}
HIDDEN = "…hidden…"
EXAMPLES = [
    (
        "Games per streamer and champion",
        "select s.twitch_login, pg.champion, count(*) as games,\n"
        "       round(avg(pg.kills + pg.assists)::numeric\n"
        "             / greatest(avg(pg.deaths), 1), 2) as kda\n"
        "from player_games pg\n"
        "join riot_accounts a on a.id = pg.account_id\n"
        "join streamers s on s.id = a.streamer_id\n"
        "group by 1, 2 order by games desc",
    ),
    (
        "Stream delays by broadcast",
        "select vod_id, count(*) as games, min(stream_delay_s), max(stream_delay_s)\n"
        "from player_games where stream_delay_s is not null\n"
        "group by vod_id order by vod_id desc",
    ),
    (
        "Render speed",
        "select pg.match_id, r.duration_s, r.encode_s,\n"
        "       round((r.duration_s / r.encode_s)::numeric, 1) as speed, r.size_bytes / 1e6 as mb\n"
        "from renders r join player_games pg on pg.id = r.player_game_id\n"
        "where r.status = 'done' order by r.finished_at desc",
    ),
    (
        "Items in a game (JSON)",
        "select p ->> 'championName' as champion, p ->> 'teamPosition' as role,\n"
        "       p ->> 'item0' as item0, p ->> 'item1' as item1, p ->> 'item2' as item2\n"
        "from matches m, jsonb_array_elements(m.details -> 'info' -> 'participants') p\n"
        "where m.match_id = (select match_id from matches order by started_at desc limit 1)",
    ),
]


def tables() -> dict:
    return {t.name: t for t in Base.metadata.sorted_tables}


def _table(name: str):
    t = tables().get(name)
    if t is None:
        raise HTTPException(404, f"No table {name}")
    return t


def _is_big(column) -> bool:
    return isinstance(column.type, (JSON, JSONB, Text))


def _mask(table: str, row: dict) -> dict:
    if table == "app_settings" and row.get("key") in SECRET_SETTINGS and row.get("value"):
        row = dict(row)
        row["value"] = f'"{HIDDEN}"'
    for t, column in SECRET_COLUMNS:
        if t == table and row.get(column):
            row = dict(row)
            row[column] = HIDDEN
    return row


def _secrets() -> list[str]:
    """Values the SQL console must not show: the keys and tokens, however selected."""
    s = get_settings()
    found = [
        s.riot_api_key.get_secret_value(),
        s.twitch_client_secret.get_secret_value(),
        s.youtube_client_secret.get_secret_value(),
    ]
    with get_engine().connect() as conn:
        found += [v for v in conn.execute(select(YouTubeAccount.refresh_token)).scalars()]
    return [v for v in found if v and len(v) >= 8]


def _hide(cell: str | None, secrets: list[str]) -> str | None:
    if cell is None:
        return None
    for secret in secrets:
        if secret in cell:
            cell = cell.replace(secret, HIDDEN)
    return cell


@router.get("", response_class=HTMLResponse)
def index(request: Request, session: SessionDep):
    rows = []
    for name, t in tables().items():
        count = session.scalar(select(func.count()).select_from(t))
        rows.append((name, count, len(t.columns)))
    sizes = dict(
        session.execute(
            text(
                "select relname, pg_total_relation_size(relid) "
                "from pg_catalog.pg_statio_user_tables"
            )
        ).all()
    )
    return render(request, "db/index.html", title="Database", tables=rows, sizes=sizes)


@router.get("/sql", response_class=HTMLResponse)
def sql_page(request: Request):
    return render(request, "db/sql.html", title="SQL", sql="", examples=EXAMPLES, result=None)


@router.post("/sql", response_class=HTMLResponse)
def run_sql(request: Request, sql: Annotated[str, Form()]):
    result: dict[str, Any] = {"columns": [], "rows": [], "error": None, "more": False}
    if not SQL_START.match(sql):
        result["error"] = "Only queries: SELECT, WITH, TABLE, VALUES, EXPLAIN or SHOW."
        result["ms"] = 0
        return render(
            request, "db/sql.html", title="SQL", sql=sql, examples=EXAMPLES, result=result
        )
    started = time.monotonic()
    hidden = _secrets()
    raw = get_engine().raw_connection()
    try:
        cur = raw.cursor()
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute(f"SET LOCAL statement_timeout = '{SQL_TIMEOUT}'")
        # A prepared statement is one statement only (Postgres refuses to parse more), so
        # a ";" can't end the read-only transaction and run something else after it. The
        # query goes through psycopg's placeholder parsing, so % must be doubled.
        cur.execute(sql.strip().rstrip(";").replace("%", "%%"), (), prepare=True)
        if cur.description:
            result["columns"] = [d.name for d in cur.description]
            rows = cur.fetchmany(SQL_ROWS + 1)
            result["more"] = len(rows) > SQL_ROWS
            result["rows"] = [[_cell(v, hidden) for v in r] for r in rows[:SQL_ROWS]]
        else:
            result["error"] = "The statement returned no rows."
    except Exception as exc:  # any database error is shown to the user
        result["error"] = str(exc).strip()
    finally:
        raw.rollback()
        raw.close()
    result["ms"] = round((time.monotonic() - started) * 1000)
    return render(request, "db/sql.html", title="SQL", sql=sql, examples=EXAMPLES, result=result)


def _cell(value: Any, hidden: list[str]) -> str | None:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        out = json.dumps(value, ensure_ascii=False, default=str)
    else:
        out = str(value)
    out = _hide(out, hidden) or ""
    return out if len(out) <= 300 else out[:300] + f"… ({len(out):,} characters)"


@router.get("/{name}", response_class=HTMLResponse)
def table_page(
    request: Request,
    session: SessionDep,
    name: str,
    page: int = 1,
    sort: str = "",
    desc: bool = True,
    col: str = "",
    q: str = "",
):
    t = _table(name)
    pk = [c.name for c in t.primary_key.columns]
    exprs = []
    for c in t.columns:
        if _is_big(c):
            exprs.append(func.left(cast(c, Text), PREVIEW).label(c.name))
            exprs.append(func.length(cast(c, Text)).label(f"{c.name}__len"))
        else:
            exprs.append(c)
    query = select(*exprs)
    if col in t.c and q:
        query = query.where(cast(t.c[col], Text).ilike(f"%{q}%"))
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    order_col = t.c[sort] if sort in t.c else t.c[pk[0]] if pk else next(iter(t.columns))
    query = query.order_by(order_col.desc().nullslast() if desc else order_col.asc().nullsfirst())
    page = max(1, page)
    rows = [
        _mask(name, dict(r._mapping))
        for r in session.execute(query.limit(PAGE).offset((page - 1) * PAGE))
    ]
    return render(
        request,
        "db/table.html",
        title=name,
        name=name,
        columns=[(c.name, _is_big(c), str(c.type)) for c in t.columns],
        pk=pk,
        rows=rows,
        sort=order_col.name,
        desc=desc,
        col=col,
        q=q,
        page=page,
        pages=max(1, -(-total // PAGE)),
        total=total,
    )


@router.get("/{name}/row", response_class=HTMLResponse)
def row_page(request: Request, session: SessionDep, name: str):
    t = _table(name)
    pk = list(t.primary_key.columns)
    if not pk:
        raise HTTPException(404, "This table has no primary key")
    query = select(t)
    for c in pk:
        value = request.query_params.get(c.name)
        if value is None:
            raise HTTPException(400, f"Give {c.name}")
        query = query.where(cast(c, Text) == value)
    row = session.execute(query).first()
    if row is None:
        raise HTTPException(404, "No such row")
    values = _mask(name, dict(row._mapping))
    fields = []
    for c in t.columns:
        v = values[c.name]
        big = isinstance(v, (dict, list)) or (isinstance(v, str) and len(v) > 200)
        pretty = (
            json.dumps(v, indent=2, ensure_ascii=False, default=str)
            if isinstance(v, (dict, list))
            else v
        )
        fields.append(
            {
                "name": c.name,
                "value": v,
                "text": pretty,
                "big": big,
                "fk": next(iter(c.foreign_keys), None),
            }
        )
    return render(request, "db/row.html", title=f"{name} row", name=name, fields=fields)
