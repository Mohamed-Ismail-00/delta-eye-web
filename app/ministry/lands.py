"""
ministry/lands.py
-----------------
The platform's own registered lands, as the ministry sees them: where they are, how big, what
grows on them and how many open alerts they have. No owner, e-mail, land name or description
ever leaves this module. Governorate totals over fewer than MIN_GROUP lands are hidden, so a
single farm cannot be picked out of a total.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.ministry import data
from app.models.crop_zone import CropZone
from app.models.land import Land
from app.models.land_alert import LandAlert

MIN_GROUP = 3


def _f(value) -> Optional[float]:
    return None if value is None else float(value)


def platform_lands(db: Session, data_dir: Optional[Path] = None) -> dict:
    lands = db.query(Land).filter(Land.is_deleted.is_(False)).all()
    land_ids = [land.land_id for land in lands]

    zones: dict[int, CropZone] = {}
    if land_ids:
        for z in (db.query(CropZone)
                  .filter(CropZone.land_id.in_(land_ids), CropZone.status == "active")
                  .order_by(CropZone.last_updated.asc())):
            if z.suppressed:
                continue
            best = zones.get(z.land_id)
            if best is None or (_f(z.area_pct) or 0) >= (_f(best.area_pct) or 0):
                zones[z.land_id] = z

    alerts: dict[int, dict[str, int]] = defaultdict(dict)
    if land_ids:
        rows = (db.query(LandAlert.land_id, LandAlert.severity, func.count(LandAlert.id))
                .filter(LandAlert.land_id.in_(land_ids), LandAlert.resolved_at.is_(None))
                .group_by(LandAlert.land_id, LandAlert.severity))
        for land_id, severity, n in rows:
            alerts[land_id][severity] = int(n)

    items = []
    for land in lands:
        lon, lat = float(land.longitude), float(land.latitude)
        zone = zones.get(land.land_id)
        area_ha = _f(land.area_hectares)
        items.append({
            "id": str(land.public_id),
            "lon": round(lon, 5),
            "lat": round(lat, 5),
            "governorate": data.governorate_of(lon, lat, data_dir),
            "area_feddan": None if area_ha is None else round(area_ha * data.FEDDAN_PER_HECTARE, 2),
            "status": land.status,
            "crop": zone.crop_type if zone else None,
            "crop_confidence": None if zone is None else _f(zone.avg_confidence),
            "crop_ambiguous": bool(zone.ambiguous) if zone else None,
            "ndvi": None if zone is None else _f(zone.latest_ndvi),
            "growth_stage": zone.latest_growth_stage if zone else None,
            "open_alerts": sum(alerts[land.land_id].values()),
            "open_alerts_high": alerts[land.land_id].get("high", 0) + alerts[land.land_id].get("critical", 0),
        })

    groups: dict[str, list] = defaultdict(list)
    for item in items:
        groups[item["governorate"] or "OTHER"].append(item)
    by_gov = []
    for code, members in sorted(groups.items()):
        hidden = len(members) < MIN_GROUP
        crops: dict[str, int] = defaultdict(int)
        for m in members:
            crops[m["crop"] or "unknown"] += 1
        by_gov.append({
            "governorate": None if code == "OTHER" else code,
            "lands": len(members),
            "hidden": hidden,
            "area_feddan": None if hidden else round(sum(m["area_feddan"] or 0 for m in members), 1),
            "open_alerts": None if hidden else sum(m["open_alerts"] for m in members),
            "crops": None if hidden else dict(crops),
        })

    return {
        "total": {
            "lands": len(items),
            "area_feddan": round(sum(i["area_feddan"] or 0 for i in items), 1),
            "open_alerts": sum(i["open_alerts"] for i in items),
            "with_crop": sum(1 for i in items if i["crop"]),
        },
        "by_governorate": by_gov,
        "min_group": MIN_GROUP,
        "lands": items,
    }
