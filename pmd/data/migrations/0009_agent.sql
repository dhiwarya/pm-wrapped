ALTER TABLE source_agent RENAME TO source_agent_0008;
CREATE TABLE source_agent (
  source_id INTEGER PRIMARY KEY REFERENCES source(id) ON DELETE CASCADE,
  mode TEXT NOT NULL DEFAULT 'OFF' CHECK (mode IN ('OFF', 'ASK', 'AUTO')),
  check_command TEXT NOT NULL DEFAULT '',
  protected_paths TEXT NOT NULL DEFAULT '[]',
  branch_prefix TEXT NOT NULL DEFAULT 'pmd/',
  max_lines INTEGER NOT NULL DEFAULT 200,
  max_files INTEGER NOT NULL DEFAULT 10,
  check_network INTEGER NOT NULL DEFAULT 0 CHECK (check_network IN (0, 1))
);
INSERT INTO source_agent(source_id, mode, check_command, protected_paths, branch_prefix, max_lines, max_files)
SELECT source_id, mode, check_command, protected_paths, branch_prefix, coalesce(max_lines, 200), coalesce(max_files, 10)
FROM source_agent_0008;
DROP TABLE source_agent_0008;

ALTER TABLE agent_action ADD COLUMN prepared_sha TEXT NOT NULL DEFAULT '';

INSERT OR IGNORE INTO setting(key, value) VALUES
  ('agent_paused', '0'),
  ('agent_daily_budget_usd', '10.00'),
  ('agent_action_budget_usd', '2.00'),
  ('agent_actions_per_tick', '3'),
  ('agent_action_timeout_s', '600');

CREATE TABLE work_reply (
  id INTEGER PRIMARY KEY,
  action_id INTEGER NOT NULL REFERENCES agent_action(id) ON DELETE CASCADE,
  event_id INTEGER REFERENCES work_event(id) ON DELETE CASCADE,
  body TEXT NOT NULL,
  attempted INTEGER NOT NULL DEFAULT 0,
  sent_url TEXT
);
CREATE INDEX work_reply_action ON work_reply(action_id, id);
