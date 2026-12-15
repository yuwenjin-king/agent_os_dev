CREATE TABLE schedules (
    id TEXT PRIMARY KEY,
    agent_version TEXT NOT NULL REFERENCES agent_versions(id),
    cron TEXT NOT NULL,
    zone TEXT NOT NULL,
    delivery TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 1,
    next_at BIGINT NOT NULL,
    created_at BIGINT NOT NULL
);
ALTER TABLE runs ADD COLUMN delivery TEXT NOT NULL DEFAULT 'draft';
ALTER TABLE runs ADD COLUMN schedule_id TEXT REFERENCES schedules(id);
ALTER TABLE runs ADD COLUMN due_at BIGINT;
ALTER TABLE runs ADD COLUMN retry_at BIGINT NOT NULL DEFAULT 0;
ALTER TABLE runs ADD COLUMN retries INTEGER NOT NULL DEFAULT 0;
ALTER TABLE runs ADD COLUMN dispatch INTEGER NOT NULL DEFAULT 0;
ALTER TABLE runs ADD COLUMN dispatched_at BIGINT NOT NULL DEFAULT 0;
CREATE UNIQUE INDEX schedule_trigger ON runs(schedule_id, due_at);
CREATE TABLE triggers (
    schedule_id TEXT NOT NULL REFERENCES schedules(id),
    due_at BIGINT NOT NULL,
    status TEXT NOT NULL,
    run_id TEXT REFERENCES runs(id),
    PRIMARY KEY(schedule_id,due_at)
);
CREATE TABLE approvals (
    run_id TEXT PRIMARY KEY REFERENCES runs(id),
    fingerprint TEXT NOT NULL,
    expires BIGINT NOT NULL,
    decision TEXT,
    reason TEXT,
    decided_at BIGINT
);
CREATE TABLE actions (
    run_id TEXT PRIMARY KEY REFERENCES runs(id),
    fingerprint TEXT NOT NULL,
    state TEXT NOT NULL,
    receipt TEXT,
    updated_at BIGINT NOT NULL
);
CREATE TABLE mock_inbox (
    run_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    receipt TEXT NOT NULL UNIQUE
);
CREATE TABLE ledger (
    run_id TEXT PRIMARY KEY REFERENCES runs(id),
    day TEXT NOT NULL,
    cents INTEGER NOT NULL,
    settled INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX daily_spend ON ledger(day);
CREATE TABLE controls (id INTEGER PRIMARY KEY, stopped INTEGER NOT NULL, revision INTEGER NOT NULL);
INSERT INTO controls VALUES (1,0,1);
