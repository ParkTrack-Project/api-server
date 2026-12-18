import json
import logging
from datetime import datetime, timedelta, timezone
from threading import Event, Thread
from time import monotonic
from zipfile import ZIP_STORED, ZipFile

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from ..db_models import DetectionExport as Export, DetectionExportItem as ExportItem
from ..db_models import DetectionList, DetectionRun as Run, PartnerMembership, User
from ..dependencies import get_effective_permissions
from ..schemas.analytics import CreateDetectionExportRequest, DetectionExport, to_utc
from .detection_limits import DetectionLimits
from .detections import ANALYTICS_PREFIX, accessible_run_ids, load_artifacts, model_version, runs_query
from .export_storage import ArchiveStorageError, archive_storage
from .snapshot_storage import (
    SnapshotAccessDeniedError, SnapshotInvalidError, SnapshotNotConfiguredError, SnapshotNotFoundError,
    SnapshotUnavailableError, read_snapshot_from_metadata,
)

logger = logging.getLogger(__name__)

PENDING_STATUSES = ("queued", "processing")
WORKER_LOCK = 0x50545A4950
BATCH_SIZE = 100
CLEANUP_BATCH_SIZE = 10
POLL_SECONDS = 2
ARTIFACT_PATHS = {
    "raw": ("image", "images", "jpg"),
    "labels": ("labels", "labels", "txt"),
    "annotated": ("annotated", "annotated", "jpg"),
}


class ExportFailure(Exception):
    def __init__(self, code: str, message: str, run_id: int | None = None):
        super().__init__(message)
        self.code = code
        self.run_id = run_id


def utc_now():
    return datetime.now(timezone.utc)


def export_has_unavailable_items(db, user, export_id):
    return db.scalar(select(
        select(1).where(
            ExportItem.export_id == export_id, ExportItem.detection_run_id.not_in(accessible_run_ids(user)),
        ).exists()
    ))


def serialize_export(record: Export) -> DetectionExport:
    expired = record.status == "completed" and record.expires_at <= utc_now()
    current_status = "expired" if expired else record.status
    download_url = f"{ANALYTICS_PREFIX}/detection-exports/{record.export_id}/download"
    return DetectionExport(
        export_id=record.export_id, list_id=record.list_id, status=current_status,
        total_detections=record.total_detections, processed_detections=record.processed_detections,
        skipped_detections=record.skipped_detections, created_at=record.created_at, finished_at=record.finished_at,
        expires_at=record.expires_at, download_url=download_url if current_status == "completed" else None,
        size_bytes=record.size_bytes, error_code=record.error_code, error_message=record.error_message,
        failed_detection_run_id=record.failed_detection_run_id,
    )


def _check_export_access(db, export_id, stop):
    if stop.is_set():
        raise ExportFailure("worker_interrupted", "The export worker stopped")
    owner = db.scalars(select(User).join(Export, Export.created_by_user_id == User.user_id).join(
        DetectionList, (DetectionList.list_id == Export.list_id) & (DetectionList.owner_user_id == User.user_id),
    ).where(Export.export_id == export_id, Export.status == "processing", User.is_active.is_(True)).options(
        selectinload(User.permissions), selectinload(User.memberships).selectinload(PartnerMembership.partner),
    )).one_or_none()
    if owner is None or "analytics.view" not in get_effective_permissions(owner):
        raise ExportFailure("access_revoked", "Export permission is no longer available")
    if export_has_unavailable_items(db, owner, export_id):
        raise ExportFailure("access_revoked", "Access to an exported detection was revoked")


def _read_artifacts(metadata, camera_id, run_id, variants):
    content = {}
    reason = None
    for variant in variants:
        try:
            artifact = read_snapshot_from_metadata(metadata, camera_id=camera_id, variant=variant)
            content[variant] = artifact.content
        except SnapshotNotFoundError:
            reason = reason or f"{variant}_not_found"
        except SnapshotUnavailableError:
            reason = reason or "artifact_unavailable"
        except SnapshotAccessDeniedError as exc:
            raise ExportFailure("artifact_access_denied", "Access to the detection artifact was denied", run_id) from exc
        except SnapshotInvalidError as exc:
            raise ExportFailure("artifact_invalid", "Detection artifact failed integrity or format checks", run_id) from exc
        except SnapshotNotConfiguredError as exc:
            raise ExportFailure("artifact_storage_unavailable", "Detection artifact storage is unavailable", run_id) from exc
    return content, reason


def _update_processing(db, export_id, **values):
    result = db.execute(update(Export).where(Export.export_id == export_id, Export.status == "processing").values(**values))
    db.commit()
    return result.rowcount == 1


def _build_archive(db, storage, job, stop):
    export_id, list_id, list_name, parameters, storage_key = job
    options = CreateDetectionExportRequest.model_validate(parameters)
    variants = [variant for variant in ARTIFACT_PATHS if getattr(options, f"include_{variant}")]
    limits = DetectionLimits.from_environment()
    exported = []
    skipped = []
    total_bytes = 0
    last_id = 0
    last_progress_update = monotonic()
    try:
        _check_export_access(db, export_id, stop)
        db.commit()
        archive = storage.begin(storage_key)
        with ZipFile(archive, "w", compression=ZIP_STORED, allowZip64=True) as target:
            while True:
                _check_export_access(db, export_id, stop)
                rows = db.execute(runs_query().join(ExportItem, ExportItem.detection_run_id == Run.detection_run_id)
                    .where(ExportItem.export_id == export_id, ExportItem.detection_run_id > last_id)
                    .order_by(ExportItem.detection_run_id).limit(BATCH_SIZE)).all()
                if not rows:
                    db.commit()
                    break
                artifacts = load_artifacts(db, {row[1] for row in rows})
                # Materialize the batch before releasing the transaction for S3 I/O.
                batch = [
                    (run_id, camera_id, observed_at, model_version(
                        artifacts[run_id].attempt.metadata_json if artifacts[run_id].attempt else
                        obs.metadata_json if isinstance(obs.metadata_json, dict) else {},
                    ))
                    for obs, run_id, camera_id, observed_at in rows
                ]
                db.commit()

                for run_id, camera_id, observed_at, version in batch:
                    if monotonic() - last_progress_update >= POLL_SECONDS:
                        _check_export_access(db, export_id, stop)
                        _save_progress(db, export_id, exported, skipped)
                        last_progress_update = monotonic()
                    if stop.is_set():
                        raise ExportFailure("worker_interrupted", "The export worker stopped")
                    artifact = artifacts[run_id]
                    content, reason = _read_artifacts(artifact.metadata(), camera_id, run_id, variants)
                    if reason is not None:
                        if not options.skip_missing:
                            raise ExportFailure(reason, "A requested detection artifact is unavailable", run_id)
                        skipped.append({"detection_run_id": run_id, "reason": reason})
                        continue

                    total_bytes += sum(len(data) for data in content.values())
                    if total_bytes > limits.export_max_bytes:
                        raise ExportFailure("size_limit_exceeded", "Uncompressed export size limit exceeded", run_id)
                    paths = {"image": None, "labels": None, "annotated": None}
                    for variant, data in content.items():
                        field, directory, extension = ARTIFACT_PATHS[variant]
                        path = f"{directory}/{run_id}.{extension}"
                        target.writestr(path, data)
                        paths[field] = path
                    exported.append({
                        "detection_run_id": run_id, "camera_id": camera_id, "zone_ids": artifact.zone_ids,
                        "observed_at": to_utc(observed_at).isoformat(), "model_version": version, **paths,
                    })

                last_id = batch[-1][0]
                _save_progress(db, export_id, exported, skipped)
                last_progress_update = monotonic()

            if not exported:
                raise ExportFailure("no_exported_detections", "No detections could be exported")
            if options.include_manifest:
                manifest = json.dumps({
                    "export_id": export_id, "list_id": list_id, "list_name": list_name, "exported_at": utc_now().isoformat(),
                    "detections": exported, "skipped_detections": skipped,
                }, ensure_ascii=False).encode()
                if total_bytes + len(manifest) > limits.export_max_bytes:
                    raise ExportFailure("size_limit_exceeded", "Uncompressed export size limit exceeded")
                target.writestr("manifest.json", manifest)

        _check_export_access(db, export_id, stop)
        db.commit()
        archive.complete()
        _check_export_access(db, export_id, stop)
        finished_at = utc_now()
        _update_processing(
            db, export_id, status="completed", size_bytes=archive.size, finished_at=finished_at,
            expires_at=finished_at + timedelta(seconds=limits.export_ttl_seconds),
        )
    except (ExportFailure, ArchiveStorageError, BotoCoreError, ClientError) as exc:
        db.rollback()
        failure = exc if isinstance(exc, ExportFailure) else ExportFailure(
            "archive_storage_unavailable", "Archive storage is unavailable",
        )
        _update_processing(
            db, export_id, status="failed", finished_at=utc_now(), error_code=failure.code,
            error_message=str(failure), failed_detection_run_id=failure.run_id,
            processed_detections=len(exported) + len(skipped), skipped_detections=len(skipped),
        )


def _save_progress(db, export_id, exported, skipped):
    if not _update_processing(
        db, export_id, processed_detections=len(exported) + len(skipped), skipped_detections=len(skipped),
    ):
        raise ExportFailure("access_revoked", "Export was cancelled")


def _recover_and_expire(db):
    # Only the lock holder can process an export. Any existing processing row
    # belongs to a stopped worker, including one that died during S3 upload.
    db.execute(update(Export).where(Export.status == "processing").values(
        status="failed", finished_at=func.now(), error_code="worker_interrupted",
        error_message="The export worker stopped before completing the archive",
    ))
    db.execute(update(Export).where(Export.status == "completed", Export.expires_at <= func.now()).values(
        status="expired",
    ))
    db.commit()


def _clean_archives(db, storage):
    rows = db.execute(select(Export.export_id, Export.storage_key).where(
        Export.status.in_(("expired", "failed")), Export.storage_key.is_not(None),
        Export.cleanup_after <= func.now(),
    ).order_by(Export.cleanup_after, Export.export_id).limit(CLEANUP_BATCH_SIZE)).all()
    db.commit()
    for export_id, key in rows:
        try:
            storage.delete(key)
        except (ArchiveStorageError, BotoCoreError, ClientError):
            logger.warning("Archive cleanup failed for export %d", export_id)
            values = {"cleanup_after": utc_now() + timedelta(minutes=1)}
        else:
            values = {"storage_key": None}
        db.execute(update(Export).where(Export.export_id == export_id, Export.storage_key == key).values(**values))
        db.commit()


def run_worker_once(engine, stop: Event) -> bool:
    with engine.connect() as connection:
        acquired = connection.scalar(select(func.pg_try_advisory_lock(WORKER_LOCK)))
        connection.commit()
        if not acquired:
            return False
        try:
            with Session(bind=connection) as db:
                _recover_and_expire(db)
                try:
                    storage = archive_storage()
                except ArchiveStorageError:
                    return False
                _clean_archives(db, storage)
                if stop.is_set():
                    return False
                export = db.scalars(select(Export).where(Export.status == "queued")
                                    .order_by(Export.created_at, Export.export_id)
                                    .limit(1).with_for_update(skip_locked=True)).first()
                if export is None:
                    return False
                key = storage.new_key()
                job = (export.export_id, export.list_id, export.list_name, export.parameters, key)
                export.status = "processing"
                export.storage_key = key
                db.commit()
                _build_archive(db, storage, job, stop)
                return True
        finally:
            if not connection.invalidated:
                try:
                    connection.execute(select(func.pg_advisory_unlock(WORKER_LOCK)))
                    connection.commit()
                except Exception:
                    # A pooled connection must never retain the advisory lock.
                    connection.invalidate()
                    raise


def start_export_worker(engine):
    stop = Event()

    def run():
        while not stop.is_set():
            try:
                if run_worker_once(engine, stop):
                    continue
            except Exception as exc:
                # Suppress driver internals that can embed credentials or object metadata.
                logger.error("Detection export worker failed (%s)", type(exc).__name__)
            stop.wait(POLL_SECONDS)

    thread = Thread(target=run, name="detection-exports", daemon=True)
    thread.start()
    return stop, thread
