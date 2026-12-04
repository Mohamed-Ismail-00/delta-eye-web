"""
Crop of a land from the trained crop model (ml/models/06_final_evaluation.ipynb).

  1. Season: the one the platform classifies today (s2_dekads.choose_season).
  2. Dekads of the field, made exactly as the training data (s2_dekads.field_dekads); the raw
     values of each scene are cached per land, so an update reads only the new scenes.
  3. The model (crop_model.classify_field): crop, confidence and status.
  4. Too early in the season for an answer: the season before is classified as well, and its
     answer is shown, with the date the current season gets its first answer.
  5. Stored: one crop zone with the answer (crop_zones), the field's index values per dekad
     (land_crops, for the charts) and a provenance record.

No made-up data: when the model is missing or the satellite data cannot be read, nothing is
replaced and the reason is logged.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from sqlalchemy.orm import Session

from app.crops import crop_model, s2_dekads
from app.cv import indices
from app.cv import ndvi as ndvi_engine
from app.lands import repository
from app.trust.provenance_service import ProvenanceService
from app.trust.types import DetectionMethod, TrustTier

logger = logging.getLogger(__name__)

CACHE_DIR = Path(os.environ.get("CROP_CACHE_DIR", "/data/cache/crop"))
SOURCE_NAME = "Sentinel-2 L2A dekads (Planetary Computer)"
ANSWERED = {"ok", "uncertain", "not_cropland"}          # statuses that name a class


def field_ring(land) -> list | None:
    """Border of the land as a lon/lat ring, or a square of its area around its centre."""
    polygon = land.boundary_polygon or {}
    if polygon.get("coordinates"):
        return [[float(x), float(y)] for x, y in polygon["coordinates"][0]]
    if land.latitude is None or land.longitude is None:
        return None
    lat, lon = float(land.latitude), float(land.longitude)
    half_m = (float(land.area_hectares or 1.0) * 10_000) ** 0.5 / 2
    dlat = half_m / 111_320
    dlon = half_m / (111_320 * np.cos(np.radians(lat)))
    return [[lon - dlon, lat - dlat], [lon + dlon, lat - dlat], [lon + dlon, lat + dlat],
            [lon - dlon, lat + dlat], [lon - dlon, lat - dlat]]


def first_answer_date(season: str, start_year: int, min_dekads: int) -> date:
    """The day the season has min_dekads finished dekads (the model answers from then)."""
    first, last = s2_dekads.season_bounds(season, start_year)
    return s2_dekads.dekad_bounds(first, last)[min_dekads - 1][1] + timedelta(days=1)


def season_label(season: str, start_year: int) -> str:
    return f"{season.capitalize()} {start_year}" + (f"/{start_year + 1}" if season == "winter" else "")


def ring_area(ring: list) -> str | None:
    """Training district of the field (by the centre of its bounding box), or None."""
    lons, lats = [p[0] for p in ring], [p[1] for p in ring]
    return crop_model.training_area((min(lons) + max(lons)) / 2, (min(lats) + max(lats)) / 2)


def classify_season(ring: list, season: str, start_year: int, today: date, models: dict, cache_dir: Path) -> tuple:
    """(result, FieldDekads or None) of one season."""
    tiles = crop_model.TRAINING_TILES.get(ring_area(ring), ())   # read from the tile the training used
    fd = s2_dekads.field_dekads(ring, season, start_year, until=today, cache_dir=cache_dir, preferred_tiles=tiles)
    if fd is None:
        return {"season": season, "season_start_year": start_year,
                "season_label": season_label(season, start_year), "status": "outside_coverage"}, None
    result = crop_model.classify_field(fd.bands, fd.dekads_seen, season, models)
    first, last = s2_dekads.season_bounds(season, start_year)
    bounds = s2_dekads.dekad_bounds(first, last)
    result.update({
        "season": season,
        "season_start_year": start_year,
        "season_label": season_label(season, start_year),
        "observed_until": str(bounds[fd.dekads_seen - 1][1]) if fd.dekads_seen else None,  # last finished dekad
        "tile": fd.tile,
        "scenes": fd.n_scenes,
    })
    if result.get("min_dekads"):
        result["first_answer_date"] = str(first_answer_date(season, start_year, result["min_dekads"]))
    return result, fd


def dekad_rows(fd) -> list[dict]:
    """Median over the field's pixels of each index, per finished dekad with a clear view."""
    rows = []
    with np.errstate(all="ignore"):
        for t in range(fd.dekads_seen):
            px = fd.bands[:, t]
            px = px[np.isfinite(px[:, 0])]
            if not len(px):
                continue
            b = {name: px[:, i] for i, name in enumerate(s2_dekads.BANDS)}
            values = {
                "ndvi_value": indices.compute_ndvi(b["B08"], b["B04"]),
                "dvi_value": indices.compute_dvi(b["B08"], b["B04"]),
                "evi_value": indices.compute_evi(b["B08"], b["B04"], b["B02"]),
                "ndwi_value": indices.compute_ndwi(b["B08"], b["B11"]),
                "savi_value": indices.compute_savi(b["B08"], b["B04"]),
                "gndvi_value": indices.compute_gndvi(b["B08"], b["B03"]),
            }
            start = fd.dekad_start[t]
            rows.append({
                # middle of the dekad, in UTC like every other timestamp of the platform (timestamptz columns)
                "timestamp": datetime(start.year, start.month, start.day, tzinfo=timezone.utc) + timedelta(days=4),
                **{k: float(np.nanmedian(v)) for k, v in values.items()},
            })
    return rows


def run_crop_detection_task(land_id: int, db: Session, days: int | None = None) -> bool:
    """
    Classify the crop of a land with the trained model and store the answer.
    `days` is kept for the old callers and not used: the model always reads whole seasons.
    Returns True when an answer (or a "too early" / "no clear view" state) was stored.
    """
    land = repository.get_land(db, land_id)
    if land is None:
        return False
    ring = field_ring(land)
    if ring is None:
        logger.warning("crop model: land %s has no border or centre", land_id)
        return False
    models = crop_model.load_models()
    if models is None:
        logger.error("crop model: no model installed in %s; land %s not classified", crop_model.MODEL_DIR, land_id)
        return False

    today = datetime.now(timezone.utc).date()
    cache_dir = CACHE_DIR / f"land_{land_id}"
    season, start_year = s2_dekads.choose_season(today)
    try:
        if float(land.area_hectares or 0) * 100 > crop_model.MAX_PIXELS:      # 100 pixels of 10 m per ha
            # checked before any download: reading a whole district would take hours for no answer
            current, current_fd = {"season": season, "season_start_year": start_year,
                                   "season_label": season_label(season, start_year), "status": "too_large"}, None
        else:
            current, current_fd = classify_season(ring, season, start_year, today, models, cache_dir)
        shown, fields = current, [current_fd]
        if current["status"] == "too_early":
            prev_season, prev_year = s2_dekads.previous_season(season, start_year)
            previous, previous_fd = classify_season(ring, prev_season, prev_year, today, models, cache_dir)
            fields.append(previous_fd)
            if previous["status"] in ANSWERED:
                shown = previous
    except Exception:                               # noqa: BLE001 - keep the last answer if the data cannot be read
        logger.exception("crop model: satellite data of land %s could not be read; last answer kept", land_id)
        return False

    area = ring_area(ring)
    crop_code = shown.get("crop") if shown["status"] in ANSWERED else None
    crop_name = crop_model.CROP_NAMES.get(crop_code, crop_code) if crop_code else "Unknown"
    config = models["config"]
    named = {key: {crop_model.CROP_NAMES.get(c, c): v for c, v in shown[key].items()}
             for key in ("probabilities", "pixel_shares") if key in shown}
    answer = {
        **{k: v for k, v in shown.items() if k != "crop"},
        **named,                                   # keyed by the names shown in the platform
        "crop_code": crop_code,
        "training_area": area,
        "unseen_district_score": None if area else crop_model.UNSEEN_DISTRICT_SCORE.get(shown.get("season")),
        "min_confidence": config.get("min_confidence"),
        "current_season": {k: current.get(k) for k in
                           ("season", "season_label", "status", "dekads_seen", "min_dekads", "first_answer_date")},
        "previous_season_shown": shown is not current,
    }

    from app.models.crop_zone import CropZone
    from app.models.data_source import DataSource
    from app.models.land_crop import LandCrop

    # Replace the rows of the crop zones and any made-up rows of the old fallback; the
    # monitoring readings of the whole field (no zone) stay, they are real observations.
    synthetic_ids = [s.source_id for s in db.query(DataSource).filter(DataSource.name.ilike("%synthetic%"))]
    db.query(LandCrop).filter(LandCrop.land_id == land_id,
                              (LandCrop.zone_id.isnot(None)) | (LandCrop.source_id.in_(synthetic_ids))
                              | (LandCrop.is_synthetic.is_(True))).delete(synchronize_session=False)
    db.query(CropZone).filter(CropZone.land_id == land_id).delete()
    db.flush()

    confidence = shown.get("confidence")
    # October is in both seasons (summer ends 31 Oct, winter starts 1 Oct): one row per dekad,
    # taken from the season whose answer is shown.
    shown_fd = fields[-1] if shown is not current else fields[0]
    by_time = {}
    for fd in [shown_fd] + [f for f in fields if f is not shown_fd]:
        for r in dekad_rows(fd) if fd is not None else []:
            by_time.setdefault(r["timestamp"], r)
    rows = sorted(by_time.values(), key=lambda r: r["timestamp"])
    latest_ndvi = rows[-1]["ndvi_value"] if rows else None
    zone = CropZone(
        land_id=land_id,
        crop_type=crop_name,
        area_pct=100.0,
        area_hectares=land.area_hectares,
        status="active",
        avg_confidence=confidence,
        latest_ndvi=latest_ndvi,
        latest_growth_stage=ndvi_engine.estimate_growth_stage(latest_ndvi, rows[-1]["timestamp"].month) if rows else None,
        detection_method=DetectionMethod.ML_SPECTRAL.value,
        trust_tier=TrustTier.ESTIMATED.value,
        ambiguous=shown["status"] == "uncertain",
        suppressed=False,
        zone_metadata={"model": answer},
    )
    db.add(zone)
    db.flush()

    source = repository.get_or_create_data_source(db, SOURCE_NAME)
    for r in rows:
        row = repository.insert_land_crop_snapshot(
            db, land_id,
            growth_stage=ndvi_engine.estimate_growth_stage(r["ndvi_value"], r["timestamp"].month),
            confidence=confidence,
            source_id=int(source.source_id),
            zone_id=int(zone.zone_id),
            crop_type=crop_name,
            **r,
        )
        row.trust_tier = TrustTier.OBSERVED.value
        row.is_synthetic = False

    ProvenanceService.record(
        db,
        land_id=land_id,
        metric="crop_type",
        trust_tier=TrustTier.ESTIMATED.value,
        confidence=confidence,
        source_id=int(source.source_id),
        source_name=SOURCE_NAME,
        spatial_scope="polygon",
        derivation={"method": DetectionMethod.ML_SPECTRAL.value, "model": config.get("kind"),
                    "model_version": config.get("version"), **{k: answer.get(k) for k in
                    ("season_label", "status", "dekads_seen", "pixels", "pixels_used", "tile", "scenes")}},
        qa_flags=["sentinel_l2a", "crop_model"] + ([] if area else ["outside_training_area"]),
    )
    backfilled = repository.backfill_image_ndvi_means(db, land_id)
    db.commit()
    logger.info("crop model: land %s -> %s (%s, %s, confidence %s); %d dekad rows, %d image backfills",
                land_id, crop_name, shown.get("season_label"), shown["status"], confidence, len(rows), backfilled)
    return True
