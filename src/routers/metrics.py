"""One current sample per camera, rebuilt from indexed PostgreSQL lookups."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..db_models import Camera, DetectionRun as Run
from ..dependencies import CurrentUser, is_api_token_authenticated
from ..services.attempts import applicable, latest_id, errors
from ..services.detections import DETECTION_STATUSES

router = APIRouter()
# Deliberately bounded: a detector may send arbitrary future codes.
KNOWN_CODES = frozenset(
    """
STREAM_DNS_ERROR STREAM_NETWORK_UNREACHABLE STREAM_CONNECTION_TIMEOUT STREAM_CONNECTION_REFUSED
STREAM_CONNECTION_RESET STREAM_OPEN_FAILED STREAM_READ_FAILED STREAM_READ_TIMEOUT STREAM_OPEN_TIMEOUT
CAMERA_SOURCE_INVALID CAMERA_SOURCE_MISSING TASK_CANCELLED CALIBRATION_INVALID CALIBRATION_FAILED
ZONE_GEOMETRY_INVALID ZONE_POLYGON_INVALID ZONE_PROCESSING_FAILED MODEL_INFERENCE_FAILED INFERENCE_FAILED FRAME_DECODE_FAILED
""".split()
)


@router.get("/metrics", tags=["System"], response_class=Response)
def metrics(user: CurrentUser, db: Annotated[Session, Depends(get_db)]):
    if not is_api_token_authenticated(user):
        raise HTTPException(403)
    last_success = (
        select(Run.observed_at)
        .where(Run.camera_id == Camera.camera_id, applicable(), Run.status.in_(("success", "partial")))
        .order_by(Run.observed_at.desc(), Run.detection_run_id.desc())
        .limit(1)
        .correlate(Camera)
        .scalar_subquery()
    )
    rows = db.execute(
        select(
            Camera.camera_id,
            Run.started_at,
            Run.status,
            Run.error_code,
            Run.metadata_json["snapshots_status"].astext,
            last_success,
        )
        .select_from(Camera)
        .outerjoin(Run, Run.detection_run_id == latest_id(Camera.camera_id))
        .where(Camera.is_active.is_(True))
    )
    families = {}

    def emit(name, labels, value):
        families.setdefault("parktrack_camera_" + name, []).append((labels, value))

    for camera, started, status, code, upload, captured in rows:
        labels = f'camera_id="{camera}"'
        emit("has_detection", labels, int(started is not None))
        for state in DETECTION_STATUSES:
            emit("detection_status", labels + f',status="{state}"', int(state == status))
        if started:
            emit("last_detection_timestamp_seconds", labels, started.timestamp())
            emit("snapshot_failed", labels, int(upload in ("partial", "failed")))
            if code:
                label = code if code in KNOWN_CODES else "OTHER"
                emit("detection_error", labels + f',error_code="{label}"', 1)
        if captured:
            emit("last_success_timestamp_seconds", labels, captured.timestamp())
    lines = []
    for name, samples in families.items():
        lines.append(f"# TYPE {name} gauge")
        lines.extend(f"{name}{{{labels}}} {value}" for labels, value in samples)
    lines.append("# TYPE parktrack_api_errors_total counter")
    for (operation, code), count in errors.copy().items():
        lines.append(f'parktrack_api_errors_total{{operation="{operation}",error_code="{code}"}} {count}')
    return Response(
        "\n".join(lines) + "\n", media_type="text/plain; version=0.0.4", headers={"Cache-Control": "no-store"}
    )
