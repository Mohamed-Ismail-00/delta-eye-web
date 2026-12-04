"""
Sentinel-2 dekads of a field, made exactly as the training data of the crop model.

The model was trained on series built by ml/research (step2_download.py, step3_build_dataset.py).
A field must be described the same way here, or the model sees numbers it never learned:

  scenes       Sentinel-2 L2A, relative orbit 21 only, newest processing of each scene,
               no scene-level cloud filter (clouds are removed pixel by pixel);
  pixels       the native 10 m grid of one tile, no resampling; a 20 m band value is the
               20 m pixel that contains the 10 m pixel;
  reflectance  (DN - offset) / 10000 with the platform's offset rule (boa_offset_dn);
  clear        all 10 bands present, Scene Classification not in SCL_INVALID, at least
               100 m from a cloud or cloud shadow, and not flagged by cloud_like_outliers;
  dekads       median of the clear passes in each dekad (days 1-10, 11-20, 21-end), from the
               first day of the season, stored like the training data (int16, x 10000).

neighbours, cloud_like_outliers and composite_dekads are copies of the research code;
ml/research/check_serving.py checks that both give the same numbers.
"""

from __future__ import annotations

import hashlib
import logging
import os
import warnings
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np

from app.connectors.sentinel import boa_offset_dn

logger = logging.getLogger(__name__)

STAC_URL = "https://planetarycomputer.microsoft.com/api/stac/v1"
COLLECTION = "sentinel-2-l2a"
BANDS = ["B02", "B03", "B04", "B05", "B06", "B07", "B08", "B8A", "B11", "B12"]
BANDS_10M = {"B02", "B03", "B04", "B08"}
SCL_INVALID = (0, 1, 3, 8, 9, 10)
SCL_CLOUD = (3, 8, 9, 10)
ORBIT = 21
CLOUD_BUFFER_M = 100
BLUE_SPIKE = 0.03
DARK_SPIKE = 0.7
MISSING = -1
SCL_HALO = 32                      # 20 m pixels read around the field, so cloud distances are right at its edge
NEIGHBOUR_MARGIN_DAYS = 30         # passes read before the season, so its first pass has a neighbour for the haze test

# Season calendar of the training data: (first month, first day) and (last month, last day).
SEASONS = {"winter": ((10, 1), (5, 31)), "summer": ((5, 1), (10, 31))}

GDAL_ENV = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif",
    "GDAL_HTTP_MAX_RETRY": "5",
    "GDAL_HTTP_RETRY_DELAY": "2",
    "GDAL_HTTP_TIMEOUT": "120",
    "GDAL_HTTP_CONNECTTIMEOUT": "30",
    "GDAL_HTTP_MERGE_CONSECUTIVE_RANGES": "YES",
    "GDAL_HTTP_MULTIRANGE": "YES",
}


# ---------------------------------------------------------------------------
# Calendar
# ---------------------------------------------------------------------------

def season_bounds(season: str, start_year: int) -> tuple[date, date]:
    """First and last day of a season that starts in start_year (winter ends the next year)."""
    (m0, d0), (m1, d1) = SEASONS[season]
    first = date(start_year, m0, d0)
    last = date(start_year + (1 if m1 < m0 else 0), m1, d1)
    return first, last


def choose_season(day: date) -> tuple[str, int]:
    """
    (season, start_year) the platform classifies on `day`. The two seasons overlap in May and
    October; each month goes to the season that has seen most of itself by then:
      June to October -> summer of that year (October is the last month of summer);
      November, December -> winter that starts that year;
      January to May -> winter that started the year before (May is its last month).
    """
    if 6 <= day.month <= 10:
        return "summer", day.year
    if day.month >= 11:
        return "winter", day.year
    return "winter", day.year - 1


def previous_season(season: str, start_year: int) -> tuple[str, int]:
    """The season before: winter Y follows summer Y; summer Y follows winter Y-1."""
    return ("summer", start_year) if season == "winter" else ("winter", start_year - 1)


def dekad_bounds(start: date, end: date) -> list[tuple[date, date]]:
    """(first day, last day) of every dekad from start to end: days 1-10, 11-20, 21-month end."""
    out, month = [], date(start.year, start.month, 1)
    while month <= end:
        next_month = date(month.year + month.month // 12, month.month % 12 + 1, 1)
        out += [(month, month.replace(day=10)), (month.replace(day=11), month.replace(day=20)),
                (month.replace(day=21), next_month - timedelta(days=1))]
        month = next_month
    return out


# ---------------------------------------------------------------------------
# Cleaning and compositing (copies of ml/research/step3_build_dataset.py)
# ---------------------------------------------------------------------------

def neighbours(x: np.ndarray, clear: np.ndarray) -> tuple:
    """Value at the previous and at the next clear pass of each pixel (NaN where there is none)."""
    before, after = np.empty_like(x), np.empty_like(x)
    last = np.full(x.shape[1], np.nan, dtype=x.dtype)
    for d in range(len(x)):
        before[d] = last
        last = np.where(clear[d], x[d], last)
    last = np.full(x.shape[1], np.nan, dtype=x.dtype)
    for d in range(len(x) - 1, -1, -1):
        after[d] = last
        last = np.where(clear[d], x[d], last)
    return before, after


def cloud_like_outliers(refl: np.ndarray, clear: np.ndarray) -> np.ndarray:
    """Clear passes that look like leftover haze (blue spike) or cloud shadow (NIR and SWIR dip).
    refl: [dates, pixels, bands] reflectance x 10000; clear: [dates, pixels]."""
    def band(name):
        return refl[:, :, BANDS.index(name)].astype(np.float32) / 1e4

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=RuntimeWarning)
        blue = band("B02")
        before, after = neighbours(blue, clear)
        outlier = blue - np.maximum(before, after) > BLUE_SPIKE
        del blue
        dark = np.ones(clear.shape, dtype=bool)
        for name in ("B08", "B11"):
            x = band(name)
            before, after = neighbours(x, clear)
            dark &= x < DARK_SPIKE * np.minimum(before, after)
        return clear & (outlier | dark)


def composite_dekads(passes: np.ndarray, pass_dates: list[date], bounds: list) -> tuple:
    """Median of the clear passes in each dekad. Returns (values int16 [N, T, bands], n_clear uint8 [N, T])."""
    n = len(passes)
    values = np.full((n, len(bounds), passes.shape[2]), MISSING, dtype=np.int16)
    n_clear = np.zeros((n, len(bounds)), dtype=np.uint8)
    for t, (first, last) in enumerate(bounds):
        idx = [i for i, d in enumerate(pass_dates) if first <= d <= last]
        if not idx:
            continue
        chunk = passes[:, idx, :].astype(np.float32)
        chunk[chunk == MISSING] = np.nan
        count = np.isfinite(chunk[:, :, 0]).sum(axis=1)
        n_clear[:, t] = count
        chunk.sort(axis=1)
        every = np.arange(n)
        last_i = len(idx) - 1
        lower = chunk[every, np.clip((count - 1) // 2, 0, last_i)]
        upper = chunk[every, np.clip(count // 2, 0, last_i)]
        seen = count > 0
        values[seen, t, :] = np.rint((lower[seen] + upper[seen]) / 2).astype(np.int16)
    return values, n_clear


def clean_passes(dn: np.ndarray, scl: np.ndarray, cloud_dist: np.ndarray, offsets: np.ndarray) -> np.ndarray:
    """
    Raw values -> clear reflectance x 10000 (int16, MISSING where unusable), as step 3 does.
    dn [dates, pixels, 10] uint16; scl, cloud_dist [dates, pixels] (distance in 20 m pixels);
    offsets [dates] digital-number offset of each scene.
    """
    has_data = (dn > 0).all(axis=2)
    refl = np.clip(dn.astype(np.int32) - offsets[:, None, None], 0, 32767).astype(np.int16)
    clear = has_data & ~np.isin(scl, SCL_INVALID) & (cloud_dist >= CLOUD_BUFFER_M / 20)
    valid = clear & ~cloud_like_outliers(refl, clear)
    refl[~valid] = MISSING
    return refl


# ---------------------------------------------------------------------------
# Scenes and reading
# ---------------------------------------------------------------------------

def search_scenes(bbox_lonlat: list[float], start: date, end: date) -> list[dict]:
    """Orbit-21 Sentinel-2 L2A scenes touching the box, newest processing per tile and day."""
    import pystac_client

    client = pystac_client.Client.open(STAC_URL)
    search = client.search(collections=[COLLECTION], bbox=list(bbox_lonlat),
                           datetime=f"{start.isoformat()}/{end.isoformat()}")
    scenes = {}
    for item in search.items():
        p = item.properties
        if p.get("sat:relative_orbit") != ORBIT:
            continue
        b04 = item.assets["B04"].extra_fields
        scene = {
            "id": item.id,
            "date": item.datetime.strftime("%Y-%m-%d"),
            "datetime": item.datetime.isoformat(),
            "tile": p.get("s2:mgrs_tile"),
            "baseline": p.get("s2:processing_baseline"),
            "generated": p.get("s2:generation_time") or "",
            "epsg": p.get("proj:epsg") or int(str(p.get("proj:code", "EPSG:0")).split(":")[-1]),
            "transform_10m": b04.get("proj:transform"),
            "shape_10m": b04.get("proj:shape"),
            "hrefs": {a: item.assets[a].href for a in BANDS + ["SCL"]},
        }
        key = (scene["date"], scene["tile"])
        rank = (str(scene["baseline"]), scene["generated"])
        if key not in scenes or rank > scenes[key][0]:
            scenes[key] = (rank, scene)
    return sorted((s for _, s in scenes.values()), key=lambda s: (s["date"], s["tile"]))


def _read(href: str, row0: int, col0: int, height: int, width: int) -> np.ndarray:
    import planetary_computer
    import rasterio
    from rasterio.windows import Window

    with rasterio.Env(**GDAL_ENV), rasterio.open(planetary_computer.sign(href)) as src:
        return src.read(1, window=Window(col0, row0, width, height), boundless=True, fill_value=0)


def read_scene(scene: dict, R: np.ndarray, C: np.ndarray) -> tuple:
    """
    Values of one scene at the 10 m tile pixels (R, C):
    dn [pixels, 10] uint16, SCL [pixels], distance to the nearest cloud [pixels] in 20 m pixels.
    """
    from scipy import ndimage

    r0, r1, c0, c1 = int(R.min()), int(R.max()), int(C.min()), int(C.max())
    dn = np.zeros((len(R), len(BANDS)), dtype=np.uint16)
    for i, band in enumerate(BANDS):
        if band in BANDS_10M:
            block = _read(scene["hrefs"][band], r0, c0, r1 - r0 + 1, c1 - c0 + 1)
            dn[:, i] = block[R - r0, C - c0]
        else:                       # the 10 m pixel (R, C) lies inside the 20 m pixel (R // 2, C // 2)
            block = _read(scene["hrefs"][band], r0 // 2, c0 // 2, r1 // 2 - r0 // 2 + 1, c1 // 2 - c0 // 2 + 1)
            dn[:, i] = block[R // 2 - r0 // 2, C // 2 - c0 // 2]

    s0, t0 = r0 // 2 - SCL_HALO, c0 // 2 - SCL_HALO
    window = _read(scene["hrefs"]["SCL"], s0, t0, r1 // 2 + SCL_HALO + 1 - s0, c1 // 2 + SCL_HALO + 1 - t0)
    cloud = np.isin(window, SCL_CLOUD)
    dist = ndimage.distance_transform_edt(~cloud) if cloud.any() else np.full(window.shape, 255.0)
    rows, cols = R // 2 - s0, C // 2 - t0
    return dn, window[rows, cols], np.minimum(dist[rows, cols], 255)


def _cache_file(cache_dir: Path, tile: str, R: np.ndarray, C: np.ndarray) -> Path:
    """One cache file per tile and pixel set: a changed field border gives a new file."""
    key = hashlib.sha1(np.stack([R, C]).astype(np.int64).tobytes()).hexdigest()[:16]
    return cache_dir / f"{tile}_{key}.npz"


def _load_cache(path: Path | None) -> dict:
    """{scene id: (dn, scl, dist)} read before, or {} (a broken file is ignored)."""
    if path is None or not path.exists():
        return {}
    try:
        with np.load(path) as z:
            return {sid: (z["dn"][i], z["scl"][i], z["dist"][i]) for i, sid in enumerate(z["ids"].tolist())}
    except Exception as exc:                    # noqa: BLE001 - a bad cache only costs a new download
        logger.warning("scene cache %s unreadable (%s); reading all scenes again", path, exc)
        return {}


def _save_cache(path: Path, ids: list[str], dn: np.ndarray, scl: np.ndarray, dist: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.stem + ".tmp.npz")
    np.savez_compressed(tmp, ids=np.array(ids), dn=dn, scl=scl, dist=dist)
    os.replace(tmp, path)                       # never leave a half-written cache


def pixel_passes(scenes: list[dict], R: np.ndarray, C: np.ndarray, progress=None,
                 cache_dir: Path | None = None) -> tuple:
    """
    Clear passes (int16 [pixels, dates, 10]) and their dates, for pixels of ONE tile.
    With cache_dir, the raw values of each scene are kept on disk, so a later update reads only
    the new scenes. The raw values are cached, not the clear ones: the haze test of a pass
    depends on the passes around it, so cleaning is always redone on the whole series.
    """
    dates = [date.fromisoformat(s["date"]) for s in scenes]
    dn = np.zeros((len(scenes), len(R), len(BANDS)), dtype=np.uint16)
    scl = np.zeros((len(scenes), len(R)), dtype=np.uint8)
    dist = np.zeros((len(scenes), len(R)), dtype=np.float32)
    path = _cache_file(cache_dir, scenes[0]["tile"], R, C) if cache_dir and scenes else None
    cached = _load_cache(path)
    new = 0
    for i, scene in enumerate(scenes):
        if scene["id"] in cached:
            dn[i], scl[i], dist[i] = cached[scene["id"]]
        else:
            dn[i], scl[i], dist[i] = read_scene(scene, R, C)
            new += 1
        if progress:
            progress(i + 1, len(scenes))
    if path is not None and new:
        # keep the scenes cached before (the other season of the same field uses them too)
        ids = [s["id"] for s in scenes]
        old = [sid for sid in cached if sid not in set(ids)]
        _save_cache(path, ids + old,
                    np.concatenate([dn, np.array([cached[s][0] for s in old], np.uint16).reshape(-1, *dn.shape[1:])]),
                    np.concatenate([scl, np.array([cached[s][1] for s in old], np.uint8).reshape(-1, *scl.shape[1:])]),
                    np.concatenate([dist, np.array([cached[s][2] for s in old], np.float32).reshape(-1, *dist.shape[1:])]))
    logger.info("field passes: %d scenes, %d read now, %d from the cache", len(scenes), new, len(scenes) - new)
    offsets = np.array([boa_offset_dn(s["baseline"], datetime.fromisoformat(s["datetime"])) for s in scenes])
    refl = clean_passes(dn, scl, dist, offsets)
    return refl.transpose(1, 0, 2), dates


# ---------------------------------------------------------------------------
# Field
# ---------------------------------------------------------------------------

@dataclass
class FieldDekads:
    bands: np.ndarray          # float32 [pixels, dekads, 10] reflectance, NaN = no clear view
    n_clear: np.ndarray        # uint8 [pixels, dekads] clear passes behind each dekad
    dekad_start: list          # first day of each dekad of the season
    dekads_seen: int           # dekads finished before `until` (the model sees only these)
    tile: str
    n_scenes: int
    lonlat: np.ndarray         # [pixels, 2] pixel centres


def field_pixels(ring_lonlat: list, scene: dict, inset_px: int = 1) -> tuple:
    """
    10 m tile pixels whose centre lies inside the field, after moving the border inwards by
    inset_px pixels (edge pixels mix the field with roads and neighbours; the model was trained
    on pixels well inside a field). Returns R, C and the pixel centres in lon/lat.
    """
    from rasterio import features as rfeatures
    from rasterio.transform import Affine
    from rasterio.warp import transform, transform_geom
    from scipy import ndimage

    crs = f"EPSG:{scene['epsg']}"
    geom = transform_geom("EPSG:4326", crs, {"type": "Polygon", "coordinates": [ring_lonlat]})
    xs = [p[0] for p in geom["coordinates"][0]]
    ys = [p[1] for p in geom["coordinates"][0]]
    a = scene["transform_10m"]                       # [10, 0, x0, 0, -10, y0]
    col0 = int(np.floor((min(xs) - a[2]) / 10)) - 1
    col1 = int(np.ceil((max(xs) - a[2]) / 10)) + 1
    row0 = int(np.floor((a[5] - max(ys)) / 10)) - 1
    row1 = int(np.ceil((a[5] - min(ys)) / 10)) + 1
    width, height = col1 - col0, row1 - row0
    win = Affine(10, 0, a[2] + col0 * 10, 0, -10, a[5] - row0 * 10)
    mask = rfeatures.rasterize([geom], out_shape=(height, width), transform=win, fill=0, default_value=1,
                               all_touched=False, dtype="uint8").astype(bool)
    if inset_px:
        inner = ndimage.binary_erosion(mask, iterations=inset_px)
        if inner.sum() >= 4:                         # very small field: keep what there is
            mask = inner
    r, c = np.nonzero(mask)
    R, C = r + row0, c + col0
    inside = (R >= 0) & (R < scene["shape_10m"][0]) & (C >= 0) & (C < scene["shape_10m"][1])
    R, C = R[inside], C[inside]
    x = a[2] + (C + 0.5) * 10
    y = a[5] - (R + 0.5) * 10
    lon, lat = transform(crs, "EPSG:4326", x.tolist(), y.tolist())
    return R.astype(np.int64), C.astype(np.int64), np.column_stack([lon, lat])


def choose_tile(scenes: list[dict], ring_lonlat: list, preferred: tuple = ()) -> str | None:
    """
    The tile to read a field from, among the tiles that hold the whole field (None if none does).
    Two overlapping tiles give slightly different values for the same place (each tile has its own
    atmospheric correction), so a field in a training district is read from the tile its training
    pixels came from (`preferred`, in order). Otherwise: the tile with the most scenes, and on a tie
    the one where the field is farthest from the tile edge.
    """
    from rasterio.warp import transform_geom

    holding = {}
    for tile in sorted({s["tile"] for s in scenes}):
        tile_scenes = [s for s in scenes if s["tile"] == tile]
        scene = tile_scenes[0]
        # field_pixels drops the pixels outside the tile, so the border itself is compared with the tile
        geom = transform_geom("EPSG:4326", f"EPSG:{scene['epsg']}", {"type": "Polygon", "coordinates": [ring_lonlat]})
        xs, ys = [p[0] for p in geom["coordinates"][0]], [p[1] for p in geom["coordinates"][0]]
        a, (h, w) = scene["transform_10m"], scene["shape_10m"]
        edge = min(min(xs) - a[2], a[2] + 10 * w - max(xs), a[5] - max(ys), min(ys) - (a[5] - 10 * h))
        if edge >= 0:
            holding[tile] = (len(tile_scenes), edge)
    for tile in preferred:
        if tile in holding:
            return tile
    return max(holding, key=lambda t: holding[t]) if holding else None


def field_dekads(ring_lonlat: list, season: str, start_year: int, until: date, progress=None,
                 cache_dir: Path | None = None, preferred_tiles: tuple = ()) -> FieldDekads | None:
    """
    Dekads of the field for one season, from its first day up to `until`.
    Returns None when no orbit-21 tile holds the whole field (outside the area the model knows).
    preferred_tiles: tiles the training pixels of the field's district came from (see choose_tile).
    """
    first, last = season_bounds(season, start_year)
    end = min(until, last)
    lons = [p[0] for p in ring_lonlat]
    lats = [p[1] for p in ring_lonlat]
    bbox = [min(lons), min(lats), max(lons), max(lats)]
    scenes = search_scenes(bbox, first - timedelta(days=NEIGHBOUR_MARGIN_DAYS), end + timedelta(days=1))
    tile = choose_tile(scenes, ring_lonlat, preferred_tiles)
    if tile is None:
        return None
    scenes = [s for s in scenes if s["tile"] == tile]
    R, C, lonlat = field_pixels(ring_lonlat, scenes[0])
    if len(R) == 0:
        return None
    passes, dates = pixel_passes(scenes, R, C, progress=progress, cache_dir=cache_dir)
    in_season = [i for i, d in enumerate(dates) if first <= d <= end]
    bounds = dekad_bounds(first, last)
    values, n_clear = composite_dekads(passes[:, in_season], [dates[i] for i in in_season], bounds)
    bands = values.astype(np.float32) / 1e4
    bands[values == MISSING] = np.nan
    seen = sum(1 for _, b1 in bounds if b1 < until)        # only finished dekads, as in training
    logger.info("field dekads: tile %s, %d scenes, %d pixels, %d dekads seen", tile, len(scenes), len(R), seen)
    return FieldDekads(bands=bands, n_clear=n_clear, dekad_start=[b[0] for b in bounds], dekads_seen=seen,
                       tile=tile, n_scenes=len(scenes), lonlat=lonlat)
