-- rebuild referenced tables
ALTER TABLE source_agent ADD COLUMN rerequest_review INTEGER NOT NULL DEFAULT 1 CHECK (rerequest_review IN (0, 1));
ALTER TABLE source_agent ADD COLUMN merge_approved INTEGER NOT NULL DEFAULT 0 CHECK (merge_approved IN (0, 1));
ALTER TABLE source_agent ADD COLUMN merge_method TEXT NOT NULL DEFAULT 'SQUASH' CHECK (merge_method IN ('MERGE', 'SQUASH', 'REBASE'));
ALTER TABLE source_agent ADD COLUMN merge_exclude_bases TEXT NOT NULL DEFAULT '[]';
ALTER TABLE source_agent ADD COLUMN merge_wait_minutes INTEGER NOT NULL DEFAULT 10 CHECK (merge_wait_minutes BETWEEN 0 AND 1440);
ALTER TABLE source_agent ADD COLUMN delete_branch INTEGER NOT NULL DEFAULT 0 CHECK (delete_branch IN (0, 1));

CREATE TABLE agent_action_0017 (
  id INTEGER PRIMARY KEY,
  work_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
  tick_id INTEGER,
  kind TEXT NOT NULL CHECK (kind IN ('RESOLVE_CONFLICT', 'APPLY_INPUT', 'FIX_CHECKS', 'PLAN_ISSUE', 'WORK_ISSUE', 'OPEN_PR', 'SEND_REPLY', 'UPDATE_BRANCH', 'MERGE')),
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

INSERT INTO agent_action_0017 (
  id, work_item_id, tick_id, kind, answers_event_ids, answers_escalation_id, started_at, ended_at, result,
  start_sha, pushed_sha, branch, files_changed, lines_changed, check_result, provider, model_seconds,
  model_cost, summary, reply_urls, prepared_sha, model, step, model_asked
)
SELECT id, work_item_id, tick_id, kind, answers_event_ids, answers_escalation_id, started_at, ended_at, result,
       start_sha, pushed_sha, branch, files_changed, lines_changed, check_result, provider, model_seconds,
       model_cost, summary, reply_urls, prepared_sha, model, step, model_asked
FROM agent_action;
DROP TABLE agent_action;
ALTER TABLE agent_action_0017 RENAME TO agent_action;
CREATE INDEX agent_action_item ON agent_action(work_item_id, id);

CREATE TABLE escalation_0017 (
  id INTEGER PRIMARY KEY,
  work_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
  action_id INTEGER REFERENCES agent_action(id) ON DELETE SET NULL,
  kind TEXT NOT NULL CHECK (kind IN ('UNSURE', 'RULE', 'QUESTION', 'APPROVE_PUSH', 'PLAN', 'CHECKS', 'CLOSE', 'LIMIT', 'APPROVE_MERGE')),
  rule TEXT NOT NULL DEFAULT '',
  question TEXT NOT NULL,
  context TEXT NOT NULL DEFAULT '{}',
  options TEXT NOT NULL DEFAULT '[]',
  recommended INTEGER NOT NULL,
  prepared TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'OPEN' CHECK (state IN ('OPEN', 'ANSWERED', 'STALE')),
  created_at TEXT NOT NULL,
  closed_at TEXT
);

INSERT INTO escalation_0017 SELECT * FROM escalation;
DROP TRIGGER escalation_answer_keep_history;
DROP TABLE escalation;
ALTER TABLE escalation_0017 RENAME TO escalation;
CREATE UNIQUE INDEX escalation_one_open ON escalation(work_item_id, kind) WHERE state = 'OPEN';
CREATE TRIGGER escalation_answer_keep_history BEFORE DELETE ON escalation_answer
WHEN EXISTS (SELECT 1 FROM escalation WHERE id = OLD.escalation_id)
BEGIN
  SELECT RAISE(ABORT, 'escalation answers are append only');
END;
