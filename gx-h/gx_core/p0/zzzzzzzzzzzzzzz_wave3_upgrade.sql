-- Wave 3 integrated upgrade additive tables (formal version routing receipts,
-- persistent single per-run async closeout audit ticket, and explicit retry links).
-- Additive only; preserves CONTRACT_DIGEST / CONTRACT_SHA byte-for-byte.

CREATE TABLE IF NOT EXISTS p0_node_routing_receipts (
    node_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    requested_capability TEXT NOT NULL,
    resolved_capability TEXT NOT NULL,
    resolution_source TEXT NOT NULL,
    gap_report_json TEXT,
    recorded_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_p0_node_routing_receipts_run
    ON p0_node_routing_receipts(run_id, resolved_capability);

CREATE TABLE IF NOT EXISTS p0_async_closeout_audits (
    run_id TEXT PRIMARY KEY,
    audit_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (
        status IN ('QUEUED', 'RUNNING', 'COMPLETED', 'TIMED_OUT', 'STALE', 'SKIPPED_TEMPLATE_ONLY')
    ),
    trigger_event_id INTEGER,
    trigger_kind TEXT NOT NULL,
    draft_version TEXT NOT NULL,
    evidence_table_digest TEXT NOT NULL,
    audit_module_id TEXT,
    seat_category TEXT NOT NULL DEFAULT 'evidence_audit',
    actionable_comment_json TEXT,
    model_calls INTEGER NOT NULL DEFAULT 0,
    close_calls INTEGER NOT NULL DEFAULT 0,
    telemetry_purpose TEXT NOT NULL DEFAULT 'async_closeout_audit',
    created_at TEXT NOT NULL,
    completed_at TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS p0_node_retry_links (
    node_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    retry_of_node_id TEXT NOT NULL,
    retry_of_job_id TEXT,
    recovery_kind TEXT NOT NULL,
    transform_macro_id TEXT,
    chain_integrity_verified INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_p0_node_retry_links_run
    ON p0_node_retry_links(run_id, retry_of_node_id);
