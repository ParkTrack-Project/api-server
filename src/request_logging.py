"""One bounded JSON event per HTTP request, including streamed responses."""

import json
import logging
import re
from contextvars import ContextVar
from datetime import datetime, timezone
from http import HTTPStatus
from time import perf_counter
from traceback import walk_tb
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from pydantic import ValidationError
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .schemas.attempts import DetectorValidationError

logger = logging.getLogger("parktrack.http")
if not logger.handlers:
    logger.addHandler(logging.StreamHandler())
logger.setLevel(logging.INFO)
logger.propagate = False

# FastAPI copies the context into synchronous dependencies and handlers.
_event: ContextVar[dict | None] = ContextVar("http_event", default=None)


def annotate(**fields):
    """Only pass server-defined labels and validated identifiers here."""
    event = _event.get()
    if event is not None:
        event.update(fields)


def _validation(errors):
    issues = []
    for error in errors[:20]:
        kind = error["type"]
        path = []
        for part in error.get("loc", ())[:12]:
            # Mapping keys and unknown property names can contain credentials.
            if path and path[-1] in ("timings_ms", "snapshots", "artifact_errors"):
                part = "*"
            elif not isinstance(part, int) and not re.fullmatch(r"[a-zA-Z_][\w-]{0,63}", part):
                part = "*"
            path.append(part)
        if kind == "extra_forbidden" and path:
            path[-1] = "*"
        issue = {"loc": path, "type": kind}
        cause = error.get("ctx", {}).get("error")
        if isinstance(cause, DetectorValidationError):
            issue["reason"] = str(cause)
        for key in ("gt", "ge", "lt", "le", "min_length", "max_length"):
            value = error.get("ctx", {}).get(key)
            if isinstance(value, (int, float)):
                issue[key] = value
        issues.append(issue)
    annotate(validation_errors=issues, validation_error_count=len(errors))


def record_error(exc: Exception, code: str | None = None):
    """Keep cause types and source locations. Never format exception text or SQL."""
    if code:
        annotate(error_code=code)
    chain = []
    while exc is not None and len(chain) < 5:
        frames = [
            f"{frame.f_globals.get('__name__')}.{frame.f_code.co_name}:{line}"
            for frame, line in walk_tb(exc.__traceback__)
        ] if exc.__traceback__ else []
        item = {"type": type(exc).__name__}
        local = [frame for frame in frames if frame.startswith("src.")]
        item["frames"] = (local or frames)[-10:]
        if isinstance(exc, (RequestValidationError, ResponseValidationError, ValidationError)):
            _validation(exc.errors())
        if isinstance(exc, json.JSONDecodeError):
            item.update(line=exc.lineno, column=exc.colno)
        if isinstance(exc, OSError):
            item["errno"] = exc.errno
        sqlstate = getattr(exc, "pgcode", None)
        if isinstance(sqlstate, str) and re.fullmatch("[0-9A-Z]{5}", sqlstate):
            item["sqlstate"] = sqlstate
        chain.append(item)
        exc = exc.__cause__ or exc.__context__
    annotate(exceptions=chain)


async def _http_error(request: Request, exc: HTTPException):
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    record_error(exc, detail.get("error_code"))
    return await http_exception_handler(request, exc)


async def _invalid_request(request: Request, exc: RequestValidationError):
    record_error(exc, "VALIDATION_ERROR")
    return await request_validation_exception_handler(request, exc)


class RequestLogMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        start = perf_counter()
        event = {"request_id": str(uuid4()), "method": scope["method"]}
        token = _event.set(event)

        async def send_logged(message):
            if message["type"] == "http.response.start":
                event["status"] = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = event["request_id"]
            await send(message)

        try:
            await self.app(scope, receive, send_logged)
        except Exception as exc:
            record_error(exc, "INTERNAL_ERROR")
            if "status" in event:
                # The status is already on the wire. Abort without leaking the
                # original exception (e.g. SQL parameters) to the ASGI server.
                raise RuntimeError("HTTP response interrupted") from None
            await PlainTextResponse("Internal Server Error", 500)(scope, receive, send_logged)
        finally:
            _event.reset(token)
            event["route"] = getattr(scope.get("route"), "path", "<unmatched>")
            for key, value in scope.get("path_params", {}).items():
                if key.endswith("_id") and re.fullmatch("[0-9]{1,18}", str(value)):
                    event[key] = int(value)
            status = event.get("status", 500)
            if status >= 400:
                try:
                    event.setdefault("error_code", HTTPStatus(status).name)
                except ValueError:
                    event.setdefault("error_code", f"HTTP_{status}")
            level = logging.INFO
            if status >= 500 or event.get("error_code") == "INTERNAL_ERROR":
                level = logging.ERROR
            elif status >= 400 or "exceptions" in event or "warning_code" in event:
                level = logging.WARNING
            event.update(
                timestamp=datetime.now(timezone.utc).isoformat(),
                level=logging.getLevelName(level),
                duration_ms=round((perf_counter() - start) * 1000, 3),
            )
            logger.log(level, json.dumps(event, separators=(",", ":")))


def install_request_logging(app: FastAPI):
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _invalid_request)
    app.add_middleware(RequestLogMiddleware)
