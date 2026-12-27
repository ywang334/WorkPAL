-- Import policy is separate from the v1/v2 canonical Session projection.
CREATE TABLE dataset_imports (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    package_hash TEXT NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('local_backup','share_redacted')),
    mapping_json TEXT NOT NULL CHECK(json_valid(mapping_json)),
    provenance_json TEXT NOT NULL CHECK(json_valid(provenance_json)),
    created_at TEXT NOT NULL,
    UNIQUE(project_id, package_hash)
) STRICT;
CREATE TABLE dataset_sessions (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id),
    import_id TEXT NOT NULL REFERENCES dataset_imports(id),
    policy TEXT NOT NULL CHECK(policy IN ('pending_mapping','read_only_import','restored'))
) STRICT;
