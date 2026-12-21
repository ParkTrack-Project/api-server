import json
import logging
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import StreamingResponse

os.environ.setdefault("DATABASE_URL", "sqlite://")

from src.dependencies import get_current_user
from src.main import app
from src.request_logging import install_request_logging, logger
from src.routers import attempts


@pytest.fixture
def events():
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(json.loads(record.getMessage()))

    handler = Capture()
    logger.addHandler(handler)
    try:
        yield records
    finally:
        logger.removeHandler(handler)


def test_request_id_and_no_raw_url(events):
    client = TestClient(app)
    headers = {"Authorization": "Bearer PRIVATE", "X-Request-ID": "PRIVATE"}
    for url, status in [("/api/v1/version?token=PRIVATE", 200), ("/PRIVATE", 404),
                        ("/api/v1/cameras/next", 401)]:
        response = client.get(url, headers=headers)
        assert response.status_code == status
        assert events[-1]["request_id"] == response.headers["X-Request-ID"]
        assert events[-1]["duration_ms"] >= 0
    assert len(events) == len({e["request_id"] for e in events}) == 3
    assert events[0]["level"] == "INFO"
    assert events[-1]["error_code"] == "UNAUTHORIZED"
    assert "PRIVATE" not in json.dumps(events)


def test_standard_validation(events):
    response = TestClient(app).post("/api/v1/auth/register", json={"password": "hide"})
    assert response.status_code == 422
    assert events[0]["level"] == "WARNING"
    assert "hide" not in json.dumps(events)
    assert any(e["loc"] == ["body", "password"] for e in events[0]["validation_errors"])


def test_detector_validation_and_failure(events, monkeypatch):
    user = SimpleNamespace(user_id=1, _authenticated_via_api_token=True)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    client = TestClient(app)
    data = dict(attempt_id=str(uuid4()), camera_id=1, detector_id="PRIVATE",
                config_version="a"*64, status="success", error_code=None, error_message=None,
                started_at="2026-01-01T10:00:00Z", finished_at="2026-01-01T10:00:01Z",
                captured_at="2026-01-01T10:00:00Z", detected_cars_count=1,
                zones=[dict(zone_id=1, occupied=1, confidence=0.9)],
                snapshots_status="pending", timings_ms={})
    url = "/api/v1/detections"
    response = client.post(url, json=data)
    assert response.status_code == 422
    assert response.json()["detail"]["error_code"] == "VALIDATION_ERROR"
    assert "timings_ms.detection_total is required for results" not in response.text
    assert events[0]["validation_errors"][0]["reason"] == "timings_ms.detection_total is required for results"
    assert events[0]["attempt_id"] == data["attempt_id"]
    assert events[0]["camera_id"] == 1
    data["timings_ms"] = {"PRIVATE": "PRIVATE"}
    client.post(url, json=data)
    assert events[1]["validation_errors"][0]["loc"][:3] == ["body", "timings_ms", "*"]

    def fail(*args):
        raise RuntimeError("PRIVATE")

    monkeypatch.setattr(attempts, "save_attempt", fail)
    data["timings_ms"] = {"detection_total": 1}
    response = client.post(url, json=data)
    assert response.status_code == 500
    assert events[-1]["exceptions"][0]["type"] == "RuntimeError"
    assert "PRIVATE" not in response.text + json.dumps(events)


def test_unhandled_error_and_stream(events):
    api = FastAPI()
    install_request_logging(api)

    @api.get("/broken/{camera_id}")
    def broken(camera_id: int):
        try:
            raise ValueError("PRIVATE")
        except ValueError as exc:
            raise RuntimeError("PRIVATE") from exc

    @api.get("/stream")
    def stream():
        return StreamingResponse(iter([b"abc", b"def"]))

    client = TestClient(api)
    response = client.get("/broken/12")
    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == events[0]["request_id"]
    assert events[0]["route"] == "/broken/{camera_id}"
    assert events[0]["camera_id"] == 12
    assert events[0]["level"] == "ERROR"
    assert [e["type"] for e in events[0]["exceptions"]] == ["RuntimeError", "ValueError"]
    assert "PRIVATE" not in response.text + json.dumps(events)
    assert client.get("/stream").content == b"abcdef"
    assert len(events) == 2
    assert "exceptions" not in events[1]
