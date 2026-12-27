-- LycheeRAG schema v1. SQLite events and projections are committed together.
-- JSON columns are validated at the boundary and constrained here where practical.

CREATE TABLE projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    settings_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    CHECK (json_valid(settings_json))
) STRICT;

CREATE TABLE sources (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    display_name TEXT NOT NULL,
    root_path TEXT NOT NULL,
    path_key TEXT NOT NULL,
    scan_generation INTEGER NOT NULL DEFAULT 0 CHECK (scan_generation >= 0),
    status TEXT NOT NULL CHECK (status IN ('pending','scanning','ready','partial','failed')),
    created_at TEXT NOT NULL,
    UNIQUE (project_id, path_key)
) STRICT;

CREATE TABLE files (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    relative_path TEXT NOT NULL,
    path_key TEXT NOT NULL,
    content_hash TEXT,
    text_hash TEXT,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    mtime_ns INTEGER NOT NULL CHECK (mtime_ns >= 0),
    media_type TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('valid','stale','missing','forbidden','unavailable')),
    scan_generation INTEGER NOT NULL DEFAULT 0 CHECK (scan_generation >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (source_id, path_key)
) STRICT;

CREATE TABLE index_generations (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('sparse','dense')),
    scan_generation INTEGER NOT NULL CHECK (scan_generation >= 0),
    spec_hash TEXT,
    status TEXT NOT NULL CHECK (status IN ('queued','running','ready','partial','failed','cancelled')),
    eligible_count INTEGER NOT NULL DEFAULT 0 CHECK (eligible_count >= 0),
    indexed_count INTEGER NOT NULL DEFAULT 0 CHECK (indexed_count >= 0),
    failed_count INTEGER NOT NULL DEFAULT 0 CHECK (failed_count >= 0),
    pending_count INTEGER NOT NULL DEFAULT 0 CHECK (pending_count >= 0),
    excluded_count INTEGER NOT NULL DEFAULT 0 CHECK (excluded_count >= 0),
    manifest_json TEXT NOT NULL DEFAULT '{}',
    is_active INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0,1)),
    created_at TEXT NOT NULL,
    activated_at TEXT,
    CHECK (json_valid(manifest_json))
) STRICT;

CREATE UNIQUE INDEX index_generations_one_active
ON index_generations(source_id, kind)
WHERE is_active = 1;

CREATE TABLE index_jobs (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    generation_id TEXT REFERENCES index_generations(id),
    kind TEXT NOT NULL CHECK (kind IN ('scan','sparse','dense')),
    status TEXT NOT NULL CHECK (status IN ('queued','running','ready','partial','failed','cancelled')),
    progress_json TEXT NOT NULL DEFAULT '{}',
    error_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (json_valid(progress_json))
) STRICT;

CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('idle','running','switching','paused','error','archived')),
    current_run_id TEXT,
    task_state_json TEXT NOT NULL DEFAULT '{}',
    parent_session_id TEXT REFERENCES sessions(id),
    parent_checkpoint_id TEXT,
    default_connector TEXT NOT NULL DEFAULT 'mock',
    epoch INTEGER NOT NULL DEFAULT 0 CHECK (epoch >= 0),
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (json_valid(task_state_json))
) STRICT;

CREATE TABLE workspaces (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL UNIQUE REFERENCES sessions(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    file_capacity INTEGER NOT NULL DEFAULT 20 CHECK (file_capacity >= 0),
    session_capacity INTEGER NOT NULL DEFAULT 5 CHECK (session_capacity >= 0),
    max_read_chars INTEGER NOT NULL DEFAULT 400000 CHECK (max_read_chars >= 0),
    max_file_read_chars INTEGER NOT NULL DEFAULT 300000 CHECK (max_file_read_chars >= 0),
    max_session_read_chars INTEGER NOT NULL DEFAULT 100000 CHECK (max_session_read_chars >= 0),
    max_tool_calls INTEGER NOT NULL DEFAULT 200 CHECK (max_tool_calls >= 0),
    max_retrieval_calls INTEGER NOT NULL DEFAULT 30 CHECK (max_retrieval_calls >= 0),
    max_response_chars INTEGER NOT NULL DEFAULT 12000 CHECK (max_response_chars > 0),
    tool_timeout_seconds INTEGER NOT NULL DEFAULT 15 CHECK (tool_timeout_seconds > 0),
    read_chars_used INTEGER NOT NULL DEFAULT 0 CHECK (read_chars_used >= 0),
    file_read_chars_used INTEGER NOT NULL DEFAULT 0 CHECK (file_read_chars_used >= 0),
    session_read_chars_used INTEGER NOT NULL DEFAULT 0 CHECK (session_read_chars_used >= 0),
    tool_calls_used INTEGER NOT NULL DEFAULT 0 CHECK (tool_calls_used >= 0),
    retrieval_calls_used INTEGER NOT NULL DEFAULT 0 CHECK (retrieval_calls_used >= 0),
    reserved_read_chars INTEGER NOT NULL DEFAULT 0 CHECK (reserved_read_chars >= 0)
) STRICT;

CREATE TABLE backend_runs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    connector TEXT NOT NULL,
    model TEXT,
    native_session_id TEXT,
    epoch INTEGER NOT NULL CHECK (epoch >= 0),
    status TEXT NOT NULL CHECK (status IN ('starting','running','stopping','completed','cancelled','failed')),
    checkpoint_id TEXT,
    capabilities_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (json_valid(capabilities_json))
) STRICT;

CREATE UNIQUE INDEX backend_runs_one_active
ON backend_runs(session_id)
WHERE status IN ('starting','running','stopping');

CREATE TABLE turns (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_message_id TEXT NOT NULL,
    run_id TEXT REFERENCES backend_runs(id),
    status TEXT NOT NULL CHECK (status IN ('pending','running','completed','interrupted','failed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE content_blobs (
    id TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL UNIQUE,
    bytes BLOB NOT NULL,
    encoding TEXT,
    dependencies_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    CHECK (json_valid(dependencies_json))
) STRICT;

CREATE TABLE messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    run_id TEXT REFERENCES backend_runs(id),
    turn_id TEXT REFERENCES turns(id),
    role TEXT NOT NULL CHECK (role IN ('user','assistant','system','tool')),
    content_ref TEXT REFERENCES content_blobs(id),
    content_blocks_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL CHECK (status IN ('created','completed','interrupted')),
    created_at TEXT NOT NULL,
    CHECK (json_valid(content_blocks_json))
) STRICT;

CREATE TABLE candidates (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    resource_type TEXT CHECK (resource_type IN ('file','session')),
    file_id TEXT REFERENCES files(id),
    target_session_id TEXT REFERENCES sessions(id),
    version TEXT,
    checkpoint_id TEXT,
    directory_source_id TEXT REFERENCES sources(id),
    directory_path TEXT,
    discoveries_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    CHECK (json_valid(discoveries_json)),
    CHECK (
        (file_id IS NOT NULL AND target_session_id IS NULL AND directory_path IS NULL) OR
        (file_id IS NULL AND target_session_id IS NOT NULL AND directory_path IS NULL) OR
        (file_id IS NULL AND target_session_id IS NULL AND directory_path IS NOT NULL)
    )
) STRICT;

CREATE TABLE workspace_items (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    resource_type TEXT NOT NULL CHECK (resource_type IN ('file','session')),
    file_id TEXT REFERENCES files(id),
    source_id TEXT REFERENCES sources(id),
    version TEXT,
    target_session_id TEXT REFERENCES sessions(id),
    checkpoint_id TEXT,
    scope TEXT CHECK (scope IN ('overview','messages','activity','evidence','full')),
    reason TEXT NOT NULL,
    actor_json TEXT NOT NULL,
    candidate_id TEXT REFERENCES candidates(id),
    version_state TEXT NOT NULL CHECK (version_state IN ('valid','stale','missing','forbidden','unavailable')),
    checked_at TEXT NOT NULL,
    admitted_at TEXT NOT NULL,
    removed_at TEXT,
    CHECK (json_valid(actor_json)),
    CHECK (
        (resource_type = 'file' AND file_id IS NOT NULL AND source_id IS NOT NULL AND version IS NOT NULL AND target_session_id IS NULL AND checkpoint_id IS NULL) OR
        (resource_type = 'session' AND file_id IS NULL AND source_id IS NULL AND version IS NULL AND target_session_id IS NOT NULL AND checkpoint_id IS NOT NULL)
    )
) STRICT;

CREATE UNIQUE INDEX workspace_items_active_file
ON workspace_items(workspace_id, file_id)
WHERE removed_at IS NULL AND resource_type = 'file';

CREATE UNIQUE INDEX workspace_items_active_session
ON workspace_items(workspace_id, target_session_id)
WHERE removed_at IS NULL AND resource_type = 'session';

CREATE TABLE operations (
    id TEXT PRIMARY KEY,
    scope_kind TEXT NOT NULL CHECK (scope_kind IN ('project','session','user_management')),
    scope_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued','running','waiting_for_budget','succeeded','failed','cancelled','unknown')),
    phase TEXT,
    result_json TEXT,
    error_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (scope_kind, scope_id, request_id),
    CHECK (result_json IS NULL OR json_valid(result_json)),
    CHECK (error_json IS NULL OR json_valid(error_json))
) STRICT;

CREATE TABLE tool_calls (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    run_id TEXT REFERENCES backend_runs(id),
    epoch INTEGER NOT NULL CHECK (epoch >= 0),
    principal_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    args_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('started','completed','failed','interrupted')),
    operation_id TEXT REFERENCES operations(id),
    result_ref TEXT REFERENCES content_blobs(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (principal_id, session_id, request_id)
) STRICT;

CREATE TABLE budget_reservations (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    category TEXT NOT NULL CHECK (category IN ('read','file_read','session_read','tool','retrieval','handoff')),
    amount INTEGER NOT NULL CHECK (amount >= 0),
    status TEXT NOT NULL CHECK (status IN ('reserved','settled','released')),
    lease_expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE read_receipts (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    run_id TEXT REFERENCES backend_runs(id),
    epoch INTEGER NOT NULL CHECK (epoch >= 0),
    request_id TEXT NOT NULL,
    tool_call_id TEXT NOT NULL REFERENCES tool_calls(id),
    resource_ref_json TEXT NOT NULL,
    item_id TEXT NOT NULL REFERENCES workspace_items(id),
    locator_json TEXT NOT NULL,
    segments_json TEXT NOT NULL,
    returned_text_hash TEXT NOT NULL,
    charged_chars INTEGER NOT NULL CHECK (charged_chars >= 0),
    content_dependencies_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    CHECK (json_valid(resource_ref_json)),
    CHECK (json_valid(locator_json)),
    CHECK (json_valid(segments_json)),
    CHECK (json_valid(content_dependencies_json))
) STRICT;

CREATE TABLE evidence (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    origin_ref_json TEXT NOT NULL,
    locator_json TEXT NOT NULL,
    read_receipt_id TEXT REFERENCES read_receipts(id),
    claim TEXT NOT NULL,
    quote_ref TEXT REFERENCES content_blobs(id),
    quote_hash TEXT NOT NULL,
    parent_evidence_id TEXT REFERENCES evidence(id),
    version_state TEXT NOT NULL CHECK (version_state IN ('valid','stale','missing','forbidden','unavailable')),
    support_status TEXT NOT NULL CHECK (support_status IN ('agent_asserted','unreviewed')),
    checked_at TEXT,
    created_at TEXT NOT NULL,
    CHECK (json_valid(origin_ref_json)),
    CHECK (json_valid(locator_json))
) STRICT;

CREATE TABLE events (
    event_id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL DEFAULT 1 CHECK (schema_version = 1),
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL CHECK (seq >= 1),
    run_id TEXT REFERENCES backend_runs(id),
    epoch INTEGER NOT NULL CHECK (epoch >= 0),
    actor_json TEXT NOT NULL,
    request_id TEXT NOT NULL,
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (session_id, seq),
    CHECK (json_valid(actor_json)),
    CHECK (json_valid(payload_json))
) STRICT;

CREATE TABLE checkpoints (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    through_seq INTEGER NOT NULL CHECK (through_seq >= 0),
    schema_version INTEGER NOT NULL DEFAULT 1 CHECK (schema_version = 1),
    core_state_json TEXT NOT NULL,
    core_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (session_id, through_seq, core_hash),
    CHECK (json_valid(core_state_json))
) STRICT;

CREATE TABLE idempotency_keys (
    principal_id TEXT NOT NULL,
    scope_kind TEXT NOT NULL CHECK (scope_kind IN ('project','session','user_management')),
    scope_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('processing','completed')),
    operation_id TEXT REFERENCES operations(id),
    result_ref TEXT REFERENCES content_blobs(id),
    error_json TEXT,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    PRIMARY KEY (principal_id, scope_kind, scope_id, request_id),
    CHECK (error_json IS NULL OR json_valid(error_json))
) WITHOUT ROWID, STRICT;

CREATE TABLE source_events (
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL CHECK (seq >= 1),
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (source_id, seq),
    CHECK (json_valid(payload_json))
) WITHOUT ROWID, STRICT;

CREATE TABLE handoffs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    run_id TEXT REFERENCES backend_runs(id),
    epoch INTEGER NOT NULL CHECK (epoch >= 0),
    checkpoint_id TEXT NOT NULL REFERENCES checkpoints(id),
    content_ref TEXT NOT NULL REFERENCES content_blobs(id),
    charged_chars INTEGER NOT NULL CHECK (charged_chars >= 0),
    delivery_status TEXT NOT NULL CHECK (delivery_status IN ('pending','delivered','failed')),
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE export_jobs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    operation_id TEXT NOT NULL UNIQUE REFERENCES operations(id),
    mode TEXT NOT NULL CHECK (mode IN ('local_backup','share_redacted')),
    status TEXT NOT NULL,
    result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (result_json IS NULL OR json_valid(result_json))
) STRICT;

CREATE TABLE import_jobs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    operation_id TEXT NOT NULL UNIQUE REFERENCES operations(id),
    package_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    id_mapping_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (project_id, package_hash),
    CHECK (json_valid(id_mapping_json)),
    CHECK (result_json IS NULL OR json_valid(result_json))
) STRICT;

CREATE INDEX files_source_status ON files(source_id, status, relative_path);
CREATE INDEX sessions_project_updated ON sessions(project_id, updated_at DESC, id ASC);
CREATE INDEX events_session_seq ON events(session_id, seq);
CREATE INDEX evidence_session_created ON evidence(session_id, created_at);
CREATE INDEX operations_scope_status ON operations(scope_kind, scope_id, status);
