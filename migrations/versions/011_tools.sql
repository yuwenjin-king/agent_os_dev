CREATE TABLE tools (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    name TEXT NOT NULL,
    version TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    level INTEGER NOT NULL CHECK (level IN (1, 2, 3)),
    endpoint TEXT NOT NULL,
    method TEXT NOT NULL DEFAULT 'POST',
    input_schema TEXT NOT NULL DEFAULT '{}',
    output_schema TEXT NOT NULL DEFAULT '{}',
    allowed_targets TEXT NOT NULL DEFAULT '[]',
    timeout_ms INTEGER NOT NULL DEFAULT 5000,
    cost_cents INTEGER NOT NULL DEFAULT 0,
    idempotent INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 1,
    created_by TEXT,
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    UNIQUE(workspace_id, name, version)
);
CREATE TABLE tool_calls (
    id TEXT PRIMARY KEY,
    tool_id TEXT NOT NULL REFERENCES tools(id),
    workspace_id TEXT NOT NULL,
    run_id TEXT,
    idempotency_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    status TEXT NOT NULL,
    request TEXT NOT NULL,
    response TEXT,
    http_status INTEGER,
    elapsed_ms BIGINT,
    created_by TEXT,
    created_at BIGINT NOT NULL,
    UNIQUE(workspace_id, idempotency_key)
);
CREATE INDEX tool_call_time ON tool_calls(created_at DESC)
