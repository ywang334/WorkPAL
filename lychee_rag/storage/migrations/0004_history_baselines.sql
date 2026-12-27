-- Only sessions present at migration may receive a one-time legacy baseline.
-- Later loss of M2 journal events must make the session read-only.
CREATE TABLE history_baselines (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id),
    established INTEGER NOT NULL CHECK (established IN (0,1))
) STRICT;
INSERT INTO history_baselines(session_id, established)
SELECT id, CASE WHEN EXISTS (
    SELECT 1 FROM events WHERE events.session_id=sessions.id AND type='state.committed'
) THEN 1 ELSE 0 END FROM sessions;
