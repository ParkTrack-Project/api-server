from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import AwareDatetime, BaseModel


class SourceErrorCode(str, Enum):
    camera_unreachable = "camera_unreachable"
    frame_capture_failed = "frame_capture_failed"
    detection_failed = "detection_failed"
    artifact_upload_failed = "artifact_upload_failed"
    ingestion_failed = "ingestion_failed"


class ReportSourceFailureRequest(BaseModel):
    error_code: SourceErrorCode


class SourceResponse(BaseModel):
    source_id:   int
    partner_id:  int | None
    entity_type: str
    entity_id:   int
    source_type: str
    title:       str
    status:      str
    is_active:   bool
    created_at:  datetime
    updated_at:  datetime
    last_data_at: AwareDatetime | None
    last_error: str | None


class SourceListResponse(BaseModel):
    items:  list[SourceResponse]
    total:  int
    top:    int
    offset: int
