ALTER TABLE runs ADD COLUMN probe_slot BIGINT;
CREATE UNIQUE INDEX monitor_probe_slot ON runs(probe_slot) WHERE probe_slot IS NOT NULL;
CREATE TABLE monitor_receipts (
    minute BIGINT PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    created_at BIGINT NOT NULL
);
