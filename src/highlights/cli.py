"""Command line: `highlights --help`."""

import functools
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from highlights.config import get_settings
from highlights.db import session_scope
from highlights.models import AccountSource, AccountStatus, Match, PlayerGame, RiotAccount, Streamer
from highlights.moments import Moment, to_intervals, total_duration
from highlights.riot import AuthError, NotFoundError, RiotClient, split_riot_id
from highlights.services.accounts import (
    AccountConflictError,
    add_account,
    find_account,
    find_streamer,
    get_or_create_streamer,
    tracked_accounts,
)
from highlights.services.seed import seed_from_file
from highlights.services.sync import sync_account

app = typer.Typer(no_args_is_help=True, help="League of Legends stream highlights.")
streamer_app = typer.Typer(no_args_is_help=True, help="Twitch streamers.")
account_app = typer.Typer(no_args_is_help=True, help="Riot accounts of streamers.")
db_app = typer.Typer(no_args_is_help=True, help="Database.")
app.add_typer(streamer_app, name="streamer")
app.add_typer(account_app, name="account")
app.add_typer(db_app, name="db")

console = Console()


@app.callback()
def main(verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(message)s",
        handlers=[RichHandler(console=console, show_path=False)],
    )
    logging.getLogger("httpx").setLevel(logging.INFO if verbose else logging.WARNING)


def riot_client() -> RiotClient:
    s = get_settings()
    try:
        return RiotClient(
            s.riot_api_key.get_secret_value(),
            limits=s.riot_rate_limits,
            account_cluster=s.riot_account_cluster,
        )
    except AuthError:
        fail("RIOT_API_KEY is not set. Put it in .env.")


def fail(message: str) -> None:
    console.print(f"[red]{message}[/red]")
    raise typer.Exit(1)


def require_streamer(session, login: str) -> Streamer:
    streamer = find_streamer(session, login)
    if streamer is None:
        fail(f"No streamer {login!r}. Add it with: highlights streamer add {login}")
    return streamer


def riot_errors(func):
    """Turn Riot errors into readable messages."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except AuthError:
            fail(
                "Riot rejected the API key. Development keys expire after 24 hours: "
                "get a new one at https://developer.riotgames.com and update .env."
            )
        except NotFoundError as exc:
            fail(str(exc))

    return wrapper


# -- db -----------------------------------------------------------------------


@db_app.command("upgrade")
def db_upgrade() -> None:
    """Create or update the database tables."""
    logging.getLogger("alembic.runtime.plugins").setLevel(logging.WARNING)
    from alembic import command
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", "highlights:migrations")
    command.upgrade(cfg, "head")
    console.print("Database is up to date.")


# -- streamers ----------------------------------------------------------------


@streamer_app.command("add")
def streamer_add(
    login: Annotated[str, typer.Argument(help="Twitch login, e.g. thebausffs")],
    name: Annotated[str | None, typer.Option(help="Display name")] = None,
) -> None:
    """Track a Twitch streamer."""
    with session_scope() as session:
        streamer, created = get_or_create_streamer(session, login, name)
        console.print(f"{'Added' if created else 'Already tracking'} {streamer.twitch_login}.")


# -- accounts -----------------------------------------------------------------


@account_app.command("lookup")
@riot_errors
def account_lookup(riot_id: Annotated[str, typer.Argument(help='e.g. "LR Nemesis#LRAT"')]) -> None:
    """Look up a Riot ID without saving anything."""
    with riot_client() as client:
        account = client.account_by_riot_id(*split_riot_id(riot_id))
        region = client.lol_region(account.puuid)
        ids = client.match_ids(account.puuid, region, match_type=None, limit=5)
    console.print(f"[bold]{account.riot_id}[/bold] plays League on [bold]{region}[/bold]")
    console.print(f"puuid: {account.puuid}")
    console.print(f"latest matches: {', '.join(ids) or 'none'}")


@account_app.command("add")
@riot_errors
def account_add(
    login: Annotated[str, typer.Argument(help="Twitch login of the streamer")],
    riot_id: Annotated[str, typer.Argument(help='e.g. "LR Nemesis#LRAT"')],
    status: AccountStatus = AccountStatus.CANDIDATE,
    source: AccountSource = AccountSource.MANUAL,
    platform: Annotated[str | None, typer.Option(help="Skip the region lookup")] = None,
    notes: str | None = None,
) -> None:
    """Link a Riot account to a streamer."""
    with session_scope() as session, riot_client() as client:
        streamer = require_streamer(session, login)
        try:
            account, created = add_account(
                session,
                client,
                streamer,
                riot_id,
                status=status,
                source=source,
                platform=platform,
                notes=notes,
            )
        except AccountConflictError as exc:
            fail(str(exc))
        verb = "Added" if created else "Already linked:"
        console.print(
            f"{verb} {account.riot_id} ({account.platform}, {account.status}) "
            f"to {streamer.twitch_login}."
        )


@account_app.command("status")
def account_status(
    riot_id: Annotated[str, typer.Argument(help='e.g. "LR Nemesis#LRAT"')],
    status: AccountStatus,
) -> None:
    """Mark an account as candidate, confirmed or rejected."""
    with session_scope() as session:
        account = find_account(session, riot_id)
        if account is None:
            fail(f"No account {riot_id!r} in the database.")
        account.status = status
        console.print(f"{account.riot_id} is now {status}.")


@account_app.command("list")
def account_list(login: Annotated[str | None, typer.Argument()] = None) -> None:
    """List streamers and their accounts."""
    with session_scope() as session:
        query = (
            select(Streamer)
            .options(selectinload(Streamer.accounts))
            .order_by(Streamer.twitch_login)
        )
        if login:
            query = query.where(Streamer.twitch_login == login.lower())
        table = Table("Streamer", "Riot ID", "Region", "Status", "Source", "Last sync")
        for streamer in session.scalars(query):
            if not streamer.accounts:
                table.add_row(streamer.twitch_login, "[dim]no accounts yet[/dim]", "", "", "", "")
            for a in streamer.accounts:
                synced = (
                    a.last_synced_at.strftime("%Y-%m-%d %H:%M") if a.last_synced_at else "never"
                )
                table.add_row(
                    streamer.twitch_login, a.riot_id, a.platform, a.status, a.source, synced
                )
        console.print(table)


# -- pipeline -----------------------------------------------------------------


@app.command("seed")
@riot_errors
def seed(path: Annotated[Path, typer.Argument(exists=True, dir_okay=False)]) -> None:
    """Add the streamers and accounts listed in a TOML file."""
    with session_scope() as session, riot_client() as client:
        report = seed_from_file(session, client, path)
    for s in report.streamers_added:
        console.print(f"Added streamer {s}")
    for a in report.accounts_added:
        console.print(f"Added account {a}")
    for p in report.problems:
        console.print(f"[yellow]Skipped: {p}[/yellow]")
    if not (report.streamers_added or report.accounts_added or report.problems):
        console.print("Nothing new.")


@app.command("sync")
@riot_errors
def sync(
    streamer: Annotated[str | None, typer.Option(help="Only this Twitch login")] = None,
    days: Annotated[int | None, typer.Option(help="How far back to look")] = None,
) -> None:
    """Fetch recent ranked games of tracked accounts and find their highlight moments."""
    settings = get_settings()
    since = datetime.now(UTC) - timedelta(days=days or settings.sync_lookback_days)
    with session_scope() as session, riot_client() as client:
        only = require_streamer(session, streamer) if streamer else None
        accounts = tracked_accounts(session, only)
        if not accounts:
            fail('No accounts to sync. Add some with: highlights account add LOGIN "Name#TAG"')
        for account in accounts:
            report = sync_account(session, client, account, settings, since=since)
            console.print(
                f"{account.streamer.twitch_login} / {report.account}: "
                f"{report.new_matches} new matches, {report.new_games} new games, "
                f"{report.timelines} timelines"
            )
            for err in report.errors:
                console.print(f"  [yellow]{err}[/yellow]")


@app.command("games")
def games(
    streamer: Annotated[str | None, typer.Option(help="Only this Twitch login")] = None,
    limit: int = 30,
) -> None:
    """List stored games, newest first."""
    settings = get_settings()
    with session_scope() as session:
        query = (
            select(PlayerGame)
            .join(Match)
            .join(RiotAccount)
            .join(Streamer)
            .options(selectinload(PlayerGame.match), selectinload(PlayerGame.account))
            .order_by(Match.started_at.desc())
            .limit(limit)
        )
        if streamer:
            query = query.where(Streamer.twitch_login == streamer.lower())
        table = Table(
            "Started (UTC)",
            "Streamer",
            "Account",
            "Champion",
            "Pos",
            "Result",
            "KDA",
            "Score",
            "Highlights",
            "Note",
        )
        for pg in session.scalars(query):
            m = pg.match
            if pg.moments is not None:
                clips = to_intervals([Moment.from_dict(d) for d in pg.moments])
                hl = f"{len(clips)} clips, {total_duration(clips) / 60:.1f} min"
            else:
                hl = "-"
            note = pg.skip_reason or ("" if pg.score >= settings.min_score else "low score")
            table.add_row(
                m.started_at.strftime("%m-%d %H:%M"),
                pg.account.streamer.twitch_login,
                pg.account.riot_id,
                pg.champion,
                pg.position.lower()[:3],
                "win" if pg.win else "loss",
                f"{pg.kills}/{pg.deaths}/{pg.assists}",
                f"{pg.score:.2f}",
                hl,
                f"[dim]{note}[/dim]",
            )
        console.print(table)
