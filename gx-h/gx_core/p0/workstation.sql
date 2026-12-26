CREATE TABLE IF NOT EXISTS workspace_steps (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    op_id TEXT NOT NULL,
    request_sha TEXT NOT NULL,
    activity_ref TEXT NOT NULL REFERENCES artifacts(artifact_ref),
    node_id TEXT,
    generation INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, op_id)
);

CREATE INDEX IF NOT EXISTS idx_workspace_steps_node
    ON workspace_steps(run_id, node_id);

CREATE TABLE IF NOT EXISTS workspace_edges (
    dst_run TEXT NOT NULL REFERENCES runs(run_id),
    dst_ref TEXT NOT NULL REFERENCES artifacts(artifact_ref),
    relation TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    src_run TEXT NOT NULL,
    src_ref TEXT NOT NULL,
    src_sha TEXT,
    locator TEXT,
    PRIMARY KEY (dst_run, dst_ref, relation, ordinal)
);

CREATE INDEX IF NOT EXISTS idx_workspace_edges_src
    ON workspace_edges(src_run, src_ref);

CREATE TABLE IF NOT EXISTS workspace_seat_ids (
    seat_key TEXT PRIMARY KEY,
    uid INTEGER NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
