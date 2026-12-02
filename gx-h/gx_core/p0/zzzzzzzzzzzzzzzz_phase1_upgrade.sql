-- Phase 1 upgrade additive tables:
-- 1. Three-layer scientific verification receipts bound to final published output SHAs.
-- 2. Per-(member_id, structure_sha256, downstream_purpose) consumption eligibility records
--    for full-path downstream gating (named port, default result_ref, direct artifact_id, cache reuse).
-- Additive only; preserves CONTRACT_DIGEST / CONTRACT_SHA byte-for-byte.

CREATE TABLE IF NOT EXISTS p0_sci_verification_receipts (
    job_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    capability TEXT NOT NULL,
    receipt_artifact_ref TEXT,
    receipt_sha256 TEXT NOT NULL,
    overall_scientific_verdict TEXT NOT NULL CHECK (
        overall_scientific_verdict IN (
            'VERIFIED',
            'BACKBONE_ONLY_VERIFIED',
            'REJECTED',
            'CONTRADICTED',
            'UNASSESSED'
        )
    ),
    schema_valid INTEGER NOT NULL DEFAULT 1,
    chiral_inversion_count INTEGER NOT NULL DEFAULT 0,
    receptor_mutation_count INTEGER NOT NULL DEFAULT 0,
    operator_version TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_p0_sci_receipts_run
    ON p0_sci_verification_receipts(run_id, overall_scientific_verdict);

CREATE TABLE IF NOT EXISTS p0_consumption_eligibility (
    run_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    structure_sha256 TEXT NOT NULL,
    downstream_purpose TEXT NOT NULL,
    job_id TEXT NOT NULL,
    artifact_ref TEXT,
    output_name TEXT,
    cohort_artifact_ref TEXT,
    eligibility_status TEXT NOT NULL CHECK (
        eligibility_status IN (
            'ELIGIBLE',
            'BACKBONE_ONLY_ELIGIBLE',
            'INELIGIBLE_REJECTED',
            'INELIGIBLE_CONTRADICTED',
            'INELIGIBLE_UNASSESSED'
        )
    ),
    reason TEXT NOT NULL,
    receipt_artifact_ref TEXT,
    receipt_sha256 TEXT,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (run_id, member_id, structure_sha256, downstream_purpose),
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_p0_elig_artifact
    ON p0_consumption_eligibility(run_id, artifact_ref);
CREATE INDEX IF NOT EXISTS idx_p0_elig_sha
    ON p0_consumption_eligibility(run_id, structure_sha256);
CREATE INDEX IF NOT EXISTS idx_p0_elig_job
    ON p0_consumption_eligibility(run_id, job_id);
CREATE INDEX IF NOT EXISTS idx_p0_elig_cohort
    ON p0_consumption_eligibility(run_id, cohort_artifact_ref);
