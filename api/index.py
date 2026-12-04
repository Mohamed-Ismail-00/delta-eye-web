"""
api/index.py on Vercel: the platform's own FastAPI app, unchanged, as one Python function.

vercel.json sends every /api/... request here; FastAPI still sees the original path, so the
routes (/api/health, /api/v1/...) are the same as in Docker. Heavy analysis never runs here:
with JOB_RUNNER=github it becomes a job that the GitHub Actions worker runs.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # the folder that holds app/
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.main import app  # noqa: E402,F401
