-- M4 derived indexes use immutable artifacts; metadata/activation remain authoritative here.
ALTER TABLE files ADD COLUMN support_status TEXT NOT NULL DEFAULT 'unknown';
UPDATE files SET support_status=CASE WHEN status='valid' THEN 'supported' ELSE 'unknown' END;
ALTER TABLE index_jobs ADD COLUMN operation_id TEXT REFERENCES operations(id);
CREATE TABLE index_requests (
    operation_id TEXT PRIMARY KEY REFERENCES operations(id),
    source_id TEXT NOT NULL REFERENCES sources(id),
    request_hash TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1))
) STRICT;
CREATE INDEX index_jobs_operation ON index_jobs(operation_id);
