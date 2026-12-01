ALTER TABLE run ADD COLUMN feed TEXT NOT NULL DEFAULT 'BASELINE'
  CHECK (feed IN ('BASELINE', 'PULLS', 'ISSUES', 'DOCS', 'PROSE', 'HEALTH', 'DIGEST'));
ALTER TABLE snapshot ADD COLUMN daily INTEGER NOT NULL DEFAULT 0 CHECK (daily IN (0, 1));

UPDATE snapshot SET daily = 1 WHERE id IN (SELECT snapshot_id FROM digest);
CREATE INDEX run_feed_result ON run(feed, result, id);

-- Feed checkpoints travel with the rows they describe.
CREATE TABLE source_checkpoint (
  snapshot_id INTEGER NOT NULL REFERENCES snapshot(id) ON DELETE CASCADE,
  source_id INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
  part TEXT NOT NULL CHECK (part IN ('PULLS', 'ISSUES', 'DOCS')),
  run_id INTEGER NOT NULL REFERENCES run(id),
  read_at TEXT NOT NULL DEFAULT '',
  unread INTEGER NOT NULL DEFAULT 0,
  commit_sha TEXT NOT NULL DEFAULT '',
  commit_date TEXT NOT NULL DEFAULT '',
  mapping TEXT NOT NULL DEFAULT '',
  dashboard_updated TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (snapshot_id, source_id, part)
);

-- Keep the last saved input for each GitHub object across work-directory cleanup.
CREATE TABLE github_input (
  snapshot_id INTEGER NOT NULL REFERENCES snapshot(id) ON DELETE CASCADE,
  source_id INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
  part TEXT NOT NULL CHECK (part IN ('PULLS', 'ISSUES')),
  number INTEGER NOT NULL,
  payload TEXT NOT NULL,
  PRIMARY KEY (snapshot_id, source_id, part, number)
);

ALTER TABLE model_source ADD COLUMN run_id INTEGER REFERENCES run(id);
ALTER TABLE model_source ADD COLUMN pulls_read_at TEXT NOT NULL DEFAULT '';
ALTER TABLE model_source ADD COLUMN issues_read_at TEXT NOT NULL DEFAULT '';
UPDATE model_source SET pulls_read_at = read_at, issues_read_at = read_at;
