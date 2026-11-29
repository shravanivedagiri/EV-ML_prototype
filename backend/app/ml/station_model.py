"""ML model: predicting EV charging station locations for the planner.

This file is the whole model -- data loading, feature engineering, training,
testing, model selection, saving and loading, and prediction. The API layer
(app/services/station_prediction_service.py) only imports from here.

Task
----
Binary classification: "does a location look like a place where a public EV
charging station gets built in Bengaluru?"

  label 1 (positive)  real, currently-listed public charger locations from
                      OpenChargeMap (data/chargers_bengaluru.json), one
                      sample per OCM POI (multi-connector POIs deduplicated).
  label 0 (negative)  OSM candidate sites (data/candidate_sites_bengaluru.json)
                      with no charger within NEGATIVE_MIN_CHARGER_KM, plus a
                      sample of random background points inside the BBMP
                      boundary box, filtered the same way. Candidates between
                      POSITIVE_MATCH_KM and NEGATIVE_MIN_CHARGER_KM of a charger
                      are ambiguous and left out of training entirely.

Features are computed ONLY from the city context around a point -- POIs,
substations, localities, distance to the centre. Distance to existing
chargers is deliberately NOT a feature: that is the label, and including it
would let the model "predict" stations by looking them up.

At inference time the model scores every candidate site. The planner sees the
ones with a high predicted probability that do NOT already have a charger
nearby: places whose surroundings look like Bengaluru's existing charging
locations but which are still unserved.

Evaluation
----------
Chargers cluster, so a random train/test split puts near-identical
neighbours on both sides and overstates accuracy. Every split here is
*spatial*: samples are grouped into SPATIAL_BLOCK_DEG grid cells and whole
cells go to either train or test (GroupShuffleSplit / GroupKFold).

  1. Hold out ~20% of spatial blocks as the test set.
  2. On the remaining 80%, compare candidate models with 5-fold spatial CV
     (ROC-AUC); pick the best.
  3. Fit the winner on the 80%, report ROC-AUC, average precision, accuracy,
     precision, recall, F1 and the confusion matrix on the untouched test set,
     plus permutation feature importance.
  4. Refit the winner on all data and save it with the metrics.

Usage (from backend/):

    python -m app.ml.station_model            # train, test, save artifact
    python -m app.ml.station_model --no-save  # train and test only
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import sklearn
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.inspection import permutation_importance
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    average_precision_score,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.model_selection import GroupKFold, GroupShuffleSplit, cross_val_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from app.services import mock_store

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

RANDOM_STATE = 42

ARTIFACT_DIR = Path(__file__).resolve().parent / "artifacts"
MODEL_PATH = ARTIFACT_DIR / "station_model.joblib"
METRICS_PATH = ARTIFACT_DIR / "station_model_metrics.json"

# Same BBMP / Greater Bengaluru Authority bounds every data file was fetched
# for (see data/README.md and site_service.BBMP_BBOX).
BBOX = {
    "min_lat": 12.8334905,
    "max_lat": 13.1426196,
    "min_lon": 77.4598797,
    "max_lon": 77.7840639,
}
CITY_CENTRE = (12.9716, 77.5946)  # MG Road / Vidhana Soudha area

POSITIVE_MATCH_KM = 0.3  # a candidate this close to a charger is "served"
NEGATIVE_MIN_CHARGER_KM = 1.0  # negatives must be at least this far from any charger
BACKGROUND_NEGATIVES_PER_POSITIVE = 1.5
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
    ]
)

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
        """Distance to the nearest existing charger. Used for LABELS and for
        the planner's "already served" filter -- never as a model feature."""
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
    source: np.ndarray  # "charger" | "candidate" | "background"


def spatial_groups(lat: np.ndarray, lon: np.ndarray, block_deg: float = SPATIAL_BLOCK_DEG) -> np.ndarray:
    rows = np.floor(lat / block_deg).astype(int)
    cols = np.floor(lon / block_deg).astype(int)
    return rows * 100_000 + cols


def build_dataset(ctx: CityContext, random_state: int = RANDOM_STATE) -> Dataset:
    if len(ctx.chargers) == 0:
        raise RuntimeError(
            "No real chargers loaded (data/chargers_bengaluru.json missing). "
            "The model needs real charger locations as positive labels."
        )
    rng = np.random.default_rng(random_state)

    in_box = (
        (ctx.chg_lat >= BBOX["min_lat"])
        & (ctx.chg_lat <= BBOX["max_lat"])
        & (ctx.chg_lon >= BBOX["min_lon"])
        & (ctx.chg_lon <= BBOX["max_lon"])
    )
    pos_lat, pos_lon = ctx.chg_lat[in_box], ctx.chg_lon[in_box]

    cand_dist = ctx.nearest_charger_km(ctx.cand_lat, ctx.cand_lon)
    neg_mask = cand_dist >= NEGATIVE_MIN_CHARGER_KM
    cneg_lat, cneg_lon = ctx.cand_lat[neg_mask], ctx.cand_lon[neg_mask]

    n_bg = int(len(pos_lat) * BACKGROUND_NEGATIVES_PER_POSITIVE)
    bg_lat_all = rng.uniform(BBOX["min_lat"], BBOX["max_lat"], n_bg * 3)
    bg_lon_all = rng.uniform(BBOX["min_lon"], BBOX["max_lon"], n_bg * 3)
    keep = ctx.nearest_charger_km(bg_lat_all, bg_lon_all) >= NEGATIVE_MIN_CHARGER_KM
    bg_lat, bg_lon = bg_lat_all[keep][:n_bg], bg_lon_all[keep][:n_bg]

    lat = np.concatenate([pos_lat, cneg_lat, bg_lat])
    lon = np.concatenate([pos_lon, cneg_lon, bg_lon])
    y = np.concatenate([np.ones(len(pos_lat)), np.zeros(len(cneg_lat)), np.zeros(len(bg_lat))]).astype(int)
    source = np.array(["charger"] * len(pos_lat) + ["candidate"] * len(cneg_lat) + ["background"] * len(bg_lat))

    X = build_features(ctx, lat, lon)
    return Dataset(X=X, y=y, groups=spatial_groups(lat, lon), lat=lat, lon=lon, source=source)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


def candidate_models() -> dict[str, Any]:
    return {
        "logistic_regression": Pipeline(
            [
                ("scale", StandardScaler()),
                ("clf", LogisticRegression(max_iter=2000, class_weight="balanced", random_state=RANDOM_STATE)),
            ]
        ),
        "random_forest": RandomForestClassifier(
            n_estimators=400,
            min_samples_leaf=3,
            class_weight="balanced_subsample",
            n_jobs=-1,
            random_state=RANDOM_STATE,
        ),
        "gradient_boosting": HistGradientBoostingClassifier(
            max_iter=300,
            learning_rate=0.05,
            max_leaf_nodes=15,
            l2_regularization=1.0,
            class_weight="balanced",
            random_state=RANDOM_STATE,
        ),
    }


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
    }


def train_and_evaluate(ctx: CityContext | None = None, verbose: bool = True) -> tuple[Any, dict[str, Any]]:
    """Full pipeline. Returns (final model fit on all data, metrics report)."""
    ctx = ctx or CityContext.load()
    data = build_dataset(ctx)

    def log(msg: str) -> None:
        if verbose:
            print(msg)

    log(
        f"Dataset: {len(data.y)} samples -- {int(data.y.sum())} charger locations (positive), "
        f"{int((data.source == 'candidate').sum())} unserved candidate sites + "
        f"{int((data.source == 'background').sum())} background points (negative)"
    )

    # 1. Spatial hold-out split
    splitter = GroupShuffleSplit(n_splits=1, test_size=TEST_SIZE, random_state=RANDOM_STATE)
    train_idx, test_idx = next(splitter.split(data.X, data.y, data.groups))
    X_tr, y_tr, g_tr = data.X[train_idx], data.y[train_idx], data.groups[train_idx]
    X_te, y_te = data.X[test_idx], data.y[test_idx]
    log(f"Spatial split: {len(train_idx)} train / {len(test_idx)} test samples, no grid cell in both")

    # 2. Model selection with spatial CV on the training portion
    cv = GroupKFold(n_splits=CV_FOLDS)
    cv_results: dict[str, dict[str, float]] = {}
    for name, model in candidate_models().items():
        scores = cross_val_score(model, X_tr, y_tr, groups=g_tr, cv=cv, scoring="roc_auc")
        cv_results[name] = {"mean_roc_auc": round(float(scores.mean()), 4), "std_roc_auc": round(float(scores.std()), 4)}
        log(f"  CV {name:<20} ROC-AUC {scores.mean():.3f} +/- {scores.std():.3f}")
    best_name = max(cv_results, key=lambda n: cv_results[n]["mean_roc_auc"])
    log(f"Selected model: {best_name}")

    # 3. Test on untouched spatial blocks
    model = candidate_models()[best_name]
    model.fit(X_tr, y_tr)
    proba_te = model.predict_proba(X_te)[:, 1]
    test = _test_metrics(y_te, proba_te)
    log(
        f"Test: ROC-AUC {test['roc_auc']:.3f}  AP {test['average_precision']:.3f}  "
        f"accuracy {test['accuracy']:.3f}  precision {test['precision']:.3f}  "
        f"recall {test['recall']:.3f}  F1 {test['f1']:.3f}"
    )
    cm = test["confusion_matrix"]
    log(f"Confusion matrix: TN={cm['tn']} FP={cm['fp']} FN={cm['fn']} TP={cm['tp']}")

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
    final = candidate_models()[best_name]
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
        "cv": {"folds": CV_FOLDS, "strategy": "GroupKFold on spatial blocks", "results": cv_results},
        "test": test,
        "feature_importance": importance,
        "data_sources": {
            "positives": "OpenChargeMap public chargers (data/chargers_bengaluru.json)",
            "negatives": "OSM candidate sites >= 1 km from any charger + random background points",
            "features": "OSM candidate sites, OSM/BESCOM substations, OSM localities",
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
    parser = argparse.ArgumentParser(description="Train and test the charging station prediction model.")
    parser.add_argument("--no-save", action="store_true", help="Evaluate only; do not write the artifact.")
    args = parser.parse_args()

    model, report = train_and_evaluate(verbose=True)
    if not args.no_save:
        save(model, report)
        print(f"Saved model to {MODEL_PATH}")
        print(f"Saved metrics to {METRICS_PATH}")


if __name__ == "__main__":
    main()
