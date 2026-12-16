CREATE TABLE workspaces (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at BIGINT NOT NULL
);
INSERT INTO workspaces(id, name, created_at) VALUES ('default', '默认工作区', 0);
CREATE TABLE users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT 'default' REFERENCES workspaces(id),
    role TEXT NOT NULL CHECK (role IN ('admin', 'operator', 'viewer')),
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at BIGINT NOT NULL
);
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    workspace_id TEXT NOT NULL,
    role TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    expires_at BIGINT NOT NULL
);
CREATE INDEX session_user_idx ON sessions(user_id);
CREATE TABLE audit_log (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    request_id TEXT,
    created_at BIGINT NOT NULL
);
CREATE INDEX audit_time ON audit_log(created_at DESC);
ALTER TABLE agents ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE runs ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE runs ADD COLUMN created_by TEXT;
ALTER TABLE runs ADD COLUMN credential_id TEXT;
ALTER TABLE schedules ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE schedules ADD COLUMN created_by TEXT;
ALTER TABLE schedules ADD COLUMN credential_id TEXT;
ALTER TABLE research_library ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default';
CREATE INDEX agent_workspace ON agents(workspace_id);
CREATE INDEX run_workspace ON runs(workspace_id, created_at DESC);
CREATE INDEX schedule_workspace ON schedules(workspace_id);
CREATE INDEX library_workspace ON research_library(workspace_id, published_at DESC)
