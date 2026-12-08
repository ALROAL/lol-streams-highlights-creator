"""The worker: runs the admin panel's jobs and starts scheduled pipeline runs.

Each job runs as `highlights <args>` in its own process group, so that it can be stopped
(with the ffmpeg processes it started) and so that a crash can't take the worker down.
Its output becomes the job's log, its progress lines the job's progress bar. One job per
lane runs at a time (see services/jobs.py).
"""

import contextlib
import logging
import os
import queue
import signal
import socket
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, inspect, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import OperationalError

from highlights import progress
from highlights.config import load_settings
from highlights.db import get_engine, session_scope
from highlights.models import AppSetting, Job, JobStatus, YouTubeAccount
from highlights.services.jobs import claim, enqueue_pipeline

log = logging.getLogger(__name__)

POLL_S = 1.0
HEARTBEAT_KEY = "_worker"
HEARTBEAT_EVERY_S = 5.0
SCHEDULE_EVERY_S = 60.0
LOG_LIMIT = 1_000_000  # characters of output kept per job
STOP_GRACE_S = 15.0  # after SIGTERM, before SIGKILL


class Running:
    """A job's process and the output it has printed since the last look."""

    def __init__(self, job: Job) -> None:
        self.job_id = job.id
        self.lane = job.lane
        env = os.environ | {progress.ENV: "1", "COLUMNS": "140", "PYTHONUNBUFFERED": "1"}
        self.proc = subprocess.Popen(
            ["highlights", *job.args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
            bufsize=1,
            env=env,
            start_new_session=True,  # its own process group, ffmpeg children included
        )
        self.lines: queue.SimpleQueue[str] = queue.SimpleQueue()
        self.logged = 0
        self.progress: dict | None = None
        self.stop_sent_at: float | None = None
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.put(line)

    def drain(self) -> tuple[str, dict | None]:
        """New output (without progress lines) and the latest progress."""
        text: list[str] = []
        latest = None
        while True:
            try:
                line = self.lines.get_nowait()
            except queue.Empty:
                break
            p = progress.parse(line)
            if p is not None:
                latest = self.progress = p
            elif self.logged < LOG_LIMIT:
                text.append(line)
                self.logged += len(line)
                if self.logged >= LOG_LIMIT:
                    text.append("\n[The rest of the output is not kept: it was too long.]\n")
        return "".join(text), latest

    def stop(self) -> None:
        """SIGTERM first (the command records what it was doing), SIGKILL if it lingers."""
        now = time.monotonic()
        sig = signal.SIGTERM
        if self.stop_sent_at is None:
            self.stop_sent_at = now
        elif now - self.stop_sent_at > STOP_GRACE_S:
            sig = signal.SIGKILL
        else:
            return
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self.proc.pid, sig)

    @property
    def finished(self) -> bool:
        return self.proc.poll() is not None


class Worker:
    def __init__(self, poll_s: float = POLL_S) -> None:
        self.poll_s = poll_s
        self.running: dict[int, Running] = {}
        self.stopping = threading.Event()
        self._last_heartbeat = 0.0
        self._last_schedule = 0.0

    # -- life cycle -------------------------------------------------------------------

    def wait_for_database(self) -> None:
        """Until the database is up and has the jobs table (the panel migrates it)."""
        while not self.stopping.is_set():
            try:
                if inspect(get_engine()).has_table("jobs"):
                    return
                log.info("Waiting for the database to be migrated...")
            except OperationalError:
                log.info("Waiting for the database...")
            self.stopping.wait(3)

    def recover(self) -> None:
        """Jobs left running by a worker that stopped can't be followed any more."""
        with session_scope() as session:
            for job in session.scalars(select(Job).where(Job.status == JobStatus.RUNNING)):
                job.status = JobStatus.FAILED
                job.finished_at = datetime.now(UTC)
                job.log += "\n[The worker stopped while this job was running.]\n"

    def run(self) -> None:
        signal.signal(signal.SIGTERM, lambda *_: self.stopping.set())
        signal.signal(signal.SIGINT, lambda *_: self.stopping.set())
        self.wait_for_database()
        self.recover()
        log.info("Worker started")
        while not self.stopping.is_set():
            try:
                self.tick()
            except OperationalError as exc:
                log.warning("Database unavailable: %s", str(exc).splitlines()[0])
            self.stopping.wait(self.poll_s)
        self.shutdown()

    def shutdown(self) -> None:
        log.info("Stopping %d running job(s)", len(self.running))
        deadline = time.monotonic() + STOP_GRACE_S + 5
        while self.running and time.monotonic() < deadline:
            for r in self.running.values():
                r.stop()
            self.follow(stopped_by_worker=True)
            time.sleep(0.5)

    # -- one round ----------------------------------------------------------------------

    def tick(self) -> None:
        now = time.monotonic()
        if now - self._last_schedule >= SCHEDULE_EVERY_S:
            self._last_schedule = now
            self.schedule()
        self.start_jobs()
        self.follow()
        if now - self._last_heartbeat >= HEARTBEAT_EVERY_S:
            self._last_heartbeat = now
            self.heartbeat()

    def start_jobs(self) -> None:
        with session_scope() as session:
            busy = {r.lane for r in self.running.values()}
            while (job := claim(session, busy)) is not None:
                job.status = JobStatus.RUNNING
                job.started_at = datetime.now(UTC)
                try:
                    self.running[job.id] = Running(job)
                    log.info("Job %d started: highlights %s", job.id, " ".join(job.args))
                except OSError as exc:
                    job.status = JobStatus.FAILED
                    job.finished_at = datetime.now(UTC)
                    job.log = f"Could not start: {exc}\n"
                session.commit()
                busy.add(job.lane)

    def follow(self, stopped_by_worker: bool = False) -> None:
        """Save new output and progress, pass on cancel requests, record finished jobs."""
        if not self.running:
            return
        with session_scope() as session:
            cancelled = set(
                session.scalars(
                    select(Job.id).where(Job.id.in_(self.running), Job.cancel_requested)
                )
            )
            for job_id, r in list(self.running.items()):
                if job_id in cancelled:
                    r.stop()
                finished = r.finished
                if finished:
                    r.reader.join(timeout=5)  # the last lines may still be in the pipe
                text, latest = r.drain()
                values: dict = {}
                if text:
                    values["log"] = Job.log + text
                if latest is not None:
                    values["progress"] = latest
                if finished:
                    code = r.proc.returncode
                    values["exit_code"] = code
                    values["finished_at"] = datetime.now(UTC)
                    if job_id in cancelled:
                        values["status"] = JobStatus.CANCELLED
                    elif code == 0:
                        values["status"] = JobStatus.DONE
                        if r.progress and r.progress.get("total"):  # show a full bar
                            values["progress"] = r.progress | {"done": r.progress["total"]}
                    else:
                        values["status"] = JobStatus.FAILED
                        if stopped_by_worker:
                            values["log"] = Job.log + text + "\n[Stopped: the worker shut down.]\n"
                    del self.running[job_id]
                    log.info("Job %d finished: %s (exit code %s)", job_id, values["status"], code)
                if values:
                    session.execute(update(Job).where(Job.id == job_id).values(**values))

    def heartbeat(self) -> None:
        value = {
            "at": datetime.now(UTC).isoformat(),
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "running": sorted(self.running),
        }
        with session_scope() as session:
            stmt = insert(AppSetting).values(key=HEARTBEAT_KEY, value=value)
            session.execute(
                stmt.on_conflict_do_update(
                    index_elements=[AppSetting.key],
                    set_={"value": stmt.excluded.value, "updated_at": func.now()},
                )
            )

    def schedule(self) -> None:
        """Start a pipeline run when the schedule says one is due."""
        settings = load_settings()
        if settings.schedule_hours <= 0 or not settings.schedule_steps:
            return
        with session_scope() as session:
            scheduled = select(Job).where(Job.source == "schedule")
            active = session.scalar(
                select(func.count()).select_from(
                    scheduled.where(
                        Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING])
                    ).subquery()
                )
            )
            if active:
                return
            last = session.scalar(select(func.max(Job.created_at)).where(Job.source == "schedule"))
            due = last is None or datetime.now(UTC) - last >= timedelta(
                hours=settings.schedule_hours
            )
            steps = settings.schedule_steps
            if session.scalar(select(func.count()).select_from(YouTubeAccount)) == 0:
                steps = [s for s in steps if not s.startswith("youtube")]  # not connected yet
            if due and steps:
                jobs = enqueue_pipeline(session, steps, source="schedule")
                log.info("Scheduled run: jobs %s", ", ".join(str(j.id) for j in jobs))


def run_worker() -> None:
    Worker().run()
