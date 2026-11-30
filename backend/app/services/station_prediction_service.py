"""Serves the charging station prediction model (app/ml/station_model.py) to
the planner API. Loads the saved artifact once; if it is missing or was saved
by an incompatible scikit-learn, trains a fresh model in-process (a few
seconds) so the endpoint keeps working.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any

import numpy as np
from fastapi import HTTPException, status

from app.ml import station_model as sm
from app.schemas.station_prediction import (
    FeatureImportanceRead,
    PointPredictionRead,
    PredictedStationRead,
    PredictionFeature,
    StationModelInfoRead,
)

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 15
MAX_LIMIT = 50
UNSERVED_MIN_KM = sm.UNSERVED_MIN_KM  # no charger within this -> candidate is unserved
SPREAD_MIN_KM = 1.0  # predictions shown at least this far apart
KEY_FEATURE_COUNT = 4


@lru_cache(maxsize=1)
def _context() -> sm.CityContext:
    return sm.CityContext.load()


@lru_cache(maxsize=1)
def _model() -> tuple[Any, dict[str, Any]]:
    try:
        return sm.load()
    except Exception as exc:  # missing file, version mismatch, changed features
        logger.warning("Station model artifact unusable (%s); training in-process.", exc)
        try:
            return sm.train_and_evaluate(_context(), verbose=False)
        except RuntimeError as train_exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(train_exc)) from train_exc


def _key_features(X_row: np.ndarray, report: dict[str, Any]) -> list[PredictionFeature]:
    values = sm.feature_dict(X_row)
    top = [row["feature"] for row in report.get("feature_importance", [])][:KEY_FEATURE_COUNT]
    return [PredictionFeature(key=f, label=sm.FEATURE_LABELS[f], value=values[f]) for f in top]


@lru_cache(maxsize=1)
def _scored_candidates() -> list[dict[str, Any]]:
    ctx = _context()
    model, report = _model()
    if not ctx.candidates:
        return []
    X = sm.build_features(ctx, ctx.cand_lat, ctx.cand_lon)
    proba = model.predict_proba(X)[:, 1]
    nearest = ctx.nearest_charger_km(ctx.cand_lat, ctx.cand_lon)
    rows = []
    for i, cand in enumerate(ctx.candidates):
        rows.append(
            {
                "id": cand["id"],
                "name": cand.get("name") or cand.get("category", "site").replace("_", " ").title(),
                "category": cand.get("category") or "unknown",
                "latitude": cand["latitude"],
                "longitude": cand["longitude"],
                "probability": float(proba[i]),
                "nearest_charger_km": None if not np.isfinite(nearest[i]) else float(nearest[i]),
                "X": X[i],
            }
        )
    rows.sort(key=lambda r: r["probability"], reverse=True)
    return rows


def list_predicted_stations(limit: int = DEFAULT_LIMIT) -> list[PredictedStationRead]:
    """Top unserved candidate sites by BUILD probability, spread apart."""
    _, report = _model()
    limit = max(1, min(limit, MAX_LIMIT))
    unserved = [
        r for r in _scored_candidates() if r["nearest_charger_km"] is None or r["nearest_charger_km"] >= UNSERVED_MIN_KM
    ]
    picked = sm.suppress_nearby(unserved, SPREAD_MIN_KM, limit)
    return [
        PredictedStationRead(
            rank=i + 1,
            id=r["id"],
            name=r["name"],
            category=r["category"],
            latitude=r["latitude"],
            longitude=r["longitude"],
            probability=round(r["probability"], 4),
            recommendation=sm.recommend(r["probability"]),
            nearest_charger_km=None if r["nearest_charger_km"] is None else round(r["nearest_charger_km"], 2),
            key_features=_key_features(r["X"], report),
        )
        for i, r in enumerate(picked)
    ]


def predict_point(latitude: float, longitude: float) -> PointPredictionRead:
    bbox = sm.BBOX
    if not (bbox["min_lat"] <= latitude <= bbox["max_lat"] and bbox["min_lon"] <= longitude <= bbox["max_lon"]):
        raise HTTPException(
            status_code=422,
            detail="Location is outside the Bengaluru (BBMP) area the model was trained on.",
        )
    ctx = _context()
    model, report = _model()
    lat, lon = np.array([latitude]), np.array([longitude])
    X = sm.build_features(ctx, lat, lon)
    probability = float(model.predict_proba(X)[0, 1])
    nearest = float(ctx.nearest_charger_km(lat, lon)[0])
    nearest_km = None if not np.isfinite(nearest) else round(nearest, 2)
    return PointPredictionRead(
        latitude=latitude,
        longitude=longitude,
        probability=round(probability, 4),
        predicted_station=probability >= sm.DECISION_THRESHOLD,
        recommendation=sm.recommend(probability),
        nearest_charger_km=nearest_km,
        already_served=nearest_km is not None and nearest_km < UNSERVED_MIN_KM,
        key_features=_key_features(X[0], report),
    )


def model_info() -> StationModelInfoRead:
    _, report = _model()
    test = report["test"]
    return StationModelInfoRead(
        model_name=report["model_name"],
        trained_at=report["trained_at"],
        n_samples=report["n_samples"],
        n_positive=report["n_positive"],
        n_negative=report["n_negative"],
        n_train=report["n_train"],
        n_test=report["n_test"],
        test_roc_auc=test["roc_auc"],
        test_average_precision=test["average_precision"],
        test_accuracy=test["accuracy"],
        test_precision=test["precision"],
        test_recall=test["recall"],
        test_f1=test["f1"],
        confusion_matrix=test["confusion_matrix"],
        cv_results=report["cv"]["results"],
        feature_importance=[FeatureImportanceRead(**row) for row in report["feature_importance"]],
        data_sources=report["data_sources"],
    )
