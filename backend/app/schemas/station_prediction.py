from typing import Literal

from pydantic import BaseModel, Field

Recommendation = Literal["BUILD A STATION", "DO NOT BUILD A STATION"]


class PredictionFeature(BaseModel):
    key: str
    label: str
    value: float


class PredictedStationRead(BaseModel):
    rank: int
    id: str
    name: str
    category: str
    latitude: float
    longitude: float
    probability: float = Field(ge=0, le=1, description="Model probability that a new charging station should be built here")
    recommendation: Recommendation = "DO NOT BUILD A STATION"
    nearest_charger_km: float | None = Field(None, description="Distance to the nearest existing public charger")
    key_features: list[PredictionFeature]


class PointPredictionRead(BaseModel):
    latitude: float
    longitude: float
    probability: float = Field(ge=0, le=1)
    predicted_station: bool = Field(description="True when the recommendation is BUILD A STATION")
    recommendation: Recommendation = "DO NOT BUILD A STATION"
    nearest_charger_km: float | None
    already_served: bool
    key_features: list[PredictionFeature]


class FeatureImportanceRead(BaseModel):
    feature: str
    label: str
    importance: float


class StationModelInfoRead(BaseModel):
    model_name: str
    trained_at: str
    n_samples: int
    n_positive: int
    n_negative: int
    n_train: int
    n_test: int
    test_roc_auc: float
    test_average_precision: float
    test_accuracy: float
    test_precision: float
    test_recall: float
    test_f1: float
    confusion_matrix: dict[str, int]
    cv_results: dict[str, dict[str, float]]
    feature_importance: list[FeatureImportanceRead]
    data_sources: dict[str, str]
