"""Command line: `highlights --help`."""

import contextlib
import functools
import logging
import shutil
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from highlights import progress as job_progress
from highlights.config import INTRO_STYLES, OUTRO_STYLES, get_settings
from highlights.db import session_scope
from highlights.ddragon import DataDragon
from highlights.kick import KickClient, KickError
from highlights.models import (
    AccountSource,
    AccountStatus,
    DownloadStatus,
    Match,
    OffsetSource,
    PlayerGame,
    Render,
    RenderStatus,
    RiotAccount,
    Short,
    Streamer,
    UnknownGame,
    UnknownStatus,
    UploadStatus,
    Vod,
    YouTubeAccount,
    YouTubeVideo,
)
from highlights.moments import Moment, to_intervals, total_duration
from highlights.platforms import KICK
from highlights.riot import AuthError, NotFoundError, RiotAPIError, RiotClient, split_riot_id
from highlights.services import youtube as yt
from highlights.services.accounts import (
    AccountConflictError,
    add_account,
    find_account,
    find_streamer,
    get_or_create_streamer,
    tracked_accounts,
)
from highlights.services.discovery import discover as discover_streamer
from highlights.services.discovery import (
    guess_riot_ids,
    mark_resolved,
    queue_name,
    riot_game_near,
    tags_to_try,
)
from highlights.services.downloads import download_game, games_to_download
from highlights.services.render import (
    RenderFailed,
    channel_logo,
    game_facts,
    games_to_render,
    make_title,
    preview_game,
    render_game,
    write_thumbnail,
)
from highlights.services.seed import seed_from_file
from highlights.services.sync import fetch_moments, sync_account
from highlights.services.vods import VodReport, check_games, place_games, sync_vods
from highlights.twitch import TwitchAuthError, TwitchClient, TwitchError
from highlights.video.banner import make_banner
from highlights.video.cards import CardError, Fonts
from highlights.video.frames import BroadcastReader
from highlights.video.render import RenderError
from highlights.youtube import QuotaError, YouTubeAuthError, YouTubeClient, YouTubeError

app = typer.Typer(no_args_is_help=True, help="League of Legends stream highlights.")
streamer_app = typer.Typer(no_args_is_help=True, help="Twitch streamers.")
account_app = typer.Typer(no_args_is_help=True, help="Riot accounts of streamers.")
unknown_app = typer.Typer(help="Games on stream that no known account explains.")
db_app = typer.Typer(no_args_is_help=True, help="Database.")
youtube_app = typer.Typer(
    no_args_is_help=True,
    help="The YouTube channel: uploads and statistics. Connect it in the panel (YouTube).",
)
shorts_app = typer.Typer(
    no_args_is_help=True,
    help="YouTube Shorts of the games' best plays, at their own publish times.",
)
app.add_typer(streamer_app, name="streamer")
app.add_typer(youtube_app, name="youtube")
app.add_typer(shorts_app, name="shorts")
app.add_typer(account_app, name="account")
app.add_typer(unknown_app, name="unknown")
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
    for noisy in ("httpcore", "PIL"):  # their debug output is per request / per PNG chunk
        logging.getLogger(noisy).setLevel(logging.INFO)
    job_progress.exit_on_sigterm()


def riot_client() -> RiotClient:
    s = get_settings()
    try:
        return RiotClient(
            s.riot_api_key.get_secret_value(),
            limits=s.riot_rate_limits,
            account_cluster=s.riot_account_cluster,
        )
    except AuthError:
        fail("No Riot API key: set RIOT_API_KEY in .env or the key in the panel's settings.")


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


@account_app.command("guess")
@riot_errors
def account_guess(
    login: Annotated[str, typer.Argument(help="Twitch login of the streamer")],
    name: Annotated[str, typer.Argument(help='Name seen on stream, e.g. "Mr Ascendant"')],
    tag: Annotated[
        list[str] | None, typer.Option(help="Tag to try (repeatable); default: common ones")
    ] = None,
    unknown: Annotated[
        int | None, typer.Option(help="Unknown game it should have played (adds it if so)")
    ] = None,
) -> None:
    """Find a Riot account from a name seen on stream, trying common tags."""
    with session_scope() as session, riot_client() as client:
        streamer = require_streamer(session, login)
        if "#" in name:
            name, given = split_riot_id(name)
            tag = [given]
        tags = tag or tags_to_try(streamer)
        ug = session.get(UnknownGame, unknown) if unknown is not None else None
        if unknown is not None and (ug is None or ug.vod.streamer_id != streamer.id):
            fail(f"No unknown game {unknown} for {streamer.twitch_login}.")

        found = guess_riot_ids(client, name, tags)
        if not found:
            fail(
                f"No account {name!r} with tags {', '.join(tags)}. Most players pick their own "
                "tag: look the name up on op.gg or lolpros.gg and pass it with --tag."
            )
        for acc in found:
            platform = client.lol_region(acc.puuid)
            known = session.scalar(select(RiotAccount).where(RiotAccount.puuid == acc.puuid))
            label = f"[bold]{acc.riot_id}[/bold] ({platform})"
            if known is not None:
                label += f", already linked to {known.streamer.twitch_login} ({known.status})"
            if ug is None:
                console.print(label)
                continue
            hit = riot_game_near(session, client, acc.puuid, platform, ug.started_at)
            if hit is None:
                console.print(f"{label}: no game starting at {ug.started_at:%m-%d %H:%M} UTC")
                continue
            match_id, queue, _ = hit
            where = f"broadcast {ug.vod_id} at {hms(ug.zero_s)}"
            account = known
            if account is None:
                account, _ = add_account(
                    session,
                    client,
                    streamer,
                    acc.riot_id,
                    source=AccountSource.STREAM,
                    platform=platform,
                    notes=f"Seen on stream in {where}: {match_id} ({queue_name(queue)}).",
                )
            mark_resolved(ug, match_id, account, f"{queue_name(queue)} game on {account.riot_id}")
            console.print(
                f"[green]{label} played {match_id} ({queue_name(queue)}), the game in {where}."
                f"[/green] Linked to {streamer.twitch_login} as {account.status}."
            )
            return
        if ug is None:
            console.print(
                "Link one on the Streamers page."
                if job_progress.in_job()
                else f'Link one with: highlights account add {login} "Name#TAG"'
            )
        else:
            console.print(
                "None of these played that game. Most players pick their own tag: look the "
                "name up on op.gg or lolpros.gg and pass it with --tag."
            )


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


def twitch_client() -> TwitchClient | None:
    s = get_settings()
    try:
        return TwitchClient(s.twitch_client_id, s.twitch_client_secret.get_secret_value())
    except TwitchAuthError:
        console.print(
            "[yellow]No Twitch credentials (.env or settings): skipping broadcasts.[/yellow]"
        )
        return None


def hms(seconds: float) -> str:
    s = round(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


@app.command("sync")
@riot_errors
def sync(
    streamer: Annotated[str | None, typer.Option(help="Only this Twitch login")] = None,
    days: Annotated[int | None, typer.Option(help="How far back to look")] = None,
    twitch: Annotated[
        bool, typer.Option(help="Find games in the broadcasts (Twitch or Kick)")
    ] = True,
    clock: Annotated[bool, typer.Option(help="Check positions with the in-game clock")] = True,
) -> None:
    """Fetch recent games, find them in the streamers' broadcasts and check the in-game clock."""
    settings = get_settings()
    since = datetime.now(UTC) - timedelta(days=days or settings.sync_lookback_days)
    with contextlib.ExitStack() as stack:
        session = stack.enter_context(session_scope())
        client = stack.enter_context(riot_client())
        tw = twitch_client() if twitch else None
        if tw:
            stack.enter_context(tw)
        kick = stack.enter_context(KickClient()) if twitch else None
        reader = stack.enter_context(BroadcastReader(settings.vod_max_height)) if clock else None

        if streamer:
            streamers = [require_streamer(session, streamer)]
        else:
            streamers = list(
                session.scalars(
                    select(Streamer).where(Streamer.active).order_by(Streamer.twitch_login)
                )
            )
        for i, s in enumerate(streamers):
            job_progress.report(s.twitch_login, i, len(streamers))
            console.rule(s.twitch_login)
            for account in tracked_accounts(session, s):
                report = sync_account(session, client, account, settings, since=since)
                console.print(
                    f"{report.account}: {report.new_matches} new matches, "
                    f"{report.new_games} new games, {report.timelines} timelines"
                )
                for err in report.errors:
                    console.print(f"  [yellow]{err}[/yellow]")
            if (kick if s.platform == KICK else tw) is None:
                continue
            vr = VodReport(s.twitch_login)
            try:
                vr.new_vods = sync_vods(session, s, since, twitch=tw, kick=kick)
            except (TwitchError, KickError) as exc:
                console.print(f"[yellow]{s.platform_name}: {exc}[/yellow]")
                continue
            place_games(session, s, since, vr)
            if reader:
                check_games(session, s, since, reader, settings, vr)
            console.print(
                f"Broadcasts: {vr.new_vods} new. Games on stream: {vr.on_stream} "
                f"({vr.verified} checked against the clock now), off stream: {vr.off_stream}"
            )
            for p in vr.problems:
                console.print(f"  [yellow]{p}[/yellow]")
            for riot_id in vr.confirmed:
                console.print(f"  [green]Confirmed {riot_id}: its games match the stream.[/green]")


def size(n: float) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


def game_label(pg: PlayerGame) -> str:
    return (
        f"{pg.match_id} {pg.account.streamer.twitch_login} {pg.champion} "
        f"{pg.kills}/{pg.deaths}/{pg.assists}"
    )


@app.command("pick")
def pick(
    dry_run: Annotated[bool, typer.Option(help="Only show what would be picked")] = False,
) -> None:
    """Pick the games to make into videos for the publish times 1 to 2 hours ahead."""
    from highlights.services.picking import apply_picks, plan_picks, role_name

    settings = get_settings()
    with session_scope() as session:
        at = yt.now()
        report = plan_picks(session, settings, at)
        tz = yt.Schedule.from_settings(settings).tz
        for pg, why in report.dropped:
            console.print(
                f"[yellow]Given up: {pg.account.streamer.display_name} "
                f"{role_name(pg.position)} {pg.champion} ({pg.match_id}): {why}[/yellow]"
            )
        for pg, t in report.replanned:
            console.print(
                f"Late, moved to {t.astimezone(tz):%a %b %d %H:%M}: "
                f"{pg.account.streamer.display_name} {pg.champion} ({pg.match_id})"
            )
        extra = (
            f" and {report.free_extra} extra"
            + ("" if report.extras_used else " (left empty: not enough games)")
            if report.free_extra
            else ""
        )
        lo, hi = (t.astimezone(tz) for t in report.window)
        console.print(
            f"Free publish times from {lo:%a %H:%M} to {hi:%a %H:%M}: "
            f"{report.free_regular}{extra}. Games to pick from: {report.candidates}."
        )
        if not report.picks:
            console.print("Nothing to pick.")
        for p in report.picks:
            console.print(f"  {p.describe(tz)}  [dim]{p.game.match_id}[/dim]")
        if dry_run:
            session.rollback()
            return
        apply_picks(report, at)
        session.commit()


@app.command("cleanup")
def cleanup(
    dry_run: Annotated[bool, typer.Option(help="Only list what would be deleted")] = False,
) -> None:
    """Delete downloads and videos that aren't needed any more, to save space."""
    from highlights.services.cleanup import delete, plan_cleanup

    settings = get_settings()
    with session_scope() as session:
        at = yt.now()
        found = plan_cleanup(session, settings, at)
        if not found:
            console.print("Nothing to delete.")
            return
        data = settings.data_dir
        for n, r in enumerate(found, start=1):
            where = r.path.relative_to(data).as_posix() if r.path.is_relative_to(data) else r.path
            console.print(f"  {where}: {size(r.size)}, {r.reason}")
            if not dry_run:
                job_progress.report("Deleting", n, len(found))
                delete(r, at)
        total = size(sum(r.size for r in found))
        if dry_run:
            console.print(f"Would delete {len(found)} file(s): {total}.")
            return
        session.commit()
        free = shutil.disk_usage(data).free
        console.print(f"Deleted {len(found)} file(s): {total}. {size(free)} free.")


@app.command("download")
def download(
    streamer: Annotated[str | None, typer.Option(help="Only this Twitch login")] = None,
    limit: Annotated[int | None, typer.Option("--max", help="At most this many games")] = None,
    match: Annotated[
        str | None, typer.Option(help="Only this match, even if it isn't worth a video")
    ] = None,
    dry_run: Annotated[bool, typer.Option(help="Only list what would be downloaded")] = False,
) -> None:
    """Download the picked games from the broadcasts (the soonest to be published first)."""
    from rich.progress import (
        BarColumn,
        MofNCompleteColumn,
        Progress,
        TextColumn,
        TimeElapsedColumn,
    )

    settings = get_settings()
    with session_scope() as session, BroadcastReader(settings.vod_max_height) as reader:
        if match:
            pgs = list(session.scalars(select(PlayerGame).where(PlayerGame.match_id == match)))
            if not pgs:
                fail(f"No tracked game {match!r}.")
            pgs = [pg for pg in pgs if pg.vod_id and pg.vod_offset_s is not None]
            if not pgs:
                fail(f"{match} hasn't been found in a broadcast. Run sync first.")
        else:
            s = require_streamer(session, streamer) if streamer else None
            pgs = games_to_download(session, settings, s, limit)
        if not pgs:
            console.print("Nothing to download.")
            return
        console.print(f"{len(pgs)} game(s) to download:")
        for pg in pgs:
            console.print(f"  {game_label(pg)} ({hms(pg.match.duration_s)})")
        if dry_run:
            return

        for n, pg in enumerate(pgs, start=1):
            label = f"{pg.match_id} ({n}/{len(pgs)})"
            columns = (
                TextColumn("{task.description}"),
                BarColumn(),
                MofNCompleteColumn(),
                TextColumn("segments {task.fields[size]}"),
                TimeElapsedColumn(),
            )
            with Progress(*columns, console=console, transient=True) as progress:
                task = progress.add_task(pg.match_id, total=None, size="")

                def on_progress(
                    done: int, total: int, nbytes: int, task=task, progress=progress, label=label
                ):
                    progress.update(task, completed=done, total=total, size=size(nbytes))
                    job_progress.report(f"Downloading {label}: {size(nbytes)}", done, total)

                started = datetime.now(UTC)
                d = download_game(session, pg, reader, settings, on_progress)
            took = (datetime.now(UTC) - started).total_seconds()
            if d.error:
                console.print(f"[yellow]✗ {game_label(pg)}: {d.error}[/yellow]")
                continue
            checked = "checked in the file" if d.zero_checked else "[yellow]not checked[/yellow]"
            muted = f", {hms(d.muted_s)} muted" if d.muted_s else ""
            console.print(
                f"[green]✓[/green] {game_label(pg)} → {d.path}: {size(d.size_bytes)} in "
                f"{took:.0f}s; 0:00 at {hms(d.game_zero_s)} ({checked}){muted}"
            )


def downloaded_game(session, match: str) -> PlayerGame:
    pgs = list(session.scalars(select(PlayerGame).where(PlayerGame.match_id == match)))
    if not pgs:
        fail(f"No tracked game {match!r}.")
    for pg in pgs:
        if pg.download and pg.download.status == DownloadStatus.DONE:
            return pg
    fail(f"{match} hasn't been downloaded. Run: highlights download --match {match}")
    raise AssertionError  # fail() exits


@app.command("render")
def render(
    streamer: Annotated[str | None, typer.Option(help="Only this Twitch login")] = None,
    limit: Annotated[int | None, typer.Option("--max", help="At most this many games")] = None,
    match: Annotated[
        str | None, typer.Option(help="Only this match (renders it again if it has a video)")
    ] = None,
    dry_run: Annotated[bool, typer.Option(help="Only list what would be rendered")] = False,
    preview: Annotated[
        bool,
        typer.Option(
            help="With --match: render to data/previews/ instead, leaving the game's video "
            "and the database alone (to try --intro / --outro)"
        ),
    ] = False,
    intro: Annotated[
        str | None, typer.Option(help=f"Intro style for this run: {', '.join(INTRO_STYLES)}")
    ] = None,
    outro: Annotated[
        str | None, typer.Option(help=f"Outro style for this run: {', '.join(OUTRO_STYLES)}")
    ] = None,
) -> None:
    """Make highlight videos of the picked, downloaded games (soonest to publish first)."""
    from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn

    settings = get_settings()
    if intro and intro not in INTRO_STYLES:
        fail(f"--intro must be one of {', '.join(INTRO_STYLES)}")
    if outro and outro not in OUTRO_STYLES:
        fail(f"--outro must be one of {', '.join(OUTRO_STYLES)}")
    if preview and not match:
        fail("--preview needs --match")
    if (intro or outro) and not preview:
        settings = settings.model_copy(
            update={k: v for k, v in (("intro_style", intro), ("outro_style", outro)) if v}
        )
    with session_scope() as session, DataDragon(settings.data_dir / "ddragon") as dd:
        if match:
            pg = downloaded_game(session, match)
            if pg.moments is None:  # picked by hand: sync only gets these for good games
                console.print(f"{match}: getting the game's timeline from Riot for its moments.")
                with riot_client() as client:
                    try:
                        fetch_moments(client, pg)
                    except (KeyError, LookupError, RiotAPIError) as exc:
                        fail(f"{match}: couldn't get its moments: {exc}")
                session.commit()
            pgs = [pg]
        else:
            s = require_streamer(session, streamer) if streamer else None
            pgs = games_to_render(session, s, limit)
        if not pgs:
            console.print("Nothing to render.")
            return
        console.print(f"{len(pgs)} game(s) to render:")
        for pg in pgs:
            clips = to_intervals(
                [Moment.from_dict(m) for m in pg.moments or []], position=pg.position
            )
            console.print(
                f"  {make_title(game_facts(pg, dd))}\n    [dim]{pg.match_id}: {len(clips)} clips, "
                f"about {hms(total_duration(clips))}[/dim]"
            )
        if dry_run:
            return

        for n, pg in enumerate(pgs, start=1):
            label = f"{pg.match_id} ({n}/{len(pgs)})"
            job_progress.report(f"Planning the clips of {label}", 0, None)
            columns = (
                TextColumn("{task.description}"),
                BarColumn(),
                TextColumn("{task.fields[done]}"),
                TimeElapsedColumn(),
            )
            with Progress(*columns, console=console, transient=True) as progress:
                task = progress.add_task(f"{pg.match_id} planning", total=None, done="")

                def on_progress(
                    done: float,
                    total: float,
                    task=task,
                    progress=progress,
                    match_id=pg.match_id,
                    label=label,
                ):
                    progress.update(
                        task,
                        description=f"{match_id} encoding",
                        completed=done,
                        total=total,
                        done=f"{hms(done)} / {hms(total)}",
                    )
                    job_progress.report(f"Encoding {label}", done, total)

                def on_step(what: str, task=task, progress=progress, label=label) -> None:
                    progress.update(task, description=f"{what.lower()}")
                    job_progress.report(f"{what}: {label}", 0, None)

                if preview:
                    out = settings.data_dir / "previews" / f"{pg.match_id}.mp4"
                    began = time.monotonic()
                    try:
                        plan = preview_game(
                            pg, settings, dd, out, intro=intro, outro=outro,
                            on_step=on_step, on_progress=on_progress,
                        )  # fmt: skip
                    except (RenderFailed, RenderError, CardError, OSError) as exc:
                        fail(f"{game_label(pg)}: {exc}")
                    where = out.relative_to(settings.data_dir).as_posix()
                    console.print(
                        f"[green]✓[/green] Preview → {where}"
                        f": {hms(plan.length)}, {len(plan.clips)} clips, made in "
                        f"{hms(time.monotonic() - began)}. The game's video wasn't changed."
                    )
                    return
                r = render_game(session, pg, settings, dd, on_progress, on_step)
            if r.error:
                console.print(f"[yellow]✗ {game_label(pg)}: {r.error}[/yellow]")
                continue
            speed = r.duration_s / r.encode_s if r.encode_s else 0
            moved = sum(abs(c["zero"] - pg.download.game_zero_s) > 0.05 for c in r.clips)
            moved_note = f", {moved} placed by their own clock" if moved else ""
            console.print(
                f"[green]✓[/green] {r.title}\n    → {r.path}: {hms(r.duration_s)}, "
                f"{len(r.clips)} clips{moved_note}, {size(r.size_bytes)}, encoded in "
                f"{hms(r.encode_s)} ({speed:.1f}x)"
            )


@app.command("thumbnail")
def thumbnail(match: Annotated[str, typer.Argument(help="A downloaded match")]) -> None:
    """Make a game's thumbnail again (after changing the design)."""
    settings = get_settings()
    with session_scope() as session, DataDragon(settings.data_dir / "ddragon") as dd:
        pg = downloaded_game(session, match)
        path = write_thumbnail(pg, settings, dd)
        if pg.render:
            pg.render.thumbnail_path = path.as_posix()
        console.print(f"Thumbnail: {path.as_posix()}")


@app.command("banner")
def banner(
    seed: Annotated[int, typer.Option(help="Another number places the drops differently")] = 3,
) -> None:
    """Make the YouTube channel banner (2560x1440, in the look of the video cards)."""
    settings = get_settings()
    out = settings.data_dir / "brand" / "banner.jpg"
    started = time.monotonic()
    make_banner(Fonts.in_assets(settings.assets_dir), channel_logo(settings), out, seed)
    console.print(
        f"✓ Banner → {out.relative_to(settings.data_dir).as_posix()} "
        f"({out.stat().st_size / 1e6:.1f} MB, {time.monotonic() - started:.0f} s)"
    )


@app.command("videos")
def videos(
    streamer: Annotated[str | None, typer.Option(help="Only this Twitch login")] = None,
    limit: int = 30,
) -> None:
    """List rendered videos, newest game first."""
    with session_scope() as session:
        query = (
            select(Render)
            .join(Render.player_game)
            .join(PlayerGame.match)
            .join(PlayerGame.account)
            .join(RiotAccount.streamer)
            .options(selectinload(Render.player_game).selectinload(PlayerGame.match))
            .order_by(Match.started_at.desc())
            .limit(limit)
        )
        if streamer:
            query = query.where(Streamer.twitch_login == streamer.lower())
        table = Table("Game (UTC)", "Title", "Length", "Clips", "Size", "Encoded", "File")
        for r in session.scalars(query):
            if r.status == RenderStatus.DONE:
                file = r.path
            else:
                file = f"[yellow]{r.status}[/yellow] {r.error or ''}"
            table.add_row(
                r.player_game.match.started_at.strftime("%m-%d %H:%M"),
                r.title or r.player_game.match_id,
                hms(r.duration_s) if r.duration_s else "",
                str(len(r.clips)),
                size(r.size_bytes) if r.size_bytes else "",
                f"{r.duration_s / r.encode_s:.1f}x" if r.encode_s and r.duration_s else "",
                file,
            )
        console.print(table)


def youtube_client(session) -> tuple[YouTubeAccount, YouTubeClient]:
    try:
        return yt.open_client(session, get_settings())
    except yt.NotConnected as exc:
        fail(str(exc))
        raise


def publish_note(v: YouTubeVideo) -> str:
    if v.privacy == "private" and v.publish_at:
        return f"public at {v.publish_at:%Y-%m-%d %H:%M} UTC"
    return v.privacy


@youtube_app.command("status")
def youtube_status() -> None:
    """The connected channel and the uploads."""
    with session_scope() as session:
        account = yt.current_account(session)
        if account is None:
            console.print("No channel connected: connect one on the panel's YouTube page.")
        else:
            subs = "hidden" if account.subscriber_count is None else f"{account.subscriber_count:,}"
            console.print(
                f"[bold]{account.title}[/bold] {account.handle or ''} ({account.channel_id}): "
                f"{subs} subscribers, {account.view_count or 0:,} views, "
                f"{account.video_count or 0} videos"
            )
            if account.auth_error:
                console.print(f"[red]{account.auth_error}[/red]")
        table = Table("Status", "Title", "YouTube", "Publish", "Views", "Sent")
        uploads = session.scalars(select(YouTubeVideo).order_by(YouTubeVideo.queued_at.desc()))
        for v in uploads:
            sent = f"{100 * v.sent_bytes / v.size_bytes:.0f}%" if v.size_bytes else ""
            table.add_row(
                str(v.status) + (f" [red]{v.error}[/red]" if v.error else ""),
                v.title,
                v.url or "",
                publish_note(v),
                f"{v.views:,}" if v.views is not None else "",
                sent,
            )
        console.print(table)
        ready = yt.approved_not_uploaded(session)
        if ready:
            console.print(f"{len(ready)} approved video(s) not queued yet.")


@youtube_app.command("upload")
def youtube_upload(
    match: Annotated[str | None, typer.Option(help="Only this match's video")] = None,
    limit: Annotated[int | None, typer.Option("--max", help="At most this many videos")] = None,
) -> None:
    """Upload the approved videos that aren't on YouTube yet; an interrupted one resumes."""
    settings = get_settings()
    with session_scope() as session, DataDragon(settings.data_dir / "ddragon") as dd:
        account, client = youtube_client(session)
        with client:
            try:
                new = yt.queue_approved(session, settings, account, match)
                if not match:
                    new += yt.queue_approved_shorts(session, settings, account)
            except yt.UploadProblem as exc:
                fail(str(exc))
            session.commit()
            todo = yt.to_upload(session, match)[:limit]
            if new:
                console.print(f"Queued {len(new)} approved video(s).")
            if not todo:
                console.print("Nothing to upload.")
                return
            failed = 0
            for n, v in enumerate(todo, start=1):
                console.print(f"({n}/{len(todo)}) {v.title}: {publish_note(v)}")
                try:
                    yt.upload_one(session, client, account, v, settings, dd)
                except YouTubeAuthError as exc:
                    session.rollback()
                    v.status = UploadStatus.QUEUED
                    yt.lost_access(session, account, exc)
                    fail(str(exc))
                except QuotaError as exc:
                    session.rollback()
                    v.status = UploadStatus.QUEUED
                    v.error = "Out of YouTube quota for today: the next upload job carries on"
                    session.commit()
                    fail(str(exc))
                except (YouTubeError, yt.UploadProblem, OSError, ValueError) as exc:
                    session.rollback()
                    v.status = UploadStatus.FAILED
                    v.error = yt.explain(exc)
                    session.commit()
                    failed += 1
                    console.print(f"[red]✗ {v.error}[/red]")
                    continue
                notes = []
                if v.thumbnail_error:
                    notes.append(f"[yellow]thumbnail not set: {v.thumbnail_error}[/yellow]")
                if v.playlist_id:
                    notes.append("added to the playlist")
                console.print(
                    f"[green]✓[/green] {v.url} ({publish_note(v)})"
                    + (f"\n    {'; '.join(notes)}" if notes else "")
                )
            if failed:
                raise typer.Exit(1)


@youtube_app.command("text")
def youtube_text(
    match: Annotated[str | None, typer.Option(help="Only this match's video")] = None,
    dry_run: Annotated[bool, typer.Option(help="Only list what would change")] = False,
) -> None:
    """Make the videos' titles and descriptions again (not those edited by hand) and send
    the ones that changed to YouTube."""
    from highlights.services.render import describe

    settings = get_settings()
    with session_scope() as session, DataDragon(settings.data_dir / "ddragon") as dd:
        query = select(Render).where(Render.status == RenderStatus.DONE).order_by(Render.id)
        if match:
            query = query.join(Render.player_game).where(PlayerGame.match_id == match)
        renders = list(session.scalars(query))
        remade = 0
        for r in renders:
            if r.edited_at is None:
                text = describe(r.player_game, dd)
                if text != (r.title, r.description):
                    r.title, r.description = text
                    remade += 1
        stale = [
            r.youtube
            for r in renders
            if r.youtube is not None
            and r.youtube.video_id
            and (r.youtube.title, r.youtube.description) != (r.title, r.description)
        ]
        console.print(
            f"{remade} of {len(renders)} video(s) got a new title or description; "
            f"{len(stale)} on YouTube to update."
        )
        if dry_run:
            for v in stale:
                console.print(f"  {v.title} ({v.url})")
            session.rollback()
            return
        session.commit()
        if not stale:
            return
        account, client = youtube_client(session)
        failed = 0
        with client:
            for n, v in enumerate(stale, start=1):
                job_progress.report("Updating the videos on YouTube", n - 1, len(stale))
                try:
                    yt.update_text(client, v, dd)
                except YouTubeAuthError as exc:
                    session.rollback()
                    yt.lost_access(session, account, exc)
                    fail(str(exc))
                except QuotaError as exc:
                    session.rollback()
                    fail(f"{exc} The rest can be sent tomorrow: run this again.")
                except (YouTubeError, yt.UploadProblem) as exc:
                    session.rollback()
                    failed += 1
                    console.print(f"[red]✗ {v.title}: {yt.explain(exc)}[/red]")
                    continue
                session.commit()
                console.print(f"[green]✓[/green] {v.title} ({v.url})")
        if failed:
            raise typer.Exit(1)


@youtube_app.command("stats")
def youtube_stats(
    match: Annotated[str | None, typer.Option(help="Only this match's video")] = None,
) -> None:
    """Read the channel's and the uploaded videos' statistics from YouTube."""
    with session_scope() as session:
        account, client = youtube_client(session)
        with client:
            try:
                report = yt.refresh_stats(session, client, account, match)
            except YouTubeAuthError as exc:
                session.rollback()
                yt.lost_access(session, account, exc)
                fail(str(exc))
            except (YouTubeError, QuotaError) as exc:
                fail(str(exc))
        console.print(
            f"✓ {account.title}: {account.subscriber_count or 0:,} subscribers. "
            f"{report.videos} video(s) read"
            + (f", {report.missing} gone from YouTube" if report.missing else "")
            + f"; {report.days} day(s) of analytics, {report.retention} retention curve(s), "
            f"{report.reach_reports} reach report(s) ({report.reach_rows} rows)."
        )
        for note in report.notes:
            console.print(f"  {note}")


# -- shorts ---------------------------------------------------------------------------


def short_label(s: Short) -> str:
    from highlights.models import ShortKind
    from highlights.services.shorts import play_name

    pg = s.player_game
    if s.kind == ShortKind.RECAP:
        return f"{pg.account.streamer.display_name}'s {pg.champion} game recap ({pg.match_id})"
    return (
        f"{pg.account.streamer.display_name}'s {play_name(s.kills)} on {pg.champion} "
        f"({pg.match_id} at {hms(s.t)})"
    )


@shorts_app.command("pick")
def shorts_pick(
    dry_run: Annotated[bool, typer.Option(help="Only show what would be picked")] = False,
) -> None:
    """Pick the plays to make into Shorts for the Shorts times 1 to 2 hours ahead."""
    from highlights.services.shorts import apply_short_picks, plan_short_picks

    settings = get_settings()
    with session_scope() as session:
        at = yt.now()
        report = plan_short_picks(session, settings, at)
        tz = yt.Schedule.for_shorts(settings).tz
        for s, why in report.dropped:
            console.print(f"[yellow]Given up: {short_label(s)}: {why}[/yellow]")
        for s, t in report.replanned:
            console.print(f"Late, moved to {t.astimezone(tz):%a %b %d %H:%M}: {short_label(s)}")
        extra = (
            f" and {report.free_extra} extra"
            + ("" if report.extras_used else " (left empty: not enough plays)")
            if report.free_extra
            else ""
        )
        lo, hi = (t.astimezone(tz) for t in report.window)
        console.print(
            f"Free Shorts times from {lo:%a %H:%M} to {hi:%a %H:%M}: "
            f"{report.free_regular}{extra}. Plays to pick from: {report.candidates}."
        )
        if not report.picks:
            console.print("Nothing to pick.")
        for p in report.picks:
            console.print(f"  {p.describe(tz)}  [dim]{p.game.match_id}[/dim]")
        if dry_run:
            session.rollback()
            return
        apply_short_picks(session, report, at)
        session.commit()


@shorts_app.command("make")
def shorts_make(
    limit: Annotated[int | None, typer.Option("--max", help="At most this many Shorts")] = None,
    short_id: Annotated[
        int | None, typer.Option("--id", help="Only this Short (makes it again)")
    ] = None,
    dry_run: Annotated[bool, typer.Option(help="Only list what would be made")] = False,
) -> None:
    """Make the picked Shorts, the soonest to be published first.

    Each one: download the play from the broadcast, find the webcam, render it with
    captions."""
    from highlights.services.shorts import LAYOUT_HEIGHT, make_short, shorts_to_make

    settings = get_settings()
    with (
        session_scope() as session,
        DataDragon(settings.data_dir / "ddragon") as dd,
        BroadcastReader(settings.vod_max_height) as reader,
        BroadcastReader(LAYOUT_HEIGHT) as layout_reader,
    ):
        if short_id is not None:
            one = session.get(Short, short_id)
            if one is None:
                fail(f"No Short {short_id}.")
            todo = [one]
        else:
            todo = shorts_to_make(session, limit)
        if not todo:
            console.print("Nothing to make.")
            return
        tz = yt.Schedule.for_shorts(settings).tz
        console.print(f"{len(todo)} Short(s) to make:")
        for s in todo:
            when = f"{s.slot_at.astimezone(tz):%a %b %d %H:%M}" if s.slot_at else "no time"
            console.print(f"  {when}  {short_label(s)}")
        if dry_run:
            return
        for n, s in enumerate(todo, start=1):
            label = f"{short_label(s)} ({n}/{len(todo)})"

            def on_step(what: str, label=label) -> None:
                job_progress.report(f"{what}: {label}", 0, None)
                console.print(f"  [dim]{what}...[/dim]")

            console.print(label)
            make_short(session, s, settings, dd, reader, layout_reader, on_step)
            if s.error:
                console.print(f"[yellow]✗ {s.error}[/yellow]")
                continue
            console.print(
                f"[green]✓[/green] {s.title}\n    → {s.path}: {hms(s.duration_s)}, "
                f"{size(s.size_bytes)}, made in {hms(s.make_s)}"
            )


@shorts_app.command("list")
def shorts_list(
    days: Annotated[int, typer.Option(help="Picked in the last this many days")] = 3,
) -> None:
    """The Shorts picked lately: their publish time and what became of them."""
    from highlights.services.shorts import short_state

    settings = get_settings()
    with session_scope() as session:
        at = yt.now()
        tz = yt.Schedule.for_shorts(settings).tz
        shorts = list(
            session.scalars(
                select(Short)
                .where(Short.picked_at >= at - timedelta(days=days))
                .options(selectinload(Short.youtube))
                .order_by(Short.slot_at.asc().nulls_last(), Short.id)
            )
        )
        if not shorts:
            console.print("No Shorts picked lately.")
            return
        table = Table("id", "publish", "play", "made", "state", "YouTube")
        for s in shorts:
            v = s.youtube
            table.add_row(
                str(s.id),
                f"{s.slot_at.astimezone(tz):%a %b %d %H:%M}" if s.slot_at else "—",
                short_label(s),
                s.status if s.status != "done" else hms(s.duration_s or 0),
                short_state(s, at),
                (v.url or v.status) if v else "",
            )
        console.print(table)


@app.command("discover")
@riot_errors
def discover(
    streamer: Annotated[str | None, typer.Option(help="Only this Twitch login")] = None,
    days: Annotated[int | None, typer.Option(help="Broadcasts from this many days back")] = None,
    step: Annotated[float, typer.Option(help="Seconds between clock readings")] = 180,
    rescan: Annotated[bool, typer.Option(help="Scan broadcasts again from the start")] = False,
) -> None:
    """Look for games on stream that no known account explains (unknown accounts).

    Run sync first: games it already placed are skipped.
    """
    settings = get_settings()
    since = datetime.now(UTC) - timedelta(days=days or settings.sync_lookback_days)
    with contextlib.ExitStack() as stack:
        session = stack.enter_context(session_scope())
        client = stack.enter_context(riot_client())
        reader = stack.enter_context(BroadcastReader(settings.vod_max_height))
        if streamer:
            streamers = [require_streamer(session, streamer)]
        else:
            streamers = list(
                session.scalars(
                    select(Streamer).where(Streamer.active).order_by(Streamer.twitch_login)
                )
            )
        for i, s in enumerate(streamers):
            job_progress.report(s.twitch_login, i, len(streamers))
            console.rule(s.twitch_login)
            report = discover_streamer(session, client, reader, s, since, settings, step, rescan)
            console.print(
                f"Scanned {hms(report.scanned_s)} of {report.vods} broadcast(s) outside known "
                f"games: {report.readings} clock readings, {len(report.new)} new game(s)."
            )
            for ug in report.resolved:
                console.print(
                    f"  [green]Explained[/green] the game at {hms(ug.zero_s)} in {ug.vod_id}: "
                    f"{ug.notes}"
                )
            for p in report.problems:
                console.print(f"  [yellow]{p}[/yellow]")
            still_open = [ug for ug in report.new if ug.status == UnknownStatus.OPEN]
            if still_open:
                console.print(
                    f"  [bold]{len(still_open)} unknown game(s)[/bold]: see `highlights unknown`"
                )


@unknown_app.callback(invoke_without_command=True)
def unknown_list(
    ctx: typer.Context,
    streamer: Annotated[str | None, typer.Option(help="Only this Twitch login")] = None,
    show_all: Annotated[bool, typer.Option("--all", help="Include resolved and ignored")] = False,
    limit: int = 30,
) -> None:
    """List games on stream that no known account explains (`unknown ignore ID` to hide)."""
    if ctx.invoked_subcommand:
        return
    with session_scope() as session:
        query = (
            select(UnknownGame)
            .join(Vod)
            .join(Streamer)
            .order_by(UnknownGame.started_at.desc())
            .limit(limit)
        )
        if streamer:
            query = query.where(Streamer.twitch_login == streamer.lower())
        if not show_all:
            query = query.where(UnknownGame.status == UnknownStatus.OPEN)
        rows = list(session.scalars(query))
        if not rows:
            console.print("No unknown games." if show_all else "No open unknown games.")
            return
        table = Table(
            "Id", "Streamer", "Started (UTC)", "Seen", "Watch", "Status", "Screenshots / notes"
        )
        for ug in rows:
            notes = ug.notes or ""
            if ug.status == UnknownStatus.OPEN:
                notes = "\n".join(ug.screenshots) or "none"
            table.add_row(
                str(ug.id),
                ug.vod.streamer.twitch_login,
                ug.started_at.strftime("%m-%d %H:%M"),
                f"{ug.game_seen_s / 60:.0f}+ min",
                ug.vod.link(ug.zero_s - 30),
                ug.status,
                notes,
            )
        console.print(table)
        console.print(
            "[dim]Screenshots are in the data folder. Name on the loading screen? "
            'highlights account guess LOGIN "Name" --unknown ID[/dim]'
        )


@unknown_app.command("ignore")
def unknown_ignore(
    ids: Annotated[list[int], typer.Argument(help="Unknown game ids")],
    note: Annotated[str | None, typer.Option(help="Why, e.g. 'replay'")] = None,
) -> None:
    """Hide unknown games that aren't the streamer's (replays, spectating, ...)."""
    with session_scope() as session:
        for i in ids:
            ug = session.get(UnknownGame, i)
            if ug is None:
                console.print(f"[yellow]No unknown game {i}.[/yellow]")
                continue
            ug.status = UnknownStatus.IGNORED
            ug.notes = note or ug.notes
            console.print(f"Ignoring unknown game {i}.")


@app.command("worker")
def worker() -> None:
    """Run the admin panel's jobs (and the schedule) until stopped."""
    from highlights.worker import run_worker

    run_worker()


@app.command("web")
def web(
    host: Annotated[str, typer.Option(help="Address to listen on")] = "127.0.0.1",
    port: int = 8000,
    reload: Annotated[bool, typer.Option(help="Restart when the code changes")] = False,
) -> None:
    """Serve the admin panel."""
    import uvicorn

    uvicorn.run("highlights.web.app:app", host=host, port=port, reload=reload)


@app.command("vods")
def vods(
    streamer: Annotated[str | None, typer.Option(help="Only this Twitch login")] = None,
    limit: int = 20,
) -> None:
    """List stored broadcasts, newest first."""
    with session_scope() as session:
        query = (
            select(Vod)
            .join(Streamer)
            .options(selectinload(Vod.games), selectinload(Vod.streamer))
            .order_by(Vod.started_at.desc())
            .limit(limit)
        )
        if streamer:
            query = query.where(Streamer.twitch_login == streamer.lower())
        table = Table("Started (UTC)", "Streamer", "Length", "Games", "Muted", "Title", "Id")
        for v in session.scalars(query):
            checked = sum(g.offset_source == OffsetSource.CLOCK for g in v.games)
            games_cell = f"{len(v.games)} ({checked} checked)" if v.games else "-"
            muted = sum(seg["duration"] for seg in v.muted_segments or [])
            table.add_row(
                v.started_at.strftime("%m-%d %H:%M"),
                v.streamer.twitch_login,
                hms(v.duration_s),
                games_cell,
                hms(muted) if muted else "",
                v.title[:50],
                v.id,
            )
        console.print(table)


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
            .options(
                selectinload(PlayerGame.match),
                selectinload(PlayerGame.account),
                selectinload(PlayerGame.download),
            )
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
            "In broadcast",
            "File",
            "Note",
        )
        for pg in session.scalars(query):
            m = pg.match
            if pg.moments is not None:
                clips = to_intervals(
                    [Moment.from_dict(d) for d in pg.moments], position=pg.position
                )
                hl = f"{len(clips)} clips, {total_duration(clips) / 60:.1f} min"
            else:
                hl = "-"
            if pg.vod_id and pg.vod_offset_s is not None:
                mark = "[green]✓[/green]" if pg.offset_source == OffsetSource.CLOCK else "~"
                where = f"{pg.vod_id} @{hms(pg.vod_offset_s)} {mark}"
            elif pg.placed_at:
                where = "[dim]off stream[/dim]"
            else:
                where = "[dim]not looked up[/dim]"
            d = pg.download
            if d is None:
                file = ""
            elif d.status == DownloadStatus.DONE:
                file = f"[green]✓[/green] {size(d.size_bytes)}"
            else:
                file = f"[yellow]{d.status}[/yellow]"
            notes = [pg.skip_reason or ("" if pg.score >= settings.min_score else "low score")]
            notes += [pg.vod_error or "", d.error if d and d.error else ""]
            note = "; ".join(n for n in notes if n)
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
                where,
                file,
                f"[dim]{note}[/dim]",
            )
        console.print(table)
