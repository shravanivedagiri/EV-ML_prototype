#!/usr/bin/env python3
"""ML model: should a NEW EV charging station be built at this location?

This file is the whole model -- data loading, feature engineering, labelling,
training, testing, saving and loading, and prediction. The API layer
(app/services/station_prediction_service.py) only imports from here.

Task
----
Binary classification with a Random Forest:
    1 = BUILD A STATION, 0 = DO NOT BUILD A STATION.

Target: "unserved demand gap"
-----------------------------
The data has no record of where stations *should* be built (chargers carry no
build dates), and "a charger exists here" is not the same question -- an
existing station is, by definition, a place that no longer needs a new one.
So the target is a planning rule built from three independent data sources.
A location is BUILD when ALL three hold:

  1. Unserved    -- no existing public charger (OpenChargeMap,
                    data/chargers_bengaluru.json) within UNSERVED_MIN_KM.
                    57% of candidate sites already have one within 1 km.
  2. Grid ready  -- an electrical substation (OSM/BESCOM) within GRID_MAX_KM.
                    1 km is used because every candidate site has one within
                    3 km, so a looser radius would not discriminate.
  3. Proven demand -- its demand score (mean percentile rank of POI density,
                    metro access, parking capacity and locality density, see
                    DEMAND_COMPONENTS) is at least the MEDIAN demand score of
                    the locations where Bengaluru's chargers already are, i.e.
                    the area is at least as busy as a typical place the market
                    has already found worth serving. The threshold is derived
                    from the data at training time, not hand-picked.

Samples are every OSM candidate site (data/candidate_sites_bengaluru.json:
parking, fuel stations, malls, bus and metro stations) plus random background
points inside the BBMP boundary box. Existing charger locations are used only
for coverage and for calibrating the demand threshold, never as labels.

Features are the city context around a point (POIs, substations, localities,
distance to the centre) plus current coverage (distance to the nearest
charger, chargers within 2 km). Because the label is a rule over these same
signals, the forest largely learns that rule: high test scores show it applies
the rule reliably to unseen areas, not that the rule is the only right one.

Evaluation
----------
Chargers cluster, so a random train/test split puts near-identical
neighbours on both sides and overstates accuracy. Every split here is
*spatial*: samples are grouped into SPATIAL_BLOCK_DEG grid cells and whole
cells go to either train or test (GroupShuffleSplit / GroupKFold).

  1. Hold out ~20% of spatial blocks as the test set.
  2. On the remaining 80%, run 5-fold spatial CV of the Random Forest
     (ROC-AUC) as a stability check.
  3. Fit on the 80% and report precision, recall, ROC-AUC, the confusion
     matrix and a classification report on the untouched test set. The ROC
     curve is saved to app/ml/outputs/station_model_roc.png.
  4. Refit on all data and save it with the metrics (app/ml/artifacts/).

Usage (from backend/):

    ../.venv/bin/python app/ml/station_model.py            # train, test, save model
    ../.venv/bin/python app/ml/station_model.py --no-save  # train and test only
    ../.venv/bin/python -m app.ml.station_model            # same, module form
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import sklearn
from sklearn.ensemble import RandomForestClassifier
from sklearn.inspection import permutation_importance
from sklearn.metrics import (
    accuracy_score,
    average_precision_score,
    classification_report,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
    roc_curve,
)
from sklearn.model_selection import GroupKFold, GroupShuffleSplit, cross_val_score

if __package__ in (None, ""):  # run as `python app/ml/station_model.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services import mock_store  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

RANDOM_STATE = 42

ARTIFACT_DIR = Path(__file__).resolve().parent / "artifacts"
MODEL_PATH = ARTIFACT_DIR / "station_model.joblib"
METRICS_PATH = ARTIFACT_DIR / "station_model_metrics.json"
OUTPUT_DIR = Path(__file__).resolve().parent / "outputs"
ROC_PNG_PATH = OUTPUT_DIR / "station_model_roc.png"

# Same BBMP / Greater Bengaluru Authority bounds every data file was fetched
# for (see data/README.md and site_service.BBMP_BBOX).
BBOX = {
    "min_lat": 12.8334905,
    "max_lat": 13.1426196,
    "min_lon": 77.4598797,
    "max_lon": 77.7840639,
}
CITY_CENTRE = (12.9716, 77.5946)  # MG Road / Vidhana Soudha area

# BUILD target (see module docstring)
UNSERVED_MIN_KM = 1.0  # no charger within this -> unserved
GRID_MAX_KM = 1.0  # substation within this -> grid ready
DEMAND_REFERENCE_QUANTILE = 0.5  # demand >= this quantile of existing-charger sites
CHARGER_COUNT_RADIUS_KM = 2.0
N_BACKGROUND = 400  # random points inside the BBOX added to the candidate sites
CLASS_NAMES = ("DO NOT BUILD A STATION", "BUILD A STATION")
SPATIAL_BLOCK_DEG = 0.02  # ~2.2 km grid cells for spatial splits
TEST_SIZE = 0.2
CV_FOLDS = 5
DECISION_THRESHOLD = 0.5

CATEGORIES = ("metro_station", "bus_station", "mall", "fuel_station", "parking")
DISTANCE_CAP_KM = 10.0
SELF_RADIUS_KM = 0.075  # POIs this close are the site itself, not its context
EARTH_RADIUS_KM = 6371.0

FEATURE_NAMES: list[str] = (
    [f"count_{c}_1km" for c in CATEGORIES]
    + [f"dist_{c}_km" for c in CATEGORIES]
    + [
        "poi_count_500m",
        "poi_count_2km",
        "parking_capacity_1km",
        "dist_substation_km",
        "nearest_substation_kv",
        "substations_3km",
        "localities_1km",
        "localities_3km",
        "dist_city_centre_km",
        "dist_charger_km",
        "chargers_2km",
    ]
)

# (feature, direction) -- direction -1 means "smaller is more demand".
DEMAND_COMPONENTS: list[tuple[str, int]] = [
    ("poi_count_2km", 1),
    ("poi_count_500m", 1),
    ("dist_metro_station_km", -1),
    ("parking_capacity_1km", 1),
    ("localities_3km", 1),
]

FEATURE_LABELS: dict[str, str] = {
    **{f"count_{c}_1km": f"{c.replace('_', ' ').title()}s within 1 km" for c in CATEGORIES},
    **{f"dist_{c}_km": f"Distance to nearest {c.replace('_', ' ')}" for c in CATEGORIES},
    "poi_count_500m": "POIs within 500 m",
    "poi_count_2km": "POIs within 2 km",
    "parking_capacity_1km": "Tagged parking spaces within 1 km",
    "dist_substation_km": "Distance to nearest substation",
    "nearest_substation_kv": "Nearest substation voltage (kV)",
    "substations_3km": "Substations within 3 km",
    "localities_1km": "Localities within 1 km",
    "localities_3km": "Localities within 3 km",
    "dist_city_centre_km": "Distance to city centre",
    "dist_charger_km": "Distance to nearest existing charger",
    "chargers_2km": "Existing chargers within 2 km",
}


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------


def haversine_matrix(lat_a: np.ndarray, lon_a: np.ndarray, lat_b: np.ndarray, lon_b: np.ndarray) -> np.ndarray:
    """Pairwise great-circle distances in km, shape (len(a), len(b))."""
    if len(lat_b) == 0:
        return np.full((len(lat_a), 0), np.inf)
    p1 = np.radians(lat_a)[:, None]
    p2 = np.radians(lat_b)[None, :]
    dphi = p2 - p1
    dlam = np.radians(lon_b)[None, :] - np.radians(lon_a)[:, None]
    h = np.sin(dphi / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dlam / 2) ** 2
    return 2 * EARTH_RADIUS_KM * np.arcsin(np.sqrt(np.clip(h, 0.0, 1.0)))


def _nearest(dist: np.ndarray) -> np.ndarray:
    if dist.shape[1] == 0:
        return np.full(dist.shape[0], DISTANCE_CAP_KM)
    return np.minimum(dist.min(axis=1), DISTANCE_CAP_KM)


# ---------------------------------------------------------------------------
# City context (everything features are built from)
# ---------------------------------------------------------------------------


def _voltage_kv(sub: dict[str, Any]) -> float:
    voltage = sub.get("bescom_voltage_class_kv")
    if voltage is None:
        osm = sub.get("osm_voltage_kv") or []
        voltage = osm[0] if isinstance(osm, list) and osm else osm if isinstance(osm, (int, float)) else None
    try:
        return float(voltage) if voltage is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


@dataclass
class CityContext:
    candidates: list[dict[str, Any]]
    cand_lat: np.ndarray
    cand_lon: np.ndarray
    cand_cat: np.ndarray
    cand_capacity: np.ndarray
    sub_lat: np.ndarray
    sub_lon: np.ndarray
    sub_kv: np.ndarray
    loc_lat: np.ndarray
    loc_lon: np.ndarray
    chargers: list[dict[str, Any]] = field(default_factory=list)
    chg_lat: np.ndarray = field(default_factory=lambda: np.zeros(0))
    chg_lon: np.ndarray = field(default_factory=lambda: np.zeros(0))

    @classmethod
    def load(cls) -> "CityContext":
        candidates = mock_store.load_candidate_sites()
        subs = [s for s in mock_store.load_substations() if s.get("latitude") is not None]
        locs = mock_store.load_localities()
        raw_chargers = mock_store.load_real_chargers() or []

        # One sample per OCM POI: a POI with 4 connectors is one station.
        seen: dict[Any, dict[str, Any]] = {}
        for c in raw_chargers:
            key = c.get("ocm_poi_id") or c.get("id")
            if key not in seen and c.get("latitude") is not None:
                seen[key] = c
        chargers = list(seen.values())

        return cls(
            candidates=candidates,
            cand_lat=np.array([c["latitude"] for c in candidates], dtype=float),
            cand_lon=np.array([c["longitude"] for c in candidates], dtype=float),
            cand_cat=np.array([c.get("category") or "unknown" for c in candidates]),
            cand_capacity=np.array([float(c.get("capacity") or 0) for c in candidates], dtype=float),
            sub_lat=np.array([s["latitude"] for s in subs], dtype=float),
            sub_lon=np.array([s["longitude"] for s in subs], dtype=float),
            sub_kv=np.array([_voltage_kv(s) for s in subs], dtype=float),
            loc_lat=np.array([loc["latitude"] for loc in locs], dtype=float),
            loc_lon=np.array([loc["longitude"] for loc in locs], dtype=float),
            chargers=chargers,
            chg_lat=np.array([c["latitude"] for c in chargers], dtype=float),
            chg_lon=np.array([c["longitude"] for c in chargers], dtype=float),
        )

    def nearest_charger_km(self, lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
        """Distance to the nearest existing charger: the coverage feature, the
        "unserved" part of the BUILD target and the planner's served filter."""
        if len(self.chg_lat) == 0:
            return np.full(len(lat), np.inf)
        return haversine_matrix(lat, lon, self.chg_lat, self.chg_lon).min(axis=1)


# ---------------------------------------------------------------------------
# Feature engineering
# ---------------------------------------------------------------------------


def build_features(ctx: CityContext, lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    """Feature matrix, columns in FEATURE_NAMES order. Shared by training and
    inference so the two can never drift apart."""
    lat = np.asarray(lat, dtype=float)
    lon = np.asarray(lon, dtype=float)

    d_cand = haversine_matrix(lat, lon, ctx.cand_lat, ctx.cand_lon)
    d_sub = haversine_matrix(lat, lon, ctx.sub_lat, ctx.sub_lon)
    d_loc = haversine_matrix(lat, lon, ctx.loc_lat, ctx.loc_lon)

    # One rule for every point (charger, candidate or background): POIs
    # within SELF_RADIUS_KM are "the spot itself" and are ignored, so the
    # features describe only the surroundings. Without this, a candidate
    # site is always 0 km from its own category while a charger usually
    # isn't, and the model learns that artifact instead of real context.
    context = d_cand > SELF_RADIUS_KM
    within_1km = (d_cand <= 1.0) & context

    columns: list[np.ndarray] = []
    for cat in CATEGORIES:
        mask = ctx.cand_cat == cat
        columns.append((within_1km[:, mask]).sum(axis=1).astype(float))
    for cat in CATEGORIES:
        mask = ctx.cand_cat == cat
        columns.append(_nearest(np.where(context[:, mask], d_cand[:, mask], np.inf)))

    columns.append(((d_cand <= 0.5) & context).sum(axis=1).astype(float))
    columns.append(((d_cand <= 2.0) & context).sum(axis=1).astype(float))
    columns.append((within_1km * ctx.cand_capacity[None, :]).sum(axis=1))

    if d_sub.shape[1]:
        idx = d_sub.argmin(axis=1)
        columns.append(np.minimum(d_sub[np.arange(len(lat)), idx], DISTANCE_CAP_KM))
        columns.append(ctx.sub_kv[idx])
    else:
        columns.append(np.full(len(lat), DISTANCE_CAP_KM))
        columns.append(np.zeros(len(lat)))
    columns.append((d_sub <= 3.0).sum(axis=1).astype(float))

    columns.append((d_loc <= 1.0).sum(axis=1).astype(float))
    columns.append((d_loc <= 3.0).sum(axis=1).astype(float))

    centre = haversine_matrix(lat, lon, np.array([CITY_CENTRE[0]]), np.array([CITY_CENTRE[1]]))[:, 0]
    columns.append(centre)

    # Current charging coverage -- the "gap" half of build-or-not.
    columns.append(np.minimum(ctx.nearest_charger_km(lat, lon), DISTANCE_CAP_KM))
    if len(ctx.chg_lat):
        d_chg = haversine_matrix(lat, lon, ctx.chg_lat, ctx.chg_lon)
        columns.append((d_chg <= CHARGER_COUNT_RADIUS_KM).sum(axis=1).astype(float))
    else:
        columns.append(np.zeros(len(lat)))

    X = np.column_stack(columns)
    assert X.shape[1] == len(FEATURE_NAMES)
    return X


# ---------------------------------------------------------------------------
# Dataset
# ---------------------------------------------------------------------------


@dataclass
class Dataset:
    X: np.ndarray
    y: np.ndarray
    groups: np.ndarray
    lat: np.ndarray
    lon: np.ndarray
    source: np.ndarray  # "candidate" | "background"
    demand_threshold: float = 0.0


def spatial_groups(lat: np.ndarray, lon: np.ndarray, block_deg: float = SPATIAL_BLOCK_DEG) -> np.ndarray:
    rows = np.floor(lat / block_deg).astype(int)
    cols = np.floor(lon / block_deg).astype(int)
    return rows * 100_000 + cols


def demand_score(X: np.ndarray, reference: np.ndarray) -> np.ndarray:
    """Mean percentile rank (0..1) of the DEMAND_COMPONENTS, ranked against a
    fixed reference matrix (all candidate sites) so a point's score does not
    depend on which other points are in the batch."""
    idx = {name: i for i, name in enumerate(FEATURE_NAMES)}
    ranks = []
    for name, direction in DEMAND_COMPONENTS:
        ref = np.sort(reference[:, idx[name]] * direction)
        vals = X[:, idx[name]] * direction
        ranks.append(np.searchsorted(ref, vals, side="right") / max(len(ref), 1))
    return np.mean(ranks, axis=0)


def build_labels(X: np.ndarray, demand: np.ndarray, demand_threshold: float) -> np.ndarray:
    """BUILD (1) = unserved AND grid ready AND proven demand."""
    idx = {name: i for i, name in enumerate(FEATURE_NAMES)}
    unserved = X[:, idx["dist_charger_km"]] >= UNSERVED_MIN_KM
    grid_ready = X[:, idx["dist_substation_km"]] <= GRID_MAX_KM
    return (unserved & grid_ready & (demand >= demand_threshold)).astype(int)


def build_dataset(ctx: CityContext, random_state: int = RANDOM_STATE) -> Dataset:
    if len(ctx.chargers) == 0:
        raise RuntimeError(
            "No real chargers loaded (data/chargers_bengaluru.json missing). "
            "The model needs real charger locations to measure coverage and demand."
        )
    rng = np.random.default_rng(random_state)

    bg_lat = rng.uniform(BBOX["min_lat"], BBOX["max_lat"], N_BACKGROUND)
    bg_lon = rng.uniform(BBOX["min_lon"], BBOX["max_lon"], N_BACKGROUND)
    lat = np.concatenate([ctx.cand_lat, bg_lat])
    lon = np.concatenate([ctx.cand_lon, bg_lon])
    source = np.array(["candidate"] * len(ctx.cand_lat) + ["background"] * N_BACKGROUND)

    X = build_features(ctx, lat, lon)
    reference = X[: len(ctx.cand_lat)]

    # Demand bar = median demand where the market already built chargers.
    X_chg = build_features(ctx, ctx.chg_lat, ctx.chg_lon)
    threshold = float(np.quantile(demand_score(X_chg, reference), DEMAND_REFERENCE_QUANTILE))

    y = build_labels(X, demand_score(X, reference), threshold)
    return Dataset(
        X=X, y=y, groups=spatial_groups(lat, lon), lat=lat, lon=lon, source=source, demand_threshold=threshold
    )


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


MODEL_NAME = "random_forest"


def make_model() -> RandomForestClassifier:
    return RandomForestClassifier(
        n_estimators=400,
        min_samples_leaf=3,
        class_weight="balanced_subsample",
        n_jobs=-1,
        random_state=RANDOM_STATE,
    )


def candidate_models() -> dict[str, Any]:
    """Kept for compatibility with existing callers: the only model is the Random Forest."""
    return {MODEL_NAME: make_model()}


def _test_metrics(y_true: np.ndarray, proba: np.ndarray, threshold: float = DECISION_THRESHOLD) -> dict[str, Any]:
    pred = (proba >= threshold).astype(int)
    tn, fp, fn, tp = confusion_matrix(y_true, pred, labels=[0, 1]).ravel()
    return {
        "roc_auc": round(float(roc_auc_score(y_true, proba)), 4),
        "average_precision": round(float(average_precision_score(y_true, proba)), 4),
        "accuracy": round(float(accuracy_score(y_true, pred)), 4),
        "precision": round(float(precision_score(y_true, pred, zero_division=0)), 4),
        "recall": round(float(recall_score(y_true, pred, zero_division=0)), 4),
        "f1": round(float(f1_score(y_true, pred, zero_division=0)), 4),
        "confusion_matrix": {"tn": int(tn), "fp": int(fp), "fn": int(fn), "tp": int(tp)},
        "threshold": threshold,
        "roc_curve": _roc_points(y_true, proba),
        "classification_report": classification_report(
            y_true, pred, labels=[0, 1], target_names=list(CLASS_NAMES), output_dict=True, zero_division=0
        ),
    }


def recommend(proba: Any, threshold: float = DECISION_THRESHOLD) -> Any:
    """Map BUILD probabilities to "BUILD A STATION" / "DO NOT BUILD A STATION"."""
    if np.ndim(proba) == 0:
        return CLASS_NAMES[int(float(proba) >= threshold)]
    return np.where(np.asarray(proba) >= threshold, CLASS_NAMES[1], CLASS_NAMES[0])


def _roc_points(y_true: np.ndarray, proba: np.ndarray, max_points: int = 60) -> list[dict[str, Any]]:
    fpr, tpr, thr = roc_curve(y_true, proba)
    keep = np.unique(np.linspace(0, len(fpr) - 1, min(len(fpr), max_points)).astype(int))
    return [
        {
            "fpr": round(float(fpr[i]), 4),
            "tpr": round(float(tpr[i]), 4),
            "threshold": None if not np.isfinite(thr[i]) else round(float(thr[i]), 4),
        }
        for i in keep
    ]


def save_roc_png(points: list[dict[str, Any]], auc: float, path: Path = ROC_PNG_PATH) -> bool:
    """Save the ROC curve image. Returns False if matplotlib is not installed."""
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fig, ax = plt.subplots(figsize=(5.5, 5))
    ax.plot([p["fpr"] for p in points], [p["tpr"] for p in points], lw=2, label=f"Random Forest (AUC = {auc:.4f})")
    ax.plot([0, 1], [0, 1], ls="--", color="grey", lw=1, label="Chance")
    ax.set_xlabel("False positive rate")
    ax.set_ylabel("True positive rate (recall)")
    ax.set_title("Build-a-station model: ROC curve (spatial test set)")
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1.01)
    ax.legend(loc="lower right")
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)
    return True


def train_and_evaluate(ctx: CityContext | None = None, verbose: bool = True) -> tuple[Any, dict[str, Any]]:
    """Full pipeline. Returns (final model fit on all data, metrics report)."""
    ctx = ctx or CityContext.load()
    data = build_dataset(ctx)

    def log(msg: str) -> None:
        if verbose:
            print(msg)

    log(
        f"Target: BUILD A STATION = no charger within {UNSERVED_MIN_KM:g} km AND substation within "
        f"{GRID_MAX_KM:g} km AND demand score >= {data.demand_threshold:.3f} "
        "(median of existing charger sites)"
    )
    log(
        f"Dataset: {len(data.y)} samples ({int((data.source == 'candidate').sum())} candidate sites + "
        f"{int((data.source == 'background').sum())} background points) -- "
        f"{int(data.y.sum())} BUILD, {int((data.y == 0).sum())} DO NOT BUILD"
    )

    # 1. Spatial hold-out split
    splitter = GroupShuffleSplit(n_splits=1, test_size=TEST_SIZE, random_state=RANDOM_STATE)
    train_idx, test_idx = next(splitter.split(data.X, data.y, data.groups))
    X_tr, y_tr, g_tr = data.X[train_idx], data.y[train_idx], data.groups[train_idx]
    X_te, y_te = data.X[test_idx], data.y[test_idx]
    log(f"Spatial split: {len(train_idx)} train / {len(test_idx)} test samples, no grid cell in both")

    # 2. Spatial CV of the Random Forest on the training portion
    cv = GroupKFold(n_splits=CV_FOLDS)
    scores = cross_val_score(make_model(), X_tr, y_tr, groups=g_tr, cv=cv, scoring="roc_auc")
    cv_results = {MODEL_NAME: {"mean_roc_auc": round(float(scores.mean()), 4), "std_roc_auc": round(float(scores.std()), 4)}}
    log(f"Random Forest {CV_FOLDS}-fold spatial CV ROC-AUC: {scores.mean():.3f} +/- {scores.std():.3f}")
    best_name = MODEL_NAME

    # 3. Test on untouched spatial blocks
    model = make_model()
    model.fit(X_tr, y_tr)
    proba_te = model.predict_proba(X_te)[:, 1]
    pred_te = (proba_te >= DECISION_THRESHOLD).astype(int)
    test = _test_metrics(y_te, proba_te)
    cm = test["confusion_matrix"]
    log("")
    log(f"=== Test set evaluation ({len(test_idx)} samples, threshold {DECISION_THRESHOLD}) ===")
    log(f"Precision Score : {test['precision']:.4f}")
    log(f"Recall Score    : {test['recall']:.4f}")
    log(f"ROC-AUC Score   : {test['roc_auc']:.4f}")
    log("")
    log("Confusion Matrix (rows = actual, columns = predicted):")
    log(f"  {'':<24}{'DO NOT BUILD':>14}{'BUILD':>8}")
    log(f"  {'DO NOT BUILD A STATION':<24}{cm['tn']:>14}{cm['fp']:>8}")
    log(f"  {'BUILD A STATION':<24}{cm['fn']:>14}{cm['tp']:>8}")
    log("")
    log("Classification Report:")
    log(classification_report(y_te, pred_te, labels=[0, 1], target_names=list(CLASS_NAMES), digits=4, zero_division=0))

    perm = permutation_importance(
        model, X_te, y_te, scoring="roc_auc", n_repeats=10, random_state=RANDOM_STATE, n_jobs=-1
    )
    importance = sorted(
        (
            {
                "feature": FEATURE_NAMES[i],
                "label": FEATURE_LABELS[FEATURE_NAMES[i]],
                "importance": round(float(perm.importances_mean[i]), 4),
            }
            for i in range(len(FEATURE_NAMES))
        ),
        key=lambda r: r["importance"],
        reverse=True,
    )
    log("Top features (permutation importance on test, ROC-AUC drop):")
    for row in importance[:6]:
        log(f"  {row['label']:<40} {row['importance']:+.4f}")

    # 4. Final model on all data
    final = make_model()
    final.fit(data.X, data.y)

    report = {
        "model_name": best_name,
        "trained_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sklearn_version": sklearn.__version__,
        "n_samples": int(len(data.y)),
        "n_positive": int(data.y.sum()),
        "n_negative": int((data.y == 0).sum()),
        "n_train": int(len(train_idx)),
        "n_test": int(len(test_idx)),
        "features": FEATURE_NAMES,
        "target": {
            "name": "build_new_station",
            "classes": list(CLASS_NAMES),
            "rule": "BUILD A STATION = no charger within unserved_min_km AND substation within grid_max_km "
            "AND demand score >= demand_threshold (median demand of existing charger sites)",
            "unserved_min_km": UNSERVED_MIN_KM,
            "grid_max_km": GRID_MAX_KM,
            "demand_threshold": round(data.demand_threshold, 4),
            "demand_components": [name for name, _ in DEMAND_COMPONENTS],
        },
        "cv": {"folds": CV_FOLDS, "strategy": "GroupKFold on spatial blocks (Random Forest only)", "results": cv_results},
        "test": test,
        "feature_importance": importance,
        "data_sources": {
            "samples": "OSM candidate sites (data/candidate_sites_bengaluru.json) + random background points",
            "labels": "Unserved demand gap: no charger within 1 km + substation within 1 km + proven demand",
            "coverage": "OpenChargeMap public chargers (data/chargers_bengaluru.json)",
            "features": "OSM candidate sites, OSM/BESCOM substations, OSM localities, OCM chargers",
        },
    }
    return final, report


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def save(model: Any, report: dict[str, Any]) -> None:
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    joblib.dump({"model": model, "features": FEATURE_NAMES, "report": report}, MODEL_PATH, compress=3)
    METRICS_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")


def load() -> tuple[Any, dict[str, Any]]:
    bundle = joblib.load(MODEL_PATH)
    if bundle.get("features") != FEATURE_NAMES:
        raise ValueError("Saved model was trained on a different feature set; retrain it.")
    return bundle["model"], bundle["report"]


# ---------------------------------------------------------------------------
# Prediction
# ---------------------------------------------------------------------------


def predict_proba(model: Any, ctx: CityContext, lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    return model.predict_proba(build_features(ctx, lat, lon))[:, 1]


def feature_dict(X_row: np.ndarray) -> dict[str, float]:
    return {name: round(float(v), 3) for name, v in zip(FEATURE_NAMES, X_row)}


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin(math.radians(lat2 - lat1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(
        math.radians(lon2 - lon1) / 2
    ) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def suppress_nearby(rows: list[dict[str, Any]], min_km: float, limit: int) -> list[dict[str, Any]]:
    """Greedy spatial de-duplication of a probability-sorted list, so the
    planner sees distinct areas instead of five parking lots on one road."""
    picked: list[dict[str, Any]] = []
    for row in rows:
        if all(_haversine_km(row["latitude"], row["longitude"], p["latitude"], p["longitude"]) >= min_km for p in picked):
            picked.append(row)
            if len(picked) >= limit:
                break
    return picked


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="Train and test the build-a-new-station Random Forest.")
    parser.add_argument("--no-save", action="store_true", help="Do not overwrite the saved model / metrics.")
    args = parser.parse_args()

    model, report = train_and_evaluate(verbose=True)
    if save_roc_png(report["test"]["roc_curve"], report["test"]["roc_auc"]):
        print(f"ROC Curve saved to {ROC_PNG_PATH}")
    else:
        print("ROC Curve image skipped: matplotlib is not installed (pip install matplotlib)")
    if not args.no_save:
        save(model, report)
        print(f"Saved model to {MODEL_PATH}")
        print(f"Saved metrics to {METRICS_PATH}")


if __name__ == "__main__":
    main()
