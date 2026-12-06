-- rebuild referenced tables
CREATE TABLE agent_action_0018 (
  id INTEGER PRIMARY KEY,
  work_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
  tick_id INTEGER,
  kind TEXT NOT NULL CHECK (kind IN ('RESOLVE_CONFLICT', 'APPLY_INPUT', 'FIX_CHECKS', 'PLAN_ISSUE', 'WORK_ISSUE', 'OPEN_PR', 'SEND_REPLY', 'UPDATE_BRANCH', 'MERGE', 'CHAT')),
  answers_event_ids TEXT NOT NULL DEFAULT '[]',
  answers_escalation_id INTEGER REFERENCES escalation(id) ON DELETE SET NULL,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  result TEXT CHECK (result IN ('PUSHED', 'PREPARED', 'ESCALATED', 'NO_CHANGE', 'ABANDONED', 'FAILED', 'MERGED')),
  start_sha TEXT NOT NULL DEFAULT '',
  pushed_sha TEXT NOT NULL DEFAULT '',
  branch TEXT NOT NULL DEFAULT '',
  files_changed INTEGER NOT NULL DEFAULT 0,
  lines_changed INTEGER NOT NULL DEFAULT 0,
  check_result TEXT NOT NULL DEFAULT '',
  provider TEXT NOT NULL DEFAULT '',
  model_seconds REAL NOT NULL DEFAULT 0,
  model_cost REAL NOT NULL DEFAULT 0,
  summary TEXT NOT NULL DEFAULT '',
  reply_urls TEXT NOT NULL DEFAULT '[]',
  prepared_sha TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  step TEXT NOT NULL DEFAULT '',
  model_asked INTEGER NOT NULL DEFAULT 0,
  pr_version TEXT NOT NULL DEFAULT ''
);

INSERT INTO agent_action_0018 (
  id, work_item_id, tick_id, kind, answers_event_ids, answers_escalation_id, started_at, ended_at, result,
  start_sha, pushed_sha, branch, files_changed, lines_changed, check_result, provider, model_seconds,
  model_cost, summary, reply_urls, prepared_sha, model, step, model_asked, pr_version
)
SELECT id, work_item_id, tick_id, kind, answers_event_ids, answers_escalation_id, started_at, ended_at, result,
       start_sha, pushed_sha, branch, files_changed, lines_changed, check_result, provider, model_seconds,
       model_cost, summary, reply_urls, prepared_sha, model, step, model_asked, pr_version
FROM agent_action;
DROP TABLE agent_action;
ALTER TABLE agent_action_0018 RENAME TO agent_action;
CREATE INDEX agent_action_item ON agent_action(work_item_id, id);

CREATE TABLE work_chat (
  id INTEGER PRIMARY KEY,
  work_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK (role IN ('OWNER', 'AGENT')),
  body TEXT NOT NULL CHECK (length(trim(body)) > 0 AND length(body) <= 20000),
  action_id INTEGER REFERENCES agent_action(id),
  at TEXT NOT NULL
);
CREATE INDEX work_chat_item ON work_chat(work_item_id, id);

-- Each checked chat commit has its own approval, even when another card is open.
DROP INDEX escalation_one_open;
CREATE UNIQUE INDEX escalation_one_open ON escalation(work_item_id, kind)
  WHERE state = 'OPEN' AND (kind <> 'APPROVE_PUSH' OR json_extract(context, '$.chat') IS NOT 1);
CREATE UNIQUE INDEX escalation_one_open_chat_push ON escalation(action_id)
  WHERE state = 'OPEN' AND kind = 'APPROVE_PUSH' AND json_extract(context, '$.chat') = 1;
