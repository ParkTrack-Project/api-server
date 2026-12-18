LOCK TABLE occupancy_observations IN SHARE ROW EXCLUSIVE MODE;
ALTER TABLE detection_runs
    ADD COLUMN attempt_id UUID UNIQUE,
    ADD COLUMN status VARCHAR(16) CHECK (status IN ('success','partial','failed')),
    ADD COLUMN started_at TIMESTAMPTZ,
    ADD COLUMN finished_at TIMESTAMPTZ,
    ADD COLUMN error_code VARCHAR(64),
    ADD COLUMN error_message TEXT,
    ADD COLUMN metadata JSONB NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(metadata) = 'object'),
    ADD CONSTRAINT detection_attempt_valid CHECK (attempt_id IS NULL OR (
        status IS NOT NULL AND started_at IS NOT NULL AND finished_at IS NOT NULL
        AND finished_at >= started_at AND (
            (status = 'success' AND error_code IS NULL AND error_message IS NULL)
            OR (status IN ('failed','partial') AND error_code IS NOT NULL
                AND error_code ~ '^[A-Z][A-Z0-9_]{0,63}$' AND error_message IS NOT NULL
                AND length(error_message) BETWEEN 1 AND 1024 AND btrim(error_message) <> '')
        )
    ));

CREATE INDEX detection_latest_attempt ON detection_runs(camera_id, started_at DESC, detection_run_id DESC)
    WHERE attempt_id IS NOT NULL;

DO $$
DECLARE
    seq regclass := pg_get_serial_sequence('occupancy_observations','observation_id');
    highest bigint := greatest((SELECT max(observation_id) FROM occupancy_observations),
                               (SELECT max(detection_run_id) FROM detection_runs));
    upcoming bigint;
BEGIN
    EXECUTE format('SELECT last_value + is_called::int FROM %s', seq) INTO upcoming;
    IF upcoming <= highest THEN PERFORM setval(seq, highest); END IF;
END $$;

CREATE OR REPLACE FUNCTION assign_detection_run()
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
    IF EXISTS (SELECT FROM detection_runs WHERE detection_run_id = old_run AND attempt_id IS NOT NULL) THEN
        IF NOT EXISTS (SELECT FROM detection_runs WHERE detection_run_id = old_run
                       AND camera_id IS NOT DISTINCT FROM NEW.camera_id
                       AND NEW.source_type = 'camera_cv'
                       AND NEW.source_ref = 'attempt:' || attempt_id::text || ':zone:' || NEW.zone_id) THEN
            RAISE EXCEPTION 'Invalid attempt membership';
        END IF;
        RETURN NULL;
    END IF;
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

    IF EXISTS (SELECT FROM detection_runs WHERE detection_run_id = run AND attempt_id IS NOT NULL) THEN
        RAISE EXCEPTION 'Attempt already recorded';
    END IF;

    IF run IS NULL THEN
        run := NEW.observation_id;
        IF EXISTS (SELECT 1 FROM detection_runs WHERE detection_run_id = run) THEN
            run := nextval(pg_get_serial_sequence('occupancy_observations', 'observation_id'));
        END IF;
        INSERT INTO detection_runs (detection_run_id,camera_id,observed_at) VALUES (run, camera, NEW.observed_at);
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
