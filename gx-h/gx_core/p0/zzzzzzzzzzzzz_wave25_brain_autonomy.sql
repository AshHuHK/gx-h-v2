-- Wave 2.5 control-plane autonomy tables: persistent prerequisite blocks and
-- auditable derived data transforms. Additive only; preserves CONTRACT_SHA.

CREATE TABLE IF NOT EXISTS p0_prerequisite_blocks (
    run_id TEXT NOT NULL,
    auth_view_digest TEXT NOT NULL,
    logical_key TEXT NOT NULL,
    context_fingerprint TEXT NOT NULL,
    last_request_sha TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    blocked INTEGER NOT NULL DEFAULT 0,
    first_event_id INTEGER,
    block_event_id INTEGER,
    receipt_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, auth_view_digest, logical_key),
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_p0_prereq_blocks_run
    ON p0_prerequisite_blocks(run_id, blocked);

CREATE TABLE IF NOT EXISTS p0_derived_transforms (
    transform_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    task_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    operation_key TEXT,
    artifact_ref TEXT NOT NULL,
    artifact_sha256 TEXT NOT NULL,
    parent_refs_json TEXT NOT NULL,
    parent_sha256s_json TEXT NOT NULL,
    script_sha256 TEXT NOT NULL,
    output_filename TEXT NOT NULL,
    media_type TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_p0_derived_transforms_run_art
    ON p0_derived_transforms(run_id, artifact_ref);
CREATE INDEX IF NOT EXISTS idx_p0_derived_transforms_scope
    ON p0_derived_transforms(run_id, scope, created_at);
