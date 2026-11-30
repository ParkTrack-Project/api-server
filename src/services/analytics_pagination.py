import base64
import binascii
import hashlib
import hmac
import json
from datetime import datetime
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import tuple_

from ..dependencies import JWT_SECRET
from ..schemas.analytics import to_utc


def api_error(status: int, message: str) -> HTTPException:
    return HTTPException(status, detail={"error_description": message})


class PageParams(BaseModel):
    limit: int = Field(20, ge=1, le=100)
    cursor: str | None = Field(None, max_length=1024)
    sort: Literal["asc", "desc"] = "desc"


class PeriodParams(PageParams):
    model_config = ConfigDict(populate_by_name=True)

    from_: datetime | None = Field(None, alias="from")
    to: datetime | None = None

    def normalize_period(self):
        if self.from_ is not None:
            self.from_ = to_utc(self.from_)
        if self.to is not None:
            self.to = to_utc(self.to)
        if self.from_ is not None and self.to is not None and self.from_ > self.to:
            raise api_error(400, "Parameter 'from' must be before or equal to 'to'")


def period_filters(column, params: PeriodParams) -> list:
    filters = []
    if params.from_ is not None:
        filters.append(column >= params.from_)
    if params.to is not None:
        filters.append(column <= params.to)
    return filters


def _signature(payload: bytes) -> bytes:
    return hmac.digest(JWT_SECRET.encode(), b"analytics-pagination\0" + payload, "sha256")


def _decode_cursor(cursor: str, scope: str) -> tuple[datetime, int]:
    try:
        raw = base64.b64decode(cursor, altchars=b"-_", validate=True)
        payload, signature = raw[:-32], raw[-32:]
        if not hmac.compare_digest(signature, _signature(payload)):
            raise ValueError
        cursor_scope, time, item_id = json.loads(payload)
        if cursor_scope != scope or type(item_id) is not int:
            raise ValueError
        return to_utc(datetime.fromisoformat(time)), item_id
    except (ValueError, TypeError, binascii.Error, OverflowError) as exc:
        raise api_error(422, "Invalid cursor for these filters and sort direction") from exc


def paginate(db, statement, time_column, id_column, params: PageParams, *scope_parts):
    scope = hashlib.sha256(json.dumps(
        [scope_parts, params.model_dump(mode="json", exclude={"cursor", "limit"})],
        sort_keys=True,
    ).encode()).hexdigest()
    ascending = params.sort == "asc"
    if params.cursor is not None:
        time, item_id = _decode_cursor(params.cursor, scope)
        key = tuple_(time_column, id_column)
        boundary = tuple_(time, item_id)
        statement = statement.where(key > boundary if ascending else key < boundary)

    order = (time_column.asc(), id_column.asc()) if ascending else (time_column.desc(), id_column.desc())
    rows = db.execute(statement.add_columns(time_column, id_column).order_by(*order).limit(params.limit + 1)).all()
    next_cursor = None
    if len(rows) > params.limit:
        rows = rows[:params.limit]
        time, item_id = rows[-1][-2:]
        payload = json.dumps([scope, to_utc(time).isoformat(), item_id], separators=(",", ":")).encode()
        next_cursor = base64.urlsafe_b64encode(payload + _signature(payload)).decode()
    return [row[:-2] for row in rows], next_cursor
