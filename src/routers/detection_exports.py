from typing import Annotated

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func, insert, select

from ..db_models import DetectionExport as Export, DetectionExportItem as ExportItem, DetectionList, DetectionListItem
from ..schemas.analytics import CreateDetectionExportRequest, DetectionExport, Page
from ..services.analytics_pagination import PageParams, api_error, paginate
from ..services.detection_exports import PENDING_STATUSES, export_has_unavailable_items, serialize_export
from ..services.detection_limits import DetectionLimits
from ..services.detections import accessible_run_ids, lock_user, require_person
from ..services.export_storage import ArchiveStorageError, archive_storage
from .detection_lists import owned_list
from .detections import AnalyticsUser, Db

router = APIRouter()


@router.post("/detection-lists/{list_id}/exports", status_code=202, response_model=DetectionExport)
def create_export(
    list_id: int, current_user: AnalyticsUser, db: Db, body: CreateDetectionExportRequest | None = None,
):
    require_person(current_user)
    lock_user(db, current_user)
    record = owned_list(db, current_user, list_id, lock=True)
    options = body if body is not None else CreateDetectionExportRequest()
    if not (options.include_raw or options.include_labels or options.include_annotated):
        raise api_error(400, "Select at least one type of artifact")
    if options.skip_missing and not options.include_manifest:
        raise api_error(400, "skip_missing requires include_manifest")

    detections = select(DetectionListItem.detection_run_id).where(DetectionListItem.list_id == list_id)
    total = db.scalar(select(func.count()).select_from(detections.subquery()))
    if not total:
        raise api_error(400, "Cannot export an empty detection list")
    if db.scalar(select(detections.where(
        DetectionListItem.detection_run_id.not_in(accessible_run_ids(current_user)),
    ).exists())):
        raise api_error(403, "Access to a detection in this list is forbidden")

    pending = db.scalar(select(func.count()).select_from(Export).where(
        Export.created_by_user_id == current_user.user_id, Export.status.in_(PENDING_STATUSES),
    ))
    if pending >= DetectionLimits.from_environment().pending_exports_per_user:
        raise api_error(429, "Pending detection export quota exceeded")
    try:
        archive_storage()
    except ArchiveStorageError as exc:
        raise api_error(503, "Archive storage is unavailable") from exc

    job = Export(list_id=list_id, created_by_user_id=current_user.user_id, list_name=record.name,
                 total_detections=total, status="queued", parameters=options.model_dump())
    db.add(job)
    db.flush()
    db.execute(insert(ExportItem).from_select(
        [ExportItem.export_id, ExportItem.detection_run_id],
        select(job.export_id, DetectionListItem.detection_run_id).where(DetectionListItem.list_id == list_id),
    ))
    result = serialize_export(job)
    db.commit()
    return result


@router.get("/detection-lists/{list_id}/exports", response_model=Page[DetectionExport])
def list_exports(list_id: int, current_user: AnalyticsUser, db: Db, params: Annotated[PageParams, Query()]):
    owned_list(db, current_user, list_id)
    statement = select(Export).where(Export.list_id == list_id, Export.created_by_user_id == current_user.user_id)
    rows, cursor = paginate(db, statement, Export.created_at, Export.export_id, params,
                            current_user.user_id, "exports", list_id)
    return Page[DetectionExport](
        items=[serialize_export(record) for (record,) in rows], next_cursor=cursor, has_more=cursor is not None,
    )


def _owned_export(db, user, export_id):
    require_person(user)
    export = db.scalars(select(Export).join(DetectionList, DetectionList.list_id == Export.list_id).where(
        Export.export_id == export_id, Export.created_by_user_id == user.user_id,
        DetectionList.owner_user_id == user.user_id,
    )).one_or_none()
    if export is None:
        raise api_error(404, "Detection export not found")
    return export


@router.get("/detection-exports/{export_id}", response_model=DetectionExport)
def get_export(export_id: int, current_user: AnalyticsUser, db: Db):
    return serialize_export(_owned_export(db, current_user, export_id))


def _stream_archive(body):
    try:
        while chunk := body.read(1024**2):
            yield chunk
    finally:
        body.close()


@router.get("/detection-exports/{export_id}/download", response_class=StreamingResponse)
def download_export(export_id: int, current_user: AnalyticsUser, db: Db):
    export = _owned_export(db, current_user, export_id)
    result = serialize_export(export)
    if result.status == "expired":
        raise api_error(410, "Detection export has expired")
    if result.status != "completed":
        raise api_error(409, "Detection export is not ready")
    if export_has_unavailable_items(db, current_user, export_id):
        raise api_error(403, "Access to an exported detection is forbidden")

    list_id, key, size = export.list_id, export.storage_key, export.size_bytes
    db.rollback()
    try:
        body = archive_storage().open(key)
    except ArchiveStorageError as exc:
        raise api_error(503, "Archive storage is unavailable") from exc
    return StreamingResponse(_stream_archive(body), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="detections-list-{list_id}.zip"',
        "Cache-Control": "private, no-store",
        "Content-Length": str(size),
    })
