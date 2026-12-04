"""
Crop model of the platform: a field's dekads -> crop, confidence and status.

The model files are made by ml/models/06_final_evaluation.ipynb and copied to CROP_MODEL_DIR:

  model.json            {"kind": "lgbm" | "lstm" | "ensemble", "version": ..., "min_confidence": 0.5,
                         "seasons": {"winter": {"file": ..., "classes": [...], "dekads": 24, "min_dekads": 8,
                                                "mean": [14], "std": [14]}, "summer": {...}}}
                        ("file" is {"lgbm": ..., "lstm": ...} for the ensemble)
  <file>                LightGBM text model and/or LSTM in ONNX format

The input of each model is made here exactly as in its training notebook:
  lgbm  (03_lightgbm)  first k dekads filled linearly (seen part only), later dekads empty, flattened
  lstm  (05_lstm)      standardised, causal fill (0 before the first clear dekad), + "seen" flag
ml/models/check_serving_model.py checks this against the validation predictions of the notebooks.
"""

from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from pathlib import Path

import numpy as np

from app.cv import indices

logger = logging.getLogger(__name__)

MODEL_DIR = Path(os.environ.get("CROP_MODEL_DIR", "/data/models/crop"))
BANDS = ["B02", "B03", "B04", "B05", "B06", "B07", "B08", "B8A", "B11", "B12"]
CHANNELS = BANDS + ["ndvi", "ndwi", "gndvi", "evi"]
NON_CROP = {"bare_soil", "water", "built_up", "roads"}
CHUNK = 4_096           # pixels classified at a time (memory)
MAX_PIXELS = 50_000     # 500 ha of 10 m pixels: larger areas are not one field, and one answer would mean little

# Names shown and stored for the model classes. Wheat, maize and cotton use the names of the
# platform's crop profiles (app/data/reference/crop_profiles.json), so health and harvest logic finds them.
CROP_NAMES = {
    "wheat": "Wheat (Winter)", "clover": "Clover (Berseem)", "sugarbeet": "Sugar beet", "flax": "Flax",
    "beans": "Beans", "vegetables": "Vegetables", "orchards": "Orchards", "cotton": "Cotton",
    "maize": "Corn (Maize)", "rice": "Rice", "water": "Water", "built_up": "Built-up area",
    "bare_soil": "Bare soil", "roads": "Road",
}

# Where the training samples are (lon/lat box of ml/research/data/dataset/samples.parquet per district).
TRAINING_AREAS = {
    "Zankalon (Sharqia)": (31.2895, 30.4909, 31.6608, 30.7960),
    "Sidi Ghazi (Kafr El-Sheikh)": (30.9204, 31.0379, 31.1326, 31.3671),
}
# Ensemble macro-F1 on a district the model had not seen (06_final_evaluation, transfer, mean over k),
# against about 0.91 for a district it had seen.
UNSEEN_DISTRICT_SCORE = {"winter": (0.865, 0.933), "summer": (0.465, 0.614)}


# Tiles the training pixels of each district were read from, in the order the dataset used
# (ml/research/step2_download.py: a pixel in two tiles is read from the tile holding most pixels;
# counts in ml/research/data/raw/<district>/pixels.parquet: ZAN 36RUU 346,526 + 36RUV 85,919, SGZ 36RUV 561,165).
TRAINING_TILES = {
    "Zankalon (Sharqia)": ("36RUU", "36RUV"),
    "Sidi Ghazi (Kafr El-Sheikh)": ("36RUV",),
}


def training_area(lon: float, lat: float) -> str | None:
    """Name of the training district that holds the point, or None outside both."""
    for name, (x0, y0, x1, y1) in TRAINING_AREAS.items():
        if x0 <= lon <= x1 and y0 <= lat <= y1:
            return name
    return None


# ---------------------------------------------------------------------------
# Features (same as ml/models/features.py and ml/research/dataset.py)
# ---------------------------------------------------------------------------

def channels(X: np.ndarray) -> np.ndarray:
    """[..., 10 bands] -> [..., 14]: the bands, then NDVI, NDWI, GNDVI, EVI."""
    b = {name: X[..., i] for i, name in enumerate(BANDS)}
    out = np.empty(X.shape[:-1] + (len(CHANNELS),), dtype=np.float32)
    out[..., :len(BANDS)] = X
    out[..., len(BANDS):] = np.stack([
        indices.compute_ndvi(b["B08"], b["B04"]),
        indices.compute_ndwi(b["B08"], b["B11"]),
        indices.compute_gndvi(b["B08"], b["B03"]),
        indices.compute_evi(b["B08"], b["B04"], b["B02"]),
    ], axis=-1)
    return out


def fill_gaps(X: np.ndarray, causal: bool = False) -> np.ndarray:
    """Copy of dataset.fill_gaps: linear in time (nearest value at the ends), or last value carried forward."""
    steps = X.shape[1]
    seen = np.isfinite(X[:, :, 0])
    prev_val, prev_t = np.empty_like(X), np.empty(seen.shape, dtype=np.float32)
    value, when = np.full(X[:, 0].shape, np.nan, dtype=X.dtype), np.full(len(X), np.nan, dtype=np.float32)
    for t in range(steps):
        value = np.where(seen[:, t, None], X[:, t], value)
        when = np.where(seen[:, t], t, when)
        prev_val[:, t], prev_t[:, t] = value, when
    if causal:
        return prev_val
    next_val, next_t = np.empty_like(X), np.empty(seen.shape, dtype=np.float32)
    value, when = np.full(X[:, 0].shape, np.nan, dtype=X.dtype), np.full(len(X), np.nan, dtype=np.float32)
    for t in range(steps - 1, -1, -1):
        value = np.where(seen[:, t, None], X[:, t], value)
        when = np.where(seen[:, t], t, when)
        next_val[:, t], next_t[:, t] = value, when
    span = next_t - prev_t
    weight = np.where(span > 0, (np.arange(steps, dtype=np.float32) - prev_t) / np.where(span > 0, span, 1), 0.0)
    filled = prev_val + (next_val - prev_val) * weight[:, :, None]
    filled = np.where(np.isnan(prev_val), next_val, filled)
    filled = np.where(np.isnan(next_val), prev_val, filled)
    return filled


def lgbm_table(C: np.ndarray, k: int, dekads: int) -> np.ndarray:
    """03_lightgbm `table`: the first k dekads filled (seen part only), the rest empty, flattened."""
    out = np.full((len(C), dekads, C.shape[2]), np.nan, dtype=np.float32)
    out[:, :k] = fill_gaps(C[:, :k])
    return out.reshape(len(C), -1)


def lstm_input(C: np.ndarray, k: int, mean, std) -> np.ndarray:
    """05_lstm `lstm_input`: standardise, carry the last clear dekad forward (0 before the first), add the seen flag."""
    S = ((C[:, :k] - np.asarray(mean, dtype=np.float32)) / np.asarray(std, dtype=np.float32)).astype(np.float32)
    seen = np.isfinite(S[:, :, 0])
    out = np.empty(S.shape[:2] + (S.shape[2] + 1,), dtype=np.float32)
    last = np.zeros((len(S), S.shape[2]), dtype=np.float32)
    for t in range(k):
        last = np.where(seen[:, t, None], np.nan_to_num(S[:, t]), last)
        out[:, t, :-1] = last
    out[:, :, -1] = seen
    return out


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class SeasonModel:
    def __init__(self, kind: str, path: Path, spec: dict):
        self.kind, self.spec = kind, spec
        self.classes = spec["classes"]
        self.dekads = spec["dekads"]
        if kind == "lgbm":
            import lightgbm
            self.model = lightgbm.Booster(model_file=str(path))
        elif kind == "lstm":
            import onnxruntime
            self.model = onnxruntime.InferenceSession(str(path), providers=["CPUExecutionProvider"])
        else:
            raise ValueError(f"unknown model kind {kind}")

    def predict_proba(self, C: np.ndarray, k: int) -> np.ndarray:
        """Class probabilities [pixels, classes] after k dekads; C = channels [pixels, >= k dekads, 14].
        Pixels are processed CHUNK at a time: the LSTM needs memory for every pixel and dekad."""
        k = int(min(k, self.dekads))
        return np.concatenate([self._proba(C[s:s + CHUNK], k) for s in range(0, len(C), CHUNK)])

    def _proba(self, C: np.ndarray, k: int) -> np.ndarray:
        if self.kind == "lgbm":
            return np.asarray(self.model.predict(lgbm_table(C, k, self.dekads)), dtype=np.float64)
        scores = self.model.run(None, {"x": lstm_input(C, k, self.spec["mean"], self.spec["std"])})[0][:, k - 1]
        scores = scores - scores.max(axis=1, keepdims=True)
        p = np.exp(scores)
        return p / p.sum(axis=1, keepdims=True)


class EnsembleModel:
    """LightGBM and LSTM of one season; the mean of their class probabilities (06_final_evaluation)."""

    def __init__(self, spec: dict):
        self.spec, self.classes, self.dekads = spec, spec["classes"], spec["dekads"]
        self.parts = [SeasonModel(kind, MODEL_DIR / spec["file"][kind], spec) for kind in ("lgbm", "lstm")]

    def predict_proba(self, C: np.ndarray, k: int) -> np.ndarray:
        return np.mean([m.predict_proba(C, k) for m in self.parts], axis=0)


@lru_cache(maxsize=1)
def load_models() -> dict | None:
    """{"config": model.json, "winter": SeasonModel, "summer": SeasonModel}, or None if no model is installed."""
    config_path = MODEL_DIR / "model.json"
    if not config_path.exists():
        logger.warning("crop model not installed: %s is missing", config_path)
        return None
    config = json.loads(config_path.read_text())
    out = {"config": config}
    for season, spec in config["seasons"].items():
        if config["kind"] == "ensemble":
            out[season] = EnsembleModel(spec)
        else:
            out[season] = SeasonModel(config["kind"], MODEL_DIR / spec["file"], spec)
    logger.info("crop model loaded: %s %s", config["kind"], config.get("version"))
    return out


# ---------------------------------------------------------------------------
# Field
# ---------------------------------------------------------------------------

def classify_field(bands: np.ndarray, k: int, season: str, models: dict | None = None) -> dict:
    """
    bands: float32 [pixels, dekads, 10] reflectance of a field (NaN = no clear view); k = dekads seen.
    Every pixel is classified, then the field takes the mean probability of its pixels.
    status: ok | uncertain | not_cropland | too_early | too_large | no_clear_view | no_model
    """
    models = models if models is not None else load_models()
    if models is None:
        return {"status": "no_model"}
    config, model = models["config"], models[season]
    result = {"season": season, "dekads_seen": int(k), "model": config["kind"], "model_version": config.get("version"),
              "pixels": int(len(bands))}
    result["min_dekads"] = int(model.spec.get("min_dekads", 6))
    if k < result["min_dekads"]:
        return {**result, "status": "too_early"}
    if len(bands) > MAX_PIXELS:
        return {**result, "status": "too_large"}
    C = channels(bands[:, :k])
    clear = np.isfinite(C[:, :, 0]).any(axis=1)            # a pixel never seen clearly tells nothing
    result["pixels_used"] = int(clear.sum())
    if not clear.any():
        return {**result, "status": "no_clear_view"}
    p = model.predict_proba(C[clear], k)
    mean = p.mean(axis=0)
    order = np.argsort(mean)[::-1]
    crop = model.classes[order[0]]
    votes = np.bincount(p.argmax(axis=1), minlength=len(model.classes)) / len(p)
    result.update({
        "crop": crop,
        "confidence": float(mean[order[0]]),
        "agreement": float(votes[order[0]]),             # share of pixels whose own answer is this crop
        "probabilities": {model.classes[i]: round(float(mean[i]), 4) for i in order},
        "pixel_shares": {model.classes[i]: round(float(votes[i]), 4) for i in np.argsort(votes)[::-1] if votes[i] > 0},
    })
    if crop in NON_CROP:
        result["status"] = "not_cropland"
    elif result["confidence"] < config.get("min_confidence", 0.5):
        result["status"] = "uncertain"
    else:
        result["status"] = "ok"
    return result
