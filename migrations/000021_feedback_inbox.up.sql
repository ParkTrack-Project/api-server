ALTER TABLE detection_feedback ADD COLUMN deleted_at TIMESTAMPTZ;
CREATE TABLE detection_feedback_reads (
    feedback_id INTEGER NOT NULL REFERENCES detection_feedback(feedback_id) ON DELETE CASCADE,
    reader_user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    read_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (feedback_id, reader_user_id)
);
CREATE INDEX idx_detection_feedback_reads_reader ON detection_feedback_reads(reader_user_id, feedback_id);
