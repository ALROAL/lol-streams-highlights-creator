"""Jobs: commands the admin panel asks the worker to run, as `highlights <args>`.

Only the commands listed here can be run, with checked values. Each command belongs to a
lane, and the worker runs one job per lane at a time: a render doesn't wait for a sync,
but two renders never compete for the CPU and two Riot-heavy jobs never share the rate
limit. A job can wait for another one to finish (the steps of a pipeline run in order);
it runs even if that one failed, since every step also works on what earlier runs left.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, aliased

from highlights.models import Job, JobStatus

FINISHED = (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED)
LOGIN_RE = r"[A-Za-z0-9_][A-Za-z0-9_-]{0,39}"  # Twitch login or Kick channel
MATCH_RE = r"[A-Z0-9]{2,5}_\d{5,14}"
TAG_RE = r"[^#\s][^#]{0,4}"


class JobError(ValueError):
    pass


@dataclass(frozen=True)
class Option:
    name: str  # form field; the CLI option is --name unless positional
    kind: str  # "str", "int", "bool" or "list" (comma separated in the form)
    label: str
    help: str = ""
    positional: bool = False
    required: bool = False
    pattern: str | None = None  # for str and list items
    streamer_choice: bool = False  # the panel offers the streamers as choices


@dataclass(frozen=True)
class Command:
    name: str  # "sync", "account guess"
    lane: str
    title: str
    help: str
    options: tuple[Option, ...] = ()
    fixed_args: tuple[str, ...] = ()

    @property
    def words(self) -> list[str]:
        return self.name.split()


STREAMER = Option(
    "streamer",
    "str",
    "Streamer",
    "All active streamers if empty",
    pattern=LOGIN_RE,
    streamer_choice=True,
)
DAYS = Option("days", "int", "Days back", "Default: the lookback setting")
MAX = Option("max", "int", "At most", "Games, newest first")
MATCH = Option("match", "str", "Match id", "Only this game, e.g. EUW1_8063377542", pattern=MATCH_RE)

COMMANDS: dict[str, Command] = {
    c.name: c
    for c in [
        Command(
            "sync",
            "riot",
            "Sync",
            "Fetch recent games from Riot, find them in the broadcasts and check their "
            "position with the in-game clock.",
            (STREAMER, DAYS),
        ),
        Command(
            "discover",
            "riot",
            "Discover",
            "Read the in-game clock in the parts of the broadcasts no known game explains, "
            "to find games of accounts we don't know about.",
            (
                STREAMER,
                DAYS,
                Option("rescan", "bool", "Scan again from the start"),
            ),
        ),
        Command(
            "pick",
            "pick",
            "Pick",
            "Choose the games to make into videos for the free publish times of the next "
            "12 hours: the newest, keeping the mix of streamers and roles.",
        ),
        Command(
            "shorts pick",
            "pick",
            "Pick Shorts",
            "Choose the plays to make into Shorts for the free Shorts times of the next 12 "
            "hours: triple kills or more, and double kills in the first 9 minutes, from any "
            "recent game on stream.",
        ),
        Command(
            "shorts make",
            "render",
            "Make Shorts",
            "Make the picked Shorts: download the play from the broadcast, find the webcam "
            "and render it with captions.",
            (
                MAX,
                Option("id", "int", "Short id", "Only this Short (makes it again)"),
            ),
        ),
        Command(
            "download",
            "download",
            "Download",
            "Download the picked games from the broadcasts (a match id downloads any game).",
            (STREAMER, MAX, MATCH),
        ),
        Command(
            "render",
            "render",
            "Render",
            "Make the videos of the picked, downloaded games (a match id renders it again).",
            (STREAMER, MAX, MATCH),
        ),
        Command(
            "youtube upload",
            "upload",
            "Upload to YouTube",
            "Upload the approved videos and Shorts that aren't on YouTube yet, scheduled as "
            "the YouTube and Shorts settings say, with their thumbnails.",
            (MATCH, MAX),
        ),
        Command(
            "youtube text",
            "youtube",
            "Update the texts on YouTube",
            "Make the videos' titles and descriptions again (not those edited by hand) and "
            "send the ones that changed to the videos on YouTube (50 units of quota each).",
            (MATCH,),
        ),
        Command(
            "youtube stats",
            "youtube",
            "YouTube statistics",
            "Read the channel's and the uploaded videos' statistics: views, watch time, "
            "retention, thumbnail impressions and click rate.",
        ),
        Command(
            "account guess",
            "riot",
            "Find an account",
            "Look for a Riot account by a name seen on stream, trying common tags.",
            (
                Option(
                    "login",
                    "str",
                    "Streamer",
                    positional=True,
                    required=True,
                    pattern=LOGIN_RE,
                    streamer_choice=True,
                ),
                Option("name", "str", "Name seen on stream", positional=True, required=True),
                Option(
                    "tag",
                    "list",
                    "Tags to try",
                    "Comma separated; common ones if empty",
                    pattern=TAG_RE,
                ),
                Option("unknown", "int", "Unknown game id", "Link it if it played that game"),
            ),
        ),
        Command(
            "cleanup",
            "files",
            "Clean up",
            "Delete what isn't needed any more: downloads of uploaded videos, videos that are "
            "public on YouTube, and anything older than the storage setting.",
        ),
        Command(
            "seed",
            "riot",
            "Load streamers file",
            "Add the streamers and accounts listed in config/streamers.toml.",
            fixed_args=("config/streamers.toml",),
        ),
    ]
}


def _value(option: Option, raw: Any) -> Any:
    """A form value, checked. None if empty."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if option.required:
            raise JobError(f"{option.label} is required")
        return None
    if option.kind == "bool":
        return raw in (True, "1", "on", "true", "yes")
    if option.kind == "int":
        try:
            n = int(str(raw).strip())
        except ValueError:
            raise JobError(f"{option.label} must be a whole number") from None
        if n < 0:
            raise JobError(f"{option.label} can't be negative")
        return n
    if option.kind == "list":
        items = raw if isinstance(raw, list) else str(raw).split(",")
        items = [i.strip() for i in items if i.strip()]
        for item in items:
            if option.pattern and not re.fullmatch(option.pattern, item):
                raise JobError(f"{option.label}: {item!r} isn't valid")
        return items or None
    text = str(raw).strip()
    if len(text) > 64 or (option.pattern and not re.fullmatch(option.pattern, text)):
        raise JobError(f"{option.label}: {text!r} isn't valid")
    return text


def build_args(command: Command, values: dict[str, Any]) -> list[str]:
    """`highlights` arguments for a command and the values from the panel's form."""
    options: list[str] = []
    positionals: list[str] = []
    for opt in command.options:
        value = _value(opt, values.get(opt.name))
        if value is None or value is False:
            continue
        if opt.positional:
            positionals.append(str(value))
        elif opt.kind == "bool":
            options.append(f"--{opt.name}")
        elif opt.kind == "list":
            for item in value:
                options += [f"--{opt.name}", item]
        else:
            options += [f"--{opt.name}", str(value)]
    # After "--" nothing is taken for an option, even a name starting with "-".
    tail = [*positionals, *command.fixed_args]
    return [*command.words, *options, *(["--", *tail] if tail else [])]


def enqueue(
    session: Session,
    command: str,
    values: dict[str, Any] | None = None,
    *,
    source: str = "panel",
    after: Job | None = None,
) -> Job:
    spec = COMMANDS.get(command)
    if spec is None:
        raise JobError(f"Unknown command {command!r}")
    job = Job(
        command=command,
        args=build_args(spec, values or {}),
        lane=spec.lane,
        status=JobStatus.QUEUED,
        source=source,
        after=after,
        log="",
        cancel_requested=False,
    )
    session.add(job)
    session.flush()
    return job


def enqueue_pipeline(
    session: Session,
    steps: list[str],
    values: dict[str, Any] | None = None,
    *,
    source: str = "panel",
) -> list[Job]:
    """The steps as jobs that run one after the other. `values` go to the steps that take
    them (e.g. a streamer)."""
    jobs: list[Job] = []
    for step in steps:
        spec = COMMANDS[step]
        names = {o.name for o in spec.options}
        step_values = {k: v for k, v in (values or {}).items() if k in names}
        jobs.append(
            enqueue(session, step, step_values, source=source, after=jobs[-1] if jobs else None)
        )
    return jobs


def rerun(session: Session, job: Job) -> Job:
    copy = Job(
        command=job.command,
        args=list(job.args),
        lane=job.lane,
        status=JobStatus.QUEUED,
        source="panel",
        log="",
        cancel_requested=False,
    )
    session.add(copy)
    session.flush()
    return copy


def claim(session: Session, busy_lanes: set[str]) -> Job | None:
    """The oldest queued job that may start now (its lane is free and the job it waits
    for has finished), locked so that no other worker takes it."""
    before = aliased(Job)
    query = (
        select(Job)
        .outerjoin(before, Job.after_id == before.id)
        .where(
            Job.status == JobStatus.QUEUED,
            or_(Job.after_id.is_(None), before.status.in_(FINISHED)),
        )
        .order_by(Job.id)
        .limit(1)
        .with_for_update(of=Job, skip_locked=True)
    )
    if busy_lanes:
        query = query.where(Job.lane.not_in(busy_lanes))
    return session.scalar(query)


def _waiting_on(session: Session, job: Job) -> list[Job]:
    """Queued jobs that wait for this one, directly or not."""
    found: list[Job] = []
    frontier = [job.id]
    while frontier:
        nxt = list(
            session.scalars(
                select(Job).where(Job.after_id.in_(frontier), Job.status == JobStatus.QUEUED)
            )
        )
        found += nxt
        frontier = [j.id for j in nxt]
    return found


def cancel(session: Session, job: Job) -> None:
    """Cancel a job and the jobs waiting for it. A running one is stopped by the worker."""
    now = datetime.now(UTC)
    for j in [job, *_waiting_on(session, job)]:
        if j.status == JobStatus.QUEUED:
            j.status = JobStatus.CANCELLED
            j.finished_at = now
        elif j.status == JobStatus.RUNNING:
            j.cancel_requested = True


def command_line(job: Job) -> str:
    """The job as it would be typed in a terminal."""
    return "highlights " + " ".join(f'"{a}"' if (" " in a or not a) else a for a in job.args)
