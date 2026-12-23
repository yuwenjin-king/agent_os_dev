-- Workspace-scoped configurable data sources (RSS/Atom, JSON API, AI_Sales).
CREATE TABLE data_sources (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    key TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('rss', 'json_api', 'ai_sales')),
    url TEXT NOT NULL,
    link_pattern TEXT NOT NULL DEFAULT '',
    config TEXT NOT NULL DEFAULT '{}',
    auth_header TEXT NOT NULL DEFAULT '',
    secret TEXT NOT NULL DEFAULT '',
    key_hint TEXT NOT NULL DEFAULT '',
    keywords TEXT NOT NULL DEFAULT '[]',
    enabled INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 1,
    created_by TEXT,
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    UNIQUE(workspace_id, key)
);
CREATE INDEX data_sources_workspace ON data_sources(workspace_id, enabled, key);
