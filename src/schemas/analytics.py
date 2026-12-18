from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import AfterValidator, BaseModel, Field, StringConstraints, field_validator


DetectionStatus = Literal["success", "failed", "partial"]
DetectionFeedbackRating = Literal["correct", "partially_correct", "incorrect"]
MyDetectionRating = Literal["correct", "partially_correct", "incorrect", "unreviewed"]
DetectionFeedbackErrorType = Literal[
    "false_positive_car",
    "false_negative_car",
    "wrong_zone_assignment",
    "bad_lighting",
    "bad_camera_angle",
    "calibration_problem",
    "other",
]
DetectorHealthStatus = Literal[
    "online",
    "stale",
    "offline",
    "no_data",
    "low_confidence",
    "error",
]


class AnalyticsSummary(BaseModel):
    active_zones_count: int
    total_capacity: int
    current_occupied_count: int | None
    current_free_count: int | None
    avg_occupancy_percent: float | None
    freshest_update_at: datetime | None
    oldest_update_at: datetime | None
    avg_update_interval_sec: float | None
    max_update_interval_sec: float | None
    avg_confidence: float | None


class OccupancyHistoryPoint(BaseModel):
    timestamp: datetime
    zone_id: int
    camera_id: int
    occupied_count: int | None
    free_count: int | None
    capacity: int
    occupancy_percent: float | None
    confidence_avg: float | None
    observations_count: int


class OccupancyHistoryResponse(BaseModel):
    granularity: str
    points: list[OccupancyHistoryPoint]


class OccupancyForecastPoint(BaseModel):
    timestamp: datetime
    zone_id: int
    predicted_occupied_count: float | None
    predicted_free_count: float | None
    predicted_occupancy_percent: float | None
    model_version: str | None
    forecast_created_at: datetime | None


class OccupancyForecastResponse(BaseModel):
    available: bool
    reason: str | None
    points: list[OccupancyForecastPoint]


class ObservationsRatePoint(BaseModel):
    timestamp: datetime
    observations_count: int


class ObservationsRateResponse(BaseModel):
    granularity: str
    points: list[ObservationsRatePoint]


class ConfidencePoint(BaseModel):
    timestamp: datetime
    zone_id: int | None
    camera_id: int | None
    confidence_avg: float | None
    confidence_min: float | None
    confidence_max: float | None
    observations_count: int


class ConfidenceResponse(BaseModel):
    granularity: str
    points: list[ConfidencePoint]


class UpdateFrequencyZone(BaseModel):
    zone_id: int
    camera_id: int
    avg_update_interval_sec: float | None
    max_update_interval_sec: float | None
    last_update_at: datetime | None


class UpdateFrequencyResponse(BaseModel):
    avg_update_interval_sec: float | None
    max_update_interval_sec: float | None
    freshest_update_at: datetime | None
    oldest_update_at: datetime | None
    by_zone: list[UpdateFrequencyZone]


class DetectorHealthRow(BaseModel):
    zone_id: int
    camera_id: int
    camera_title: str
    capacity: int
    occupied_count: int | None
    free_count: int | None
    occupancy_percent: float | None
    confidence_avg: float | None
    last_update_at: datetime | None
    sec_ago: int | None
    avg_update_interval_sec: float | None
    max_update_interval_sec: float | None
    status: DetectorHealthStatus


class DetectorHealthResponse(BaseModel):
    items: list[DetectorHealthRow]


def to_utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


UTCDateTime = Annotated[datetime, AfterValidator(to_utc)]
PageItem = TypeVar("PageItem")


class Page(BaseModel, Generic[PageItem]):
    items: list[PageItem]
    next_cursor: str | None
    has_more: bool


class DetectionFeedbackSummary(BaseModel):
    total: int
    correct: int
    partially_correct: int
    incorrect: int


class DetectionZone(BaseModel):
    zone_id: int
    occupied: int | None = None
    confidence: float | None = None
    capacity: int | None = None
    free_count: int | None = None
    error_code: str | None = None
    error_message: str | None = None


class DetectionRun(BaseModel):
    zones: list[DetectionZone] | None = None
    snapshots_status: str | None = None
    snapshots_error_code: str | None = None
    snapshots_error_message: str | None = None
    artifact_errors: dict | None = None
    config_changed: bool = False
    detection_run_id: int
    canonical_detection_run_id: int
    camera_id: int
    zone_id: int | None
    zone_ids: list[int]
    observed_at: UTCDateTime
    started_at: UTCDateTime
    finished_at: UTCDateTime | None
    status: DetectionStatus
    processing_time_ms: int | float | None
    model_version: str | None
    detected_cars_count: int | None
    occupied_count: int | None
    free_count: int | None
    capacity: int | None
    confidence_avg: float | None
    error_code: str | None
    error_message: str | None
    has_feedback: bool
    my_rating: DetectionFeedbackRating | None
    feedback_summary: DetectionFeedbackSummary | None = None
    has_raw_snapshot: bool
    has_annotated_snapshot: bool
    has_labels: bool
    raw_snapshot_url: str | None
    annotated_snapshot_url: str | None
    yolo_labels_url: str | None


class DetectionRunListResponse(Page[DetectionRun]):
    pass


class CreateDetectionFeedbackRequest(BaseModel):
    rating: DetectionFeedbackRating
    expected_occupied_count: int | None = Field(None, ge=0)
    expected_free_count: int | None = Field(None, ge=0)
    error_type: DetectionFeedbackErrorType | None = None
    comment: str | None = None


class CreateDetectionFeedbackResponse(BaseModel):
    feedback_id: int
    detection_run_id: int
    created_at: UTCDateTime


class PutDetectionFeedbackRequest(CreateDetectionFeedbackRequest):
    expected_occupied_count: int | None = Field(None, strict=True, ge=0, le=2147483647)
    expected_free_count: int | None = Field(None, strict=True, ge=0, le=2147483647)
    comment: str | None = Field(None, max_length=4000)


class DetectionFeedback(BaseModel):
    feedback_id: int
    detection_run_id: int
    created_by_user_id: int | None
    created_by_email: str | None
    created_by_name: str | None = None
    is_read: bool | None = None
    rating: DetectionFeedbackRating
    expected_occupied_count: int | None
    expected_free_count: int | None
    error_type: DetectionFeedbackErrorType | None
    comment: str | None
    created_at: UTCDateTime
    updated_at: UTCDateTime | None


class FeedbackIdsRequest(BaseModel):
    feedback_ids: list[Annotated[int, Field(gt=0, le=2147483647)]] = Field(min_length=1, max_length=1000)


class FeedbackReadStatusRequest(FeedbackIdsRequest):
    is_read: bool


class FeedbackMutationResponse(BaseModel):
    updated_count: int


class DetectionFeedbackListResponse(BaseModel):
    items: list[DetectionFeedback]


class DetectionFeedbackWithRun(DetectionFeedback):
    detection: DetectionRun


ListName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class CreateDetectionListRequest(BaseModel):
    name: ListName
    description: str | None = Field(None, max_length=2000)


class UpdateDetectionListRequest(BaseModel):
    name: ListName | None = None
    description: str | None = Field(None, max_length=2000)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("name cannot be null")
        return value


class DetectionList(BaseModel):
    list_id: int
    owner_user_id: int
    name: str
    description: str | None
    items_count: int
    created_at: UTCDateTime
    updated_at: UTCDateTime


class DetectionListItem(BaseModel):
    detection_run_id: int
    added_at: UTCDateTime
    detection: DetectionRun


class AddDetectionListItemsRequest(BaseModel):
    detection_run_ids: list[Annotated[int, Field(strict=True, gt=0, le=2147483647)]] = Field(
        min_length=1, max_length=1000,
    )


class AddDetectionListItemsResponse(BaseModel):
    added_count: int
    already_exists_count: int
    items_count: int


class RemoveUnavailableItemsResponse(BaseModel):
    removed_count: int


class CreateDetectionExportRequest(BaseModel):
    include_raw: bool = True
    include_labels: bool = True
    include_annotated: bool = False
    include_manifest: bool = True
    skip_missing: bool = False


class DetectionExport(BaseModel):
    export_id: int
    list_id: int
    status: Literal["queued", "processing", "completed", "failed", "expired"]
    total_detections: int
    processed_detections: int
    skipped_detections: int
    created_at: UTCDateTime
    finished_at: UTCDateTime | None
    expires_at: UTCDateTime | None
    download_url: str | None
    size_bytes: int | None
    error_code: str | None
    error_message: str | None
    failed_detection_run_id: int | None


class ForecastQualityMetrics(BaseModel):
    mae_occupied_count: float | None
    mae_occupancy_percent: float | None
    bias_occupancy_percent: float | None
    points_count: int


class ForecastQualityPoint(BaseModel):
    timestamp: datetime
    zone_id: int
    actual_occupied_count: int | None
    actual_occupancy_percent: float | None
    predicted_occupied_count: float | None
    predicted_occupancy_percent: float | None
    absolute_error_occupancy_percent: float | None


class ForecastQualityResponse(BaseModel):
    granularity: str
    metrics: ForecastQualityMetrics
    points: list[ForecastQualityPoint]
