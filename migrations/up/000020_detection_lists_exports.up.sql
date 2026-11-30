CREATE TABLE detection_lists (
    list_id SERIAL PRIMARY KEY,
    owner_user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    name VARCHAR(100) NOT NULL CHECK (char_length(name) >= 1),
    description VARCHAR(2000),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_detection_lists_owner_updated ON detection_lists(owner_user_id, updated_at, list_id);

CREATE TABLE detection_list_items (
    list_id INTEGER NOT NULL REFERENCES detection_lists(list_id) ON DELETE CASCADE,
    detection_run_id INTEGER NOT NULL REFERENCES detection_runs(detection_run_id),
    added_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (list_id, detection_run_id)
);
CREATE INDEX idx_detection_list_items_added ON detection_list_items(list_id, added_at, detection_run_id);

CREATE TABLE detection_exports (
    export_id SERIAL PRIMARY KEY,
    -- Retain the ID after list deletion for out-of-transaction storage cleanup.
    list_id INTEGER NOT NULL,
    created_by_user_id INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    status VARCHAR(16) NOT NULL CHECK (status IN ('queued', 'processing', 'completed', 'failed', 'expired')),
    parameters JSONB NOT NULL,
    list_name VARCHAR(100) NOT NULL,
    total_detections INTEGER NOT NULL,
    processed_detections INTEGER NOT NULL DEFAULT 0,
    skipped_detections INTEGER NOT NULL DEFAULT 0,
    storage_key TEXT,
    size_bytes BIGINT,
    error_code VARCHAR(64),
    error_message TEXT,
    failed_detection_run_id INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    cleanup_after TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_detection_exports_list_created ON detection_exports(list_id, created_at, export_id);
CREATE INDEX idx_detection_exports_queue ON detection_exports(status, created_at, export_id)
    WHERE status IN ('queued', 'processing');
CREATE INDEX idx_detection_exports_user_pending ON detection_exports(created_by_user_id)
    WHERE status IN ('queued', 'processing');
CREATE INDEX idx_detection_exports_expiry ON detection_exports(expires_at) WHERE status = 'completed';
CREATE INDEX idx_detection_exports_storage_cleanup ON detection_exports(cleanup_after, export_id)
    WHERE storage_key IS NOT NULL AND status IN ('failed', 'expired');

CREATE TABLE detection_export_items (
    export_id INTEGER NOT NULL REFERENCES detection_exports(export_id) ON DELETE CASCADE,
    detection_run_id INTEGER NOT NULL REFERENCES detection_runs(detection_run_id),
    PRIMARY KEY (export_id, detection_run_id)
);

CREATE FUNCTION cancel_detection_list_exports()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    UPDATE detection_exports SET status = 'failed', finished_at = now(),
        error_code = 'list_deleted', error_message = 'Detection list was deleted'
    WHERE list_id = OLD.list_id AND status IN ('queued', 'processing');
    UPDATE detection_exports SET status = 'expired'
    WHERE list_id = OLD.list_id AND status = 'completed';
    RETURN NULL;
END;
$$;

CREATE TRIGGER detection_lists_cancel_exports AFTER DELETE ON detection_lists
FOR EACH ROW EXECUTE FUNCTION cancel_detection_list_exports();
