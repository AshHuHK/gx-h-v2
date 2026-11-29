-- Additive dual-pool seat routing and 3-state report handoff persistence.
ALTER TABLE p0_roots ADD COLUMN pool_id TEXT;
ALTER TABLE p0_roots ADD COLUMN seat_category TEXT;

CREATE TABLE IF NOT EXISTS p0_scope_seats (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    scope TEXT NOT NULL,
    pool_id TEXT NOT NULL,
    model_provider TEXT NOT NULL,
    model TEXT NOT NULL,
    reasoning_effort TEXT NOT NULL,
    seat_category TEXT NOT NULL,
    role TEXT NOT NULL,
    multi_agent INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY(run_id, scope)
);

CREATE TABLE IF NOT EXISTS p0_task_seats (
    task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    scope TEXT NOT NULL,
    pool_id TEXT NOT NULL,
    model_provider TEXT NOT NULL,
    model TEXT NOT NULL,
    reasoning_effort TEXT NOT NULL,
    seat_category TEXT NOT NULL,
    role TEXT NOT NULL,
    multi_agent INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS p0_report_handoffs (
    report_ref TEXT PRIMARY KEY REFERENCES artifacts(artifact_ref),
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    module_instance_id TEXT NOT NULL UNIQUE REFERENCES v62_modules(module_instance_id),
    report_status TEXT NOT NULL,
    handoff_state TEXT NOT NULL CHECK(handoff_state IN ('REPORT_DELIVERED','LEAD_READ','LEAD_ADOPTED')),
    author_kind TEXT NOT NULL,
    pool_id TEXT,
    seat_category TEXT,
    provider TEXT,
    model TEXT,
    published_event_id INTEGER NOT NULL,
    wake_event_id INTEGER,
    delivered_at TEXT NOT NULL,
    read_task_id TEXT,
    read_thread_id TEXT,
    read_turn_id TEXT,
    read_event_id TEXT,
    read_at TEXT,
    adopted_decision_ref TEXT,
    adopted_event_id INTEGER,
    adopted_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_p0_report_handoffs_run ON p0_report_handoffs(run_id, handoff_state);

CREATE TABLE IF NOT EXISTS p0_report_handoff_transitions (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    report_ref TEXT NOT NULL REFERENCES artifacts(artifact_ref),
    module_instance_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('REPORT_DELIVERED','LEAD_READ','LEAD_ADOPTED')),
    event_ref TEXT,
    thread_id TEXT,
    turn_id TEXT,
    decision_ref TEXT,
    at TEXT NOT NULL,
    PRIMARY KEY(run_id, report_ref, state)
);
