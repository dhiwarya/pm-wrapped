CREATE TABLE agent_activity (
  id INTEGER PRIMARY KEY,
  action_id INTEGER NOT NULL REFERENCES agent_action(id) ON DELETE CASCADE,
  at TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('ATTEMPT', 'STEP', 'REASONING', 'MESSAGE', 'COMMAND', 'FILE', 'ERROR')),
  text TEXT NOT NULL CHECK (length(text) <= 8000)
);

CREATE INDEX agent_activity_action_id ON agent_activity(action_id, id);

CREATE TRIGGER agent_activity_start AFTER INSERT ON agent_action
WHEN NEW.result IS NULL AND NEW.step <> ''
BEGIN
  INSERT INTO agent_activity(action_id, at, kind, text) VALUES (
    NEW.id, NEW.started_at, 'STEP',
    CASE WHEN length(NEW.step) > 8000 THEN substr(NEW.step, 1, 7999) || '…' ELSE NEW.step END
  );
END;

-- Some delivery and recovery paths update the action directly.
CREATE TRIGGER agent_activity_step AFTER UPDATE OF step ON agent_action
WHEN NEW.result IS NULL AND NEW.step <> '' AND (NEW.step <> OLD.step OR OLD.result IS NOT NULL)
BEGIN
  INSERT INTO agent_activity(action_id, at, kind, text) VALUES (
    NEW.id, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), 'STEP',
    CASE WHEN length(NEW.step) > 8000 THEN substr(NEW.step, 1, 7999) || '…' ELSE NEW.step END
  );
END;

CREATE TRIGGER agent_activity_finish AFTER UPDATE OF result, ended_at ON agent_action
WHEN NEW.result IS NOT NULL AND NEW.ended_at IS NOT NULL
  AND (NEW.result IS NOT OLD.result OR NEW.ended_at IS NOT OLD.ended_at)
BEGIN
  INSERT INTO agent_activity(action_id, at, kind, text)
  SELECT NEW.id, NEW.ended_at, 'STEP',
         CASE WHEN length(label) > 8000 THEN substr(label, 1, 7999) || '…' ELSE label END
  FROM (
    SELECT CASE
      WHEN NEW.result = 'PUSHED' AND NEW.pushed_sha <> '' THEN 'Pushed ' || substr(NEW.pushed_sha, 1, 7)
      WHEN NEW.result = 'FAILED' AND NEW.summary <> '' THEN 'Failed: ' || NEW.summary
      ELSE upper(substr(NEW.result, 1, 1)) || lower(replace(substr(NEW.result, 2), '_', ' '))
    END AS label
  );
END;
