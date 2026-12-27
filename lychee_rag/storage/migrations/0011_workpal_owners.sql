-- Keep WorkPAL account IDs outside the checkpoint and replay format.
CREATE TABLE workpal_session_owners (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL CHECK(length(owner_id) > 0)
) STRICT;
CREATE INDEX workpal_owner_sessions ON workpal_session_owners(owner_id, session_id);

-- A fork can be requested through either the REST API or a model tool.
CREATE TRIGGER workpal_fork_owner AFTER INSERT ON sessions
WHEN NEW.parent_session_id IS NOT NULL
BEGIN
    INSERT INTO workpal_session_owners(session_id, owner_id)
    VALUES (NEW.id, (SELECT owner_id FROM workpal_session_owners
                    WHERE session_id = NEW.parent_session_id));
END;
