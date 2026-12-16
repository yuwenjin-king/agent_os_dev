-- M3.1 reliability schema: request replay compatibility, workspace session
-- authorization, explicitly scoped circuit breakers, tool charges and
-- platform-admin separation.

CREATE TABLE IF NOT EXISTS tool_charges (
    call_id TEXT PRIMARY KEY REFERENCES tool_calls(id),
    workspace_id TEXT NOT NULL,
    run_id TEXT,
    day TEXT NOT NULL,
    cents INTEGER NOT NULL,
    settled INTEGER NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL
);
CREATE INDEX tool_charge_day ON tool_charges(workspace_id, day);

ALTER TABLE workspaces ADD COLUMN allow_session INTEGER NOT NULL DEFAULT 0;
UPDATE workspaces SET allow_session=1 WHERE id='default';

ALTER TABLE users ADD COLUMN platform_admin INTEGER NOT NULL DEFAULT 0;
UPDATE users SET platform_admin=1 WHERE workspace_id='default' AND role='admin';

ALTER TABLE model_breakers RENAME TO model_breakers_legacy;
CREATE TABLE model_breakers (
    workspace_id TEXT NOT NULL DEFAULT 'default',
    provider TEXT NOT NULL DEFAULT '*',
    route TEXT NOT NULL DEFAULT '*',
    model TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'closed' CHECK (state IN ('closed', 'open', 'half_open')),
    failures INTEGER NOT NULL DEFAULT 0,
    opened_at BIGINT NOT NULL DEFAULT 0,
    probe_until BIGINT NOT NULL DEFAULT 0,
    updated_at BIGINT NOT NULL,
    PRIMARY KEY(workspace_id, provider, route, model)
);
INSERT INTO model_breakers(workspace_id,provider,route,model,state,failures,opened_at,probe_until,updated_at)
    SELECT 'default','*','*',model,state,failures,opened_at,probe_until,updated_at FROM model_breakers_legacy;
DROP TABLE model_breakers_legacy;
