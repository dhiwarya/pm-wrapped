ALTER TABLE agent_action ADD COLUMN model TEXT NOT NULL DEFAULT '';
ALTER TABLE agent_action ADD COLUMN step TEXT NOT NULL DEFAULT '';

INSERT OR IGNORE INTO setting(key, value) VALUES
  ('agent_provider', 'codex'),
  ('agent_model', 'gpt-6.2-sol'),
  ('agent_effort', 'high');
