CREATE TABLE model_credentials (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    model TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'aliyun-maas',
    url TEXT NOT NULL,
    secret TEXT NOT NULL,
    key_hint TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 1,
    created_by TEXT,
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    rotated_at BIGINT NOT NULL
);
CREATE INDEX credential_model ON model_credentials(workspace_id, model, active);
CREATE TABLE model_breakers (
    model TEXT PRIMARY KEY,
    state TEXT NOT NULL DEFAULT 'closed' CHECK (state IN ('closed', 'open', 'half_open')),
    failures INTEGER NOT NULL DEFAULT 0,
    opened_at BIGINT NOT NULL DEFAULT 0,
    probe_until BIGINT NOT NULL DEFAULT 0,
    updated_at BIGINT NOT NULL
);
ALTER TABLE model_calls ADD COLUMN probe INTEGER NOT NULL DEFAULT 0
