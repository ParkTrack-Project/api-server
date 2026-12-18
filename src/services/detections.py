from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import and_, case, func, or_, select, tuple_
from sqlalchemy.orm import Session, aliased

from ..db_models import (
    Camera, ConfidenceLevel, DetectionFeedback as Feedback, DetectionRun as Run, GlobalRole,
    OccupancyObservation as Observation, ParkingZone, User,
)
from ..dependencies import active_partner_ids_query, get_effective_permissions, is_api_token_authenticated
from ..schemas.analytics import DetectionFeedback, DetectionFeedbackSummary, DetectionRun, to_utc
from .analytics_pagination import api_error
from .detection_freshness import detection_freshness_cutoff
from .snapshot_storage import snapshot_reference_from_metadata

ANALYTICS_PREFIX = "/api/v1/admin/analytics"
DETECTION_STATUSES = ("success", "partial", "failed")
VARIANTS = ("raw", "annotated", "labels")
FEEDBACK_ORDER = (Feedback.created_at.desc(), Feedback.feedback_id.desc())


def confidence_level(confidence: float) -> ConfidenceLevel:
    if confidence >= 0.85:
        return ConfidenceLevel.high
    elif confidence >= 0.65:
        return ConfidenceLevel.medium
    elif confidence >= 0.40:
        return ConfidenceLevel.low
    else:
        return ConfidenceLevel.very_low


def camera_scope(user: User, permission: str = "analytics.view"):
    if user.global_role == GlobalRole.admin or is_api_token_authenticated(user):
        return Camera.camera_id.is_not(None)
    # Use the camera's current owner; observation partner IDs can be historical.
    return Camera.partner_id.in_(active_partner_ids_query(user, permission))


def require_person(user: User):
    if is_api_token_authenticated(user):
        raise api_error(403, "This operation requires a user session")


def can_view_feedback(user: User) -> bool:
    return (
        user.global_role == GlobalRole.admin
        and not is_api_token_authenticated(user)
        and "analytics.feedback.view" in get_effective_permissions(user)
    )


def lock_user(db: Session, user: User):
    # The same lock serializes ratings and per-user quota checks, including legacy writes.
    db.execute(select(User.user_id).where(User.user_id == user.user_id).with_for_update(key_share=True)).scalar_one()


def _member_exists(run_id):
    return select(1).select_from(Observation).where(Observation.canonical_detection_run_id == run_id).exists()


def accessible_run_ids(user: User):
    return select(Run.detection_run_id).join(Camera, Camera.camera_id == Run.camera_id).where(
        camera_scope(user), or_(Run.attempt_id.is_not(None), _member_exists(Run.detection_run_id)),
    )


def resolve_run_ids(db: Session, ids: set[int]) -> dict[int, int]:
    # Legacy identifiers select their observation. A canonical ID remains usable
    # when the original observation is gone but its run still has other members.
    aliases = dict(db.execute(select(Observation.observation_id, Observation.canonical_detection_run_id)
                              .where(Observation.observation_id.in_(ids))).all())
    remaining = ids - aliases.keys()
    if remaining:
        aliases.update((run_id, run_id) for run_id in db.scalars(
            select(Run.detection_run_id).where(Run.detection_run_id.in_(remaining), or_(Run.attempt_id.is_not(None), _member_exists(Run.detection_run_id)))
        ))
    return aliases


def visible_run_ids(db: Session, user: User, ids: set[int]) -> set[int]:
    return set(db.scalars(accessible_run_ids(user).where(Run.detection_run_id.in_(ids))))


def runs_query(*, frames: bool = True):
    statement = select(Observation, Run.detection_run_id, Camera.camera_id, Run.observed_at).select_from(Run)
    if frames:
        member = aliased(Observation)
        first_observation = (
            select(member.observation_id)
            .where(member.canonical_detection_run_id == Run.detection_run_id)
            .order_by(member.observation_id != Run.detection_run_id, member.observation_id)
            .limit(1)
            .correlate(Run)
            .scalar_subquery()
        )
        statement = statement.outerjoin(Observation, Observation.observation_id == first_observation).where(
            or_(Run.attempt_id.is_not(None), Observation.observation_id.is_not(None)))
    else:
        statement = statement.join(Observation, Observation.canonical_detection_run_id == Run.detection_run_id)
    return statement.join(Camera, Camera.camera_id == Run.camera_id)


def get_detection(db: Session, user: User, detection_id: int, permission: str = "analytics.view"):
    aliases = resolve_run_ids(db, {detection_id})
    if detection_id not in aliases:
        raise api_error(404, "Detection run not found")
    run_id = aliases[detection_id]
    statement = runs_query(frames=run_id == detection_id).where(Run.detection_run_id == run_id)
    # Prefer the exact legacy observation, falling back to another member of the run.
    row = db.execute(statement.add_columns(camera_scope(user, permission)).order_by(
        (Observation.observation_id == detection_id).desc(), Observation.observation_id,
    ).limit(1)).first()
    if row is None:
        raise api_error(404, "Detection camera not found")
    if not row[-1]:
        raise api_error(403, "Access to this detection run is forbidden")
    return row[:-1]


def zone_matches(zone_id: int):
    member = aliased(Observation)
    return or_(select(1).where(
        member.canonical_detection_run_id == Run.detection_run_id, member.zone_id == zone_id,
    ).exists(), *(Run.metadata_json[key].contains([{"zone_id": zone_id}])
                  for key in ("zone_errors", "unapplied_zone_results")))


def own_rating(user: User):
    return select(Feedback.rating).where(latest_feedback(),
        Feedback.canonical_detection_run_id == Run.detection_run_id,
        Feedback.created_by_user_id == user.user_id,
    ).order_by(*FEEDBACK_ORDER).limit(1).scalar_subquery()


def latest_feedback():
    newer = aliased(Feedback)
    return and_(
        Feedback.created_by_user_id.is_not(None), Feedback.deleted_at.is_(None),
        ~select(1).where(
            newer.canonical_detection_run_id == Feedback.canonical_detection_run_id,
            newer.created_by_user_id == Feedback.created_by_user_id,
            tuple_(newer.created_at, newer.feedback_id) > tuple_(Feedback.created_at, Feedback.feedback_id),
        ).exists(),
    )


def has_rating(rating: str):
    return select(1).where(
        Feedback.canonical_detection_run_id == Run.detection_run_id, Feedback.rating == rating,
        latest_feedback(),
    ).exists()


def _published_artifact_url(metadata, variant: str):
    artifact = metadata["snapshots"][variant]
    url = func.btrim(artifact["url"].astext)
    # The public uploader emits an HTTPS base URL and a percent-encoded key.
    # Reject embedded credentials, query strings, and encrypted object links.
    return case((and_(
        func.jsonb_typeof(artifact["url"]) == "string",
        url.regexp_match(r"^https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?/[a-zA-Z0-9._~%/+-]+$"),
        url.not_ilike("%.aesgcm"),
        func.nullif(artifact["encryption_key_id"].astext, "").is_(None),
        func.nullif(artifact["key_id"].astext, "").is_(None),
    ), url))


def has_artifact(variant: str):
    member = aliased(Observation)
    return case((Run.attempt_id.is_not(None), Run.metadata_json["snapshots"][variant].is_not(None)),
        else_=select(1).where(
        member.canonical_detection_run_id == Run.detection_run_id,
        or_(
            _published_artifact_url(member.metadata_json, variant).is_not(None),
            func.detection_artifact(member.metadata_json, variant).is_not(None),
        ),
    ).exists())


def metadata_value(metadata: dict, *keys: str):
    return next((metadata[key] for key in keys if metadata.get(key) is not None), None)


def detection_status(metadata: dict) -> str:
    value = metadata_value(metadata, "status", "detection_status")
    if isinstance(value, str) and value in DETECTION_STATUSES:
        return value
    return "failed" if metadata_value(metadata, "error_code", "error_message", "error") is not None else "success"


def status_column():
    metadata = Observation.metadata_json
    value = func.coalesce(metadata["status"].astext, metadata["detection_status"].astext)
    return case(
        (value.in_(DETECTION_STATUSES), value),
        (func.coalesce(metadata["error_code"].astext, metadata["error_message"].astext, metadata["error"].astext)
         .is_not(None), "failed"),
        else_="success",
    )


def zone_has_fresh_detection(reference_time: datetime):
    return select(1).where(
        Observation.zone_id == ParkingZone.parking_zone_id,
        Observation.source_type == "camera_cv",
        Observation.observed_at.between(detection_freshness_cutoff(reference_time), reference_time),
        status_column() != "failed",
    ).exists()


def model_version_column():
    metadata = Observation.metadata_json
    return case((Run.attempt_id.is_not(None), Run.metadata_json["model_version"].astext),
                else_=func.coalesce(metadata["model_version"].astext, metadata["detector_model_version"].astext))


def _metadata_datetime(value) -> datetime | None:
    if isinstance(value, datetime):
        return to_utc(value)
    if isinstance(value, str):
        try:
            return to_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except (ValueError, OverflowError):
            pass
    return None


def _metadata_int(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _metadata_string(value) -> str | None:
    return str(value) if value is not None else None


def model_version(metadata: dict) -> str | None:
    return _metadata_string(metadata_value(metadata, "model_version", "detector_model_version"))


@dataclass
class RunArtifacts:
    zone_ids: list[int]
    # This intentionally retains metadata only, never decrypted content.
    snapshots: dict[str, dict]
    observation_snapshots: dict[int, dict[str, dict]]
    published_urls: dict[str, str]
    observation_published_urls: dict[int, dict[str, str]]

    attempt: Run | None = None
    zones: list[dict] = field(default_factory=list)

    def metadata(self, observation_id: int | None = None) -> dict:
        return {"snapshots": self.snapshots | self.observation_snapshots.get(observation_id, {})}

    def display_urls(self, detection_id: int, observation_id: int | None) -> dict[str, str]:
        routes = {variant: _artifact_url(detection_id, variant) for variant in self.metadata(observation_id)["snapshots"]}
        return routes | self.published_urls | self.observation_published_urls.get(observation_id, {})


def load_artifacts(db: Session, run_ids: set[int]) -> dict[int, RunArtifacts]:
    result = {run_id: RunArtifacts([], {}, {}, {}, {}) for run_id in run_ids}
    if not run_ids:
        return result

    for run in db.scalars(select(Run).where(Run.detection_run_id.in_(run_ids), Run.attempt_id.is_not(None))):
        artifacts = result[run.detection_run_id]
        artifacts.attempt = run
        meta = run.metadata_json
        artifacts.snapshots = meta.get("snapshots", {})
        artifacts.published_urls = {k: v["url"] for k, v in artifacts.snapshots.items()}
        for z in meta.get("zone_errors", []) + meta.get("unapplied_zone_results", []):
            artifacts.zones.append(dict(occupied=None, confidence=None, capacity=None, free_count=None,
                                        error_code=None, error_message=None) | z)
            artifacts.zone_ids.append(z["zone_id"])

    rows = db.execute(select(
        Observation.canonical_detection_run_id, Observation.observation_id, Observation.zone_id,
        Observation.occupied, Observation.capacity, Observation.confidence, Observation.metadata_json["snapshots"],
        *(_published_artifact_url(Observation.metadata_json, variant) for variant in VARIANTS),
    ).where(Observation.canonical_detection_run_id.in_(run_ids)).order_by(Observation.observation_id))
    for run_id, observation_id, zone_id, occupied, capacity, confidence, snapshots, *published_urls in rows:
        artifacts = result[run_id]
        artifacts.zone_ids.append(zone_id)
        if artifacts.attempt:
            artifacts.zones.append(dict(zone_id=zone_id, occupied=occupied, confidence=confidence,
                capacity=capacity, free_count=capacity-occupied, error_code=None, error_message=None))
            continue
        valid = {variant: snapshots[variant] for variant in VARIANTS
                 if snapshot_reference_from_metadata({"snapshots": snapshots}, variant) is not None}
        artifacts.observation_snapshots[observation_id] = valid
        for variant, reference in valid.items():
            artifacts.snapshots.setdefault(variant, reference)
        urls = {variant: url for variant, url in zip(VARIANTS, published_urls) if url is not None}
        artifacts.observation_published_urls[observation_id] = urls
        for variant, url in urls.items():
            artifacts.published_urls.setdefault(variant, url)
    for run_id, artifacts in result.items():
        artifacts.zones.sort(key=lambda z: z["zone_id"])
        artifacts.zone_ids = sorted(set(artifacts.zone_ids))
        artifacts.snapshots.update(artifacts.observation_snapshots.get(run_id, {}))
        artifacts.published_urls.update(artifacts.observation_published_urls.get(run_id, {}))
    return result


def _artifact_url(detection_id: int, variant: str) -> str:
    base = f"https://api.parktrack.app{ANALYTICS_PREFIX}/detections/{detection_id}"
    return f"{base}/labels" if variant == "labels" else f"{base}/snapshot?variant={variant}"


def attempt_metadata(run):
    meta = {k: v for k, v in run.metadata_json.items() if not k.startswith("_")}
    return meta | dict(detector_run_id=str(run.attempt_id), status=run.status,
        started_at=to_utc(run.started_at).isoformat(), finished_at=to_utc(run.finished_at).isoformat(),
        processing_time_ms=meta["timings_ms"].get("detection_total"),
        error_code=run.error_code, error_message=run.error_message)


def attempt_detail(artifacts, observation, detection_id, urls):
    run = artifacts.attempt
    meta = run.metadata_json
    zones = artifacts.zones
    occupied = capacity = confidence = free = None
    if observation:
        occupied, capacity, confidence = observation.occupied, observation.capacity, observation.confidence
        free = capacity - occupied
    elif zones and run.status == "success" and not meta.get("config_changed"):
        occupied = sum(z["occupied"] for z in zones)
        capacity = sum(z["capacity"] for z in zones)
        confidence = sum(z["confidence"] for z in zones) / len(zones)
        free = capacity - occupied
    return DetectionRun(
        detection_run_id=detection_id, canonical_detection_run_id=run.detection_run_id, camera_id=run.camera_id,
        zone_id=observation.zone_id if observation else None, zone_ids=artifacts.zone_ids, zones=zones,
        observed_at=run.observed_at, started_at=run.started_at, finished_at=run.finished_at, status=run.status,
        error_code=run.error_code, error_message=run.error_message, processing_time_ms=meta["timings_ms"].get("detection_total"),
        model_version=meta.get("model_version"), detected_cars_count=meta["detected_cars_count"],
        occupied_count=occupied, capacity=capacity, confidence_avg=confidence, free_count=free,
        has_feedback=False, my_rating=None, has_raw_snapshot="raw" in urls, has_annotated_snapshot="annotated" in urls,
        has_labels="labels" in urls, raw_snapshot_url=urls.get("raw"), annotated_snapshot_url=urls.get("annotated"),
        yolo_labels_url=urls.get("labels"), config_changed=meta.get("config_changed", False),
        **{k:meta.get(k) for k in ("snapshots_status","snapshots_error_code","snapshots_error_message","artifact_errors")},
    )


def serialize_runs(db: Session, user: User, rows: list, *, frames: bool = True) -> list[DetectionRun]:
    run_ids = {row[1] for row in rows}
    if not run_ids:
        return []
    artifacts_by_id = load_artifacts(db, run_ids)
    rated_runs = set(db.scalars(select(Feedback.canonical_detection_run_id)
        .where(Feedback.canonical_detection_run_id.in_(run_ids), Feedback.deleted_at.is_(None)).distinct()))
    my_ratings = dict(db.execute(select(Feedback.canonical_detection_run_id, Feedback.rating).where(
        Feedback.canonical_detection_run_id.in_(run_ids), Feedback.created_by_user_id == user.user_id,
        latest_feedback(),
    )).all())
    summaries = {}
    show_summary = can_view_feedback(user)
    if show_summary:
        for run_id, rating, count in db.execute(select(
            Feedback.canonical_detection_run_id, Feedback.rating, func.count(),
        ).where(Feedback.canonical_detection_run_id.in_(run_ids), latest_feedback())
            .group_by(Feedback.canonical_detection_run_id, Feedback.rating)):
            summaries.setdefault(run_id, {})[rating] = count

    items = []
    for observation, run_id, camera_id, run_time in rows:
        detection_id = run_id if frames else observation.observation_id
        observed_at = run_time if frames else observation.observed_at
        artifacts = artifacts_by_id[run_id]
        urls = artifacts.display_urls(detection_id, None if frames else detection_id)
        if artifacts.attempt:
            item = attempt_detail(artifacts, None if frames else observation, detection_id, urls)
            item.has_feedback = run_id in rated_runs
            item.my_rating = my_ratings.get(run_id)
        else:
            metadata = observation.metadata_json if isinstance(observation.metadata_json, dict) else {}
            item = DetectionRun(
                detection_run_id=detection_id, canonical_detection_run_id=run_id,
                camera_id=camera_id, zone_id=observation.zone_id, zone_ids=artifacts.zone_ids, observed_at=observed_at,
                started_at=_metadata_datetime(metadata_value(metadata, "started_at", "detection_started_at")) or observed_at,
                finished_at=_metadata_datetime(metadata_value(metadata, "finished_at", "detection_finished_at"))
                or observation.ingested_at,
                status=detection_status(metadata),
                processing_time_ms=_metadata_int(metadata_value(metadata, "processing_time_ms", "processing_ms", "duration_ms")),
                model_version=model_version(metadata),
                detected_cars_count=_metadata_int(metadata_value(metadata, "detected_cars_count", "cars_count", "detections_count")),
                occupied_count=observation.occupied, free_count=max(observation.capacity - observation.occupied, 0),
                capacity=observation.capacity, confidence_avg=observation.confidence,
                error_code=_metadata_string(metadata_value(metadata, "error_code")),
                error_message=_metadata_string(metadata_value(metadata, "error_message", "error")),
                has_feedback=run_id in rated_runs, my_rating=my_ratings.get(run_id),
                has_raw_snapshot="raw" in urls, has_annotated_snapshot="annotated" in urls,
                has_labels="labels" in urls,
                raw_snapshot_url=urls.get("raw"),
                annotated_snapshot_url=urls.get("annotated"),
                yolo_labels_url=urls.get("labels"),
            )
        if show_summary:
            counts = summaries.get(run_id, {})
            item.feedback_summary = DetectionFeedbackSummary(
                total=sum(counts.values()), correct=counts.get("correct", 0),
                partially_correct=counts.get("partially_correct", 0), incorrect=counts.get("incorrect", 0),
            )
        items.append(item)
    return items


def serialize_feedback(feedback: Feedback, email: str | None = None, *, canonical: bool = False) -> DetectionFeedback:
    return DetectionFeedback(
        feedback_id=feedback.feedback_id,
        detection_run_id=feedback.canonical_detection_run_id if canonical else feedback.detection_run_id,
        created_by_user_id=feedback.created_by_user_id, created_by_email=email, rating=feedback.rating,
        expected_occupied_count=feedback.expected_occupied_count, expected_free_count=feedback.expected_free_count,
        error_type=feedback.error_type, comment=feedback.comment, created_at=feedback.created_at,
        updated_at=feedback.updated_at,
    )
