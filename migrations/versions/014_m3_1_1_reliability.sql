-- M3.1.1 reliability follow-up: explicit idempotency scoping, one cost
-- accounting path, per-worker heartbeats and platform-admin provenance.

ALTER TABLE requests ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE requests ADD COLUMN raw_key TEXT;
ALTER TABLE requests ADD COLUMN conflicted INTEGER NOT NULL DEFAULT 0;
CREATE UNIQUE INDEX request_scope ON requests(workspace_id, raw_key) WHERE conflicted=0;

CREATE TABLE IF NOT EXISTS cost_entries (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    run_id TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('task', 'tool')),
    ref TEXT NOT NULL,
    day TEXT NOT NULL,
    cents INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'held', 'settled', 'released')),
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    UNIQUE(kind, ref)
);
CREATE INDEX IF NOT EXISTS cost_entry_day ON cost_entries(workspace_id, day);
CREATE INDEX IF NOT EXISTS cost_entry_run ON cost_entries(run_id);

CREATE TABLE IF NOT EXISTS gateway_workers (
    worker_id TEXT PRIMARY KEY,
    heartbeat BIGINT NOT NULL,
    enabled_until BIGINT NOT NULL,
    daily_limit INTEGER NOT NULL,
    session_id TEXT
);
CREATE INDEX IF NOT EXISTS gateway_worker_heartbeat ON gateway_workers(heartbeat);

ALTER TABLE users ADD COLUMN platform_admin_source TEXT NOT NULL DEFAULT '';
