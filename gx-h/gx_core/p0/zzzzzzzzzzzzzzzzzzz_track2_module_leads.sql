-- Track 2: Stage Module Leads (L1), Consultation Workers (L2), thread continuity, and child report wakes.
CREATE TABLE IF NOT EXISTS p0_module_hierarchy (
    module_instance_id TEXT PRIMARY KEY REFERENCES v62_modules(module_instance_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL,
    parent_module_instance_id TEXT REFERENCES v62_modules(module_instance_id) ON DELETE CASCADE,
    parent_scope TEXT NOT NULL DEFAULT 'run',
    depth INTEGER NOT NULL DEFAULT 1 CHECK (depth BETWEEN 1 AND 2),
    module_role TEXT NOT NULL DEFAULT 'stage_lead',
    deliverable_stage TEXT,
    consultation_kind TEXT,
    last_thread_id TEXT,
    last_pool_id TEXT,
    last_root_key TEXT,
    previous_root_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_p0_module_hierarchy_parent
    ON p0_module_hierarchy(run_id, parent_module_instance_id, depth);

CREATE TABLE IF NOT EXISTS p0_module_child_wakes (
    run_id TEXT NOT NULL,
    parent_module_instance_id TEXT NOT NULL REFERENCES v62_modules(module_instance_id) ON DELETE CASCADE,
    child_module_instance_id TEXT NOT NULL REFERENCES v62_modules(module_instance_id) ON DELETE CASCADE,
    child_status TEXT NOT NULL,
    report_ref TEXT,
    event_id INTEGER NOT NULL,
    has_counterevidence INTEGER NOT NULL DEFAULT 0,
    counterevidence_escalated_to_run INTEGER NOT NULL DEFAULT 0,
    delivered_to_parent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, parent_module_instance_id, child_module_instance_id)
);

CREATE INDEX IF NOT EXISTS idx_p0_module_child_wakes_parent
    ON p0_module_child_wakes(run_id, parent_module_instance_id, event_id);
