"""
jobs: heavy work of a request, run by the worker instead of the API (serverless deployment only).

    if jobs.runner_mode() == "github":
        jobs.enqueue("land_refresh", land_id=2, sections=[...], user_id=3)
    else:
        background_tasks.add_task(...)          # the API's own line, unchanged

JOB_RUNNER unset (laptop, Docker server): the API keeps its own BackgroundTasks lines, untouched.
JOB_RUNNER=github: the job is saved in the `jobs` table and GitHub Actions is asked to run the worker
(app/worker.py), which calls the same function with the same arguments. If the request to GitHub fails the
job is not lost: the worker's scheduled run picks it up.

The functions are imported only when a job runs, so the API never loads the model libraries.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable

import httpx

logger = logging.getLogger(__name__)


def land_status(land_id: int) -> str | None:
    """The land's status as the platform left it ("active", "failed ...")."""
    from app.db.session import SessionLocal
    from app.models.land import Land

    db = SessionLocal()
    try:
        land = db.get(Land, land_id)
        return str(land.status) if land is not None and land.status is not None else None
    finally:
        db.close()


# The discovery and refresh functions catch their own errors and mark the land "failed" (that is how the
# user sees it, unchanged). They return the land's status so the worker can record the job as failed too.
def _land_discovery(land_id: int) -> str | None:
    from app.pipeline.land_discovery_pipeline import run_in_session

    run_in_session(land_id)
    return land_status(land_id)


def _land_refresh(land_id: int, sections: list[str], user_id: int | None) -> str | None:
    from app.pipeline.land_refresh import run_land_refresh

    run_land_refresh(land_id, sections, user_id)
    return land_status(land_id)


def _ai_analysis(land_id: int, user_id: int, land_public_id: str) -> None:
    from app.api.ai import _run_analysis_background

    _run_analysis_background(land_id=land_id, user_id=user_id, land_public_id=land_public_id)


RUNNERS: dict[str, Callable[..., str | None]] = {
    "land_discovery": _land_discovery,
    "land_refresh": _land_refresh,
    "ai_analysis": _ai_analysis,
}


def runner_mode() -> str:
    return "github" if os.environ.get("JOB_RUNNER", "").strip().lower() == "github" else "local"


def enqueue(kind: str, **payload: Any) -> int:
    """Save the job and ask GitHub Actions to run the worker. Returns the job id."""
    if kind not in RUNNERS:
        raise ValueError(f"unknown job kind: {kind}")
    from app.db.session import SessionLocal
    from app.models.job import Job

    db = SessionLocal()
    try:
        job = Job(kind=kind, payload=payload, status="pending")
        db.add(job)
        db.commit()
        job_id = int(job.id)
    finally:
        db.close()
    trigger_worker()
    return job_id


def trigger_worker() -> bool:
    """Ask GitHub Actions to run the worker now. A failure is logged, never raised: the job stays pending."""
    # values pasted into a host's settings can carry spaces or a Windows line end ("\r")
    token = os.environ.get("GITHUB_DISPATCH_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_WORKER_REPO", "").strip()
    workflow = os.environ.get("GITHUB_WORKER_WORKFLOW", "").strip() or "worker.yml"
    ref = os.environ.get("GITHUB_WORKER_REF", "").strip() or "main"
    if not token or not repo:
        logger.warning("jobs: GITHUB_DISPATCH_TOKEN or GITHUB_WORKER_REPO is missing; the scheduled run will pick the job up")
        return False
    try:
        r = httpx.post(
            f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"},
            json={"ref": ref, "inputs": {"task": "run-pending"}},
            timeout=10,
        )
        if r.status_code == 204:
            return True
        logger.warning("jobs: GitHub answered %s when asked to run the worker", r.status_code)
    except Exception as exc:  # never fail the user's request: the job is saved, the scheduled run takes it
        logger.warning("jobs: could not ask GitHub to run the worker: %s", type(exc).__name__)
    return False
