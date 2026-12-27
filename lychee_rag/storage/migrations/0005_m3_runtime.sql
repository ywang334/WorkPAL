-- Run metadata is portable; credentials/process handles remain memory-only.
CREATE TABLE run_details (
    id TEXT PRIMARY KEY REFERENCES backend_runs(id),
    session_id TEXT NOT NULL REFERENCES sessions(id),
    native_turn_id TEXT,
    phase TEXT NOT NULL DEFAULT 'preparing',
    usage_json TEXT NOT NULL DEFAULT '{}',
    remote_stop_unconfirmed INTEGER NOT NULL DEFAULT 0,
    CHECK (json_valid(usage_json))
) STRICT;
CREATE TABLE backend_events (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    run_id TEXT NOT NULL REFERENCES backend_runs(id),
    native_event_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    UNIQUE(run_id,native_event_id,kind)
) STRICT;
