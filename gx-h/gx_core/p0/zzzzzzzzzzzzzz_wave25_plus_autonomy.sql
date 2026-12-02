-- Wave 2.5+ control-plane autonomy tables: revisable Lead working plans and
-- cross-brain module guidance requests/replies. Additive only; preserves CONTRACT_SHA.

CREATE TABLE IF NOT EXISTS p0_working_plans (
    run_id TEXT NOT NULL,
    goal_version INTEGER NOT NULL,
    plan_version INTEGER NOT NULL DEFAULT 1,
    items_json TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    event_id INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, goal_version),
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS p0_module_guidance (
    guidance_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    module_instance_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    round_index INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'REPLIED', 'CANCELLED')),
    requester_task_id TEXT NOT NULL,
    requester_thread_id TEXT NOT NULL,
    requester_turn_id TEXT NOT NULL,
    requester_call_id TEXT NOT NULL,
    requester_pool_id TEXT,
    previous_root_json TEXT,
    reason TEXT NOT NULL,
    options_json TEXT NOT NULL DEFAULT '[]',
    artifact_refs_json TEXT NOT NULL DEFAULT '[]',
    operation_key TEXT,
    request_event_id INTEGER,
    reply_message TEXT,
    reply_attachments_json TEXT NOT NULL DEFAULT '[]',
    reply_thread_id TEXT,
    reply_turn_id TEXT,
    reply_call_id TEXT,
    reply_event_id INTEGER,
    continuation_task_id TEXT,
    continuation_mode TEXT,
    fallback_reason TEXT,
    resumed_thread_id TEXT,
    resumed_event_id INTEGER,
    created_at TEXT NOT NULL,
    replied_at TEXT,
    resumed_at TEXT,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE,
    FOREIGN KEY (module_instance_id) REFERENCES v62_modules(module_instance_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_p0_module_guidance_run_status
    ON p0_module_guidance(run_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_p0_module_guidance_module_status
    ON p0_module_guidance(module_instance_id, status);
