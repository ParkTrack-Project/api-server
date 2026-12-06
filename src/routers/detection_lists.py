from typing import Annotated, Literal

from fastapi import APIRouter, Query, Response
from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from ..db_models import Camera, DetectionList as List, DetectionListItem as ListItem, DetectionRun as Run, User
from ..schemas.analytics import (
    AddDetectionListItemsRequest, AddDetectionListItemsResponse, CreateDetectionListRequest,
    DetectionList, DetectionListItem, Page, RemoveUnavailableItemsResponse, UpdateDetectionListRequest,
)
from ..services.analytics_pagination import PageParams, api_error, paginate
from ..services.detection_limits import DetectionLimits
from ..services.detections import (
    accessible_run_ids, camera_scope, lock_user, require_person, resolve_run_ids, runs_query, serialize_runs,
    visible_run_ids,
)
from .detections import AnalyticsUser, Db, ResourceId

router = APIRouter(prefix="/detection-lists")


class ListFilters(PageParams):
    search: str | None = None
    detection_run_id: ResourceId | None = None


class ItemFilters(PageParams):
    camera_id: ResourceId | None = None
    sort_by: Literal["added_at", "observed_at"] = "added_at"


def owned_list(db: Session, user: User, list_id: int, *, lock: bool = False) -> List:
    require_person(user)
    statement = select(List).where(List.list_id == list_id, List.owner_user_id == user.user_id)
    if lock:
        statement = statement.with_for_update()
    record = db.scalars(statement).one_or_none()
    if record is None:
        raise api_error(404, "Detection list not found")
    return record


def _visible_item_count(user: User):
    return select(func.count()).select_from(ListItem).where(
        ListItem.list_id == List.list_id, ListItem.detection_run_id.in_(accessible_run_ids(user)),
    ).correlate(List).scalar_subquery()


def _serialize_list(record: List, count: int) -> DetectionList:
    return DetectionList(
        list_id=record.list_id, owner_user_id=record.owner_user_id, name=record.name, description=record.description,
        items_count=count, created_at=record.created_at, updated_at=record.updated_at,
    )


def _list_summary(db: Session, user: User, record: List):
    count = db.scalar(select(_visible_item_count(user)).where(List.list_id == record.list_id))
    return _serialize_list(record, count)


def _touch_list(db: Session, record: List):
    record.updated_at = func.clock_timestamp()
    db.flush()


@router.get("", response_model=Page[DetectionList])
def list_detection_lists(current_user: AnalyticsUser, db: Db, params: Annotated[ListFilters, Query()]):
    require_person(current_user)
    statement = select(List, _visible_item_count(current_user)).where(List.owner_user_id == current_user.user_id)
    if params.search is not None:
        statement = statement.where(List.name.icontains(params.search, autoescape=True))
    if params.detection_run_id is not None:
        run_id = resolve_run_ids(db, {params.detection_run_id}).get(params.detection_run_id)
        statement = statement.where(select(1).where(
            ListItem.list_id == List.list_id, ListItem.detection_run_id == run_id,
            ListItem.detection_run_id.in_(accessible_run_ids(current_user)),
        ).exists())
    rows, cursor = paginate(db, statement, List.updated_at, List.list_id, params, current_user.user_id, "lists")
    return Page[DetectionList](
        items=[_serialize_list(record, count) for record, count in rows],
        next_cursor=cursor, has_more=cursor is not None,
    )


@router.post("", status_code=201, response_model=DetectionList)
def create_detection_list(body: CreateDetectionListRequest, current_user: AnalyticsUser, db: Db):
    require_person(current_user)
    lock_user(db, current_user)
    count = db.scalar(select(func.count()).select_from(List).where(List.owner_user_id == current_user.user_id))
    if count >= DetectionLimits.from_environment().lists_per_user:
        raise api_error(429, "Detection list quota exceeded")
    record = List(owner_user_id=current_user.user_id, **body.model_dump())
    db.add(record)
    db.flush()
    result = _serialize_list(record, 0)
    db.commit()
    return result


@router.get("/{list_id}", response_model=DetectionList)
def get_detection_list(list_id: int, current_user: AnalyticsUser, db: Db):
    return _list_summary(db, current_user, owned_list(db, current_user, list_id))


@router.patch("/{list_id}", response_model=DetectionList)
def update_detection_list(list_id: int, body: UpdateDetectionListRequest, current_user: AnalyticsUser, db: Db):
    record = owned_list(db, current_user, list_id, lock=True)
    changes = {key: value for key, value in body.model_dump(exclude_unset=True).items()
               if getattr(record, key) != value}
    for key, value in changes.items():
        setattr(record, key, value)
    if changes:
        _touch_list(db, record)
    result = _list_summary(db, current_user, record)
    db.commit()
    return result


@router.delete("/{list_id}", status_code=204)
def delete_detection_list(list_id: int, current_user: AnalyticsUser, db: Db):
    db.delete(owned_list(db, current_user, list_id, lock=True))
    db.commit()
    return Response(status_code=204)


@router.get("/{list_id}/items", response_model=Page[DetectionListItem], response_model_exclude_unset=True)
def list_detection_items(list_id: int, current_user: AnalyticsUser, db: Db, params: Annotated[ItemFilters, Query()]):
    owned_list(db, current_user, list_id)
    statement = runs_query().add_columns(ListItem.added_at).join(
        ListItem, ListItem.detection_run_id == Run.detection_run_id,
    ).where(ListItem.list_id == list_id, camera_scope(current_user))
    if params.camera_id is not None:
        statement = statement.where(Camera.camera_id == params.camera_id)
    time_column = ListItem.added_at if params.sort_by == "added_at" else Run.observed_at
    rows, cursor = paginate(db, statement, time_column, Run.detection_run_id, params,
                            current_user.user_id, "list_items", list_id)
    detections = serialize_runs(db, current_user, [row[:4] for row in rows])
    items = [
        DetectionListItem(detection_run_id=row[1], added_at=row[4], detection=detection)
        for row, detection in zip(rows, detections)
    ]
    return Page[DetectionListItem](items=items, next_cursor=cursor, has_more=cursor is not None)


@router.post("/{list_id}/items", response_model=AddDetectionListItemsResponse)
def add_detection_items(list_id: int, body: AddDetectionListItemsRequest, current_user: AnalyticsUser, db: Db):
    record = owned_list(db, current_user, list_id, lock=True)
    ids = set(body.detection_run_ids)
    aliases = resolve_run_ids(db, ids)
    if ids != aliases.keys():
        raise api_error(404, "Detection run not found")
    canonical_ids = set(aliases.values())
    if visible_run_ids(db, current_user, canonical_ids) != canonical_ids:
        raise api_error(403, "Access to a detection run is forbidden")

    existing = set(db.scalars(select(ListItem.detection_run_id).where(
        ListItem.list_id == list_id, ListItem.detection_run_id.in_(canonical_ids),
    )))
    additions = canonical_ids - existing
    if additions:
        total = db.scalar(select(func.count()).select_from(ListItem).where(ListItem.list_id == list_id))
        if total + len(additions) > DetectionLimits.from_environment().items_per_list:
            raise api_error(429, "Detection list item quota exceeded")
        db.execute(insert(ListItem), [{"list_id": list_id, "detection_run_id": run_id} for run_id in additions])
        _touch_list(db, record)
    result = AddDetectionListItemsResponse(
        added_count=len(additions), already_exists_count=len(existing),
        items_count=_list_summary(db, current_user, record).items_count,
    )
    db.commit()
    return result


@router.delete("/{list_id}/items/unavailable", response_model=RemoveUnavailableItemsResponse)
def remove_unavailable_items(list_id: int, current_user: AnalyticsUser, db: Db):
    record = owned_list(db, current_user, list_id, lock=True)
    result = db.execute(delete(ListItem).where(
        ListItem.list_id == list_id, ListItem.detection_run_id.not_in(accessible_run_ids(current_user)),
    ))
    if result.rowcount:
        _touch_list(db, record)
    db.commit()
    return RemoveUnavailableItemsResponse(removed_count=result.rowcount)


@router.delete("/{list_id}/items/{detection_run_id}", status_code=204)
def remove_detection_item(list_id: int, detection_run_id: int, current_user: AnalyticsUser, db: Db):
    record = owned_list(db, current_user, list_id, lock=True)
    run_id = resolve_run_ids(db, {detection_run_id}).get(detection_run_id, detection_run_id)
    result = db.execute(delete(ListItem).where(ListItem.list_id == list_id, ListItem.detection_run_id == run_id))
    if result.rowcount:
        _touch_list(db, record)
    db.commit()
    return Response(status_code=204)
