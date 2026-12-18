from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from test_detection_api import TEST_BUCKET, ARTIFACT_DATA
from test_detection_api import env as env
from src.routers import attempts

API = "/api/v1/detections"


@pytest.fixture
def job(env, monkeypatch):
    monkeypatch.setattr(attempts, "cursor", 0)
    monkeypatch.setenv("SNAPSHOT_S3_BUCKET", TEST_BUCKET)
    monkeypatch.setenv("SNAPSHOT_PUBLIC_BASE_URL", "https://cdn.example.org")
    res = env.client.get("/api/v1/cameras/next", headers=env.headers["api"])
    assert res.status_code == 200, res.text
    data = res.json()
    assert [z["zone_id"] for z in data["zones"]] == [1, 2]
    assert "capacity" not in data["zones"][0]
    return dict(
        attempt_id=str(uuid4()),
        camera_id=1,
        config_version=data["config_version"],
        detector_id="test",
        model_version="v2",
        status="success",
        error_code=None,
        error_message=None,
        started_at="2026-01-01T10:00:00Z",
        captured_at="2026-01-01T10:00:01Z",
        finished_at="2026-01-01T10:00:02Z",
        detected_cars_count=14,
        zones=[dict(zone_id=1, occupied=14, confidence=0.9), dict(zone_id=2, occupied=0, confidence=0)],
        snapshots_status="pending",
        timings_ms={"detection_total": 2.5},
    )


def post(env, job, status=201):
    r = env.client.post(API, json=job, headers=env.headers["api"])
    assert r.status_code == status, r.text
    assert r.headers["cache-control"] == "no-store"
    return r.json()


def uploaded(env, job):
    files = {}
    for i, variant in enumerate(ARTIFACT_DATA):
        key = (
            "camera-snapshots/"
            + ("a" * 32 + "/") * 2
            + str(i) * 48
            + (".txt" if variant == "labels" else ".jpg")
        )
        files[variant] = dict(
            bucket=TEST_BUCKET,
            object_key=key,
            url="https://cdn.example.org/" + key,
            variant=variant,
            captured_at=job["captured_at"],
            content_type="text/plain; charset=utf-8" if variant == "labels" else "image/jpeg",
        )
        env.s3.objects[TEST_BUCKET, key] = b"" if variant == "labels" else ARTIFACT_DATA[variant]
    return dict(
        snapshots_status="uploaded",
        snapshots_error_code=None,
        snapshots_error_message=None,
        metadata=dict(snapshots=files),
        artifact_errors={},
        timings_ms={"s3_upload_total": 2},
    )


def test_round_trip(env, job):
    rid = post(env, job)["detection_run_id"]
    assert post(env, job | dict(zones=job["zones"][::-1]), 200)["detection_run_id"] == rid
    assert post(env, job | dict(model_version="v3"), 409)["detail"]["error_code"] == "ATTEMPT_CONFLICT"
    assert env.execute("SELECT occupied,metadata FROM occupancy_observations ORDER BY zone_id") == [
        (12, {"raw_occupied": 14}),
        (0, {}),
    ]
    result = env.req("GET", f"/detections/{rid}").json()
    assert result["occupied_count"] == 12 and result["capacity"] == 24 and result["confidence_avg"] == 0.45
    assert result["zone_ids"] == [1, 2] and result["zone_id"] is None
    data = uploaded(env, job)
    for _ in range(2):
        r = env.client.patch(f"{API}/{rid}", json=data, headers=env.headers["api"])
        assert r.status_code == 204, r.text
    assert not env.s3.reads
    assert (
        env.req("GET", "/detections?has_labels=true&model_version=v2").json()["items"][0]["snapshots_status"]
        == "uploaded"
    )
    assert env.req("GET", f"/detections/{rid}/snapshot").content == ARTIFACT_DATA["raw"]
    assert env.req("GET", f"/detections/{rid}/labels").content == b""
    assert (
        env.client.get(
            f"/api/v1/cameras/1/snapshot?detection_run_id={rid}", headers=env.headers["api"]
        ).content
        == ARTIFACT_DATA["raw"]
    )
    lid = env.new_list()
    env.add_items(lid, rid)
    eid = env.queue(lid)
    env.run_worker()
    assert env.req("GET", f"/detection-exports/{eid}/download").status_code == 200


def failed(job, code="STREAM_DNS_ERROR"):
    return job | dict(
        attempt_id=str(uuid4()),
        status="failed",
        error_code=code,
        error_message="no frame",
        captured_at=None,
        zones=[],
        snapshots_status="not_available",
        timings_ms={},
        detected_cars_count=None,
    )


def test_failed_without_frame(env, job):
    body = failed(job)
    rid = post(env, body)["detection_run_id"]
    assert not env.execute("SELECT * FROM occupancy_observations")
    assert env.execute(
        "SELECT last_data_at,last_error FROM data_sources WHERE entity_id=1 AND entity_type='camera'"
    ) == [(None, "camera_unreachable")]
    item = env.req("GET", "/detections?status=failed").json()["items"][0]
    assert item["capacity"] is None and item["error_code"] == body["error_code"]
    assert env.req("GET", f"/detections/{rid}").json() == item
    assert env.req("GET", "/cameras/1/detections").json()["items"] == []
    assert env.req("GET", "/cameras/1/detections?group_by=frame").json()["items"] == [item]
    assert env.req("GET", f"/detections/{rid}", 3).status_code == 403
    assert env.req("PUT", f"/detections/{rid}/my-feedback", json={"rating": "incorrect"}).status_code == 201
    assert env.req("GET", "/feedback", 1).json()["items"][0]["detection"]["status"] == "failed"
    assert env.client.get("/metrics").status_code == 401
    metrics = env.client.get("/metrics", headers=env.headers["api"]).text
    assert 'parktrack_camera_has_detection{camera_id="2"} 0' in metrics
    assert 'parktrack_camera_detection_error{camera_id="1",error_code="STREAM_DNS_ERROR"} 1' in metrics
    assert body["attempt_id"] not in metrics
    admin = env.client.get("/api/v1/admin/cameras", headers=env.headers[1])
    assert admin.json()["items"][0]["last_error"] == "STREAM_DNS_ERROR"


def test_partial_stale_and_conflicting_config(env, job):
    error = dict(error_code="ZONE_GEOMETRY_INVALID", error_message="bad geometry")
    partial = (
        job | error | dict(status="partial", zones=job["zones"][:1], zone_errors=[dict(zone_id=2, **error)])
    )
    rid = post(env, partial)["detection_run_id"]
    item = env.req("GET", "/detections?zone_id=2").json()["items"][0]
    assert item["occupied_count"] is None and item["zones"][1]["occupied"] is None
    health = env.req(
        "GET", "/detector-health?from=2026-01-01T00:00:00Z&to=2026-01-02T00:00:00Z&camera_id=1"
    ).json()
    assert [r["status"] == "error" for r in health["items"]] == [False, True]
    older = job | dict(
        attempt_id=str(uuid4()),
        started_at="2025-01-01T00:00:00Z",
        captured_at="2025-01-01T00:00:01Z",
        zones=[dict(zone_id=1, occupied=0, confidence=0), job["zones"][1]],
    )
    post(env, older)
    assert env.execute("SELECT occupied FROM parking_zones WHERE parking_zone_id=1") == [(12,)]
    assert env.execute("SELECT last_error FROM data_sources WHERE entity_id=1") == [("detection_failed",)]
    env.execute("UPDATE parking_zones SET capacity=20 WHERE parking_zone_id=1")
    changed = post(env, job | dict(attempt_id=str(uuid4())))["detection_run_id"]
    item = env.req("GET", f"/detections/{changed}").json()
    assert item["config_changed"] and item["zones"][0]["capacity"] is None
    assert env.execute("SELECT count(*) FROM occupancy_observations") == [(3,)]
    assert post(env, partial, 200)["detection_run_id"] == rid


def test_parallel_and_legacy(env, job):
    with ThreadPoolExecutor(4) as pool:
        results = list(
            pool.map(lambda _: env.client.post(API, json=job, headers=env.headers["api"]), range(4))
        )
    assert sorted(r.status_code for r in results) == [200, 200, 200, 201]
    assert len({r.json()["detection_run_id"] for r in results}) == 1
    assert env.execute("SELECT count(*) FROM occupancy_observations") == [(2,)]
    old = str(uuid4())
    env.observe(metadata=dict(detector_run_id=old))
    assert post(env, job | dict(attempt_id=old), 409)["detail"]["error_code"] == "LEGACY_ATTEMPT_CONFLICT"


def test_validation_and_upload_conflicts(env, job):
    for changes in [
        dict(camera_id=True),
        dict(camera_id="1"),
        dict(zones=[]),
        dict(started_at="2026-01-01"),
        dict(extra=1),
        dict(zones=job["zones"] * 2),
        dict(timings_ms={"detection_total": False}),
        dict(error_code="BAD"),
    ]:
        post(env, job | changes, 422)
    assert (
        post(env, job | dict(zones=job["zones"][:1]), 422)["detail"]["error_code"] == "INVALID_ZONE_RESULTS"
    )
    for content, status in [(b"{", 400), (b"x" * 262145, 413), (b'{"camera_id":NaN}', 422)]:
        assert (
            env.client.post(
                API, content=content, headers=env.headers["api"] | {"Content-Type": "application/json"}
            ).status_code
            == status
        )
    assert not env.execute("SELECT * FROM detection_runs")
    rid = post(env, job)["detection_run_id"]

    def patch(data):
        return env.client.patch(f"{API}/{rid}", json=data, headers=env.headers["api"])

    bad = uploaded(env, job)
    bad["metadata"]["snapshots"]["raw"]["url"] += "?token=bad"
    assert patch(bad).status_code == 422
    data = dict(
        snapshots_status="failed",
        snapshots_error_code="ARTIFACT_SPOOL_FULL",
        snapshots_error_message="full",
        metadata={"snapshots": {}},
        artifact_errors={},
        timings_ms={"detection_total": 8},
    )
    assert patch(data).json()["detail"]["error_code"] == "TIMING_CONFLICT"
    assert patch(data | dict(timings_ms={})).status_code == 204
    assert patch(uploaded(env, job)).json()["detail"]["error_code"] == "SNAPSHOTS_STATE_CONFLICT"
    assert env.execute("SELECT status FROM detection_runs") == [("success",)]


def test_task_round_robin_limits_and_empty_camera(env, job):
    def fetch(_=None):
        return env.client.get("/api/v1/cameras/next", headers=env.headers["api"])

    with ThreadPoolExecutor(3) as pool:
        assert sorted(res.json()["camera_id"] for res in pool.map(fetch, range(3))) == [1, 2, 3]
    env.execute("UPDATE parking_zones SET is_active=false WHERE camera_id=2")
    empty = fetch().json()
    assert empty["camera_id"] == 2 and empty["zones"] == []
    body = job | dict(
        camera_id=2,
        config_version=empty["config_version"],
        zones=[],
        snapshots_status="not_available",
        detected_cars_count=0,
    )
    rid = post(env, body)["detection_run_id"]
    assert env.req("GET", f"/detections/{rid}", 3).json()["capacity"] is None
    r = env.client.patch(f"{API}/{rid}", json=uploaded(env, job), headers=env.headers["api"])
    assert r.status_code == 409
    env.execute("""INSERT INTO parking_zones(camera_id,zone_type,capacity,geometry,image_polygon)
        SELECT 3,'standard',1,'{}','{}' FROM generate_series(1,128)""")
    res = fetch()
    assert res.status_code == 409 and res.json()["detail"]["camera_id"] == 3
    assert fetch().json()["camera_id"] == 1
    env.execute("UPDATE cameras SET is_active=false")
    assert fetch().status_code == 204


def test_task_config_hash_scope_and_auth(env, job):
    env.execute("UPDATE cameras SET is_active=false WHERE camera_id<>1")

    def version():
        return env.client.get("/api/v1/cameras/next", headers=env.headers["api"]).json()["config_version"]

    env.execute("UPDATE parking_zones SET occupied=2,confidence=0.1")
    assert version() == job["config_version"]
    versions = [version()]
    for sql in (
        "UPDATE cameras SET source='updated'",
        "UPDATE cameras SET calib='[1,2]'",
        "UPDATE parking_zones SET image_polygon='[3,4]'",
        "UPDATE parking_zones SET capacity=19",
        "UPDATE parking_zones SET is_active=false",
    ):
        env.execute(sql)
        versions.append(version())
    assert len(set(versions)) == 6
    assert env.client.get("/api/v1/cameras/next", headers=env.headers[3]).status_code == 204
    assert env.client.post(API, json=job, headers=env.headers[1]).status_code == 403
    assert env.client.post(API, json=job).status_code == 401
    assert env.client.post(API, content="{}", headers=env.headers["api"]).status_code == 415
    assert env.client.get("/metrics", headers=env.headers[1]).status_code == 403


def test_atomic_rollback(env, job, monkeypatch):
    from src.services import attempts as service

    def abort(db, *args):
        db.flush()
        raise RuntimeError("sensitive content")

    monkeypatch.setattr(service, "diagnose", abort)
    result = post(env, job, 500)
    assert "sensitive" not in str(result)
    for table in ("detection_runs", "occupancy_observations", "detection_run_keys"):
        assert not env.execute("SELECT * FROM " + table)
    assert env.execute("SELECT max(occupied) FROM parking_zones") == [(0,)]


def test_partial_upload_does_not_change_camera_error(env, job):
    rid = post(env, job)["detection_run_id"]
    post(env, failed(job, "NEW_DETECTOR_ERROR"))
    data = uploaded(env, job)
    del data["metadata"]["snapshots"]["annotated"]
    data.update(
        snapshots_status="partial",
        snapshots_error_code="UPLOAD_FAILED",
        snapshots_error_message="failed",
        artifact_errors={"annotated": {"error_code": "UPLOAD_FAILED", "error_message": "failed"}},
    )
    r = env.client.patch(f"{API}/{rid}", json=data, headers=env.headers["api"])
    assert r.status_code == 204
    assert env.execute("SELECT last_error FROM data_sources WHERE entity_id=1") == [("detection_failed",)]
    assert env.execute(
        "SELECT last_snapshot_at=CAST(:ts AS timestamptz) FROM cameras WHERE camera_id=1",
        ts=job["captured_at"],
    ) == [(True,)]
    metrics = env.client.get("/metrics", headers=env.headers["api"]).text
    assert 'error_code="OTHER"' in metrics and "NEW_DETECTOR_ERROR" not in metrics
    assert post(env, job, 200)["detection_run_id"] == rid
    feed = env.client.get("/api/v1/occupancy?camera_id=1")
    assert feed.json()[0]["metadata"]["detector_run_id"] == job["attempt_id"]
    assert not any(
        key in feed.text for key in ("_post_hash", "_patch_hash", "object_key", "bucket", "cdn.example")
    )
    assert env.req("GET", "/detections?confidence_max=0").json()["items"][0]["detection_run_id"] == rid


def test_history_survives_upgrade(env, job):
    from test_detection_api import MIGRATIONS

    old = env.observe(metadata=env.artifacts())
    lid = env.new_list()
    env.add_items(lid, old)
    eid = env.queue(lid)
    assert env.req("PUT", f"/detections/{old}/my-feedback", json={"rating": "correct"}).status_code == 201
    with env.engine.begin() as conn:

        def migrate(direction):
            sql = (MIGRATIONS / f"000022_detection_attempts.{direction}.sql").read_text()
            conn.exec_driver_sql(sql, execution_options={"no_parameters": True})

        migrate("down")
        conn.exec_driver_sql("INSERT INTO detection_runs VALUES (500,1,now())")
        migrate("up")
    assert post(env, job)["detection_run_id"] == 501
    assert env.req("GET", f"/detections/{old}/my-feedback").json()["rating"] == "correct"
    assert env.req("GET", f"/detection-lists/{lid}/items").json()["items"][0]["detection_run_id"] == old
    assert env.req("GET", "/detections/500").status_code == 404
    env.run_worker()
    assert env.req("GET", f"/detection-exports/{eid}/download").status_code == 200


def test_camera_lock_serializes_config_changes(env, job):
    from sqlalchemy import text

    with ThreadPoolExecutor(1) as pool:
        with env.engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(238405619,1)"))
            conn.execute(text("UPDATE parking_zones SET capacity=99 WHERE parking_zone_id=1"))
            submitted = pool.submit(post, env, job)
            with pytest.raises(TimeoutError):
                submitted.result(timeout=0.3)
        rid = submitted.result(timeout=5)["detection_run_id"]
    assert env.req("GET", f"/detections/{rid}").json()["config_changed"]
    assert not env.execute("SELECT * FROM occupancy_observations")


def test_upload_allowlist_alias_and_time(env, job, monkeypatch):
    legacy = env.observe()
    rid = post(env, job)["detection_run_id"]
    alias = env.execute(
        "SELECT min(observation_id) FROM occupancy_observations WHERE canonical_detection_run_id=:rid",
        rid=rid,
    )[0][0]

    def patch(data, ref=rid):
        return env.client.patch(f"{API}/{ref}", json=data, headers=env.headers["api"])

    assert patch(uploaded(env, job), legacy).json()["detail"]["error_code"] == "LEGACY_DETECTION"
    assert patch(uploaded(env, job), alias).status_code == 404
    for changes in (
        {"bucket": "other"},
        {"content_type": "image/png"},
        {"variant": "labels"},
        {"object_key": "camera-snapshots/../file.jpg"},
        {"url": "https://other.invalid/file.jpg"},
        {"captured_at": "2020-01-01T00:00:00Z"},
    ):
        data = uploaded(env, job)
        data["metadata"]["snapshots"]["raw"].update(changes)
        assert patch(data).status_code == 422
    monkeypatch.delenv("SNAPSHOT_PUBLIC_BASE_URL")
    assert patch(uploaded(env, job)).status_code == 503
    assert not env.s3.reads
    assert env.execute(
        "SELECT metadata->>'snapshots_status' FROM detection_runs WHERE detection_run_id=:rid", rid=rid
    ) == [("pending",)]


def test_source_conflict_and_no_data_metrics(env, job):
    env.execute("""INSERT INTO data_sources(entity_type,entity_id,source_type,title,status)
        VALUES ('camera',1,'other','existing','paused')""")
    post(env, job)
    assert env.execute("SELECT source_type,status,last_data_at FROM data_sources WHERE entity_id=1") == [
        ("other", "paused", None)
    ]
    metrics = env.client.get("/metrics", headers=env.headers["api"]).text
    assert 'operation="post",error_code="SOURCE_TYPE_CONFLICT"' in metrics
    assert 'parktrack_camera_last_success_timestamp_seconds{camera_id="1"}' in metrics
    assert 'parktrack_camera_last_success_timestamp_seconds{camera_id="2"}' not in metrics


def test_legacy_and_new_artifact_reads_without_keys(env, job, monkeypatch):
    from src.services import snapshot_storage

    reader = snapshot_storage.S3SnapshotReader(
        snapshot_storage.SnapshotStorageSettings.from_environment({"SNAPSHOT_S3_BUCKET": TEST_BUCKET}),
        s3_client=env.s3,
    )
    monkeypatch.setattr(snapshot_storage, "get_snapshot_reader", lambda: reader)
    key = "camera-snapshots/raw.jpg"
    env.s3.objects[TEST_BUCKET, key] = ARTIFACT_DATA["raw"]
    legacy = env.observe(
        metadata={
            "snapshots": {
                "raw": dict(bucket=TEST_BUCKET, object_key=key, variant="raw", content_type="image/jpeg")
            }
        }
    )
    assert env.req("GET", f"/detections/{legacy}/snapshot").content == ARTIFACT_DATA["raw"]
    rid = post(env, job)["detection_run_id"]
    data = uploaded(env, job)
    assert env.client.patch(f"{API}/{rid}", json=data, headers=env.headers["api"]).status_code == 204
    assert env.req("GET", f"/detections/{rid}/snapshot").content == ARTIFACT_DATA["raw"]
    env.s3.objects[TEST_BUCKET, data["metadata"]["snapshots"]["labels"]["object_key"]] = b"\xff"
    assert env.req("GET", f"/detections/{rid}/labels").status_code == 502


def test_openapi_contract(env):
    paths = env.client.get("/openapi.json").json()["paths"]
    assert "201" in paths[API]["post"]["responses"]
    assert "204" in paths[API + "/{detection_run_id}"]["patch"]["responses"]
    assert "409" in paths["/api/v1/cameras/next"]["get"]["responses"]
