import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.api.deps import require_planner
from app.main import app
from app.ml import station_model as sm
from app.schemas.auth import AuthUser


@pytest.fixture(scope="module")
def ctx():
    return sm.CityContext.load()


def test_coverage_features_reflect_existing_chargers(ctx):
    """Current coverage is an input to the build decision."""
    assert {"dist_charger_km", "chargers_2km"} <= set(sm.FEATURE_NAMES)
    i = sm.FEATURE_NAMES.index("dist_charger_km")
    X = sm.build_features(ctx, ctx.chg_lat[:5], ctx.chg_lon[:5])
    assert np.allclose(X[:, i], 0.0, atol=1e-6)  # standing at a charger, the gap is zero


def test_feature_matrix_shape_and_finite(ctx):
    X = sm.build_features(ctx, ctx.cand_lat[:50], ctx.cand_lon[:50])
    assert X.shape == (50, len(sm.FEATURE_NAMES))
    assert np.isfinite(X).all()


def test_build_target_is_unserved_grid_ready_demand_gap(ctx):
    data = sm.build_dataset(ctx)
    assert set(np.unique(data.y)) == {0, 1}
    idx = {n: i for i, n in enumerate(sm.FEATURE_NAMES)}
    build = data.y == 1
    assert (data.X[build, idx["dist_charger_km"]] >= sm.UNSERVED_MIN_KM).all()
    assert (data.X[build, idx["dist_substation_km"]] <= sm.GRID_MAX_KM).all()
    # Not a station-existence label: a place that already has a charger is never BUILD.
    served = data.X[:, idx["dist_charger_km"]] < sm.UNSERVED_MIN_KM
    assert (data.y[served] == 0).all()


def test_random_forest_only():
    assert list(sm.candidate_models()) == ["random_forest"]
    _, report = sm.load()
    assert report["model_name"] == "random_forest"


def test_recommend_labels():
    assert sm.recommend(0.9) == "BUILD A STATION"
    assert sm.recommend(0.1) == "DO NOT BUILD A STATION"


def test_report_has_roc_curve_and_classification_report():
    _, report = sm.load()
    roc = report["test"]["roc_curve"]
    assert roc[0]["fpr"] == 0 and roc[-1]["tpr"] == 1
    assert "BUILD A STATION" in report["test"]["classification_report"]


def test_saved_model_beats_chance_on_spatial_test():
    _, report = sm.load()
    assert report["test"]["roc_auc"] > 0.6
    assert report["features"] == sm.FEATURE_NAMES


def test_suppress_nearby_spreads_points():
    rows = [
        {"latitude": 12.9700, "longitude": 77.5900},
        {"latitude": 12.9701, "longitude": 77.5901},
        {"latitude": 13.0000, "longitude": 77.6000},
    ]
    assert len(sm.suppress_nearby(rows, 1.0, 10)) == 2


@pytest.fixture
def planner_client():
    app.dependency_overrides[require_planner] = lambda: AuthUser(
        id="planner-1",
        email="p@example.com",
        full_name="Planner",
        role="planner",
        is_verified=True,
        is_active=True,
        verification_status="approved",
    )
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def test_predicted_stations_endpoint(planner_client):
    res = planner_client.get("/api/planner/predicted-stations", params={"limit": 5})
    assert res.status_code == 200
    rows = res.json()
    assert 1 <= len(rows) <= 5
    probs = [r["probability"] for r in rows]
    assert probs == sorted(probs, reverse=True)
    assert all(r["nearest_charger_km"] is None or r["nearest_charger_km"] >= 1.0 for r in rows)
    assert all(r["recommendation"] in {"BUILD A STATION", "DO NOT BUILD A STATION"} for r in rows)


def test_point_prediction_and_bbox(planner_client):
    ok = planner_client.get("/api/planner/predicted-stations/predict", params={"lat": 12.9352, "lon": 77.6245})
    assert ok.status_code == 200
    body = ok.json()
    assert 0 <= body["probability"] <= 1
    assert body["recommendation"] == ("BUILD A STATION" if body["predicted_station"] else "DO NOT BUILD A STATION")
    outside = planner_client.get("/api/planner/predicted-stations/predict", params={"lat": 19.07, "lon": 72.87})
    assert outside.status_code == 422


def test_model_info_endpoint(planner_client):
    res = planner_client.get("/api/planner/predicted-stations/model")
    assert res.status_code == 200
    assert res.json()["model_name"] in sm.candidate_models()


def test_predicted_stations_requires_planner():
    res = TestClient(app).get("/api/planner/predicted-stations")
    assert res.status_code == 401
