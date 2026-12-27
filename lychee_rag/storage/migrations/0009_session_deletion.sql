-- A human-requested Session deletion may remove its immutable history as one
-- transaction. Ordinary event/checkpoint updates and deletes remain forbidden.
CREATE TABLE session_deletion_intents (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE
) STRICT;

DROP TRIGGER events_no_delete;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events
WHEN NOT EXISTS (
    SELECT 1 FROM session_deletion_intents WHERE session_id=OLD.session_id
)
BEGIN SELECT RAISE(ABORT, 'events are immutable'); END;

DROP TRIGGER checkpoints_no_delete;
CREATE TRIGGER checkpoints_no_delete BEFORE DELETE ON checkpoints
WHEN NOT EXISTS (
    SELECT 1 FROM session_deletion_intents WHERE session_id=OLD.session_id
)
BEGIN SELECT RAISE(ABORT, 'checkpoints are immutable'); END;
