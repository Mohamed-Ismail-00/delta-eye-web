"""ORM for `jobs`: heavy work waiting for, or done by, the background worker.

Used only when JOB_RUNNER=github (the serverless deployment): the API stores a row here and the worker
(app/worker.py, run by GitHub Actions) runs the same function the API would have run in the background.
On a laptop or a normal server JOB_RUNNER is unset and this table stays empty.
"""

from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB

from app.models.user import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Job(Base):
    __tablename__ = "jobs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    kind = Column(String(40), nullable=False)                     # land_discovery, land_refresh, ai_analysis
    payload = Column(JSONB, nullable=False, default=dict)          # the keyword arguments of the function
    status = Column(String(16), nullable=False, default="pending", index=True)  # pending, running, done, failed
    attempts = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=3)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
