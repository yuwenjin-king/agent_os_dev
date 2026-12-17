-- Temporary session loss must not advertise the previous credential as usable.
ALTER TABLE gateway_workers ADD COLUMN session_ready INTEGER NOT NULL DEFAULT 1;
CREATE INDEX gateway_session_expiry ON gateway_workers(session_id, enabled_until);
