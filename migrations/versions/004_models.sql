ALTER TABLE runs ADD COLUMN model TEXT NOT NULL DEFAULT 'mock';
ALTER TABLE runs ADD COLUMN fallback INTEGER NOT NULL DEFAULT 0;
ALTER TABLE schedules ADD COLUMN model TEXT NOT NULL DEFAULT 'mock';
ALTER TABLE schedules ADD COLUMN fallback INTEGER NOT NULL DEFAULT 0;
CREATE TABLE gateway_status (
    id INTEGER PRIMARY KEY,
    heartbeat BIGINT NOT NULL,
    enabled_until BIGINT NOT NULL,
    daily_limit INTEGER NOT NULL
);
CREATE TABLE model_calls (
    run_id TEXT NOT NULL REFERENCES runs(id),
    attempt INTEGER NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL,
    day TEXT NOT NULL,
    started_at BIGINT NOT NULL,
    elapsed_ms BIGINT,
    http_status INTEGER,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    reserved INTEGER NOT NULL,
    claims TEXT,
    PRIMARY KEY(run_id,attempt)
);
CREATE INDEX model_day ON model_calls(day,model);
ALTER TABLE gateway_status ADD COLUMN session_id TEXT;
ALTER TABLE runs ADD COLUMN session_id TEXT;
ALTER TABLE schedules ADD COLUMN session_id TEXT;
