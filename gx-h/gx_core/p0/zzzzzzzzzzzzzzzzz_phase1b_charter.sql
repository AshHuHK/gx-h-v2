-- GX Phase 1B: Lightweight 5-slot pointer DesignCharter table (additive migration; immutable CONTRACT_DIGEST)

CREATE TABLE IF NOT EXISTS p0_design_charters (
    run_id TEXT PRIMARY KEY,
    charter_id TEXT NOT NULL UNIQUE,
    schema_version TEXT NOT NULL DEFAULT 'gx.design_charter/1',
    preset_id TEXT,
    comparison_mode TEXT NOT NULL CHECK (
        comparison_mode IN ('exploratory', 'preset_matched', 'novel_formal_comparison')
    ),
    target_spec_ref TEXT,
    target_spec_sha256 TEXT,
    evaluation_criteria_ref TEXT,
    evaluation_criteria_sha256 TEXT,
    chemistry_and_scope_json TEXT NOT NULL,
    operator_versions_json TEXT NOT NULL,
    comparison_intent_json TEXT NOT NULL,
    diff_confirmed INTEGER NOT NULL DEFAULT 1,
    archived_at TEXT,
    archive_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_p0_design_charters_preset
    ON p0_design_charters(preset_id, comparison_mode);
