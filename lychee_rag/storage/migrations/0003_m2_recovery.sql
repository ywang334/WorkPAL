-- M2 adds local source revocation, message ordering, and immutable history.
ALTER TABLE sources ADD COLUMN access_enabled INTEGER NOT NULL DEFAULT 1
    CHECK (access_enabled IN (0,1));
ALTER TABLE messages ADD COLUMN completed_seq INTEGER;
ALTER TABLE sessions ADD COLUMN objective_origin TEXT NOT NULL DEFAULT 'user';
CREATE INDEX messages_session_sequence ON messages(session_id, completed_seq, id);
CREATE TRIGGER events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are immutable'); END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are immutable'); END;
CREATE TRIGGER checkpoints_no_update BEFORE UPDATE ON checkpoints
BEGIN SELECT RAISE(ABORT, 'checkpoints are immutable'); END;
CREATE TRIGGER checkpoints_no_delete BEFORE DELETE ON checkpoints
BEGIN SELECT RAISE(ABORT, 'checkpoints are immutable'); END;
