"""Progress of a command run by the worker, for the admin panel.

When the worker runs a command it sets HIGHLIGHTS_JOB; the command then prints lines like
`@@progress {"label": ..., "done": 3, "total": 10}`, which the worker turns into the
job's progress bar instead of adding them to its log. In a terminal nothing is printed.
"""

import json
import os
import signal
import time

PREFIX = "@@progress "
ENV = "HIGHLIGHTS_JOB"
_last = 0.0


def in_job() -> bool:
    return bool(os.environ.get(ENV))


def exit_on_sigterm() -> None:
    """In a job, make Cancel (SIGTERM) raise SystemExit instead of killing the process
    outright, so half-written files are removed and open transactions roll back."""
    if not in_job():
        return

    def stop(signum: int, _frame: object) -> None:
        print("\n[Cancelled.]", flush=True)
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, stop)


def report(label: str, done: float, total: float | None = None) -> None:
    """At most one line a second, but always the last one."""
    global _last
    if not in_job():
        return
    now = time.monotonic()
    if now - _last < 1 and (total is None or done < total):
        return
    _last = now
    line = json.dumps({"label": label, "done": round(done, 1), "total": total})
    print(PREFIX + line, flush=True)


def parse(line: str) -> dict | None:
    if not line.startswith(PREFIX):
        return None
    try:
        data = json.loads(line[len(PREFIX) :])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
