CREATE TABLE agents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    current_version INTEGER NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL
);
CREATE TABLE agent_versions (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    number INTEGER NOT NULL,
    config TEXT NOT NULL,
    trial_id TEXT,
    created_at BIGINT NOT NULL,
    UNIQUE(agent_id, number)
);
CREATE TABLE runs (
    id TEXT PRIMARY KEY,
    agent_version TEXT REFERENCES agent_versions(id),
    config TEXT NOT NULL,
    scenario TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    generation INTEGER NOT NULL DEFAULT 0,
    lease_until BIGINT NOT NULL DEFAULT 0,
    checkpoint TEXT NOT NULL DEFAULT '{}',
    error TEXT
);
CREATE INDEX run_queue ON runs(status, lease_until, created_at);
CREATE INDEX run_history ON runs(created_at, id);
CREATE TABLE steps (
    run_id TEXT NOT NULL REFERENCES runs(id),
    ordinal INTEGER NOT NULL,
    stage TEXT NOT NULL,
    summary TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    PRIMARY KEY(run_id, ordinal)
);
CREATE TABLE artifacts (
    run_id TEXT PRIMARY KEY REFERENCES runs(id),
    body TEXT NOT NULL,
    sha256 TEXT NOT NULL
);
CREATE TABLE requests (
    key TEXT PRIMARY KEY,
    digest TEXT NOT NULL,
    result TEXT NOT NULL
);
