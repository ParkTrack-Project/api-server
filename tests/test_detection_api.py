import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZipFile

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.orm import Session

os.environ.setdefault("DATABASE_URL", "sqlite://")

from src.database import get_db
from src.dependencies import create_access_token
from src.main import app
from src.routers import analytics
from src.routers import detection_exports as export_routes
from src.services import detection_freshness
from src.services import detection_exports as worker, snapshot_storage
from src.services.export_storage import ArchiveStorage

from test_snapshot_storage import TEST_BUCKET, TEST_KEY, TEST_KEY_ID, build_container

BASE = "/api/v1/admin/analytics"
OBSERVED = datetime(2026, 7, 22, 12, tzinfo=timezone.utc)
MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
ARTIFACT_DATA = {
    "raw": b"\xff\xd8raw\xff\xd9", "annotated": b"\xff\xd8annotated\xff\xd9",
    "labels": b"0 0.500000 0.500000 0.100000 0.100000\r\n",
}


class MemoryS3:
    def __init__(self):
        self.objects = {}
        self.uploads = {}
        self.errors = {}
        self.reads = []
        self.completed_part_counts = []

    def get_object(self, Bucket, Key):
        self.reads.append((Bucket, Key))
        code = self.errors.get((Bucket, Key))
        if code or (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": code or "NoSuchKey"}}, "GetObject")
        value = self.objects[Bucket, Key]
        return {"Body": io.BytesIO(value), "ContentLength": len(value)}

    def create_multipart_upload(self, Bucket, Key, ContentType, ServerSideEncryption):
        assert ContentType == "application/zip"
        assert ServerSideEncryption == "AES256"
        upload_id = str(uuid4())
        self.uploads[upload_id] = (Bucket, Key, {})
        return {"UploadId": upload_id}

    def upload_part(self, Bucket, Key, UploadId, PartNumber, Body):
        bucket, key, parts = self.uploads[UploadId]
        assert (bucket, key) == (Bucket, Key)
        parts[PartNumber] = Body
        return {"ETag": str(PartNumber)}

    def complete_multipart_upload(self, Bucket, Key, UploadId, MultipartUpload):
        bucket, key, parts = self.uploads.pop(UploadId)
        assert (bucket, key) == (Bucket, Key)
        self.completed_part_counts.append(len(parts))
        self.objects[bucket, key] = b"".join(parts[p["PartNumber"]] for p in MultipartUpload["Parts"])

    def get_paginator(self, name):
        assert name == "list_multipart_uploads"
        return self

    def paginate(self, Bucket, Prefix):
        yield {"Uploads": [
            {"Key": key, "UploadId": upload_id} for upload_id, (bucket, key, _) in self.uploads.items()
            if bucket == Bucket and key.startswith(Prefix)
        ]}

    def abort_multipart_upload(self, Bucket, Key, UploadId):
        bucket, key, _ = self.uploads.pop(UploadId)
        assert (bucket, key) == (Bucket, Key)

    def delete_object(self, Bucket, Key):
        self.objects.pop((Bucket, Key), None)


class Environment:
    def __init__(self, engine, client, s3, archive):
        self.engine, self.client, self.s3, self.archive = engine, client, s3, archive
        self.headers = {user: {"Authorization": f"Bearer {create_access_token(user)}"} for user in range(1, 6)}
        self.headers["api"] = {"Authorization": "Bearer test-technical-token"}

    def req(self, method, path, user=2, **kwargs):
        return self.client.request(method, f"{BASE}{path}", headers=self.headers[user], **kwargs)

    def execute(self, statement, **parameters):
        with self.engine.begin() as conn:
            result = conn.execute(text(statement), parameters)
            return result.all() if result.returns_rows else result.rowcount

    def observe(self, zone=1, camera=1, partner=1, time=OBSERVED, metadata=None, confidence=0.8, source="camera_cv"):
        return self.execute("""
            INSERT INTO occupancy_observations
                (zone_id, camera_id, partner_id, source_type, capacity, occupied, confidence, observed_at, metadata)
            VALUES (:zone, :camera, :partner, :source, 12, 3, :confidence, :time, CAST(:metadata AS jsonb))
            RETURNING observation_id
        """, zone=zone, camera=camera, partner=partner, time=time, metadata=json.dumps(metadata),
            confidence=confidence, source=source)[0][0]

    def artifacts(self, variants=tuple(ARTIFACT_DATA), camera=1, folder=None, contents=None):
        folder = folder or f"20260722T120000.000000Z_{uuid4().hex}"
        snapshots = {}
        for variant in variants:
            key = f"camera-snapshots/camera-{camera}/2026/07/22/{folder}/{variant}.encrypted"
            snapshots[variant] = {
                "bucket": TEST_BUCKET, "object_key": key, "variant": variant, "encryption_key_id": TEST_KEY_ID,
                "url": f"https://public-s3.invalid/{key}",
            }
            plaintext = (contents or {}).get(variant, ARTIFACT_DATA[variant])
            self.s3.objects[TEST_BUCKET, key] = build_container(
                plaintext, camera_id=camera, variant=variant,
                content_type="text/plain; charset=utf-8" if variant == "labels" else "image/jpeg",
            )
        return {"snapshots": snapshots}

    def new_list(self, name="Review set", user=2):
        response = self.req("POST", "/detection-lists", user, json={"name": name})
        assert response.status_code == 201, response.text
        return response.json()["list_id"]

    def add_items(self, list_id, *ids, user=2):
        return self.req("POST", f"/detection-lists/{list_id}/items", user, json={"detection_run_ids": ids})

    def queue(self, list_id, user=2, **params):
        response = self.req("POST", f"/detection-lists/{list_id}/exports", user, json=params)
        assert response.status_code == 202, response.text
        assert response.json()["status"] == "queued"
        return response.json()["export_id"]

    def run_worker(self):
        return worker.run_worker_once(self.engine, Event())


@pytest.fixture
def env(engine, monkeypatch):
    with engine.begin() as conn:
        conn.exec_driver_sql("TRUNCATE users, partners, cameras, parking_zones, occupancy_observations, "
                             "detection_feedback, detection_runs, detection_lists, detection_exports "
                             "RESTART IDENTITY CASCADE")
        conn.exec_driver_sql("""
            INSERT INTO users (full_name, email, hashed_password, global_role) VALUES
                ('Admin', 'admin@example.test', 'unused', 'admin'),
                ('Analyst', 'analyst@example.test', 'unused', 'user'),
                ('Other', 'other@example.test', 'unused', 'user'),
                ('Viewer', 'viewer@example.test', 'unused', 'user'),
                ('Extra', 'extra@example.test', 'unused', 'user');
            INSERT INTO partners (legal_name, slug, contact_email, contact_phone) VALUES
                ('One', 'one', 'one@example.test', '111'), ('Two', 'two', 'two@example.test', '222');
            INSERT INTO partner_memberships (user_id, partner_id, user_role) VALUES
                (2, 1, 'partner_analyst'), (3, 2, 'partner_analyst'), (4, 1, 'partner_viewer');
            INSERT INTO user_permissions (user_id, permission) VALUES (5, 'analytics.feedback.view'), (5, 'analytics.view');
            INSERT INTO cameras (title, source, image_width, image_height, latitude, longitude, partner_id) VALUES
                ('Camera 1', 'unused', 100, 100, 0, 0, 1),
                ('Camera 2', 'unused', 100, 100, 0, 0, 2),
                ('Camera 3', 'unused', 100, 100, 0, 0, 1);
            INSERT INTO parking_zones (camera_id, zone_type, capacity, geometry, image_polygon, partner_id) VALUES
                (1, 'standard', 12, '{}', '{}', 1), (1, 'standard', 12, '{}', '{}', 1),
                (2, 'standard', 12, '{}', '{}', 2), (3, 'standard', 12, '{}', '{}', 1);
        """)

    def database():
        with Session(engine, autoflush=False) as db:
            yield db

    s3 = MemoryS3()
    archive = ArchiveStorage(s3, "private-archives", "detection-exports")
    reader = snapshot_storage.S3SnapshotReader(
        snapshot_storage.SnapshotStorageSettings(bucket=TEST_BUCKET, encryption_keys={TEST_KEY_ID: TEST_KEY}),
        s3_client=s3,
    )
    monkeypatch.setattr(snapshot_storage, "get_snapshot_reader", lambda: reader)
    monkeypatch.setattr(worker, "archive_storage", lambda: archive)
    monkeypatch.setattr(export_routes, "archive_storage", lambda: archive)
    monkeypatch.setenv("API_TOKEN", "test-technical-token")
    app.dependency_overrides[get_db] = database
    client = TestClient(app)
    yield Environment(engine, client, s3, archive)
    client.close()
    app.dependency_overrides.clear()


def test_map_views_use_zone_and_camera_activity_and_the_correct_freshness_reference(env, monkeypatch):
    freshness_window = timedelta(seconds=60)
    monkeypatch.setattr(detection_freshness, "_freshness_window", freshness_window)
    env.execute("UPDATE parking_zones SET is_active = FALSE WHERE parking_zone_id = 4")
    now = datetime.now(timezone.utc)
    env.observe(zone=1, time=now - timedelta(seconds=20))
    env.observe(zone=2, time=now - timedelta(seconds=61))
    env.observe(zone=2, time=now, source="manual")
    env.observe(zone=3, camera=2, partner=2, time=now, metadata={"status": "failed"})
    env.observe(zone=4, camera=3, time=now)

    def map_items(endpoint, **params):
        response = env.client.get(f"/api/v1/{endpoint}", params={"view": "map", **params})
        assert response.status_code == 200, response.text
        return {item["zone_id"]: item for item in response.json()}

    assert set(map_items("zones")) == {1}
    assert set(map_items("zones", fresh_only="false")) == {1, 2, 3}

    env.observe(zone=3, camera=2, partner=2, time=now)
    assert set(map_items("zones")) == {1, 3}
    env.execute("UPDATE cameras SET is_active = FALSE WHERE camera_id = 2")
    assert set(map_items("zones")) == {1}
    assert set(map_items("zones", fresh_only="false")) == {1, 2}

    historical_at = now - timedelta(days=1)
    boundary = historical_at - freshness_window
    env.observe(zone=1, time=boundary)
    env.observe(zone=2, time=boundary - timedelta(seconds=1))
    env.observe(zone=3, camera=1, time=historical_at)
    env.observe(zone=4, camera=3, time=historical_at)
    historical = map_items("occupancy", at=historical_at.isoformat())
    assert set(historical) == {1}
    assert datetime.fromisoformat(historical[1]["observed_at"]) == boundary
    assert {
        row["zone_id"] for row in env.client.get("/api/v1/occupancy", params={"at": historical_at.isoformat()}).json()
    } == {1, 2, 3, 4}

    env.execute("""
        INSERT INTO forecasts (zone_id, model_type, generated_at, predicted_for,
                               capacity, predicted_occupied, probability_free_space, confidence)
        SELECT parking_zone_id, 'test', :now, :predicted_for, 12, 3, 0.9, 0.8
        FROM parking_zones
    """, now=now, predicted_for=now + timedelta(hours=1))
    assert set(map_items("forecasts", at=(now + timedelta(hours=1)).isoformat())) == {1, 2}


@pytest.mark.parametrize("mode", ["find_parking", "route_to_destination"])
@pytest.mark.parametrize("use_forecast", [False, True])
def test_routing_search_excludes_zones_without_fresh_detections(env, monkeypatch, mode, use_forecast):
    monkeypatch.setattr(detection_freshness, "_freshness_window", timedelta(seconds=300))
    monkeypatch.setattr(analytics, "STALE_THRESHOLD_SECONDS", 120)
    monkeypatch.delenv("GEOAPIFY_API_KEY", raising=False)
    env.execute("UPDATE parking_zones SET centroid_latitude = 55.75, centroid_longitude = 37.61")
    env.execute("UPDATE cameras SET is_active = FALSE WHERE camera_id = 2")
    env.execute("UPDATE parking_zones SET is_active = FALSE WHERE parking_zone_id = 4")
    now = datetime.now(timezone.utc)
    env.observe(zone=1, time=now - timedelta(seconds=200))
    env.observe(zone=2, time=now - timedelta(seconds=330))
    env.observe(zone=2, time=now, source="manual")
    env.observe(zone=2, time=now, metadata={"status": "failed"})
    env.observe(zone=3, camera=2, partner=2, time=now)
    env.observe(zone=4, camera=3, time=now)

    request = {
        "mode": mode,
        "origin": {"latitude": 55.75, "longitude": 37.61},
        "use_forecast": use_forecast,
    }
    if mode == "route_to_destination":
        request["destination"] = {"latitude": 55.751, "longitude": 37.61}

    response = env.client.post("/api/v1/routing/search", json=request)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["total_candidates"] == 1
    assert [item["zone_id"] for item in result["candidates"]] == [1]

    response = env.client.post("/api/v1/routing/new", json={**request, "selected_zone_id": 2})
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error_description"] == "No suitable parking zones found"


def test_detector_health_checks_offline_before_configured_low_confidence(env, monkeypatch):
    monkeypatch.setattr(detection_freshness, "_freshness_window", timedelta(seconds=300))
    monkeypatch.setattr(analytics, "LOW_CONFIDENCE_THRESHOLD", 0.6)
    monkeypatch.setattr(analytics, "STALE_THRESHOLD_SECONDS", 120)
    now = datetime.now(timezone.utc)
    env.observe(zone=1, time=now - timedelta(seconds=330), confidence=0.5)
    env.observe(zone=2, time=now - timedelta(seconds=200))
    env.observe(zone=3, camera=2, partner=2, time=now - timedelta(seconds=30), confidence=0.5)
    env.observe(zone=4, camera=3, time=now - timedelta(seconds=400), metadata={"status": "failed"})

    response = env.req("GET", "/detector-health", user=1, params={
        "from": (now - timedelta(minutes=10)).isoformat(),
        "to": now.isoformat(),
    })
    assert response.status_code == 200, response.text
    assert {row["zone_id"]: row["status"] for row in response.json()["items"]} == {
        1: "offline",
        2: "stale",
        3: "low_confidence",
        4: "error",
    }


def test_real_ingestion_groups_zone_observations(env):
    metadata = env.artifacts()
    aliases = []
    for zone in (1, 2):
        payload = {
            "zone_id": zone, "source_type": "camera_cv", "source_ref": f"zone-{zone}", "occupied": 3,
            "confidence": 0.8, "observed_at": OBSERVED.isoformat(), "metadata": metadata,
        }
        result = env.client.post("/api/v1/occupancy/new", headers=env.headers["api"], json=payload)
        assert result.status_code == 201, result.text
        aliases.append(result.json()["observation_id"])
        assert env.client.post("/api/v1/occupancy/new", headers=env.headers["api"], json=payload).json() == result.json()
    result = env.req("GET", "/cameras/1/detections").json()["items"]
    assert [item["detection_run_id"] for item in result] == aliases[::-1]
    assert all(item["canonical_detection_run_id"] == aliases[0] for item in result)
    assert result[0]["zone_ids"] == [1, 2]
    assert "feedback_summary" not in result[0]
    assert env.req("GET", "/cameras/1/detections?group_by=frame").json()["items"][0]["detection_run_id"] == aliases[0]
    assert env.req("GET", f"/detections/{aliases[1]}").json()["detection_run_id"] == aliases[1]


def test_frames_group_different_variants_in_shared_detector_directory(env):
    folder = f"20260722T120000.000000Z_{uuid4().hex}"
    run = env.observe(metadata=env.artifacts(("raw",), folder=folder))
    alias = env.observe(zone=2, metadata=env.artifacts(("labels",), folder=folder))
    items = env.req("GET", "/detections?has_labels=true&has_raw_snapshot=true").json()["items"]
    assert [item["detection_run_id"] for item in items] == [run]
    assert items[0]["zone_ids"] == [1, 2]
    assert env.req("GET", f"/detections/{alias}/snapshot").content == ARTIFACT_DATA["raw"]


def test_equal_timestamps_never_group_without_shared_identity(env):
    ids = [env.observe(zone=zone, metadata={"writer": "detection_pipeline"}) for zone in (1, 2)]
    items = env.req("GET", "/detections").json()["items"]
    assert [item["detection_run_id"] for item in items] == ids[::-1]


def test_explicit_run_id_is_stable_and_scoped_to_camera(env):
    metadata = {"detector_run_id": "run-without-artifact"}
    first = env.observe(metadata=metadata)
    alias = env.observe(zone=2, metadata=metadata)
    other_camera = env.observe(zone=4, camera=3, metadata=metadata)
    assert env.req("GET", f"/detections/{alias}").json()["canonical_detection_run_id"] == first
    assert env.req("GET", f"/detections/{other_camera}").json()["canonical_detection_run_id"] == other_camera


def test_explicit_run_ids_distinguish_reused_artifacts(env):
    metadata = env.artifacts()
    a = env.observe(metadata={**metadata, "detector_run_id": "execution-a"})
    b = env.observe(metadata={**metadata, "detector_run_id": "execution-b"})
    assert [item["detection_run_id"] for item in env.req("GET", "/detections").json()["items"]] == [b, a]


def test_canonical_id_survives_removing_first_observation(env):
    metadata = env.artifacts()
    first = env.observe(metadata=metadata)
    alias = env.observe(zone=2, metadata=metadata)
    env.req("PUT", f"/detections/{first}/my-feedback", json={"rating": "correct"})
    env.execute("DELETE FROM occupancy_observations WHERE observation_id = :id", id=first)
    assert env.req("GET", f"/detections/{alias}").json()["canonical_detection_run_id"] == first
    assert env.req("GET", f"/detections/{first}").json()["detection_run_id"] == first
    assert env.req("GET", f"/detections/{first}/my-feedback").json()["rating"] == "correct"


@pytest.mark.parametrize("sort", ["asc", "desc"])
def test_cursor_traverses_more_than_100_observations_with_tied_timestamps(env, sort):
    ids = [env.observe() for _ in range(107)]
    expected = ids if sort == "asc" else ids[::-1]
    seen = []
    params = {"sort": sort, "limit": 20}
    while True:
        response = env.req("GET", "/cameras/1/detections", params=params)
        assert response.status_code == 200, response.text
        page = response.json()
        seen.extend(item["detection_run_id"] for item in page["items"])
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        params["cursor"] = page["next_cursor"]
        assert len(seen) <= len(expected)
    assert seen == expected


@pytest.mark.parametrize("change", [
    {"sort": "asc"}, {"status": "success"}, {"my_rating": "unreviewed"}, {"has_labels": "false"}, {"group_by": "frame"},
])
def test_cursor_is_bound_to_filter_and_sort(env, change):
    env.observe()
    env.observe()
    cursor = env.req("GET", "/cameras/1/detections?limit=1").json()["next_cursor"]
    rejected = env.req("GET", "/cameras/1/detections", params={"cursor": cursor, **change})
    assert rejected.status_code == 422


def test_malformed_cursor_and_foreign_cursor_are_rejected(env):
    env.observe()
    env.observe()
    cursor = env.req("GET", "/detections?limit=1").json()["next_cursor"]
    assert env.req("GET", "/detections", user=1, params={"cursor": cursor}).status_code == 422
    assert env.req("GET", "/detections", params={"cursor": cursor[:5] + "!"}).status_code == 422
    assert env.req("GET", "/cameras/1/detections", params={"cursor": cursor}).status_code == 422


def test_status_filter_runs_before_limit_and_uses_legacy_metadata(env):
    failed = env.observe(time=OBSERVED - timedelta(minutes=1), metadata={"error": False})
    for _ in range(10):
        env.observe()
    response = env.req("GET", "/cameras/1/detections?status=failed&limit=1")
    assert response.status_code == 200
    assert [item["detection_run_id"] for item in response.json()["items"]] == [failed]
    assert env.req("GET", "/cameras/1/detections?status=bad").status_code == 422


def test_registry_combines_every_detection_filter(env):
    run = env.observe(metadata={**env.artifacts(), "model_version": "version-A", "status": "partial"})
    env.observe(zone=2, metadata=env.artifacts())
    env.req("PUT", f"/detections/{run}/my-feedback", user=1, json={"rating": "partially_correct"})
    response = env.req("GET", "/detections", user=1, params={
        "camera_id": 1, "partner_id": 1, "zone_id": 1, "from": OBSERVED.isoformat(), "to": OBSERVED.isoformat(),
        "model_version": "version-A", "status": "partial", "rating": "partially_correct",
        "my_rating": "partially_correct", "confidence_min": 0.8, "confidence_max": 0.8,
        "has_labels": True, "has_raw_snapshot": True,
    })
    assert response.status_code == 200, response.text
    item, = response.json()["items"]
    assert item["detection_run_id"] == run
    assert item["observed_at"].endswith("Z")
    assert item["feedback_summary"] == {"correct": 0, "partially_correct": 1, "incorrect": 0, "total": 1}


def test_period_filters_are_inclusive_and_validate_order(env):
    before = env.observe(time=OBSERVED - timedelta(seconds=1))
    at = env.observe()
    after = env.observe(time=OBSERVED + timedelta(seconds=1))
    path = "/cameras/1/detections"
    result = env.req("GET", path, params={"from": OBSERVED.isoformat(), "to": OBSERVED.isoformat()}).json()
    assert [item["detection_run_id"] for item in result["items"]] == [at]
    result = env.req("GET", path, params={"from": OBSERVED.isoformat()}).json()
    assert [item["detection_run_id"] for item in result["items"]] == [after, at]
    result = env.req("GET", path, params={"to": OBSERVED.isoformat()}).json()
    assert [item["detection_run_id"] for item in result["items"]] == [at, before]
    assert env.req("GET", path, params={"from": "2026-07-23", "to": "2026-07-22"}).status_code == 400


def test_camera_and_partner_visibility_abides_by_current_owner(env):
    visible = env.observe()
    hidden = env.observe(zone=3, camera=2, partner=1)
    assert [item["detection_run_id"] for item in env.req("GET", "/detections?partner_id=1").json()["items"]] == [visible]
    assert env.req("GET", "/detections?partner_id=2").status_code == 403
    assert env.req("GET", f"/detections/{hidden}").status_code == 403
    assert env.req("GET", "/cameras/2/detections").status_code == 403
    assert env.req("GET", "/cameras/999/detections").status_code == 404
    assert env.req("GET", f"/detections/{hidden}", user=1).status_code == 200


def test_detection_serialization_uses_bounded_number_of_sql_queries(env):
    for _ in range(25):
        env.observe()
    counts = []

    def count(*args):
        counts.append(1)

    event.listen(env.engine, "before_cursor_execute", count)
    try:
        assert env.req("GET", "/detections?limit=20").status_code == 200
        many = len(counts)
        counts.clear()
        assert env.req("GET", "/detections?limit=1").status_code == 200
        assert len(counts) == many
    finally:
        event.remove(env.engine, "before_cursor_execute", count)


def test_own_feedback_lifecycle_and_legacy_posts(env):
    metadata = env.artifacts()
    run = env.observe(metadata=metadata)
    alias = env.observe(zone=2, metadata=metadata)
    path = f"/detections/{alias}/my-feedback"
    assert env.req("GET", path).status_code == 404
    first = env.req("PUT", path, json={"rating": "correct"})
    assert first.status_code == 201
    assert first.json()["detection_run_id"] == run
    repeat = env.req("PUT", path, json={"rating": "correct", "comment": None})
    assert repeat.status_code == 200
    assert repeat.json() == first.json()
    legacy = env.req("POST", f"/detections/{alias}/feedback", json={"rating": "incorrect"})
    assert legacy.status_code == 201
    assert legacy.json()["detection_run_id"] == alias
    assert env.req("GET", path).json()["rating"] == "incorrect"
    updated = env.req("PUT", path, json={"rating": "partially_correct", "expected_free_count": 0, "comment": "new"})
    assert updated.status_code == 200
    assert env.req("GET", f"/detections/{run}").json()["my_rating"] == "partially_correct"
    assert env.req("GET", f"/detections/{alias}/feedback/{legacy.json()['feedback_id']}", user=1).status_code == 200
    assert len(env.req("GET", f"/detections/{run}/feedback", user=1).json()["items"]) == 3


@pytest.mark.parametrize("body", [
    {}, {"rating": "unreviewed"}, {"rating": "correct", "error_type": "bad"},
    {"rating": "correct", "expected_free_count": -1}, {"rating": "correct", "expected_occupied_count": 1.5},
    {"rating": "correct", "expected_free_count": True}, {"rating": "correct", "comment": "a" * 4001},
])
def test_feedback_validates_payload(env, body):
    run = env.observe()
    assert env.req("PUT", f"/detections/{run}/my-feedback", json=body).status_code == 422


def test_simultaneous_identical_feedback_stores_one_version(env):
    run = env.observe()
    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(lambda _: env.req("PUT", f"/detections/{run}/my-feedback",
                                                 json={"rating": "incorrect"}).status_code, range(8)))
    assert sorted(statuses) == [200] * 7 + [201]
    assert env.execute("SELECT count(*) FROM detection_feedback") == [(1,)]


def test_feedback_registry_latest_history_and_restrictions(env):
    meta = {**env.artifacts(), "model_version": "v1"}
    run = env.observe(metadata=meta)
    alias = env.observe(zone=2, metadata=meta)
    other = env.observe()
    assert env.req("GET", "/feedback", user=5).status_code == 403
    assert env.req("GET", "/feedback", user="api").status_code == 403
    assert env.req("GET", "/detections?rating=correct", user=2).status_code == 403
    env.req("PUT", f"/detections/{alias}/my-feedback", json={"rating": "incorrect", "error_type": "other"})
    env.req("PUT", f"/detections/{run}/my-feedback", json={"rating": "correct"})
    env.req("PUT", f"/detections/{run}/my-feedback", user=1, json={"rating": "incorrect", "error_type": "other"})
    assert env.req("GET", f"/detections/{run}/my-feedback", user=4).status_code == 404
    assert env.req("GET", f"/detections/{run}/my-feedback", user="api").status_code == 403
    assert env.req("PUT", f"/detections/{run}/my-feedback", user=4, json={"rating": "correct"}).status_code == 403
    assert env.req("PUT", f"/detections/{run}/my-feedback", user="api", json={"rating": "correct"}).status_code == 403
    assert env.req("POST", f"/detections/{run}/feedback", user="api", json={"rating": "correct"}).status_code == 403
    for path, expected in (
        ("/feedback", ["incorrect", "correct"]),
        ("/feedback?rating=incorrect", ["incorrect"]),
        ("/feedback?rating=incorrect&include_history=true", ["incorrect", "incorrect"]),
        (f"/feedback?camera_id=1&zone_id=2&partner_id=1&model_version=v1&user_id=2&detection_run_id={alias}", ["correct"]),
        ("/feedback?error_type=other", ["incorrect"]),
    ):
        result = env.req("GET", path, user=1)
        assert result.status_code == 200, result.text
        items = result.json()["items"]
        assert [item["rating"] for item in items] == expected
        assert all(item["detection"]["detection_run_id"] == run for item in items)
    assert len(env.req("GET", "/detections?rating=incorrect", user=1).json()["items"]) == 1
    assert env.req("GET", "/detections?my_rating=unreviewed").json()["items"][0]["detection_run_id"] == other
    result = env.req("GET", "/detections?my_rating=correct").json()["items"][0]
    assert result["my_rating"] == "correct" and "feedback_summary" not in result


def test_feedback_registry_pages_stably_and_filters_created_at(env):
    run = env.observe()
    for rating in ("incorrect", "correct", "partially_correct"):
        env.req("PUT", f"/detections/{run}/my-feedback", json={"rating": rating})
    env.execute("UPDATE detection_feedback SET created_at = :time", time=OBSERVED)
    params = {"sort": "asc", "limit": 2, "include_history": True, "from": OBSERVED.isoformat(), "to": OBSERVED.isoformat()}
    first = env.req("GET", "/feedback", user=1, params=params).json()
    second = env.req("GET", "/feedback", user=1, params={**params, "cursor": first["next_cursor"]}).json()
    ids = [item["feedback_id"] for item in first["items"] + second["items"]]
    assert ids == [1, 2, 3]
    assert second["has_more"] is False


@pytest.mark.parametrize("variant, suffix, mime, disposition", [
    ("raw", "/snapshot?variant=raw", "image/jpeg", 'inline; filename="raw.jpg"'),
    ("annotated", "/snapshot?variant=annotated", "image/jpeg", 'inline; filename="annotated.jpg"'),
    ("labels", "/labels", "text/plain; charset=utf-8", 'attachment; filename="labels.txt"'),
])
def test_original_artifact_download_contract(env, variant, suffix, mime, disposition):
    metadata = env.artifacts()
    run = env.observe(metadata=metadata)
    env.observe(metadata=env.artifacts(), time=OBSERVED + timedelta(seconds=10))
    result = env.req("GET", f"/detections/{run}{suffix}")
    assert result.status_code == 200
    assert result.content == ARTIFACT_DATA[variant]
    assert result.headers["Content-Type"] == mime
    assert result.headers["Content-Disposition"] == disposition
    assert result.headers["Cache-Control"] == "private, no-store"
    assert result.headers["X-Detection-Run-Id"] == str(run)
    assert result.headers["X-Snapshot-Variant"] == variant
    assert result.headers["X-Snapshot-Captured-At"].endswith("Z")
    assert env.s3.reads == [(TEST_BUCKET, metadata["snapshots"][variant]["object_key"])]


def test_protected_links_empty_labels_and_no_raw_fallback(env):
    run = env.observe(metadata=env.artifacts(("labels", "annotated"), contents={"labels": b""}))
    item = env.req("GET", f"/detections/{run}").json()
    labels_url = urlsplit(item["yolo_labels_url"])
    annotated_url = urlsplit(item["annotated_snapshot_url"])
    assert labels_url.path == f"{BASE}/detections/{run}/labels"
    assert annotated_url.path == f"{BASE}/detections/{run}/snapshot"
    assert annotated_url.query == "variant=annotated"
    assert item["has_labels"] and item["has_annotated_snapshot"]
    assert item["raw_snapshot_url"] is None and not item["has_raw_snapshot"]
    assert env.req("GET", f"/detections/{run}/snapshot").status_code == 404
    labels = env.req("GET", f"/detections/{run}/labels")
    assert labels.status_code == 200 and labels.content == b""
    assert env.client.get(item["yolo_labels_url"]).status_code == 401
    assert env.req("GET", f"/detections/{run}/labels", user=3).status_code == 403


@pytest.mark.parametrize("mode, code", [("missing", 404), ("corrupt", 502), ("access", 502), ("transient", 503)])
def test_download_maps_storage_errors(env, mode, code):
    metadata = env.artifacts()
    run = env.observe(metadata=metadata)
    key = TEST_BUCKET, metadata["snapshots"]["labels"]["object_key"]
    if mode == "missing":
        del env.s3.objects[key]
    elif mode == "corrupt":
        data = env.s3.objects[key]
        env.s3.objects[key] = data[:-1] + bytes([data[-1] ^ 1])
    else:
        env.s3.errors[key] = "AccessDenied" if mode == "access" else "SlowDown"
    assert env.req("GET", f"/detections/{run}/labels").status_code == code


def test_list_crud_persists_across_requests_and_hides_other_owners(env):
    response = env.req("POST", "/detection-lists", json={"name": "  Night errors  ", "description": "Original"})
    assert response.status_code == 201
    record = response.json()
    assert record["name"] == "Night errors" and record["items_count"] == 0 and record["owner_user_id"] == 2
    assert record["created_at"].endswith("Z")
    path = f"/detection-lists/{record['list_id']}"
    assert env.req("GET", path).json() == record
    for user in (1, 3, 4):
        assert env.req("GET", path, user=user).status_code == 404
        assert env.req("DELETE", path, user=user).status_code == 404
    assert env.req("POST", "/detection-lists", user="api", json={"name": "No"}).status_code == 403
    assert env.req("GET", "/detection-lists", user="api").status_code == 403
    renamed = env.req("PATCH", path, json={"name": "Renamed"}).json()
    assert renamed["description"] == "Original" and renamed["name"] == "Renamed"
    assert renamed["updated_at"] > record["updated_at"]
    assert env.req("PATCH", path, json={"description": None}).json()["description"] is None
    assert env.req("DELETE", path).status_code == 204
    assert env.req("GET", path).status_code == 404


@pytest.mark.parametrize("body", [
    {}, {"name": ""}, {"name": "  "}, {"name": "a" * 101}, {"name": None}, {"name": "valid", "description": "a" * 2001},
])
def test_list_create_constraints(env, body):
    assert env.req("POST", "/detection-lists", json=body).status_code == 422


def test_list_patch_rejects_null_name_and_empty_patch_is_valid(env):
    list_id = env.new_list()
    path = f"/detection-lists/{list_id}"
    current = env.req("GET", path).json()
    assert env.req("PATCH", path, json={"name": None}).status_code == 422
    assert env.req("PATCH", path, json={}).json() == current


def test_list_search_membership_filters_and_pagination(env):
    older = env.new_list("night first")
    newer = env.new_list("Night second")
    env.new_list("day")
    percent = env.new_list("Night 100%")
    run = env.observe()
    assert env.add_items(newer, run).status_code == 200
    assert env.add_items(older, run).status_code == 200
    params = {"limit": 1, "search": "NIGHT", "detection_run_id": run}
    first = env.req("GET", "/detection-lists", params=params).json()
    assert [x["list_id"] for x in first["items"]] == [older]
    second = env.req("GET", "/detection-lists", params={**params, "cursor": first["next_cursor"]}).json()
    assert [x["list_id"] for x in second["items"]] == [newer]
    assert second["has_more"] is False
    assert [x["list_id"] for x in env.req("GET", "/detection-lists?search=%25").json()["items"]] == [percent]


def test_bulk_add_normalizes_aliases_and_is_idempotent(env):
    first = env.new_list()
    second = env.new_list("Other list")
    metadata = env.artifacts()
    run = env.observe(metadata=metadata)
    alias = env.observe(zone=2, metadata=metadata)
    standalone = env.observe()
    assert env.add_items(first, run, alias, run, standalone).json() == {
        "added_count": 2, "already_exists_count": 0, "items_count": 2,
    }
    assert env.add_items(first, alias, alias).json() == {
        "added_count": 0, "already_exists_count": 1, "items_count": 2,
    }
    assert env.add_items(second, alias).json()["added_count"] == 1
    path = f"/detection-lists/{first}/items/{alias}"
    assert env.req("DELETE", path).status_code == 204
    assert env.req("DELETE", path).status_code == 204
    assert env.req("GET", f"/detection-lists/{first}").json()["items_count"] == 1
    assert env.req("GET", f"/detection-lists/{second}").json()["items_count"] == 1
    assert env.req("GET", f"/detections/{run}").status_code == 200


def test_bulk_add_rolls_back_whole_request_and_enforces_quota(env, monkeypatch):
    monkeypatch.setenv("DETECTION_ITEMS_PER_LIST", "1")
    monkeypatch.setenv("DETECTION_LISTS_PER_USER", "1")
    list_id = env.new_list()
    assert env.req("POST", "/detection-lists", json={"name": "Another"}).status_code == 429
    assert env.new_list(user=3) != list_id
    first = env.observe()
    second = env.observe()
    invisible = env.observe(zone=3, camera=2, partner=2)
    assert env.add_items(list_id, first, invisible).status_code == 403
    assert env.add_items(list_id, first, 1000).status_code == 404
    assert env.add_items(list_id, first, second).status_code == 429
    assert env.req("GET", f"/detection-lists/{list_id}").json()["items_count"] == 0
    assert env.add_items(list_id, first).status_code == 200
    assert env.add_items(list_id, first).status_code == 200


@pytest.mark.parametrize("ids", [[], [0], [True], [1.5], [1] * 1001])
def test_bulk_add_validates_ids(env, ids):
    list_id = env.new_list()
    assert env.add_items(list_id, *ids).status_code == 422


def test_list_items_support_both_sort_keys_camera_filter_and_cursor(env):
    list_id = env.new_list()
    newest = env.observe(time=OBSERVED + timedelta(seconds=1))
    oldest = env.observe()
    other_camera = env.observe(zone=4, camera=3)
    env.add_items(list_id, oldest)
    env.add_items(list_id, newest)
    env.add_items(list_id, other_camera)
    path = f"/detection-lists/{list_id}/items"
    assert [x["detection_run_id"] for x in env.req("GET", path).json()["items"]] == [other_camera, newest, oldest]
    params = {"sort_by": "observed_at", "sort": "asc", "limit": 1, "camera_id": 1}
    first = env.req("GET", path, params=params).json()
    second = env.req("GET", path, params={**params, "cursor": first["next_cursor"]}).json()
    assert first["items"][0]["detection"]["detection_run_id"] == oldest
    assert second["items"][0]["detection_run_id"] == newest
    assert first["items"][0]["added_at"].endswith("Z")
    assert "feedback_summary" not in first["items"][0]["detection"]
    assert env.req("GET", path, params={**params, "camera_id": 3, "cursor": first["next_cursor"]}).status_code == 422


def test_concurrent_adds_and_list_quota_are_serialized(env, monkeypatch):
    monkeypatch.setenv("DETECTION_LISTS_PER_USER", "1")
    with ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(lambda _: env.req("POST", "/detection-lists", json={"name": "List"}).status_code,
                                 range(4)))
    assert sorted(statuses) == [201, 429, 429, 429]
    list_id = env.req("GET", "/detection-lists").json()["items"][0]["list_id"]
    run = env.observe()
    with ThreadPoolExecutor(max_workers=4) as pool:
        additions = list(pool.map(lambda _: env.add_items(list_id, run).json()["added_count"], range(4)))
    assert sorted(additions) == [0, 0, 0, 1]


def test_list_items_exclude_revoked_camera_and_can_be_removed(env):
    list_id = env.new_list()
    revoked = env.observe(metadata=env.artifacts())
    retained = env.observe(zone=4, camera=3)
    env.add_items(list_id, revoked, retained)
    env.execute("UPDATE cameras SET partner_id = 2 WHERE camera_id = 1")
    path = f"/detection-lists/{list_id}"
    assert env.req("GET", path).json()["items_count"] == 1
    assert [item["detection_run_id"] for item in env.req("GET", f"{path}/items").json()["items"]] == [retained]
    assert env.req("GET", f"/detections/{revoked}/labels").status_code == 403
    assert env.req("POST", f"{path}/exports").status_code == 403
    assert env.req("DELETE", f"{path}/items/unavailable").json() == {"removed_count": 1}
    assert env.req("DELETE", f"{path}/items/unavailable").json() == {"removed_count": 0}
    assert env.req("GET", path).json()["items_count"] == 1


def test_owner_can_delete_individual_unavailable_item(env):
    list_id = env.new_list()
    revoked = env.observe()
    env.add_items(list_id, revoked)
    env.execute("UPDATE cameras SET partner_id = 2 WHERE camera_id = 1")
    assert env.req("DELETE", f"/detection-lists/{list_id}/items/{revoked}").status_code == 204
    assert env.execute("SELECT count(*) FROM detection_list_items") == [(0,)]


@pytest.mark.parametrize("params", [
    {"include_raw": False, "include_labels": False, "include_annotated": False},
    {"skip_missing": True, "include_manifest": False},
])
def test_export_rejects_invalid_parameters(env, params):
    list_id = env.new_list()
    env.add_items(list_id, env.observe())
    assert env.req("POST", f"/detection-lists/{list_id}/exports", json=params).status_code == 400


def test_export_validates_empty_lists_ownership_and_queue_quota(env):
    list_id = env.new_list()
    path = f"/detection-lists/{list_id}/exports"
    assert env.req("POST", path).status_code == 400
    for user in (1, 3):
        assert env.req("POST", path, user=user).status_code == 404
        assert env.req("GET", path, user=user).status_code == 404
    env.add_items(list_id, env.observe())
    first, second = env.queue(list_id), env.queue(list_id)
    assert env.req("POST", path).status_code == 429
    result = env.req("GET", f"{path}?limit=1").json()
    assert [item["export_id"] for item in result["items"]] == [second]
    result = env.req("GET", path, params={"cursor": result["next_cursor"]}).json()
    assert [item["export_id"] for item in result["items"]] == [first]
    assert result["has_more"] is False
    assert env.req("GET", f"/detection-exports/{first}", user=1).status_code == 404
    assert env.req("GET", f"/detection-exports/{first}/download").status_code == 409


def test_zip_freezes_list_contents_and_embeds_original_files_and_manifest(env):
    metadata = {**env.artifacts(), "model_version": "version-9"}
    first = env.observe(metadata=metadata)
    alias = env.observe(zone=2, metadata=metadata)
    second = env.observe(metadata=env.artifacts(contents={"labels": b""}))
    list_id = env.new_list(" Original name ")
    env.add_items(list_id, first, alias, second)
    export_id = env.queue(list_id, include_annotated=True)
    assert env.req("PATCH", f"/detection-lists/{list_id}", json={"name": "Renamed"}).status_code == 200
    assert env.req("DELETE", f"/detection-lists/{list_id}/items/{second}").status_code == 204
    env.add_items(list_id, env.observe(metadata=env.artifacts()))
    assert env.run_worker() is True
    status = env.req("GET", f"/detection-exports/{export_id}").json()
    assert status["status"] == "completed", status
    assert status["total_detections"] == status["processed_detections"] == 2
    assert status["skipped_detections"] == 0
    assert status["finished_at"].endswith("Z") and status["expires_at"].endswith("Z")
    assert status["download_url"] == f"{BASE}/detection-exports/{export_id}/download"
    result = env.req("GET", f"/detection-exports/{export_id}/download")
    assert result.status_code == 200
    assert result.headers["Content-Type"] == "application/zip"
    assert result.headers["Cache-Control"] == "private, no-store"
    assert result.headers["Content-Disposition"] == f'attachment; filename="detections-list-{list_id}.zip"'
    assert status["size_bytes"] == len(result.content)
    with ZipFile(io.BytesIO(result.content)) as archive:
        assert set(archive.namelist()) == {
            "manifest.json", *(f"images/{run}.jpg" for run in (first, second)),
            *(f"labels/{run}.txt" for run in (first, second)), *(f"annotated/{run}.jpg" for run in (first, second)),
        }
        assert archive.read(f"images/{first}.jpg") == ARTIFACT_DATA["raw"]
        assert archive.read(f"annotated/{first}.jpg") == ARTIFACT_DATA["annotated"]
        assert archive.read(f"labels/{first}.txt") == ARTIFACT_DATA["labels"]
        assert archive.read(f"labels/{second}.txt") == b""
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["list_name"] == "Original name"
    assert manifest["export_id"] == export_id and manifest["list_id"] == list_id
    assert manifest["skipped_detections"] == []
    assert manifest["detections"][0] == {
        "detection_run_id": first, "camera_id": 1, "zone_ids": [1, 2], "observed_at": OBSERVED.isoformat(),
        "model_version": "version-9", "image": f"images/{first}.jpg", "labels": f"labels/{first}.txt",
        "annotated": f"annotated/{first}.jpg",
    }


def test_export_uses_multipart_and_supports_optional_manifest(env):
    raw = b"0" * (9 * 1024**2)
    run = env.observe(metadata=env.artifacts(("raw",), contents={"raw": raw}))
    list_id = env.new_list()
    env.add_items(list_id, run)
    export_id = env.queue(list_id, include_labels=False, include_manifest=False)
    assert env.run_worker()
    result = env.req("GET", f"/detection-exports/{export_id}/download")
    assert result.status_code == 200
    assert env.s3.completed_part_counts == [2]
    with ZipFile(io.BytesIO(result.content)) as archive:
        assert archive.namelist() == [f"images/{run}.jpg"]
        assert archive.read(f"images/{run}.jpg") == raw


@pytest.mark.parametrize("variant", ["raw", "labels", "annotated"])
def test_export_missing_artifact_fails_and_removes_incomplete_upload(env, variant):
    variants = tuple(name for name in ARTIFACT_DATA if name != variant)
    run = env.observe(metadata=env.artifacts(variants))
    list_id = env.new_list()
    env.add_items(list_id, run)
    export_id = env.queue(list_id, include_annotated=True)
    assert env.run_worker()
    status = env.req("GET", f"/detection-exports/{export_id}").json()
    assert status["status"] == "failed"
    assert status["error_code"] == f"{variant}_not_found"
    assert status["failed_detection_run_id"] == run and status["processed_detections"] == 0
    assert env.req("GET", f"/detection-exports/{export_id}/download").status_code == 409
    assert env.run_worker() is False
    assert env.s3.uploads == {}


def test_skip_missing_omits_entire_detection_and_records_reason(env):
    incomplete = env.observe(metadata=env.artifacts(("raw", "annotated")))
    complete = env.observe(metadata=env.artifacts())
    transient_meta = env.artifacts()
    transient = env.observe(metadata=transient_meta)
    env.s3.errors[TEST_BUCKET, transient_meta["snapshots"]["labels"]["object_key"]] = "SlowDown"
    list_id = env.new_list()
    env.add_items(list_id, incomplete, complete, transient)
    export_id = env.queue(list_id, skip_missing=True)
    assert env.run_worker()
    status = env.req("GET", f"/detection-exports/{export_id}").json()
    assert status["processed_detections"] == 3 and status["skipped_detections"] == 2
    result = env.req("GET", f"/detection-exports/{export_id}/download")
    with ZipFile(io.BytesIO(result.content)) as archive:
        assert set(archive.namelist()) == {"manifest.json", f"images/{complete}.jpg", f"labels/{complete}.txt"}
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["detections"][0]["annotated"] is None
    assert manifest["skipped_detections"] == [
        {"detection_run_id": incomplete, "reason": "labels_not_found"},
        {"detection_run_id": transient, "reason": "artifact_unavailable"},
    ]


def test_export_fails_if_every_detection_is_skipped(env):
    list_id = env.new_list()
    env.add_items(list_id, env.observe())
    export_id = env.queue(list_id, skip_missing=True)
    assert env.run_worker()
    result = env.req("GET", f"/detection-exports/{export_id}").json()
    assert result["status"] == "failed" and result["error_code"] == "no_exported_detections"
    assert result["processed_detections"] == result["skipped_detections"] == 1


@pytest.mark.parametrize("error", ["artifact_invalid", "artifact_access_denied"])
def test_export_never_skips_integrity_or_access_errors(env, error):
    metadata = env.artifacts(("labels",))
    key = TEST_BUCKET, metadata["snapshots"]["labels"]["object_key"]
    if error == "artifact_invalid":
        env.s3.objects[key] = b"corrupted"
    else:
        env.s3.errors[key] = "AccessDenied"
    list_id = env.new_list()
    run = env.observe(metadata=metadata)
    env.add_items(list_id, run)
    export_id = env.queue(list_id, skip_missing=True)
    assert env.run_worker()
    result = env.req("GET", f"/detection-exports/{export_id}").json()
    assert result["status"] == "failed" and result["error_code"] == error
    assert result["skipped_detections"] == 0 and result["failed_detection_run_id"] == run


def test_export_enforces_configured_uncompressed_byte_limit(env, monkeypatch):
    monkeypatch.setenv("DETECTION_EXPORT_MAX_BYTES", "5")
    list_id = env.new_list()
    run = env.observe(metadata=env.artifacts())
    env.add_items(list_id, run)
    export_id = env.queue(list_id)
    assert env.run_worker()
    result = env.req("GET", f"/detection-exports/{export_id}").json()
    assert result["status"] == "failed" and result["error_code"] == "size_limit_exceeded"
    assert result["failed_detection_run_id"] == run


def test_export_enforces_revocation_before_processing_and_before_download(env):
    list_id = env.new_list()
    run = env.observe(metadata=env.artifacts())
    env.add_items(list_id, run)
    ready = env.queue(list_id)
    pending = env.queue(list_id)
    assert env.run_worker()
    assert env.req("GET", f"/detection-exports/{ready}/download").status_code == 200
    env.execute("UPDATE cameras SET partner_id = 2 WHERE camera_id = 1")
    assert env.req("GET", f"/detection-exports/{ready}/download").status_code == 403
    previous_reads = len(env.s3.reads)
    assert env.run_worker()
    assert len(env.s3.reads) == previous_reads
    status = env.req("GET", f"/detection-exports/{pending}").json()
    assert status["status"] == "failed" and status["error_code"] == "access_revoked"


def test_expired_archive_is_inaccessible_before_cleanup_and_then_deleted(env):
    list_id = env.new_list()
    env.add_items(list_id, env.observe(metadata=env.artifacts()))
    export_id = env.queue(list_id)
    assert env.run_worker()
    key = env.execute("SELECT storage_key FROM detection_exports WHERE export_id = :id", id=export_id)[0][0]
    assert ("private-archives", key) in env.s3.objects
    env.execute("UPDATE detection_exports SET expires_at = now() - interval '1 second' WHERE export_id = :id", id=export_id)
    assert env.req("GET", f"/detection-exports/{export_id}").json()["status"] == "expired"
    assert env.req("GET", f"/detection-exports/{export_id}/download").status_code == 410
    assert env.run_worker() is False
    assert ("private-archives", key) not in env.s3.objects
    assert env.execute("SELECT status, storage_key FROM detection_exports") == [("expired", None)]


def test_list_deletion_cancels_pending_and_hides_and_cleans_completed_exports(env):
    list_id = env.new_list()
    env.add_items(list_id, env.observe(metadata=env.artifacts()))
    complete, pending = env.queue(list_id), env.queue(list_id)
    assert env.run_worker()
    assert env.req("DELETE", f"/detection-lists/{list_id}").status_code == 204
    assert env.execute("SELECT status FROM detection_exports ORDER BY export_id") == [("expired",), ("failed",)]
    for export_id in (complete, pending):
        assert env.req("GET", f"/detection-exports/{export_id}").status_code == 404
        assert env.req("GET", f"/detection-exports/{export_id}/download").status_code == 404
    assert env.run_worker() is False
    assert not any(bucket == "private-archives" for bucket, key in env.s3.objects)


def test_worker_recovers_interrupted_upload_and_continues_queue(env):
    list_id = env.new_list()
    env.add_items(list_id, env.observe(metadata=env.artifacts()))
    interrupted, pending = env.queue(list_id), env.queue(list_id)
    key = env.archive.new_key()
    env.archive.begin(key)
    env.execute("UPDATE detection_exports SET status = 'processing', storage_key = :key WHERE export_id = :id",
                id=interrupted, key=key)
    assert env.run_worker()
    assert env.s3.uploads == {}
    assert env.req("GET", f"/detection-exports/{interrupted}").json()["error_code"] == "worker_interrupted"
    assert env.req("GET", f"/detection-exports/{pending}").json()["status"] == "completed"


def test_migrations_backfill_historical_runs_and_preserve_existing_feedback(env):
    latest = ("000019_detection_runs", "000020_detection_lists_exports", "000021_feedback_inbox", "000022_detection_attempts")
    with env.engine.begin() as conn:
        for name in reversed(latest):
            conn.exec_driver_sql((MIGRATIONS / f"{name}.down.sql").read_text(),
                                 execution_options={"no_parameters": True})
    metadata = env.artifacts()
    first = env.observe(metadata=metadata)
    alias = env.observe(zone=2, metadata=metadata)
    standalone = env.observe()
    env.execute("INSERT INTO detection_feedback (detection_run_id, created_by_user_id, rating) VALUES (:id, 2, 'incorrect')",
                id=alias)
    with env.engine.begin() as conn:
        for name in latest:
            conn.exec_driver_sql((MIGRATIONS / f"{name}.up.sql").read_text(),
                                 execution_options={"no_parameters": True})
    rows = env.execute("SELECT observation_id, canonical_detection_run_id FROM occupancy_observations ORDER BY observation_id")
    assert rows == [(first, first), (alias, first), (standalone, standalone)]
    assert env.req("GET", f"/detections/{first}/my-feedback").json()["rating"] == "incorrect"
    assert env.req("GET", f"/detections/{alias}/feedback", user=1).json()["items"][0]["detection_run_id"] == alias


def test_public_occupancy_feed_does_not_expose_snapshot_storage_references(env):
    metadata = env.artifacts()
    metadata["writer"] = "detection_pipeline"
    metadata["snapshots"]["raw"]["captured_at"] = "2026-07-22T15:00:00+03:00"
    run = env.observe(metadata=metadata)
    response = env.client.get("/api/v1/occupancy?camera_id=1")
    assert response.status_code == 200
    observation = response.json()[0]
    assert observation["observation_id"] == run
    assert observation["metadata"]["writer"] == "detection_pipeline"
    assert observation["metadata"]["snapshots"]["raw"] == {"variant": "raw", "captured_at": "2026-07-22T12:00:00Z"}
    assert "object_key" not in response.text and "public-s3.invalid" not in response.text


def test_enriching_observation_with_artifacts_preserves_run_and_list(env):
    run = env.observe()
    list_id = env.new_list()
    env.add_items(list_id, run)
    metadata = env.artifacts()
    env.execute("UPDATE occupancy_observations SET metadata = CAST(:metadata AS jsonb) WHERE observation_id = :id",
                metadata=json.dumps(metadata), id=run)
    alias = env.observe(zone=2, metadata=metadata)
    assert env.req("GET", f"/detections/{alias}").json()["canonical_detection_run_id"] == run
    result = env.req("GET", f"/detection-lists/{list_id}/items").json()["items"][0]["detection"]
    assert result["has_labels"] and result["canonical_detection_run_id"] == run


def test_export_runs_concurrently_with_api_and_only_one_worker_claims_it(env, monkeypatch):
    run = env.observe(metadata=env.artifacts())
    list_id = env.new_list()
    env.add_items(list_id, run)
    export_id = env.queue(list_id)
    started, release = Event(), Event()
    get_object = env.s3.get_object

    def delayed_read(**kwargs):
        started.set()
        assert release.wait(10)
        return get_object(**kwargs)

    monkeypatch.setattr(env.s3, "get_object", delayed_read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(env.run_worker)
        try:
            assert started.wait(10)
            response = env.req("GET", f"/detection-exports/{export_id}")
            assert response.json()["status"] == "processing"
            assert env.req("GET", "/detections").status_code == 200
            assert env.run_worker() is False
            assert env.req("GET", f"/detection-exports/{export_id}/download").status_code == 409
        finally:
            release.set()
        assert running.result(timeout=10)
    assert env.req("GET", f"/detection-exports/{export_id}").json()["status"] == "completed"


def test_deleting_list_during_archive_production_never_publishes_it(env, monkeypatch):
    list_id = env.new_list()
    env.add_items(list_id, env.observe(metadata=env.artifacts()))
    export_id = env.queue(list_id)
    started, release = Event(), Event()
    get_object = env.s3.get_object

    def delayed_read(**kwargs):
        started.set()
        assert release.wait(10)
        return get_object(**kwargs)

    monkeypatch.setattr(env.s3, "get_object", delayed_read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(env.run_worker)
        try:
            assert started.wait(10)
            assert env.req("DELETE", f"/detection-lists/{list_id}").status_code == 204
        finally:
            release.set()
        assert running.result(timeout=10)
    assert env.req("GET", f"/detection-exports/{export_id}/download").status_code == 404
    assert env.execute("SELECT status, error_code FROM detection_exports") == [("failed", "list_deleted")]
    assert env.run_worker() is False
    assert env.s3.uploads == {} and not env.s3.completed_part_counts


def test_archive_cleanup_retries_storage_failures(env, monkeypatch):
    list_id = env.new_list()
    env.add_items(list_id, env.observe(metadata=env.artifacts()))
    export_id = env.queue(list_id)
    assert env.run_worker()
    env.execute("UPDATE detection_exports SET expires_at = now() - interval '1 second'")
    delete_object = env.s3.delete_object

    def fail(**kwargs):
        raise ClientError({"Error": {"Code": "SlowDown"}}, "DeleteObject")

    monkeypatch.setattr(env.s3, "delete_object", fail)
    assert env.run_worker() is False
    assert env.req("GET", f"/detection-exports/{export_id}/download").status_code == 410
    assert env.execute("SELECT storage_key IS NOT NULL, cleanup_after > now() FROM detection_exports") == [(True, True)]
    monkeypatch.setattr(env.s3, "delete_object", delete_object)
    env.execute("UPDATE detection_exports SET cleanup_after = now()")
    assert env.run_worker() is False
    assert env.execute("SELECT storage_key FROM detection_exports") == [(None,)]


def test_application_lifespan_picks_up_durable_queue(env, monkeypatch):
    import time

    from src import main

    monkeypatch.setattr(main, "engine", env.engine)
    list_id = env.new_list()
    env.add_items(list_id, env.observe(metadata=env.artifacts()))
    export_id = env.queue(list_id)
    with TestClient(main.app) as client:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            response = client.get(f"{BASE}/detection-exports/{export_id}", headers=env.headers[2])
            assert response.status_code == 200
            if response.json()["status"] == "completed":
                break
            time.sleep(0.025)
        else:
            pytest.fail("The application worker did not process the queued export")


def test_current_detector_links_are_returned_directly_for_each_variant(env):
    variants = {"raw": "raw.jpg", "annotated": "annotated.jpg", "labels": "labels.txt"}
    urls = {variant: f"https://objects.example.test/bucket/camera-snapshots/{filename}"
            for variant, filename in variants.items()}
    snapshot_metadata = {"snapshots": {
        variant: {
            "url": urls[variant],
            "bucket": "public-artifacts",
            "object_key": f"camera-snapshots/{filename}",
            "variant": variant,
            "content_type": "text/plain; charset=utf-8" if variant == "labels" else "image/jpeg",
        }
        for variant, filename in variants.items()
    }}
    run = env.observe(metadata=snapshot_metadata)
    alias = env.observe(zone=2, metadata=snapshot_metadata)
    for result in (
        env.req("GET", f"/detections/{alias}").json(),
        env.req("GET", "/cameras/1/detections").json()["items"][0],
        env.req("GET", "/detections").json()["items"][0],
    ):
        assert result["canonical_detection_run_id"] == run
        assert result["raw_snapshot_url"] == urls["raw"]
        assert result["annotated_snapshot_url"] == urls["annotated"]
        assert result["yolo_labels_url"] == urls["labels"]
    assert env.req("GET", f"/detections/{alias}", user=3).status_code == 403
    assert env.s3.reads == []


def test_url_only_artifacts_participate_in_availability_filters(env):
    url = "https://objects.example.test/bucket/raw%20frame.jpg"
    run = env.observe(metadata={"snapshots": {"raw": {"url": url}}})
    other = env.observe()
    result = env.req("GET", "/detections?has_raw_snapshot=true&has_labels=false").json()["items"]
    item, = result
    assert item["detection_run_id"] == run
    assert item["has_raw_snapshot"] is True and item["raw_snapshot_url"] == url
    assert item["annotated_snapshot_url"] is None and item["yolo_labels_url"] is None
    result = env.req("GET", "/detections?has_raw_snapshot=false").json()["items"]
    assert [item["detection_run_id"] for item in result] == [other]


@pytest.mark.parametrize("url", [
    "https://username:secret@objects.example.test/raw.jpg",
    "https://objects.example.test/raw.jpg?X-Amz-Signature=secret",
    "https://objects.example.test/raw.jpg.aesgcm",
    "javascript:alert(1)",
    "",
])
def test_unsafe_or_encrypted_urls_are_not_advertised(env, url):
    run = env.observe(metadata={"snapshots": {"raw": {"url": url}}})
    result = env.req("GET", f"/detections/{run}").json()
    assert result["raw_snapshot_url"] is None and result["has_raw_snapshot"] is False
    assert env.req("GET", "/detections?has_raw_snapshot=true").json()["items"] == []



def test_feedback_inbox_is_personal_and_deleting_latest_does_not_restore_old_rating(env):
    run = env.observe()
    older = env.req("PUT", f"/detections/{run}/my-feedback", json={"rating": "incorrect"}).json()["feedback_id"]
    latest = env.req("PUT", f"/detections/{run}/my-feedback", json={"rating": "correct"}).json()["feedback_id"]
    env.execute("UPDATE users SET global_role = 'admin' WHERE user_id = 3")
    body = {"feedback_ids": [latest], "is_read": True}
    for user in (2, 5, "api"):
        assert env.req("PATCH", "/feedback/read-status", user=user, json=body).status_code == 403
        assert env.req("DELETE", "/feedback", user=user, json={"feedback_ids": [latest]}).status_code == 403
    assert env.req("GET", "/feedback?is_read=false", user=1).json()["items"][0]["feedback_id"] == latest
    for _ in range(2):
        assert env.req("PATCH", "/feedback/read-status", user=1, json=body).json()["updated_count"] == 1
    row = env.req("GET", "/feedback?is_read=true", user=1).json()["items"][0]
    assert row["is_read"] is True and row["created_by_name"] == "Analyst"
    assert env.req("GET", "/feedback?is_read=true", user=3).json()["items"] == []
    assert env.req("PATCH", "/feedback/read-status", user=1, json={**body, "is_read": False}).status_code == 200
    assert env.req("GET", "/feedback?is_read=true", user=1).json()["items"] == []
    assert env.req("DELETE", "/feedback", user=1, json={"feedback_ids": [latest]}).status_code == 200
    assert env.req("GET", "/feedback", user=1).json()["items"] == []
    history = env.req("GET", "/feedback?include_history=true", user=1).json()["items"]
    assert [item["feedback_id"] for item in history] == [older]
    assert env.req("GET", f"/detections/{run}/my-feedback").status_code == 404


def test_parking_viewer_cannot_inherit_camera_permissions_from_another_organization(env):
    first = env.observe()
    other = env.observe(zone=3, camera=2, partner=2)
    env.execute("INSERT INTO partner_memberships (user_id, partner_id, user_role) VALUES (2, 2, 'partner_parking_viewer')")
    env.execute("UPDATE partner_memberships SET user_role = 'partner_parking_viewer' WHERE user_id = 4")
    assert env.req("GET", "/detections", user=4).status_code == 403
    assert env.client.get("/api/v1/cameras", headers=env.headers[4]).status_code == 403
    assert env.req("GET", f"/detections/{first}").status_code == 200
    assert env.req("GET", f"/detections/{other}").status_code == 403
    assert env.req("PUT", f"/detections/{other}/my-feedback", json={"rating": "correct"}).status_code == 403
    assert env.client.get("/api/v1/cameras/2", headers=env.headers[2]).status_code == 404
