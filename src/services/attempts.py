import hashlib
import json
import os
import re
from collections import Counter
from threading import Lock
from urllib.parse import quote, urlsplit
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select, update, func, text, or_
from sqlalchemy.dialects.postgresql import insert

from ..request_logging import annotate
from ..db_models import (
    Camera,
    ParkingZone as Zone,
    DetectionRun as Run,
    DataSource,
    OccupancyObservation as Observation,
)
from .detections import camera_scope, confidence_level

errors = Counter()
_counter_lock = Lock()


def report(operation, code, camera):
    with _counter_lock:
        errors[operation, code] += 1
    annotate(operation=operation, warning_code=code, camera_id=camera)


def fail(status, code, **extra):
    raise HTTPException(
        status, dict(error_code=code, error_description=code.replace("_", " ").capitalize(), **extra)
    )


def digest(data):
    return hashlib.sha256(
        json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def lock_cameras(db, *ids):
    for camera in sorted({i for i in ids if i is not None}):
        db.execute(select(func.pg_advisory_xact_lock(238405619, camera)))


def configuration(db, *, camera_id=None, user=None, cursor=0):
    # Limit the camera before joining zones so GET uses one MVCC snapshot.
    query = select(
        Camera.camera_id,
        Camera.source,
        Camera.image_width,
        Camera.image_height,
        Camera.calib,
        Camera.is_active,
        Camera.partner_id,
        Camera.title,
    )
    if camera_id is None:
        query = query.where(Camera.is_active.is_(True), camera_scope(user, "cameras.view")).order_by(
            Camera.camera_id <= cursor, Camera.camera_id
        )
    else:
        query = query.where(Camera.camera_id == camera_id)
    c = query.limit(1).subquery()
    rows = db.execute(
        select(
            c,
            Zone.parking_zone_id,
            Zone.image_polygon,
            Zone.capacity,
            Zone.partner_id.label("zone_partner_id"),
        )
        .outerjoin(Zone, (Zone.camera_id == c.c.camera_id) & Zone.is_active.is_(True))
        .order_by(Zone.parking_zone_id)
        .limit(129)
    ).all()
    if not rows:
        return None
    r = rows[0]
    zones = [
        dict(zone_id=z.parking_zone_id, image_polygon=z.image_polygon, capacity=z.capacity)
        for z in rows
        if z.parking_zone_id
    ]
    data = dict(
        camera_id=r.camera_id,
        source=r.source,
        image_width=r.image_width,
        image_height=r.image_height,
        calib=r.calib,
        is_active=r.is_active,
        zones=zones,
    )
    version = digest(data) if len(zones) <= 128 else None
    for z in zones:
        del z["capacity"]
    return (
        data | dict(config_version=version, partner_id=r.partner_id),
        r,
        {z.parking_zone_id: z for z in rows if z.parking_zone_id},
    )


def applicable():
    return Run.attempt_id.is_not(None) & Run.metadata_json["config_changed"].astext.is_distinct_from("true")


def latest_id(camera):
    return (
        select(Run.detection_run_id)
        .where(Run.camera_id == camera, applicable())
        .order_by(Run.started_at.desc(), Run.detection_run_id.desc())
        .limit(1)
        .correlate_except(Run)
        .scalar_subquery()
    )


def source_error(code):
    if not code:
        return None
    if any(
        token in code
        for token in (
            "DNS",
            "NETWORK_UNREACHABLE",
            "CONNECTION_TIMEOUT",
            "CONNECTION_REFUSED",
            "CONNECTION_RESET",
            "CONNECT_TIMEOUT",
        )
    ):
        return "camera_unreachable"
    if code.startswith(("STREAM_", "CAMERA_SOURCE_")):
        return "frame_capture_failed"
    return "ingestion_failed" if code == "TASK_CANCELLED" else "detection_failed"


def diagnose(db, camera, user_id, run, body):
    db.execute(
        insert(DataSource)
        .values(
            entity_type="camera",
            entity_id=camera.camera_id,
            source_type="camera_stream",
            title=camera.title,
            partner_id=camera.partner_id,
            is_active=camera.is_active,
            status="active",
            created_by_user_id=user_id,
        )
        .on_conflict_do_nothing(index_elements=["entity_type", "entity_id"])
    )
    source = db.scalar(
        select(DataSource)
        .where(DataSource.entity_type == "camera", DataSource.entity_id == camera.camera_id)
        .with_for_update()
    )
    if source.source_type != "camera_stream":
        report("post", "SOURCE_TYPE_CONFLICT", camera.camera_id)
        return
    if body.status != "failed" and (not source.last_data_at or source.last_data_at < body.captured_at):
        source.last_data_at = body.captured_at
    if db.scalar(select(latest_id(camera.camera_id))) == run.detection_run_id:
        source.last_error = source_error(run.error_code)


def save_attempt(db, body, user_id):
    data = body.model_dump(mode="json")
    fingerprint = digest(data)
    attempt = UUID(body.attempt_id)
    # Serialize identical UUIDs even if a conflicting request names another camera.
    db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(body.attempt_id, 0))))
    existing = db.scalar(select(Run).where(Run.attempt_id == attempt))
    if existing:
        if existing.metadata_json["_post_hash"] != fingerprint:
            fail(409, "ATTEMPT_CONFLICT")
        return existing.detection_run_id, 200
    lock_cameras(db, body.camera_id)
    config = configuration(db, camera_id=body.camera_id)
    if not config:
        fail(404, "CAMERA_NOT_FOUND")
    task, camera, zones = config
    key = "id:" + body.attempt_id
    if db.scalar(text("SELECT 1 FROM detection_run_keys WHERE identity=:key LIMIT 1"), {"key": key}):
        fail(409, "LEGACY_ATTEMPT_CONFLICT")
    meta = {
        k: data[k]
        for k in (
            "detector_id",
            "model_version",
            "detected_cars_count",
            "captured_at",
            "timings_ms",
            "snapshots_status",
        )
    }
    meta["_post_hash"] = fingerprint
    if body.zone_errors:
        meta["zone_errors"] = data["zone_errors"]
    changed = not camera.is_active or body.config_version != task["config_version"]
    if changed:
        meta["config_changed"] = True
        if body.zones:
            meta["unapplied_zone_results"] = data["zones"]
    else:
        ids = {z.zone_id for z in body.zones + body.zone_errors}
        if not ids <= zones.keys() or (body.status != "failed" and ids != zones.keys()):
            annotate(missing_zone_ids=sorted(zones.keys() - ids), unknown_zone_ids=sorted(ids - zones.keys()))
            fail(422, "INVALID_ZONE_RESULTS")
    rid = db.scalar(text("SELECT nextval(pg_get_serial_sequence('occupancy_observations','observation_id'))"))
    run = Run(
        detection_run_id=rid,
        camera_id=body.camera_id,
        attempt_id=attempt,
        status=body.status,
        started_at=body.started_at,
        finished_at=body.finished_at,
        observed_at=body.captured_at or body.finished_at,
        error_code=body.error_code,
        error_message=body.error_message,
        metadata_json=meta,
    )
    db.add(run)
    db.flush()
    db.execute(
        text(
            "INSERT INTO detection_run_keys(camera_id,source_type,identity,detection_run_id) VALUES (:camera,'camera_cv',:key,:rid)"
        ),
        dict(camera=body.camera_id, key=key, rid=rid),
    )
    if not changed:
        for result in body.zones:
            zone = zones[result.zone_id]
            occupied = min(result.occupied, zone.capacity)
            values = dict(
                occupied=occupied,
                confidence=result.confidence,
                confidence_level=confidence_level(result.confidence),
            )
            db.add(
                Observation(
                    zone_id=result.zone_id,
                    partner_id=zone.zone_partner_id,
                    camera_id=body.camera_id,
                    created_by_user_id=user_id,
                    source_type="camera_cv",
                    source_ref=f"attempt:{attempt}:zone:{result.zone_id}",
                    canonical_detection_run_id=rid,
                    capacity=zone.capacity,
                    observed_at=body.captured_at,
                    metadata_json={} if occupied == result.occupied else {"raw_occupied": result.occupied},
                    **values,
                )
            )
            db.execute(
                update(Zone)
                .where(
                    Zone.parking_zone_id == result.zone_id,
                    or_(Zone.occupancy_updated_at.is_(None), Zone.occupancy_updated_at < body.captured_at),
                )
                .values(**values, occupancy_updated_at=body.captured_at, updated_at=func.now())
            )
        diagnose(db, camera, user_id, run, body)
    return rid, 201


def validate_links(files, run):
    base = os.getenv("SNAPSHOT_PUBLIC_BASE_URL", "").rstrip("/")
    bucket = os.getenv("SNAPSHOT_S3_BUCKET", "").strip()
    prefix = os.getenv("SNAPSHOT_S3_PREFIX", "camera-snapshots").strip("/")
    try:
        parts = urlsplit(base)
        valid = (
            parts.hostname
            and not parts.username
            and not parts.password
            and parts.port != 0
            and not re.search(r"[?#@\s\\]", base)
        )
    except ValueError:
        valid = False
    schemes = (
        ("https",)
        if os.getenv("APP_ENV", "production").lower() not in ("dev", "development", "local", "test")
        else ("https", "http")
    )
    if (
        not valid
        or parts.scheme not in schemes
        or not prefix
        or not bucket
        or re.search(r"[\s/\\?#]", bucket)
        or len(bucket) > 255
        or any(segment in ("", ".", "..") for segment in prefix.split("/"))
    ):
        fail(503, "SERVICE_UNAVAILABLE")
    for variant, f in files.items():
        ext = "txt" if variant == "labels" else "jpg"
        pattern = re.escape(prefix) + r"/(?:[A-Za-z0-9]{32}/){2}[A-Za-z0-9]{48}\." + ext
        invalid = []
        if f.bucket != bucket:
            invalid.append("bucket")
        if not re.fullmatch(pattern, f.object_key):
            invalid.append("object_key")
        if f.url != base + "/" + quote(f.object_key, safe="/"):
            invalid.append("url")
        if not run.started_at <= f.captured_at <= run.observed_at:
            invalid.append("captured_at")
        if invalid:
            annotate(variant=variant, invalid_artifact_fields=invalid)
            fail(422, "VALIDATION_ERROR")


def save_upload(db, rid, body):
    run = db.scalar(select(Run).where(Run.detection_run_id == rid).with_for_update())
    if not run:
        fail(404, "DETECTION_NOT_FOUND")
    if not run.attempt_id:
        fail(409, "LEGACY_DETECTION")
    data = body.model_dump(mode="json")
    fingerprint = digest(data)
    meta = run.metadata_json
    if meta.get("_patch_hash") == fingerprint:
        return
    if meta["snapshots_status"] != "pending":
        fail(409, "SNAPSHOTS_STATE_CONFLICT")
    files = body.metadata.snapshots
    if files:
        validate_links(files, run)
    times = meta["timings_ms"]
    if any(k in times and times[k] != v for k, v in body.timings_ms.items()):
        fail(409, "TIMING_CONFLICT")
    if len(times.keys() | body.timings_ms.keys()) > 128:
        annotate(reason="combined_timings_limit")
        fail(422, "VALIDATION_ERROR")
    data.update(data.pop("metadata"))
    run.metadata_json = meta | data | dict(_patch_hash=fingerprint, timings_ms=times | body.timings_ms)
    jpeg = files.get("raw") or files.get("annotated")
    if jpeg and run.camera_id:
        db.execute(
            update(Camera)
            .where(Camera.camera_id == run.camera_id)
            .values(last_snapshot_at=func.greatest(Camera.last_snapshot_at, jpeg.captured_at))
        )
