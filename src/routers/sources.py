from __future__ import annotations

from datetime import timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import and_, case, or_
from sqlalchemy.orm import Session

from ..database import get_db
from ..db_models import Camera, DataSource, GlobalRole, User
from ..dependencies import active_partner_ids_query, require
from ..schemas.sources import ReportSourceFailureRequest, SourceListResponse, SourceResponse
from ..services.source_diagnostics import describe_source_error, record_camera_ingestion

router = APIRouter(prefix="/sources", tags=["Sources"])


# Camera ownership can change after the source is created.
source_partner_id = case((Camera.camera_id.is_not(None), Camera.partner_id), else_=DataSource.partner_id)


def _source_query(db: Session, user: User):
    query = db.query(DataSource, source_partner_id).outerjoin(
        Camera, and_(DataSource.entity_type == "camera", DataSource.entity_id == Camera.camera_id),
    )
    if user.global_role != GlobalRole.admin:
        query = query.filter(
            source_partner_id.in_(active_partner_ids_query(user)),
            or_(DataSource.entity_type != "camera",
                source_partner_id.in_(active_partner_ids_query(user, "cameras.view"))),
        )
    return query


def _serialize(source: DataSource, partner_id: int | None) -> SourceResponse:
    return SourceResponse(
        source_id=source.source_id,
        partner_id=partner_id,
        entity_type=source.entity_type,
        entity_id=source.entity_id,
        source_type=source.source_type,
        title=source.title,
        status=source.status,
        is_active=source.is_active,
        created_at=source.created_at,
        updated_at=source.updated_at,
        last_data_at=source.last_data_at.astimezone(timezone.utc) if source.last_data_at is not None else None,
        last_error=describe_source_error(source.last_error),
    )


@router.get("", response_model=SourceListResponse)
def list_sources(
    current_user: Annotated[User, require("sources.view")],
    db: Annotated[Session, Depends(get_db)],
    partner_id: int | None = None,
    is_active: bool | None = None,
    top: int = 20,
    offset: int = 0,
):
    query = _source_query(db, current_user)
    if partner_id is not None:
        query = query.filter(source_partner_id == partner_id)
    if is_active is not None:
        query = query.filter(DataSource.is_active == is_active)
    total = query.count()
    rows = query.order_by(DataSource.source_id).offset(offset).limit(top).all()
    return SourceListResponse(items=[_serialize(*row) for row in rows], total=total, top=top, offset=offset)


def _source_not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, detail={"error_description": "Source not found"})


@router.get("/{source_id}", response_model=SourceResponse)
def get_source(
    source_id: int,
    current_user: Annotated[User, require("sources.view")],
    db: Annotated[Session, Depends(get_db)],
):
    row = _source_query(db, current_user).filter(DataSource.source_id == source_id).one_or_none()
    if row is None:
        raise _source_not_found()
    return _serialize(*row)


@router.post("/cameras/{camera_id}/ingestion-failure", status_code=status.HTTP_204_NO_CONTENT)
def report_camera_ingestion_failure(
    camera_id: int,
    body: ReportSourceFailureRequest,
    current_user: Annotated[User, require("occupancy.write")],
    db: Annotated[Session, Depends(get_db)],
):
    if not record_camera_ingestion(db, camera_id, current_user, error=body.error_code):
        raise _source_not_found()
    db.commit()
