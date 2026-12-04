"""
worker.py: runs the platform's heavy work outside the API (GitHub Actions in the serverless deployment).

    python -m app.worker run-pending   # the jobs the API saved (land discovery, land refresh, AI analysis)
    python -m app.worker cycle         # the scheduler's two jobs, then the pending jobs
    python -m app.worker migrate       # tables, column additions and the admin account, as at API startup

Every job calls the same function the API runs in the background on a normal server (app/jobs RUNNERS).
A job is claimed with a row lock (FOR UPDATE SKIP LOCKED), so two workers never run it twice. A job that
raises is tried again, up to its max_attempts, then marked failed with the error. A job left "running" by a
worker that died is put back in the queue after STALE_MINUTES.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("app.worker")

STALE_MINUTES = 70          # longer than the 60-minute limit of one GitHub Actions run
TIME_BUDGET_SECONDS = 50 * 60
RETRY_DELAY_SECONDS = 30    # a failed job is tried again in the same run after this pause (network blips)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def requeue_stale(db) -> int:
    """Put back jobs left 'running' by a worker that stopped (machine lost, timeout)."""
    from app.models.job import Job

    limit = _now() - timedelta(minutes=STALE_MINUTES)
    stale = [j for j in db.query(Job).filter(Job.status == "running").all() if (_as_utc(j.started_at) or limit) <= limit]
    for job in stale:
        if job.attempts >= job.max_attempts:
            job.status = "failed"
            job.error = (job.error or "") + "\nstopped while running, no attempts left"
            job.finished_at = _now()
        else:
            job.status = "pending"
    db.commit()
    return len(stale)


def claim_next(db):
    """The oldest pending job, now marked running, or None. Locked so another worker skips it."""
    from app.models.job import Job

    job = (db.query(Job)
           .filter(Job.status == "pending")
           .order_by(Job.id)
           .with_for_update(skip_locked=True)
           .first())
    if job is None:
        db.rollback()
        return None
    job.status = "running"
    job.attempts = (job.attempts or 0) + 1
    job.started_at = _now()
    db.commit()
    return job


def run_one(db, job) -> bool:
    """Run one claimed job with the platform's own function. True when it finished without raising."""
    from app.jobs import RUNNERS

    t0 = time.time()
    try:
        outcome = RUNNERS[job.kind](**(job.payload or {}))
    except Exception:
        error = traceback.format_exc(limit=8)[-4000:]
        db.refresh(job)
        job.error = error
        if job.attempts >= job.max_attempts:
            job.status = "failed"
            job.finished_at = _now()
        else:
            job.status = "pending"
        db.commit()
        logger.error("job %s (%s) failed, attempt %s of %s", job.id, job.kind, job.attempts, job.max_attempts)
        return False
    db.refresh(job)
    if isinstance(outcome, str) and outcome.lower().startswith("failed"):
        # the platform caught its own error and marked the land failed (the user sees that, as always);
        # not retried: the platform already decided, and a discovery takes minutes
        job.status = "failed"
        job.error = f"the platform marked the land '{outcome}'; the reason is in this run's log"
        job.finished_at = _now()
        db.commit()
        logger.error("job %s (%s): land marked '%s'", job.id, job.kind, outcome)
        return False
    job.status = "done"
    job.error = None
    job.finished_at = _now()
    db.commit()
    logger.info("job %s (%s) done in %.0f s", job.id, job.kind, time.time() - t0)
    return True


def run_pending(budget_seconds: float = TIME_BUDGET_SECONDS) -> dict:
    """Run pending jobs until none is left or the time budget is used."""
    from app.db.session import SessionLocal

    started = time.time()
    summary = {"requeued": 0, "done": 0, "failed_attempts": 0}
    db = SessionLocal()
    try:
        from app.models.job import Job

        database = db.get_bind().url.database                 # the name only, never the address or password
        waiting = db.query(Job).filter(Job.status == "pending").count()
        logger.info("database %s: %s job(s) waiting", database, waiting)
        summary["requeued"] = requeue_stale(db)
        while time.time() - started < budget_seconds:
            job = claim_next(db)
            if job is None:
                break
            if run_one(db, job):
                summary["done"] += 1
            else:
                summary["failed_attempts"] += 1
                time.sleep(RETRY_DELAY_SECONDS)
    finally:
        db.close()
    return summary


def run_cycle() -> dict:
    """The scheduler's two jobs, exactly as app/scheduler/runner.py runs them, then the pending jobs."""
    from app.scheduler import jobs as scheduled

    scheduled.run_land_monitoring_cycle()
    scheduled.run_ai_analysis_cycle()
    return run_pending()


def run_migrate() -> None:
    """Tables, column additions and the admin account: the API's own startup function."""
    from sqlalchemy import inspect

    from app.db.session import get_engine
    from app.main import create_tables

    create_tables()
    # create_tables stays silent when the database cannot be reached (as at API startup), so check here
    missing = {"users", "lands", "jobs"} - set(inspect(get_engine()).get_table_names())
    if missing:
        raise RuntimeError(f"migrate: tables still missing after migration: {sorted(missing)}")


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="python -m app.worker")
    parser.add_argument("task", choices=["run-pending", "cycle", "migrate"])
    args = parser.parse_args(argv)
    if args.task == "migrate":
        run_migrate()
        print("migrate: done")
        return 0
    summary = run_cycle() if args.task == "cycle" else run_pending()
    print(f"{args.task}: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
