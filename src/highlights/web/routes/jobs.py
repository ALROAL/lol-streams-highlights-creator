"""Jobs: run commands through the worker, follow them, stop them, run them again."""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select

from highlights.config import PIPELINE_STEPS
from highlights.models import Job, JobStatus
from highlights.services.jobs import (
    COMMANDS,
    JobError,
    cancel,
    command_line,
    enqueue,
    enqueue_pipeline,
    rerun,
)
from highlights.web.deps import SessionDep, get_or_404, streamer_logins
from highlights.web.templating import back, redirect, render

router = APIRouter(prefix="/jobs")

PAGE = 50
LIVE_LOG_CHARS = 200_000
FILTERS = {
    "all": None,
    "active": [JobStatus.QUEUED, JobStatus.RUNNING],
    "failed": [JobStatus.FAILED],
    "done": [JobStatus.DONE],
}


def problems(job: Job) -> int:
    """Items a command reported as failed (lines starting with ✗)."""
    return sum(1 for line in job.log.splitlines() if line.lstrip().startswith("✗"))


@router.get("", response_class=HTMLResponse)
def jobs_page(request: Request, session: SessionDep, show: str = "all", page: int = 1):
    query = select(Job)
    if FILTERS.get(show):
        query = query.where(Job.status.in_(FILTERS[show]))
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = max(1, page)
    jobs = list(
        session.scalars(query.order_by(Job.id.desc()).limit(PAGE).offset((page - 1) * PAGE))
    )
    return render(
        request,
        "jobs/list.html",
        title="Jobs",
        jobs=jobs,
        show=show,
        filters=FILTERS,
        page=page,
        pages=max(1, -(-total // PAGE)),
        total=total,
        commands=COMMANDS,
        steps=PIPELINE_STEPS,
        logins=streamer_logins(session),
        any_active=any(j.status in (JobStatus.QUEUED, JobStatus.RUNNING) for j in jobs),
    )


@router.get("/recent", response_class=HTMLResponse)
def recent(request: Request, session: SessionDep):
    jobs = list(session.scalars(select(Job).order_by(Job.id.desc()).limit(8)))
    return render(request, "jobs/_table.html", jobs=jobs)


@router.post("")
async def run(request: Request, session: SessionDep):
    form = await request.form()
    command = str(form.get("command", ""))
    spec = COMMANDS.get(command)
    values = {opt.name: form.get(opt.name) for opt in spec.options} if spec else {}
    try:
        job = enqueue(session, command, values)
    except JobError as exc:
        return redirect(request, back(request, "/jobs"), err=str(exc))
    session.commit()
    return redirect(request, f"/jobs/{job.id}", ok=f"Queued: {command_line(job)}")


@router.post("/pipeline")
async def run_pipeline(request: Request, session: SessionDep):
    form = await request.form()
    steps = [s for s in PIPELINE_STEPS if s in form.getlist("steps")]
    if not steps:
        return redirect(request, back(request, "/jobs"), err="Pick at least one step")
    try:
        jobs = enqueue_pipeline(session, steps, {"streamer": form.get("streamer") or None})
    except JobError as exc:
        return redirect(request, back(request, "/jobs"), err=str(exc))
    session.commit()
    return redirect(
        request, "/jobs?show=active", ok=f"Queued {len(jobs)} jobs: {' → '.join(steps)}"
    )


@router.get("/{job_id}", response_class=HTMLResponse)
def job_page(request: Request, session: SessionDep, job_id: int):
    job = get_or_404(session, Job, job_id)
    return render(
        request,
        "jobs/detail.html",
        title=f"Job {job.id}",
        job=job,
        cmd=command_line(job),
        problems=problems(job),
        log=job.log,
        log_cut=False,
    )


@router.get("/{job_id}/live", response_class=HTMLResponse)
def job_live(request: Request, session: SessionDep, job_id: int):
    job = get_or_404(session, Job, job_id)
    log = job.log
    cut = len(log) > LIVE_LOG_CHARS and not job.finished
    if cut:
        log = log[-LIVE_LOG_CHARS:]
    return render(
        request,
        "jobs/_live.html",
        job=job,
        cmd=command_line(job),
        problems=problems(job),
        log=log,
        log_cut=cut,
    )


@router.post("/{job_id}/cancel")
def cancel_job(request: Request, session: SessionDep, job_id: int):
    job = get_or_404(session, Job, job_id)
    if job.finished:
        return redirect(request, back(request, f"/jobs/{job_id}"), err="It has already finished")
    cancel(session, job)
    session.commit()
    msg = "Stopping…" if job.status == JobStatus.RUNNING else "Cancelled"
    return redirect(request, back(request, f"/jobs/{job_id}"), ok=msg)


@router.post("/{job_id}/rerun")
def rerun_job(request: Request, session: SessionDep, job_id: int):
    job = get_or_404(session, Job, job_id)
    copy = rerun(session, job)
    session.commit()
    return redirect(request, f"/jobs/{copy.id}", ok=f"Queued again as job {copy.id}")
