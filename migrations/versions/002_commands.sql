CREATE TABLE commands (
    request_key TEXT PRIMARY KEY REFERENCES requests(key),
    run_id TEXT NOT NULL REFERENCES runs(id),
    action TEXT NOT NULL,
    reason TEXT NOT NULL,
    target_run TEXT NOT NULL REFERENCES runs(id),
    created_at BIGINT NOT NULL
);
