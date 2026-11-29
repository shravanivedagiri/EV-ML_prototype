from fastapi import APIRouter, Depends, Query

from app.api.deps import require_planner
from app.schemas.auth import AuthUser
from app.schemas.station_prediction import PointPredictionRead, PredictedStationRead, StationModelInfoRead
from app.services import station_prediction_service as svc

router = APIRouter()


@router.get("/planner/predicted-stations/model", response_model=StationModelInfoRead)
def get_station_model_info(current_user: AuthUser = Depends(require_planner)) -> StationModelInfoRead:
    """Training and test metrics of the station prediction model."""
    return svc.model_info()


@router.get("/planner/predicted-stations/predict", response_model=PointPredictionRead)
def predict_station_at_point(
    lat: float = Query(..., ge=-90, le=90),
    lon: float = Query(..., ge=-180, le=180),
    current_user: AuthUser = Depends(require_planner),
) -> PointPredictionRead:
    """Model probability that a station suits this exact location."""
    return svc.predict_point(lat, lon)


@router.get("/planner/predicted-stations", response_model=list[PredictedStationRead])
def get_predicted_stations(
    limit: int = Query(svc.DEFAULT_LIMIT, ge=1, le=svc.MAX_LIMIT),
    current_user: AuthUser = Depends(require_planner),
) -> list[PredictedStationRead]:
    """Unserved candidate sites the ML model predicts as charging station locations."""
    return svc.list_predicted_stations(limit=limit)
