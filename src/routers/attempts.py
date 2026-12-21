"""Endpoints used by the detector, independent of the admin analytics API."""

import json
import re
from threading import Lock
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, Path
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.exc import OperationalError, TimeoutError, IntegrityError
from sqlalchemy.orm import Session

from ..database import get_db
from ..request_logging import annotate, record_error
from ..db_models import User
from ..dependencies import require, is_api_token_authenticated
from ..schemas.attempts import Attempt, Receipt, Upload
from ..schemas.cameras import CameraNextResponse
from ..services.attempts import configuration, fail, report, save_attempt, save_upload

CODES = {
    400: "INVALID_JSON",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "DETECTION_NOT_FOUND",
    409: "ATTEMPT_CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    415: "UNSUPPORTED_MEDIA_TYPE",
    422: "VALIDATION_ERROR",
    429: "RATE_LIMITED",
    500: "INTERNAL_ERROR",
    503: "SERVICE_UNAVAILABLE",
}


def reject(status, detail=None, headers=None):
    if not isinstance(detail, dict) or not detail.get("error_code"):
        code = CODES.get(status, "INTERNAL_ERROR")
        detail = dict(error_code=code, error_description=code.replace("_", " ").capitalize())
    annotate(error_code=detail["error_code"])
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


class DetectorRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def bounded(request: Request):
            try:
                if request.method in ("POST", "PATCH"):
                    if (
                        request.headers.get("content-type", "").split(";")[0].strip().lower()
                        != "application/json"
                    ):
                        fail(415, "UNSUPPORTED_MEDIA_TYPE")
                    buf = bytearray()
                    async for chunk in request.stream():
                        if len(buf) + len(chunk) > 262144:
                            fail(413, "PAYLOAD_TOO_LARGE")
                        buf.extend(chunk)
                    try:
                        request._body = bytes(buf)
                        request._json = json.loads(buf.decode("utf8"))
                    except (ValueError, RecursionError):
                        fail(400, "INVALID_JSON")
                    data = request._json
                    if isinstance(data, dict):
                        attempt = data.get("attempt_id")
                        if isinstance(attempt, str) and re.fullmatch(
                            r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", attempt
                        ):
                            annotate(attempt_id=attempt)
                        camera = data.get("camera_id")
                        if type(camera) is int and 0 < camera <= 2147483647:
                            annotate(camera_id=camera)
                    if b"\\u0000" in buf:
                        annotate(reason="nul_character")
                        fail(422, "VALIDATION_ERROR")
                else:
                    if request.query_params:
                        annotate(reason="unexpected_query")
                        fail(422, "VALIDATION_ERROR")
                    async for chunk in request.stream():
                        if chunk:
                            annotate(reason="unexpected_body")
                            fail(422, "VALIDATION_ERROR")
                response = await handler(request)
            except HTTPException as exc:
                record_error(exc)
                response = reject(exc.status_code, exc.detail, exc.headers)
            except RequestValidationError as exc:
                record_error(exc)
                response = reject(422)
            except (OperationalError, TimeoutError) as exc:
                record_error(exc)
                response = reject(503)
            except Exception as exc:
                record_error(exc)
                response = reject(500)
            response.headers["Cache-Control"] = "no-store"
            return response

        return bounded


router = APIRouter(
    route_class=DetectorRoute,
    tags=["Detector"],
    responses={
        n: {
            "description": code,
            "content": {
                "application/json": {
                    "example": {
                        "detail": {
                            "error_code": code,
                            "error_description": code.replace("_", " ").capitalize(),
                        }
                    }
                }
            },
        }
        for n, code in CODES.items()
        if n not in (404, 409)
    },
)
Db = Annotated[Session, Depends(get_db)]
Writer = Annotated[User, require("occupancy.write")]
cursor_lock = Lock()
cursor = 0


@router.get(
    "/cameras/next",
    response_model=CameraNextResponse,
    responses={204: {"description": "No active camera"}, 409: {"description": "CAMERA_TASK_TOO_LARGE"}},
)
def next_camera(user: Annotated[User, require("cameras.view")], db: Db):
    global cursor
    with cursor_lock:
        config = configuration(db, user=user, cursor=cursor)
        if config is None:
            return Response(status_code=204)
        task = config[0]
        cursor = task["camera_id"]
        annotate(camera_id=cursor)
    response = JSONResponse(task) if len(task["zones"]) <= 128 else None
    if response is None or len(response.body) > 524288:
        report("next", "CAMERA_TASK_TOO_LARGE", task["camera_id"])
        fail(409, "CAMERA_TASK_TOO_LARGE", camera_id=task["camera_id"])
    return response


def transaction(db, operation):
    for retry in range(3):
        try:
            result = operation()
            db.commit()
            return result
        except (IntegrityError, OperationalError) as exc:
            db.rollback()
            if getattr(exc.orig, "pgcode", None) not in ("23505", "40P01", "40001") or retry == 2:
                raise
        except Exception:
            db.rollback()
            raise


@router.post(
    "/detections",
    status_code=201,
    response_model=Receipt,
    responses={
        200: {"model": Receipt},
        404: {"description": "CAMERA_NOT_FOUND"},
        409: {"description": "ATTEMPT_CONFLICT / LEGACY_ATTEMPT_CONFLICT"},
    },
)
def post_attempt(body: Attempt, user: Writer, db: Db, response: Response):
    if not is_api_token_authenticated(user):
        fail(403, "FORBIDDEN")
    user_id = user.user_id
    rid, response.status_code = transaction(db, lambda: save_attempt(db, body, user_id))
    annotate(detection_run_id=rid)
    return Receipt(detection_run_id=rid)


@router.patch(
    "/detections/{detection_run_id}",
    status_code=204,
    responses={
        404: {"description": "DETECTION_NOT_FOUND"},
        409: {"description": "LEGACY_DETECTION / SNAPSHOTS_STATE_CONFLICT / TIMING_CONFLICT"},
    },
)
def patch_attempt(
    detection_run_id: Annotated[int, Path(gt=0, le=2147483647)], body: Upload, user: Writer, db: Db
):
    if not is_api_token_authenticated(user):
        fail(403, "FORBIDDEN")
    transaction(db, lambda: save_upload(db, detection_run_id, body))
    return Response(status_code=204)
