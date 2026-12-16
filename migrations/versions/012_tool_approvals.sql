CREATE TABLE tool_approvals (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    tool_id TEXT NOT NULL REFERENCES tools(id),
    tool_version TEXT NOT NULL,
    tool_revision INTEGER NOT NULL,
    run_id TEXT,
    request_digest TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (state IN ('PENDING', 'APPROVED', 'REJECTED', 'CONSUMED', 'REVOKED', 'EXPIRED')),
    created_by TEXT,
    created_at BIGINT NOT NULL,
    expires_at BIGINT NOT NULL,
    decided_by TEXT,
    decided_at BIGINT,
    reason TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX tool_approval_ws ON tool_approvals(workspace_id, created_at DESC);
CREATE INDEX tool_approval_tool ON tool_approvals(tool_id, state);
ALTER TABLE tool_calls ADD COLUMN approval_id TEXT REFERENCES tool_approvals(id);
CREATE UNIQUE INDEX tool_call_approval ON tool_calls(approval_id) WHERE approval_id IS NOT NULL;
