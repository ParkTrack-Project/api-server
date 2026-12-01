import os
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

os.environ.setdefault("DATABASE_URL", "sqlite://")

from src.database import get_db
from src.dependencies import create_access_token
from src.main import app

SOURCES = "/api/v1/sources"
FAILURE = f"{SOURCES}/cameras/1/ingestion-failure"


def user_headers(user_id):
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


def ingest(client, *, source_type="camera_cv", metadata=None, zone_id=1, headers=None):
    return client.post("/api/v1/occupancy/new", headers=headers or {"Authorization": "Bearer tech-token"}, json={
        "zone_id": zone_id,
        "source_type": source_type,
        "occupied": 2,
        "confidence": 0.9,
        "observed_at": "2026-06-12T12:00:00Z",
        "metadata": metadata,
    })


@pytest.fixture
def client(engine, monkeypatch):
    with engine.begin() as conn:
        conn.exec_driver_sql("""
            TRUNCATE users, partners, cameras, parking_zones, data_sources, detection_runs
            RESTART IDENTITY CASCADE;
            INSERT INTO users (full_name, email, hashed_password, global_role) VALUES
                ('A', 'a@example.test', 'unused', 'user'),
                ('B', 'b@example.test', 'unused', 'user'),
                ('Unaffiliated', 'user@example.test', 'unused', 'user'),
                ('Admin', 'admin@example.test', 'unused', 'admin');
            INSERT INTO partners (legal_name, slug, contact_email, contact_phone) VALUES
                ('A', 'a', 'a@example.test', '111'), ('B', 'b', 'b@example.test', '222');
            INSERT INTO partner_memberships (user_id, partner_id, user_role) VALUES
                (1, 1, 'partner_viewer'), (2, 2, 'partner_viewer');
            INSERT INTO cameras (title, source, image_width, image_height, latitude, longitude, partner_id) VALUES
                ('Camera A', 'unused', 100, 100, 0, 0, 1), ('Camera B', 'unused', 100, 100, 0, 0, 2);
            INSERT INTO parking_zones (camera_id, zone_type, capacity, geometry, image_polygon, partner_id) VALUES
                (1, 'standard', 12, '{}', '{}', 1), (2, 'standard', 12, '{}', '{}', 2);
            INSERT INTO data_sources (partner_id, source_type, entity_type, entity_id, title, status, is_active) VALUES
                (1, 'camera_stream', 'camera', 1, 'Camera A', 'active', true),
                (2, 'camera_stream', 'camera', 2, 'Camera B', 'active', true),
                (1, 'parking_sensor', 'zone', 1, 'Sensor A', 'paused', false),
                (NULL, 'partner_api', 'partner', 5, 'Unassigned API', 'active', true);
        """)

    def get_test_db():
        with Session(engine, autoflush=False) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, get_test_db)
    monkeypatch.setenv("API_TOKEN", "tech-token")
    test_client = TestClient(app)
    yield test_client
    test_client.close()


def test_list_scopes_results_and_total_before_pagination(client):
    response = client.get(SOURCES, headers=user_headers(1), params={"top": 1, "offset": 1})
    assert response.status_code == 200
    page = response.json()
    assert page["total"] == 2
    assert [row["source_id"] for row in page["items"]] == [3]
    active = client.get(SOURCES, headers=user_headers(1), params={"is_active": True}).json()
    assert active["total"] == 1 and active["items"][0]["source_id"] == 1
    foreign = client.get(SOURCES, headers=user_headers(1), params={"partner_id": 2}).json()
    assert foreign["total"] == 0 and foreign["items"] == []
    unaffiliated = client.get(SOURCES, headers=user_headers(3)).json()
    assert unaffiliated["total"] == 0
    assert client.get(SOURCES, headers=user_headers(4)).json()["total"] == 4


def test_detail_hides_foreign_and_unassigned_sources(client):
    assert client.get(f"{SOURCES}/1", headers=user_headers(1)).status_code == 200
    hidden = client.get(f"{SOURCES}/2", headers=user_headers(1))
    missing = client.get(f"{SOURCES}/100", headers=user_headers(1))
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json() == missing.json()
    assert client.get(f"{SOURCES}/4", headers=user_headers(1)).status_code == 404
    assert client.get(f"{SOURCES}/4", headers=user_headers(4)).status_code == 200
    assert client.get(SOURCES).status_code == 401
    assert client.get(f"{SOURCES}/1").status_code == 401


def test_scope_tracks_camera_transfers_and_inactive_partners(client, engine):
    with engine.begin() as conn:
        conn.execute(text("UPDATE cameras SET partner_id = 2 WHERE camera_id = 1"))
    assert client.get(f"{SOURCES}/1", headers=user_headers(1)).status_code == 404
    card = client.get(f"{SOURCES}/1", headers=user_headers(2)).json()
    assert card["partner_id"] == 2
    assigned = client.get(SOURCES, headers=user_headers(2), params={"partner_id": 2}).json()
    assert [source["source_id"] for source in assigned["items"]] == [1, 2]
    with engine.begin() as conn:
        conn.execute(text("UPDATE partners SET is_active = false WHERE partner_id = 2"))
    assert client.get(SOURCES, headers=user_headers(2)).json()["total"] == 0
    assert client.get(f"{SOURCES}/1", headers=user_headers(2)).status_code == 404


def test_uninitialized_source_and_legacy_error_redaction(client, engine):
    headers = user_headers(1)
    response = client.get(f"{SOURCES}/1", headers=headers).json()
    assert response["last_data_at"] is None and response["last_error"] is None
    unsafe_error = "Traceback\nrtsp://admin:secret@camera:554/path\nAuthorization: Bearer token-value"
    with engine.begin() as conn:
        conn.execute(text("UPDATE data_sources SET last_error = :error WHERE source_id = 1"), {"error": unsafe_error})
    detail = client.get(f"{SOURCES}/1", headers=headers)
    registry = client.get(SOURCES, headers=headers)
    assert detail.json()["last_error"] == registry.json()["items"][0]["last_error"] == "Data ingestion failed"
    for response in (detail, registry):
        assert all(fragment not in response.text for fragment in ("secret", "token-value", "Traceback", "rtsp://"))


def test_ingestion_sets_timestamp_and_clears_error_on_recovery(client):
    headers = user_headers(1)
    card_path = f"{SOURCES}/1"
    initial = client.get(card_path, headers=headers).json()

    result = ingest(client)
    assert result.status_code == 201, result.text
    healthy = client.get(card_path, headers=headers).json()
    assert healthy["last_data_at"].endswith("Z")
    assert datetime.fromisoformat(healthy["last_data_at"].replace("Z", "+00:00")) > datetime(2026, 6, 12, tzinfo=timezone.utc)
    assert healthy["last_error"] is None
    assert healthy["updated_at"] == initial["updated_at"]
    assert client.get(f"{SOURCES}/2", headers=user_headers(2)).json()["last_data_at"] is None

    failure = client.post(FAILURE, headers={"Authorization": "Bearer tech-token"}, json={"error_code": "camera_unreachable"})
    assert failure.status_code == 204, failure.text
    failed = client.get(card_path, headers=headers).json()
    assert failed["last_error"] == "Camera is unreachable"
    assert failed["last_data_at"] == healthy["last_data_at"]
    assert failed["updated_at"] == initial["updated_at"]

    assert ingest(client, source_type="manual").status_code == 201
    assert client.get(card_path, headers=headers).json() == failed
    assert ingest(client).status_code == 201
    recovered = client.get(card_path, headers=headers).json()
    assert recovered["last_error"] is None and recovered["last_data_at"] > failed["last_data_at"]
    assert recovered["updated_at"] == initial["updated_at"]
    assert client.get(SOURCES, headers=headers).json()["items"][0] == recovered


def test_failure_observation_keeps_last_success_and_exposes_fixed_description(client):
    headers = user_headers(1)
    assert ingest(client).status_code == 201
    timestamp = client.get(f"{SOURCES}/1", headers=headers).json()["last_data_at"]
    result = ingest(client, metadata={"status": "failed", "error": "Internal error with password=secret"})
    assert result.status_code == 201
    failed = client.get(f"{SOURCES}/1", headers=headers).json()
    assert failed["last_data_at"] == timestamp
    assert failed["last_error"] == "Vehicle detection failed"


def test_reporting_requires_permission_and_current_organization(client, engine):
    valid = {"error_code": "frame_capture_failed"}
    assert client.post(FAILURE, json=valid).status_code == 401
    assert client.post(FAILURE, headers=user_headers(1), json=valid).status_code == 403
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO user_permissions (user_id, permission) VALUES (2, 'occupancy.write')"))
    assert client.post(FAILURE, headers=user_headers(2), json=valid).status_code == 404
    result = client.post(f"{SOURCES}/cameras/2/ingestion-failure", headers=user_headers(2), json=valid)
    assert result.status_code == 204
    failing = client.get(f"{SOURCES}/2", headers=user_headers(2)).json()
    assert failing["last_data_at"] is None and failing["last_error"] == "Could not capture a camera frame"
    assert client.get(f"{SOURCES}/1", headers=user_headers(1)).json()["last_error"] is None
    invalid = client.post(FAILURE, headers={"Authorization": "Bearer tech-token"}, json={"error_code": "unrecognized"})
    assert invalid.status_code == 422
    assert client.get(f"{SOURCES}/1", headers=user_headers(1)).json()["last_error"] is None
