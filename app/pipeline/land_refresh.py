"""
pipeline/land_refresh.py
------------------------
Refresh of one land's data on demand (POST /lands/{public_id}/analyze).

This is the body that used to be written inside the endpoint (`_run_fetch` in api/lands.py), moved here
line for line so that the API's background task and the serverless worker run the very same code:
same steps, same order, same status messages. Nothing in its behaviour changed.
"""

from __future__ import annotations

import logging
from typing import Iterable, Optional


def run_land_refresh(land_id: int, sections: Iterable[str], user_id: Optional[int]) -> None:
    """Refresh the chosen sections of a land (environment, satellite, crops), then its AI insights."""
    from app.ai.land_analyst import run_ai_land_analysis
    from app.db.session import SessionLocal
    from app.pipeline.land_discovery_pipeline import refresh_environment_data
    from app.tasks.crop_task import run_crop_detection_task
    from app.tasks.sentinel_task import run_sentinel_visual_fetch

    sections = set(sections)
    uid = user_id
    local_db = SessionLocal()
    try:
        def update_progress(msg: str):
            from app.models.land import Land
            l = local_db.get(Land, land_id)
            if l:
                l.status = msg
                local_db.commit()

        if "environment" in sections:
            refresh_environment_data(
                land_id,
                local_db,
                days=30,
                update_progress=update_progress,
            )

        if "satellite" in sections:
            update_progress("Downloading visual Sentinel-2 thumbnails...")
            run_sentinel_visual_fetch(land_id, local_db, update_progress=update_progress)

        if "crops" in sections:
            # The task replaces the crop rows itself, and keeps the last answer if the data cannot be read.
            update_progress("Reading Sentinel-2 dekads and running the crop model...")
            run_crop_detection_task(land_id, local_db)

        if sections:
            update_progress("Generating AI insights via Groq Vision...")
            run_ai_land_analysis(land_id, local_db, user_id=uid)

        update_progress("active")
    except Exception as e:
        # same logger name as before the move, so the log lines read the same
        logging.getLogger("app.api.lands").exception("Background analysis failed: %s", e)
        update_progress("failed")
    finally:
        local_db.close()
