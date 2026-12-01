CREATE TABLE source_agent (
  source_id INTEGER PRIMARY KEY REFERENCES source(id) ON DELETE CASCADE,
  mode TEXT NOT NULL DEFAULT 'OFF' CHECK (mode IN ('OFF', 'ASK', 'AUTO')),
  check_command TEXT NOT NULL DEFAULT '',
  protected_paths TEXT NOT NULL DEFAULT '[]',
  branch_prefix TEXT NOT NULL DEFAULT 'pmd/',
  max_lines INTEGER,
  max_files INTEGER
);

CREATE TABLE work_control (
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('PR', 'ISSUE')),
  number INTEGER NOT NULL,
  control TEXT NOT NULL CHECK (control IN ('PAUSED', 'RESUMED', 'OWNER_TAKES', 'HANDED_BACK', 'DISMISS_INPUT')),
  note TEXT NOT NULL DEFAULT '',
  at TEXT NOT NULL
);
CREATE INDEX work_control_item ON work_control(source_id, kind, number, id);
CREATE TRIGGER work_control_append_only BEFORE UPDATE ON work_control
BEGIN
  SELECT RAISE(ABORT, 'work controls are append only');
END;

CREATE TRIGGER work_control_keep_history BEFORE DELETE ON work_control
WHEN EXISTS (SELECT 1 FROM source WHERE id = OLD.source_id)
BEGIN
  SELECT RAISE(ABORT, 'work controls are append only');
END;

CREATE TABLE work_item (
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('PR', 'ISSUE', 'REVIEW_OWED')),
  number INTEGER NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL DEFAULT '',
  author_raw TEXT NOT NULL DEFAULT '',
  github_state TEXT NOT NULL,
  draft INTEGER NOT NULL DEFAULT 0,
  base TEXT NOT NULL DEFAULT '',
  head TEXT NOT NULL DEFAULT '',
  head_sha TEXT NOT NULL DEFAULT '',
  merge_state TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK (merge_state IN ('CLEAN', 'CONFLICT', 'BLOCKED', 'UNKNOWN')),
  checks_state TEXT NOT NULL DEFAULT 'NONE',
  review_state TEXT NOT NULL DEFAULT 'NONE',
  state TEXT NOT NULL,
  turn TEXT NOT NULL CHECK (turn IN ('NOBODY', 'OWNER', 'AGENT', 'REVIEWER')),
  turn_person_id INTEGER REFERENCES person(id) ON DELETE SET NULL,
  first_seen_at TEXT NOT NULL,
  changed_at TEXT NOT NULL,
  checked_at TEXT NOT NULL,
  details TEXT NOT NULL DEFAULT '{}',
  UNIQUE (source_id, kind, number)
);

CREATE TABLE agent_action (
  id INTEGER PRIMARY KEY,
  work_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
  tick_id INTEGER,
  kind TEXT NOT NULL CHECK (kind IN ('RESOLVE_CONFLICT', 'APPLY_INPUT', 'FIX_CHECKS', 'PLAN_ISSUE', 'WORK_ISSUE', 'OPEN_PR', 'SEND_REPLY')),
  answers_event_ids TEXT NOT NULL DEFAULT '[]',
  answers_escalation_id INTEGER REFERENCES escalation(id) ON DELETE SET NULL,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  result TEXT CHECK (result IN ('PUSHED', 'PREPARED', 'ESCALATED', 'NO_CHANGE', 'ABANDONED', 'FAILED')),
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
  reply_urls TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX agent_action_item ON agent_action(work_item_id, id);

CREATE TABLE escalation (
  id INTEGER PRIMARY KEY,
  work_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
  action_id INTEGER REFERENCES agent_action(id) ON DELETE SET NULL,
  kind TEXT NOT NULL CHECK (kind IN ('UNSURE', 'RULE', 'QUESTION', 'APPROVE_PUSH', 'PLAN', 'CHECKS', 'CLOSE', 'LIMIT')),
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
CREATE UNIQUE INDEX escalation_one_open ON escalation(work_item_id, kind) WHERE state = 'OPEN';

CREATE TABLE escalation_answer (
  id INTEGER PRIMARY KEY,
  escalation_id INTEGER NOT NULL UNIQUE REFERENCES escalation(id) ON DELETE CASCADE,
  choice TEXT NOT NULL,
  text TEXT NOT NULL DEFAULT '',
  at TEXT NOT NULL
);
CREATE TRIGGER escalation_answer_append_only BEFORE UPDATE ON escalation_answer
BEGIN
  SELECT RAISE(ABORT, 'escalation answers are append only');
END;

CREATE TRIGGER escalation_answer_keep_history BEFORE DELETE ON escalation_answer
WHEN EXISTS (SELECT 1 FROM escalation WHERE id = OLD.escalation_id)
BEGIN
  SELECT RAISE(ABORT, 'escalation answers are append only');
END;

CREATE TABLE work_event (
  id INTEGER PRIMARY KEY,
  work_item_id INTEGER NOT NULL REFERENCES work_item(id) ON DELETE CASCADE,
  github_id TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL CHECK (kind IN ('REVIEW', 'REVIEW_COMMENT', 'COMMENT', 'PUSH', 'CHECK_FAILED', 'CHECK_PASSED',
                                    'CONFLICT', 'MERGE_STATE', 'ASSIGNED', 'CLOSED')),
  actor_raw TEXT NOT NULL DEFAULT '',
  actor_person_id INTEGER REFERENCES person(id) ON DELETE SET NULL,
  trusted INTEGER NOT NULL DEFAULT 0,
  body TEXT NOT NULL DEFAULT '',
  path TEXT NOT NULL DEFAULT '',
  line INTEGER,
  at TEXT NOT NULL,
  handled_by_action_id INTEGER REFERENCES agent_action(id) ON DELETE SET NULL,
  url TEXT NOT NULL DEFAULT ''
);
CREATE INDEX work_event_item ON work_event(work_item_id, at, id);

CREATE TABLE link (
  snapshot_id INTEGER NOT NULL REFERENCES snapshot(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('CLOSES', 'REFERENCES', 'DEPENDS_ON', 'STACKED_ON', 'PARENT_OF', 'SAME_TASK', 'SAME_UNIT')),
  from_source_id INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
  from_kind TEXT NOT NULL CHECK (from_kind IN ('PR', 'ISSUE')),
  from_number INTEGER NOT NULL,
  to_source_id INTEGER REFERENCES source(id) ON DELETE CASCADE,
  to_kind TEXT CHECK (to_kind IN ('PR', 'ISSUE')),
  to_number INTEGER,
  to_url TEXT,
  read_by TEXT NOT NULL DEFAULT 'PROGRAM' CHECK (read_by IN ('PROGRAM', 'MODEL')),
  quote TEXT NOT NULL DEFAULT '',
  src_source_id INTEGER, src_commit TEXT, src_path TEXT, src_line_from INTEGER, src_line_to INTEGER,
  src_object TEXT, src_number INTEGER, src_url TEXT,
  CHECK (NULLIF(src_path, '') IS NOT NULL OR NULLIF(src_url, '') IS NOT NULL),
  CHECK (read_by = 'PROGRAM' OR length(quote) > 0),
  CHECK ((to_source_id IS NOT NULL AND to_kind IS NOT NULL AND to_number IS NOT NULL)
      OR (to_source_id IS NULL AND to_kind IS NULL AND to_number IS NULL AND NULLIF(to_url, '') IS NOT NULL))
);
CREATE UNIQUE INDEX link_identity ON link(snapshot_id, kind, from_source_id, from_kind, from_number,
    coalesce(to_source_id, 0), coalesce(to_kind, ''), coalesce(to_number, 0),
    CASE WHEN to_source_id IS NULL THEN lower(to_url) ELSE '' END);

CREATE TABLE work_link (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('CLOSES', 'REFERENCES', 'DEPENDS_ON', 'STACKED_ON', 'PARENT_OF', 'SAME_TASK', 'SAME_UNIT')),
  from_source_id INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
  from_kind TEXT NOT NULL CHECK (from_kind IN ('PR', 'ISSUE')),
  from_number INTEGER NOT NULL,
  to_source_id INTEGER REFERENCES source(id) ON DELETE CASCADE,
  to_kind TEXT CHECK (to_kind IN ('PR', 'ISSUE')),
  to_number INTEGER,
  to_url TEXT,
  read_by TEXT NOT NULL DEFAULT 'PROGRAM' CHECK (read_by IN ('PROGRAM', 'MODEL')),
  quote TEXT NOT NULL DEFAULT '',
  seen_at TEXT NOT NULL,
  gone_at TEXT,
  src_source_id INTEGER, src_commit TEXT, src_path TEXT, src_line_from INTEGER, src_line_to INTEGER,
  src_object TEXT, src_number INTEGER, src_url TEXT,
  CHECK (NULLIF(src_path, '') IS NOT NULL OR NULLIF(src_url, '') IS NOT NULL),
  CHECK (read_by = 'PROGRAM' OR length(quote) > 0),
  CHECK ((to_source_id IS NOT NULL AND to_kind IS NOT NULL AND to_number IS NOT NULL)
      OR (to_source_id IS NULL AND to_kind IS NULL AND to_number IS NULL AND NULLIF(to_url, '') IS NOT NULL))
);
CREATE UNIQUE INDEX work_link_live ON work_link(kind, from_source_id, from_kind, from_number,
    coalesce(to_source_id, 0), coalesce(to_kind, ''), coalesce(to_number, 0),
    CASE WHEN to_source_id IS NULL THEN lower(to_url) ELSE '' END) WHERE gone_at IS NULL;
CREATE INDEX work_link_target ON work_link(to_source_id, to_kind, to_number);

-- In Phase 5 the feed run is the poll tick. Actions have no writer yet.
CREATE TABLE work_request (
  tick_id INTEGER REFERENCES run(id) ON DELETE CASCADE,
  action_id INTEGER REFERENCES agent_action(id) ON DELETE CASCADE,
  method TEXT NOT NULL,
  host TEXT NOT NULL,
  path TEXT NOT NULL,
  status INTEGER,
  at TEXT NOT NULL,
  CHECK (tick_id IS NOT NULL OR action_id IS NOT NULL)
);
CREATE INDEX work_request_tick ON work_request(tick_id);

-- Extend the existing blocker kind constraint.
ALTER TABLE blocker RENAME TO blocker_0007;
CREATE TABLE blocker (
  id INTEGER PRIMARY KEY, snapshot_id INTEGER NOT NULL, project_id INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('REVIEW_WAITING', 'CHANGES_REQUESTED', 'CHECK_FAILING', 'TASK_LATE',
                                     'DEPENDENCY_LATE', 'UNIT_BLOCKED', 'STATED', 'LINK_OPEN', 'CONFLICT')),
  subject_type TEXT NOT NULL, subject_key TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
  since TEXT NOT NULL, age_days INTEGER NOT NULL DEFAULT 0, person_id INTEGER, person_raw TEXT NOT NULL DEFAULT '',
  src_source_id INTEGER, src_commit TEXT, src_path TEXT, src_line_from INTEGER, src_line_to INTEGER,
  src_object TEXT, src_number INTEGER, src_url TEXT,
  CHECK (src_path IS NOT NULL OR src_url IS NOT NULL OR subject_type = 'HAND_TASK')
);
INSERT INTO blocker SELECT * FROM blocker_0007;
DROP TABLE blocker_0007;
CREATE INDEX blocker_snap ON blocker(snapshot_id, project_id);
