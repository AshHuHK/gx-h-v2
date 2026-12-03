-- Phase 1C-2 additive migration: append-only monotonic eligibility ledger & filtered-view provenance.
-- Preserves every historical evaluation record, criteria_sha256, reason, receipt_artifact_ref,
-- and settlement_event_id so later runs can never overwrite or erase prior CONTRADICTED/REJECTED evidence.

CREATE TABLE IF NOT EXISTS p0_consumption_eligibility_log (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    structure_sha256 TEXT NOT NULL,
    criteria_sha256 TEXT NOT NULL DEFAULT '',
    downstream_purpose TEXT NOT NULL,
    job_id TEXT NOT NULL,
    artifact_ref TEXT,
    output_name TEXT,
    cohort_artifact_ref TEXT,
    eligibility_status TEXT NOT NULL,
    reason TEXT NOT NULL,
    missing_dimensions_json TEXT NOT NULL DEFAULT '[]',
    verified_dimensions_json TEXT NOT NULL DEFAULT '[]',
    receipt_artifact_ref TEXT,
    receipt_sha256 TEXT,
    settlement_event_id INTEGER NOT NULL DEFAULT 0,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_p0_elig_log_lookup
    ON p0_consumption_eligibility_log(run_id, downstream_purpose, structure_sha256, settlement_event_id);

CREATE INDEX IF NOT EXISTS idx_p0_elig_log_art
    ON p0_consumption_eligibility_log(run_id, downstream_purpose, artifact_ref, cohort_artifact_ref);

CREATE INDEX IF NOT EXISTS idx_p0_elig_log_job
    ON p0_consumption_eligibility_log(run_id, downstream_purpose, job_id, settlement_event_id);
