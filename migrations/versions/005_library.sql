CREATE TABLE research_library (
    url_hash TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    source TEXT NOT NULL,
    fact TEXT NOT NULL,
    mode TEXT NOT NULL,
    published_at BIGINT NOT NULL,
    run_id TEXT NOT NULL REFERENCES runs(id)
);
CREATE INDEX library_date ON research_library(published_at DESC);
