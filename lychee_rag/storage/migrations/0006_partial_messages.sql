-- Preserve all M2 columns and statuses while allowing finalized partial output.
CREATE TABLE messages_m3 (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    run_id TEXT REFERENCES backend_runs(id),
    turn_id TEXT REFERENCES turns(id),
    role TEXT NOT NULL CHECK (role IN ('user','assistant','system','tool')),
    content_ref TEXT REFERENCES content_blobs(id),
    content_blocks_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL CHECK (status IN ('created','completed','interrupted','partial')),
    created_at TEXT NOT NULL,
    completed_seq INTEGER,
    CHECK (json_valid(content_blocks_json))
) STRICT;
INSERT INTO messages_m3 SELECT * FROM messages;
DROP TABLE messages;
ALTER TABLE messages_m3 RENAME TO messages;
CREATE INDEX messages_session_sequence ON messages(session_id, completed_seq, id);
