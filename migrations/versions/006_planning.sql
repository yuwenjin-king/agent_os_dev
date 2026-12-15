ALTER TABLE model_calls ADD COLUMN phase TEXT NOT NULL DEFAULT 'compose'
    CHECK (phase IN ('plan', 'adjust', 'compose'));
