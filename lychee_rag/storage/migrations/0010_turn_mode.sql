ALTER TABLE backend_runs ADD COLUMN mode TEXT NOT NULL DEFAULT 'agent'
    CHECK (mode IN ('agent', 'flash'));
ALTER TABLE backend_runs ADD COLUMN turn_id TEXT;

CREATE INDEX backend_runs_flash_turn
ON backend_runs(session_id, turn_id) WHERE mode = 'flash';
