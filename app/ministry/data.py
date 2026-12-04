"""
ministry/data.py
----------------
Reads the files made by ml/ministry/build_delta_data.py and turns them into the numbers the
ministry dashboard shows. Nothing here invents a value: every number is read from those files
or computed from them, and a value that cannot be computed is returned as None.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "ministry"
OVERLAY_NAME = re.compile(r"^[a-z]+(_[A-Z0-9]+)?_[0-9A-Z-]+\.png$|^crops_[A-Z]{3}_[SW][0-9]{4}\.png$")
FEDDAN_PER_HECTARE = 10_000 / 4200.83
MIN_BASELINE_YEARS = 3


class MinistryDataMissing(RuntimeError):
    """The data files have not been built on this server yet."""


def _read(name: str, data_dir: Optional[Path] = None) -> Any:
    path = (data_dir or DATA_DIR) / name
    if not path.exists():
        raise MinistryDataMissing(name)
    return _read_cached(str(path), path.stat().st_mtime_ns)


@lru_cache(maxsize=16)
def _read_cached(path: str, _mtime: int) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def stats(data_dir: Optional[Path] = None) -> dict:
    return _read("delta_stats.json", data_dir)


def governorates_geojson(data_dir: Optional[Path] = None) -> dict:
    return _read("governorates.geojson", data_dir)


def districts(data_dir: Optional[Path] = None) -> dict:
    return _read("districts.json", data_dir)


def sources(data_dir: Optional[Path] = None) -> dict:
    return _read("sources.json", data_dir)


def overlay_path(name: str, data_dir: Optional[Path] = None) -> Optional[Path]:
    """Path of an overlay image, or None when the name is not a plain overlay file name."""
    if not OVERLAY_NAME.match(name):
        return None
    path = (data_dir or DATA_DIR) / "overlays" / name
    return path if path.is_file() else None


# ---------------------------------------------------------------------------
# Summaries
# ---------------------------------------------------------------------------

def _pct(cur: Optional[float], base: Optional[float]) -> Optional[float]:
    if cur is None or base is None or base == 0:
        return None
    return round((cur - base) / base * 100, 1)


def baseline(months: list[str], values: list, index: int) -> Optional[float]:
    """Mean of the same calendar month in the other years; None with fewer than 3 years."""
    month = months[index][5:7]
    others = [values[i] for i, m in enumerate(months) if m[5:7] == month and i != index and values[i] is not None]
    return sum(others) / len(others) if len(others) >= MIN_BASELINE_YEARS else None


def last_complete_index(series: dict) -> int:
    """Index of the latest month that has both water and growth values."""
    aeti, npp = series["aeti_mm"], series["npp"]
    for i in range(len(aeti) - 1, -1, -1):
        if aeti[i] is not None and npp[i] is not None:
            return i
    raise MinistryDataMissing("no complete month")


def summarize_area(months: list[str], area: dict, index: int) -> dict:
    s = area["series"]
    year_ago = index - 12 if index >= 12 else None
    water_12 = s["water_mcm"][max(0, index - 11): index + 1]
    water_prev_12 = s["water_mcm"][max(0, index - 23): max(0, index - 11)] if index >= 23 else []
    total_12 = sum(water_12) if len(water_12) == 12 and None not in water_12 else None
    total_prev = sum(water_prev_12) if len(water_prev_12) == 12 and None not in water_prev_12 else None
    npp_base = baseline(months, s["npp"], index)
    water_base = baseline(months, s["water_mcm"], index)
    return {
        "name_en": area["name_en"],
        "name_ar": area["name_ar"],
        "cropland_feddan": area["cropland_feddan"],
        "total_feddan": area["total_feddan"],
        "month": months[index],
        "water_mcm": s["water_mcm"][index],
        "water_mcm_baseline": None if water_base is None else round(water_base, 1),
        "water_vs_baseline_pct": _pct(s["water_mcm"][index], water_base),
        "water_mcm_last_12": None if total_12 is None else round(total_12, 1),
        "water_mcm_prev_12": None if total_prev is None else round(total_prev, 1),
        "water_12_change_pct": _pct(total_12, total_prev),
        "aeti_mm": s["aeti_mm"][index],
        "npp": s["npp"][index],
        "npp_baseline": None if npp_base is None else round(npp_base, 2),
        "growth_vs_baseline_pct": _pct(s["npp"][index], npp_base),
        "growth_vs_last_year_pct": _pct(s["npp"][index], s["npp"][year_ago] if year_ago is not None else None),
        "water_per_feddan_m3": None if s["water_mcm"][index] is None or not area["cropland_feddan"]
        else round(s["water_mcm"][index] * 1e6 / area["cropland_feddan"], 1),
        "coverage": s["coverage"][index],
    }


def overview(data_dir: Optional[Path] = None) -> dict:
    st = stats(data_dir)
    months = st["months"]
    index = last_complete_index(st["governorates"]["DELTA"]["series"])
    govs = [
        {"code": code, **summarize_area(months, area, index)}
        for code, area in st["governorates"].items() if code != "DELTA"
    ]
    govs.sort(key=lambda g: -(g["water_mcm"] or 0))
    for rank, g in enumerate(govs, 1):
        g["water_rank"] = rank
    rsm_series = st["governorates"]["DELTA"]["series"]["rsm"]
    rsm_i = max((i for i, v in enumerate(rsm_series) if v is not None), default=None)
    return {
        "built_at": st["built_at"],
        "month": months[index],
        "first_month": months[0],
        "delta": {"code": "DELTA", **summarize_area(months, st["governorates"]["DELTA"], index),
                  "soil_moisture": None if rsm_i is None else rsm_series[rsm_i],
                  "soil_moisture_month": None if rsm_i is None else months[rsm_i]},
        "governorates": govs,
    }


# ---------------------------------------------------------------------------
# Governorate of a point (platform lands), without extra dependencies
# ---------------------------------------------------------------------------

def _in_ring(x: float, y: float, ring: list) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _in_polygon(x: float, y: float, rings: list) -> bool:
    return _in_ring(x, y, rings[0]) and not any(_in_ring(x, y, hole) for hole in rings[1:])


def governorate_of(lon: float, lat: float, data_dir: Optional[Path] = None) -> Optional[str]:
    """Governorate code (e.g. EG-SHR) of a point, or None outside the eight Delta governorates."""
    for feat in _read("governorates_full.geojson", data_dir)["features"]:
        geom = feat["geometry"]
        polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
        if any(_in_polygon(lon, lat, rings) for rings in polys):
            return feat["properties"]["code"]
    return None
