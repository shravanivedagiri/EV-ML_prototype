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


def test_features_never_use_charger_locations(ctx):
    """Distance to existing chargers is the label; it must not leak in."""
    assert not any("charger" in name for name in sm.FEATURE_NAMES)
    lat, lon = np.array([12.97]), np.array([77.59])
    before = sm.build_features(ctx, lat, lon)
    ctx_no_chargers = sm.CityContext(**{**ctx.__dict__, "chargers": [], "chg_lat": np.zeros(0), "chg_lon": np.zeros(0)})
    assert np.array_equal(before, sm.build_features(ctx_no_chargers, lat, lon))


def test_feature_matrix_shape_and_finite(ctx):
    X = sm.build_features(ctx, ctx.cand_lat[:50], ctx.cand_lon[:50])
    assert X.shape == (50, len(sm.FEATURE_NAMES))
    assert np.isfinite(X).all()


def test_dataset_labels_and_negative_distance(ctx):
    data = sm.build_dataset(ctx)
    assert set(np.unique(data.y)) == {0, 1}
    neg = data.y == 0
    dist = ctx.nearest_charger_km(data.lat[neg], data.lon[neg])
    assert (dist >= sm.NEGATIVE_MIN_CHARGER_KM).all()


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


def test_point_prediction_and_bbox(planner_client):
    ok = planner_client.get("/api/planner/predicted-stations/predict", params={"lat": 12.9352, "lon": 77.6245})
    assert ok.status_code == 200
    assert 0 <= ok.json()["probability"] <= 1
    outside = planner_client.get("/api/planner/predicted-stations/predict", params={"lat": 19.07, "lon": 72.87})
    assert outside.status_code == 422


def test_model_info_endpoint(planner_client):
    res = planner_client.get("/api/planner/predicted-stations/model")
    assert res.status_code == 200
    assert res.json()["model_name"] in sm.candidate_models()


def test_predicted_stations_requires_planner():
    res = TestClient(app).get("/api/planner/predicted-stations")
    assert res.status_code == 401
