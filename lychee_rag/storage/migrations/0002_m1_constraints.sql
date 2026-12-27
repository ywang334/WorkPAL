-- M1 candidate merge and lookup constraints.

CREATE UNIQUE INDEX candidates_file_identity
ON candidates(session_id, file_id, version)
WHERE file_id IS NOT NULL;

CREATE UNIQUE INDEX candidates_directory_identity
ON candidates(session_id, directory_source_id, directory_path)
WHERE directory_path IS NOT NULL;

CREATE INDEX workspace_items_active_lookup
ON workspace_items(workspace_id, resource_type, removed_at);

CREATE INDEX candidates_session_created
ON candidates(session_id, created_at, id);

CREATE INDEX read_receipts_session_created
ON read_receipts(session_id, created_at, id);
