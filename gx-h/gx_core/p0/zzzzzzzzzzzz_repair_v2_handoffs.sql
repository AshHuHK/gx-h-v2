-- Additive Repair 2: 4-fact cross-brain handoff accounting and branch-adopted version registry.

CREATE TABLE IF NOT EXISTS p0_report_handoff_facts (
    fact_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    report_ref TEXT NOT NULL REFERENCES artifacts(artifact_ref),
    module_instance_id TEXT NOT NULL,
    fact_kind TEXT NOT NULL CHECK(fact_kind IN ('summary_delivered','explicit_body_read','decision_cited','action_materialized')),
    fact_key TEXT NOT NULL,
    actor_kind TEXT NOT NULL, -- 'lead' | 'native_subagent' | 'module' | 'system'
    actor_id TEXT,            -- thread_id or child_id
    pool_id TEXT,
    thread_id TEXT,
    turn_id TEXT,
    task_id TEXT,
    call_id TEXT,
    decision_ref TEXT,
    artifact_ref TEXT,
    artifact_sha256 TEXT,
    read_scope TEXT,          -- 'full' | 'partial' | 'summary' | NULL
    page_range_json TEXT,     -- {"offset":..., "bytes":..., "endpoint_offset":..., "eof":...}
    action_kind TEXT,         -- 'job_admitted' | 'module_opened' | 'branch_revision' | 'decision_stop' | 'decision_reject' | 'decision_keep_unknown'
    action_ref TEXT,
    detail_json TEXT,
    at TEXT NOT NULL,
    UNIQUE(run_id, report_ref, fact_kind, fact_key)
);

CREATE INDEX IF NOT EXISTS idx_p0_handoff_facts_run ON p0_report_handoff_facts(run_id, report_ref, fact_kind);

CREATE TABLE IF NOT EXISTS p0_branch_adopted_versions (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    branch_id TEXT NOT NULL,
    artifact_role TEXT NOT NULL, -- 'target_spec' | 'candidate_cohort' | 'evaluation_criteria'
    artifact_ref TEXT NOT NULL REFERENCES artifacts(artifact_ref),
    artifact_sha256 TEXT NOT NULL,
    decision_ref TEXT NOT NULL,
    event_id INTEGER NOT NULL,
    adopted_at TEXT NOT NULL,
    PRIMARY KEY(run_id, branch_id, artifact_role)
);
