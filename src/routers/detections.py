from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import Field
from sqlalchemy import case, delete, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ..database import get_db
from ..db_models import Camera, DetectionFeedback as Feedback, DetectionFeedbackRead, DetectionRun as Run, GlobalRole, OccupancyObservation, User
from ..dependencies import active_partner_ids_query, is_api_token_authenticated, require
from ..schemas.analytics import (
    CreateDetectionFeedbackRequest, CreateDetectionFeedbackResponse, DetectionFeedback,
    DetectionFeedbackErrorType, DetectionFeedbackListResponse, DetectionFeedbackRating,
    DetectionFeedbackWithRun, DetectionRun, DetectionRunListResponse, DetectionStatus,
    MyDetectionRating, Page, PutDetectionFeedbackRequest, FeedbackIdsRequest, FeedbackReadStatusRequest, FeedbackMutationResponse,
)
from ..services.analytics_pagination import PeriodParams, api_error, paginate, period_filters
from ..services.detections import (
    DETECTION_STATUSES, FEEDBACK_ORDER, camera_scope, can_view_feedback,
    get_detection, has_artifact, has_rating, latest_feedback, load_artifacts, lock_user,
    model_version_column, own_rating, require_person, resolve_run_ids, runs_query, serialize_feedback, serialize_runs,
    status_column, zone_matches,
)
from ..services.snapshot_storage import (
    SnapshotInvalidError, SnapshotNotConfiguredError, SnapshotNotFoundError, SnapshotUnavailableError,
    read_snapshot_from_metadata,
)

router = APIRouter()

Db = Annotated[Session, Depends(get_db)]
AnalyticsUser = Annotated[User, require("analytics.view")]
FeedbackWriter = Annotated[User, require("analytics.feedback.create")]
FeedbackReader = Annotated[User, require("analytics.feedback.view")]
ResourceId = Annotated[int, Field(gt=0, le=2147483647)]


class DetectionFilters(PeriodParams):
    status: DetectionStatus | None = None
    my_rating: MyDetectionRating | None = None
    has_labels: bool | None = None
    has_raw_snapshot: bool | None = None


class CameraDetectionFilters(DetectionFilters):
    status: str | None = None
    group_by: Literal["observation", "frame"] = "observation"


class RegistryFilters(DetectionFilters):
    camera_id: ResourceId | None = None
    zone_id: ResourceId | None = None
    partner_id: ResourceId | None = None
    model_version: str | None = None
    rating: DetectionFeedbackRating | None = None
    confidence_min: float | None = Field(None, ge=0, le=1)
    confidence_max: float | None = Field(None, ge=0, le=1)


class FeedbackFilters(PeriodParams):
    rating: DetectionFeedbackRating | None = None
    error_type: DetectionFeedbackErrorType | None = None
    camera_id: ResourceId | None = None
    zone_id: ResourceId | None = None
    partner_id: ResourceId | None = None
    user_id: ResourceId | None = None
    detection_run_id: ResourceId | None = None
    model_version: str | None = None
    include_history: bool = False
    is_read: bool | None = None


def _require_feedback_admin(user: User):
    if not can_view_feedback(user):
        raise api_error(403, "Detection feedback is available only to administrators")


def _detection_page(db, user, params, filters, *scope, frames=True):
    params.normalize_period()
    time_column = Run.observed_at if frames else OccupancyObservation.observed_at
    id_column = Run.detection_run_id if frames else OccupancyObservation.observation_id
    filters.extend(period_filters(time_column, params))
    if params.status is not None:
        filters.append(func.coalesce(Run.status, status_column()) == params.status)
    if params.my_rating is not None:
        rating = own_rating(user)
        filters.append(rating.is_(None) if params.my_rating == "unreviewed" else rating == params.my_rating)
    if params.has_labels is not None:
        filters.append(has_artifact("labels") == params.has_labels)
    if params.has_raw_snapshot is not None:
        filters.append(has_artifact("raw") == params.has_raw_snapshot)
    statement = runs_query(frames=frames).where(camera_scope(user), *filters)
    rows, cursor = paginate(db, statement, time_column, id_column, params, user.user_id, *scope)
    return DetectionRunListResponse(
        items=serialize_runs(db, user, rows, frames=frames), next_cursor=cursor, has_more=cursor is not None,
    )


@router.get("/cameras/{camera_id}/detections", response_model=DetectionRunListResponse, response_model_exclude_unset=True)
def list_camera_detections(
    camera_id: int, current_user: AnalyticsUser, db: Db, params: Annotated[CameraDetectionFilters, Query()],
):
    allowed = db.execute(select(Camera.camera_id, camera_scope(current_user))
                         .where(Camera.camera_id == camera_id)).first()
    if allowed is None:
        raise api_error(404, "Camera not found")
    if not allowed[1]:
        raise api_error(403, "Access to this camera is forbidden")
    if params.status is not None and params.status not in DETECTION_STATUSES:
        raise api_error(422, "status must be one of: success, failed, partial")

    return _detection_page(db, current_user, params, [Run.camera_id == camera_id], "camera", camera_id,
                           frames=params.group_by == "frame")


@router.get("/detections", response_model=DetectionRunListResponse, response_model_exclude_unset=True)
def list_detections(current_user: AnalyticsUser, db: Db, params: Annotated[RegistryFilters, Query()]):
    filters = []
    if params.camera_id is not None:
        filters.append(Run.camera_id == params.camera_id)
    if params.partner_id is not None:
        filters.append(Camera.partner_id == params.partner_id)
        if current_user.global_role != GlobalRole.admin and not is_api_token_authenticated(current_user):
            allowed = db.scalar(select(literal(params.partner_id).in_(active_partner_ids_query(current_user, "analytics.view"))))
            if not allowed:
                raise api_error(403, "Access to this partner is forbidden")
    if params.zone_id is not None:
        filters.append(zone_matches(params.zone_id))
    if params.model_version is not None:
        filters.append(model_version_column() == params.model_version)
    if params.rating is not None:
        _require_feedback_admin(current_user)
        filters.append(has_rating(params.rating))
    if params.confidence_min is not None and params.confidence_max is not None:
        if params.confidence_min > params.confidence_max:
            raise api_error(400, "confidence_min must be less than or equal to confidence_max")
    if params.confidence_min is not None or params.confidence_max is not None:
        lower = params.confidence_min if params.confidence_min is not None else 0
        upper = params.confidence_max if params.confidence_max is not None else 1
        matches = OccupancyObservation.confidence.between(lower, upper)
        usable = select(1).where(
            OccupancyObservation.canonical_detection_run_id == Run.detection_run_id, matches
        ).correlate(Run).exists()
        filters.append(case((Run.attempt_id.is_not(None), usable), else_=matches))

    return _detection_page(db, current_user, params, filters, "detections")


@router.get("/detections/{detection_run_id}", response_model=DetectionRun, response_model_exclude_unset=True)
def get_detection_run(detection_run_id: int, current_user: AnalyticsUser, db: Db):
    row = get_detection(db, current_user, detection_run_id)
    return serialize_runs(db, current_user, [row], frames=row[0] is None or row[0].observation_id != detection_run_id)[0]


def _artifact_response(db: Session, user: User, detection_id: int, variant: str):
    observation, run_id, camera_id, _ = get_detection(db, user, detection_id)
    metadata = load_artifacts(db, {run_id})[run_id].metadata(observation.observation_id if observation else None)
    db.rollback()
    try:
        artifact = read_snapshot_from_metadata(metadata, camera_id=camera_id, variant=variant)
    except SnapshotNotFoundError as exc:
        raise api_error(404, "Detection artifact not available") from exc
    except SnapshotInvalidError as exc:
        raise api_error(502, "Detection artifact is invalid") from exc
    except (SnapshotUnavailableError, SnapshotNotConfiguredError) as exc:
        raise api_error(503, "Snapshot storage is unavailable") from exc

    disposition = "attachment" if variant == "labels" else "inline"
    return Response(content=artifact.content, media_type=artifact.content_type, headers={
        "Content-Disposition": f'{disposition}; filename="{artifact.filename}"',
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "X-Detection-Run-Id": str(detection_id),
        "X-Snapshot-Captured-At": artifact.captured_at,
        "X-Snapshot-Variant": variant,
    })


@router.get("/detections/{detection_run_id}/snapshot", response_class=Response)
def get_detection_snapshot(
    detection_run_id: int, current_user: AnalyticsUser, db: Db, variant: Literal["raw", "annotated"] = "raw",
):
    return _artifact_response(db, current_user, detection_run_id, variant)


@router.get("/detections/{detection_run_id}/labels", response_class=Response)
def get_detection_labels(detection_run_id: int, current_user: AnalyticsUser, db: Db):
    return _artifact_response(db, current_user, detection_run_id, "labels")


def _get_my_feedback(db, user, run_id):
    return db.scalars(select(Feedback).where(
        Feedback.canonical_detection_run_id == run_id, Feedback.created_by_user_id == user.user_id, latest_feedback(),
    ).order_by(*FEEDBACK_ORDER).limit(1)).first()


@router.get("/detections/{detection_run_id}/my-feedback", response_model=DetectionFeedback)
def get_my_feedback(detection_run_id: int, current_user: AnalyticsUser, db: Db):
    require_person(current_user)
    _, run_id, _, _ = get_detection(db, current_user, detection_run_id)
    feedback = _get_my_feedback(db, current_user, run_id)
    if feedback is None:
        raise api_error(404, "Detection feedback not found")
    return serialize_feedback(feedback, current_user.email, canonical=True)


@router.put("/detections/{detection_run_id}/my-feedback", response_model=DetectionFeedback)
def put_my_feedback(
    detection_run_id: int, body: PutDetectionFeedbackRequest, current_user: FeedbackWriter, db: Db, response: Response,
):
    require_person(current_user)
    lock_user(db, current_user)
    _, run_id, _, _ = get_detection(db, current_user, detection_run_id, "analytics.feedback.create")
    previous = _get_my_feedback(db, current_user, run_id)
    values = body.model_dump()
    if previous is not None and all(getattr(previous, key) == value for key, value in values.items()):
        return serialize_feedback(previous, current_user.email, canonical=True)

    feedback = Feedback(
        detection_run_id=run_id, canonical_detection_run_id=run_id, created_by_user_id=current_user.user_id,
        created_at=func.clock_timestamp(), **values,
    )
    db.add(feedback)
    db.flush()
    result = serialize_feedback(feedback, current_user.email, canonical=True)
    db.commit()
    response.status_code = 201 if previous is None else 200
    return result


@router.post("/detections/{detection_run_id}/feedback", response_model=CreateDetectionFeedbackResponse, status_code=201)
def create_detection_feedback(
    detection_run_id: int, body: CreateDetectionFeedbackRequest, current_user: FeedbackWriter, db: Db,
):
    require_person(current_user)
    lock_user(db, current_user)
    _, run_id, _, _ = get_detection(db, current_user, detection_run_id, "analytics.feedback.create")
    feedback = Feedback(
        detection_run_id=detection_run_id, canonical_detection_run_id=run_id,
        created_by_user_id=current_user.user_id, created_at=func.clock_timestamp(), **body.model_dump(),
    )
    db.add(feedback)
    db.flush()
    result = CreateDetectionFeedbackResponse(
        feedback_id=feedback.feedback_id, detection_run_id=feedback.detection_run_id, created_at=feedback.created_at,
    )
    db.commit()
    return result


@router.get("/feedback", response_model=Page[DetectionFeedbackWithRun], response_model_exclude_unset=True)
def list_feedback(current_user: FeedbackReader, db: Db, params: Annotated[FeedbackFilters, Query()]):
    _require_feedback_admin(current_user)
    params.normalize_period()
    read_status = select(1).where(DetectionFeedbackRead.feedback_id == Feedback.feedback_id,
        DetectionFeedbackRead.reader_user_id == current_user.user_id).exists()
    filters = [Feedback.deleted_at.is_(None), *period_filters(Feedback.created_at, params)]
    if params.is_read is not None:
        filters.append(read_status if params.is_read else ~read_status)
    for value, column in (
        (params.rating, Feedback.rating), (params.error_type, Feedback.error_type),
        (params.camera_id, Run.camera_id), (params.partner_id, Camera.partner_id),
        (params.user_id, Feedback.created_by_user_id), (params.model_version, model_version_column()),
    ):
        if value is not None:
            filters.append(column == value)
    if params.zone_id is not None:
        filters.append(zone_matches(params.zone_id))
    if params.detection_run_id is not None:
        canonical = resolve_run_ids(db, {params.detection_run_id}).get(params.detection_run_id)
        filters.append(Feedback.canonical_detection_run_id == canonical)
    if not params.include_history:
        filters.append(latest_feedback())

    statement = runs_query().add_columns(Feedback, User.email, User.full_name, read_status.label("is_read")).join(
        Feedback, Feedback.canonical_detection_run_id == Run.detection_run_id,
    ).outerjoin(User, User.user_id == Feedback.created_by_user_id).where(*filters)
    rows, cursor = paginate(db, statement, Feedback.created_at, Feedback.feedback_id, params,
                            current_user.user_id, "feedback")
    detections = serialize_runs(db, current_user, [row[:4] for row in rows])
    items = [
        DetectionFeedbackWithRun(**{**serialize_feedback(row[4], row[5], canonical=True).model_dump(), "created_by_name": row[6], "is_read": row[7]}, detection=detection)
        for row, detection in zip(rows, detections)
    ]
    return Page[DetectionFeedbackWithRun](items=items, next_cursor=cursor, has_more=cursor is not None)


def _feedback_targets(db: Session, user: User, ids: list[int]):
    _require_feedback_admin(user)
    requested = set(ids)
    found = set(db.scalars(select(Feedback.feedback_id).where(
        Feedback.feedback_id.in_(requested), Feedback.deleted_at.is_(None),
    ).order_by(Feedback.feedback_id).with_for_update()).all())
    if found != requested:
        raise api_error(404, "Detection feedback not found")
    return requested


@router.patch("/feedback/read-status", response_model=FeedbackMutationResponse)
def set_feedback_read_status(body: FeedbackReadStatusRequest, current_user: FeedbackReader, db: Db):
    ids = _feedback_targets(db, current_user, body.feedback_ids)
    if body.is_read:
        db.execute(insert(DetectionFeedbackRead).values([
            {"feedback_id": feedback_id, "reader_user_id": current_user.user_id, "read_at": func.now()}
            for feedback_id in sorted(ids)
        ]).on_conflict_do_nothing())
    else:
        db.execute(delete(DetectionFeedbackRead).where(DetectionFeedbackRead.feedback_id.in_(ids),
            DetectionFeedbackRead.reader_user_id == current_user.user_id))
    db.commit()
    return FeedbackMutationResponse(updated_count=len(ids))


@router.delete("/feedback", response_model=FeedbackMutationResponse)
def remove_feedback(body: FeedbackIdsRequest, current_user: FeedbackReader, db: Db):
    ids = _feedback_targets(db, current_user, body.feedback_ids)
    # Keep a tombstone so deleting a current version never resurrects its predecessor.
    db.execute(update(Feedback).where(Feedback.feedback_id.in_(ids)).values(deleted_at=func.now()))
    db.execute(delete(DetectionFeedbackRead).where(DetectionFeedbackRead.feedback_id.in_(ids)))
    db.commit()
    return FeedbackMutationResponse(updated_count=len(ids))


def _legacy_feedback_query(db, user, detection_id):
    _require_feedback_admin(user)
    _, run_id, _, _ = get_detection(db, user, detection_id)
    criteria = (Feedback.canonical_detection_run_id == run_id) & Feedback.deleted_at.is_(None)
    if detection_id != run_id:
        criteria &= Feedback.detection_run_id == detection_id
    return select(Feedback, User.email).outerjoin(User, User.user_id == Feedback.created_by_user_id).where(criteria)


@router.get("/detections/{detection_run_id}/feedback", response_model=DetectionFeedbackListResponse)
def list_detection_feedback(detection_run_id: int, current_user: FeedbackReader, db: Db):
    rows = db.execute(_legacy_feedback_query(db, current_user, detection_run_id).order_by(*FEEDBACK_ORDER))
    return DetectionFeedbackListResponse(items=[serialize_feedback(feedback, email) for feedback, email in rows])


@router.get("/detections/{detection_run_id}/feedback/{feedback_id}", response_model=DetectionFeedback)
def get_detection_feedback(detection_run_id: int, feedback_id: int, current_user: FeedbackReader, db: Db):
    row = db.execute(_legacy_feedback_query(db, current_user, detection_run_id)
                     .where(Feedback.feedback_id == feedback_id)).one_or_none()
    if row is None:
        raise api_error(404, "Detection feedback not found")
    return serialize_feedback(*row)
