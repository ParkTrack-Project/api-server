from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..db_models import Camera, DataSource, GlobalRole, User
from ..dependencies import active_partner_ids_query
from ..schemas.sources import SourceErrorCode

ERROR_DESCRIPTIONS = {
    SourceErrorCode.camera_unreachable: "Camera is unreachable",
    SourceErrorCode.frame_capture_failed: "Could not capture a camera frame",
    SourceErrorCode.detection_failed: "Vehicle detection failed",
    SourceErrorCode.artifact_upload_failed: "Could not store detection artifacts",
    SourceErrorCode.ingestion_failed: "Data ingestion failed",
}


def describe_source_error(stored_error: str | None) -> str | None:
    if not stored_error or not stored_error.strip():
        return None
    # Historical rows can contain arbitrary upstream text. Expose fixed messages only.
    return ERROR_DESCRIPTIONS.get(stored_error, ERROR_DESCRIPTIONS[SourceErrorCode.ingestion_failed])


def record_camera_ingestion(
    db: Session, camera_id: int, user: User, *, error: SourceErrorCode | None = None,
) -> bool:
    camera = select(Camera.camera_id).where(Camera.camera_id == camera_id)
    if user.global_role != GlobalRole.admin:
        camera = camera.where(Camera.partner_id.in_(active_partner_ids_query(user)))

    # Diagnostics do not modify the source record's configuration timestamp.
    statement = update(DataSource).where(
        DataSource.entity_type == "camera",
        DataSource.source_type == "camera_stream",
        DataSource.entity_id.in_(camera),
    ).values(updated_at=DataSource.updated_at, last_error=error.value if error is not None else None)
    if error is None:
        statement = statement.values(last_data_at=func.clock_timestamp())

    return db.scalar(statement.returning(DataSource.source_id)) is not None
