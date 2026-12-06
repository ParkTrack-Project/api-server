-- Observation IDs remain valid. A run keeps its ID if its first zone observation
-- is deleted. Runs without observations are kept as tombstones for saved exports.
CREATE TABLE detection_runs (
    detection_run_id INTEGER PRIMARY KEY,
    camera_id INTEGER REFERENCES cameras(camera_id) ON DELETE SET NULL,
    observed_at TIMESTAMPTZ NOT NULL
);

ALTER TABLE occupancy_observations ADD COLUMN canonical_detection_run_id INTEGER
    REFERENCES detection_runs(detection_run_id);
CREATE INDEX idx_detection_run_observations
    ON occupancy_observations(canonical_detection_run_id, observation_id);
CREATE INDEX idx_camera_observation_history
    ON occupancy_observations(camera_id, observed_at, observation_id);
CREATE INDEX idx_detection_runs_camera_time ON detection_runs(camera_id, observed_at, detection_run_id);
CREATE INDEX idx_detection_runs_time ON detection_runs(observed_at, detection_run_id);

CREATE TABLE detection_run_keys (
    camera_id INTEGER NOT NULL REFERENCES cameras(camera_id) ON DELETE CASCADE,
    source_type VARCHAR(50) NOT NULL,
    identity TEXT NOT NULL,
    detection_run_id INTEGER NOT NULL REFERENCES detection_runs(detection_run_id),
    PRIMARY KEY (camera_id, source_type, identity)
);
CREATE INDEX idx_detection_run_keys_run ON detection_run_keys(detection_run_id);

CREATE FUNCTION detection_artifact(metadata JSONB, variant TEXT)
RETURNS JSONB LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT artifact
    FROM (SELECT metadata -> 'snapshots' -> variant AS artifact) AS candidate
    WHERE jsonb_typeof(artifact -> 'bucket') = 'string'
      AND artifact ->> 'bucket' <> ''
      AND (CASE WHEN artifact -> 'object_key' IS NULL
                     OR artifact -> 'object_key' IN ('null', '""')
                THEN jsonb_typeof(artifact -> 'key') = 'string' AND artifact ->> 'key' <> ''
                ELSE jsonb_typeof(artifact -> 'object_key') = 'string'
           END)
      AND (NOT artifact ? 'variant' OR artifact ->> 'variant' = variant)
      AND (CASE WHEN artifact -> 'encryption_key_id' IS NULL
                     OR artifact -> 'encryption_key_id' IN ('null', '""')
                THEN NOT artifact ? 'key_id' OR artifact -> 'key_id' = 'null'
                     OR (jsonb_typeof(artifact -> 'key_id') = 'string' AND artifact ->> 'key_id' <> '')
                ELSE jsonb_typeof(artifact -> 'encryption_key_id') = 'string'
           END);
$$;

CREATE FUNCTION assign_detection_run()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    camera INTEGER := coalesce(NEW.camera_id, (SELECT camera_id FROM parking_zones WHERE parking_zone_id = NEW.zone_id));
    old_run INTEGER := NEW.canonical_detection_run_id;
    run INTEGER;
    matches INTEGER[];
    run_keys TEXT[];
    explicit_key TEXT;
    has_conflict BOOLEAN;
BEGIN
    IF camera IS NOT NULL AND jsonb_typeof(NEW.metadata -> 'detector_run_id') IN ('string', 'number')
       AND length(btrim(NEW.metadata ->> 'detector_run_id')) BETWEEN 1 AND 255 THEN
        explicit_key := 'id:' || btrim(NEW.metadata ->> 'detector_run_id');
    END IF;

    IF camera IS NOT NULL THEN
        -- Serialize identity assignment for one camera. A single snapshot directory
        -- from the detector contains the same per-run UUID for all three variants.
        SELECT ARRAY(
            SELECT DISTINCT 'artifact:' || encode(sha256(convert_to(
                jsonb_build_array(artifact ->> 'bucket', CASE
                  WHEN object_key ~ '/[0-9]{8}T[0-9]{6}\.[0-9]{6}Z_[[:xdigit:]]{32}/[^/]+$'
                  THEN regexp_replace(object_key, '/[^/]+$', '')
                  ELSE object_key END)::text, 'UTF8')), 'hex')
            FROM unnest(ARRAY['raw', 'annotated', 'labels']) AS variants(variant)
            CROSS JOIN LATERAL (SELECT detection_artifact(NEW.metadata, variant) AS artifact) AS a
            CROSS JOIN LATERAL (SELECT coalesce(nullif(artifact ->> 'object_key', ''), artifact ->> 'key') AS object_key) AS k
            WHERE artifact IS NOT NULL
        ) INTO run_keys;

        IF explicit_key IS NOT NULL THEN
            run_keys := array_append(run_keys, explicit_key);
        END IF;

        IF cardinality(run_keys) > 0 THEN
            PERFORM pg_advisory_xact_lock(238405619, camera);
            SELECT array_agg(DISTINCT detection_run_id)
            INTO matches
            FROM detection_run_keys
            WHERE camera_id = camera AND source_type = NEW.source_type AND identity = ANY(run_keys);

            SELECT detection_run_id INTO run FROM detection_run_keys
            WHERE camera_id = camera AND source_type = NEW.source_type AND identity = explicit_key;

            IF run IS NULL AND cardinality(matches) = 1 THEN
                -- Explicit IDs distinguish separate executions even if an artifact was reused.
                SELECT EXISTS (
                    SELECT 1 FROM detection_run_keys
                    WHERE camera_id = camera AND source_type = NEW.source_type
                      AND detection_run_id = matches[1] AND identity LIKE 'id:%'
                ) INTO has_conflict;
                IF explicit_key IS NULL OR NOT has_conflict THEN
                    run := matches[1];
                END IF;
            END IF;
        END IF;
    END IF;

    -- Metadata can be enriched after the original observation was accepted.
    -- Preserve the assigned ID if that run has no identity yet, or the patch
    -- carries no evidence that could change the assignment.
    IF run IS NULL AND old_run IS NOT NULL
       AND (coalesce(cardinality(run_keys), 0) = 0 OR (
            matches IS NULL AND NOT EXISTS (
                SELECT 1 FROM detection_run_keys WHERE detection_run_id = old_run
            )
       ))
       AND EXISTS (SELECT 1 FROM detection_runs WHERE detection_run_id = old_run
                   AND camera_id IS NOT DISTINCT FROM camera) THEN
        run := old_run;
    END IF;

    IF run IS NULL THEN
        run := NEW.observation_id;
        IF EXISTS (SELECT 1 FROM detection_runs WHERE detection_run_id = run) THEN
            run := nextval(pg_get_serial_sequence('occupancy_observations', 'observation_id'));
        END IF;
        INSERT INTO detection_runs VALUES (run, camera, NEW.observed_at);
    ELSIF run = NEW.observation_id THEN
        UPDATE detection_runs SET observed_at = NEW.observed_at
        WHERE detection_run_id = run AND observed_at IS DISTINCT FROM NEW.observed_at;
    END IF;

    IF cardinality(run_keys) > 0 THEN
        INSERT INTO detection_run_keys
        SELECT camera, NEW.source_type, identity, run FROM unnest(run_keys) AS keys(identity)
        ON CONFLICT DO NOTHING;
    END IF;

    IF old_run IS DISTINCT FROM run THEN
        UPDATE occupancy_observations SET canonical_detection_run_id = run
        WHERE observation_id = NEW.observation_id;
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER occupancy_assign_detection_run
AFTER INSERT OR UPDATE OF camera_id, zone_id, metadata, observed_at, source_type
ON occupancy_observations FOR EACH ROW EXECUTE FUNCTION assign_detection_run();

-- Backfill in observation ID order so the earliest saved observation determines
-- the initial canonical ID. Rows without evidence each receive their own run.
DO $$
DECLARE
    row_id INTEGER;
BEGIN
    INSERT INTO detection_runs
    SELECT observation_id, coalesce(o.camera_id, z.camera_id), observed_at
    FROM occupancy_observations o JOIN parking_zones z ON z.parking_zone_id = o.zone_id
    WHERE o.metadata -> 'snapshots' IS NULL AND o.metadata -> 'detector_run_id' IS NULL;
    UPDATE occupancy_observations SET canonical_detection_run_id = observation_id
    WHERE metadata -> 'snapshots' IS NULL AND metadata -> 'detector_run_id' IS NULL;

    FOR row_id IN SELECT observation_id FROM occupancy_observations
        WHERE canonical_detection_run_id IS NULL ORDER BY observation_id
    LOOP
        UPDATE occupancy_observations SET metadata = metadata WHERE observation_id = row_id;
    END LOOP;
END;
$$;

ALTER TABLE detection_feedback ADD COLUMN canonical_detection_run_id INTEGER REFERENCES detection_runs(detection_run_id);
UPDATE detection_feedback f SET canonical_detection_run_id = o.canonical_detection_run_id
FROM occupancy_observations o WHERE o.observation_id = f.detection_run_id;
ALTER TABLE detection_feedback DROP CONSTRAINT detection_feedback_detection_run_id_fkey;
ALTER TABLE detection_feedback ALTER COLUMN canonical_detection_run_id SET NOT NULL;

CREATE FUNCTION set_feedback_detection_run()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.canonical_detection_run_id IS NULL THEN
        SELECT canonical_detection_run_id INTO NEW.canonical_detection_run_id
        FROM occupancy_observations WHERE observation_id = NEW.detection_run_id;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER feedback_set_detection_run BEFORE INSERT ON detection_feedback
FOR EACH ROW EXECUTE FUNCTION set_feedback_detection_run();

CREATE INDEX idx_feedback_latest
    ON detection_feedback(canonical_detection_run_id, created_by_user_id, created_at DESC, feedback_id DESC);
CREATE INDEX idx_feedback_rating_time ON detection_feedback(rating, created_at, feedback_id);
CREATE INDEX idx_feedback_error_time ON detection_feedback(error_type, created_at, feedback_id);
