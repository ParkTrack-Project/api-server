DROP TRIGGER feedback_set_detection_run ON detection_feedback;
DROP FUNCTION set_feedback_detection_run();
DROP INDEX idx_feedback_error_time;
DROP INDEX idx_feedback_rating_time;
DROP INDEX idx_feedback_latest;

-- Restore the old observation FK. If the original observation disappeared,
-- retain its feedback on a remaining observation of the same run when possible.
UPDATE detection_feedback f SET detection_run_id = (
    SELECT min(observation_id) FROM occupancy_observations o
    WHERE o.canonical_detection_run_id = f.canonical_detection_run_id
)
WHERE NOT EXISTS (SELECT 1 FROM occupancy_observations o WHERE o.observation_id = f.detection_run_id)
  AND EXISTS (SELECT 1 FROM occupancy_observations o WHERE o.canonical_detection_run_id = f.canonical_detection_run_id);
DELETE FROM detection_feedback f
WHERE NOT EXISTS (SELECT 1 FROM occupancy_observations o WHERE o.observation_id = f.detection_run_id);
ALTER TABLE detection_feedback ADD CONSTRAINT detection_feedback_detection_run_id_fkey
    FOREIGN KEY (detection_run_id) REFERENCES occupancy_observations(observation_id) ON DELETE CASCADE;
ALTER TABLE detection_feedback DROP COLUMN canonical_detection_run_id;

DROP TRIGGER occupancy_assign_detection_run ON occupancy_observations;
DROP FUNCTION assign_detection_run();
DROP FUNCTION detection_artifact(JSONB, TEXT);
DROP INDEX idx_camera_observation_history;
ALTER TABLE occupancy_observations DROP COLUMN canonical_detection_run_id;
DROP TABLE detection_run_keys;
DROP TABLE detection_runs;
