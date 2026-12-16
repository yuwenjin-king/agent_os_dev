CREATE TABLE memory_documents (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    title TEXT NOT NULL,
    source TEXT NOT NULL,
    source_ref TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT,
    created_at BIGINT NOT NULL,
    expires_at BIGINT NOT NULL
);
CREATE INDEX memory_document_ws ON memory_documents(workspace_id, expires_at);
CREATE TABLE memory_chunks (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES memory_documents(id),
    workspace_id TEXT NOT NULL DEFAULT 'default',
    ordinal INTEGER NOT NULL,
    content TEXT NOT NULL,
    embedding TEXT NOT NULL,
    created_at BIGINT NOT NULL
);
CREATE INDEX memory_chunk_ws ON memory_chunks(workspace_id, document_id)
