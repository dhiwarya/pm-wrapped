-- Ticks now have a run row of their own. Keep feed values and all run IDs.
DROP INDEX run_feed_result;
ALTER TABLE run ADD COLUMN previous_feed TEXT;
UPDATE run SET previous_feed = feed;
ALTER TABLE run DROP COLUMN feed;
ALTER TABLE run ADD COLUMN feed TEXT NOT NULL DEFAULT 'BASELINE'
    CHECK (feed IN ('BASELINE', 'PULLS', 'ISSUES', 'DOCS', 'PROSE', 'HEALTH', 'DIGEST', 'TICK'));
UPDATE run SET feed = previous_feed;
ALTER TABLE run DROP COLUMN previous_feed;
CREATE INDEX run_feed_result ON run(feed, result, id);

ALTER TABLE run ADD COLUMN progress_step TEXT NOT NULL DEFAULT '';
ALTER TABLE run ADD COLUMN progress_done INTEGER;
ALTER TABLE run ADD COLUMN progress_total INTEGER;
ALTER TABLE run ADD COLUMN progress_at TEXT;
ALTER TABLE run ADD COLUMN parent_run_id INTEGER REFERENCES run(id);

CREATE TABLE run_step (
    run_id INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    label TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'PENDING' CHECK (state IN ('PENDING', 'RUNNING', 'DONE', 'SKIPPED', 'FAILED')),
    started_at TEXT,
    ended_at TEXT,
    done INTEGER,
    total INTEGER,
    PRIMARY KEY (run_id, ord)
);

CREATE INDEX run_active ON run(id) WHERE result = 'RUNNING';
CREATE INDEX run_finished ON run(ended_at, id) WHERE ended_at IS NOT NULL;
CREATE INDEX run_duration_history ON run(feed, scope, ended_at, id) WHERE ended_at IS NOT NULL;
CREATE INDEX run_children ON run(parent_run_id) WHERE parent_run_id IS NOT NULL;

CREATE TRIGGER finish_run_steps AFTER UPDATE OF result ON run
WHEN OLD.result = 'RUNNING' AND NEW.result <> 'RUNNING'
BEGIN
    UPDATE run_step SET ended_at = NEW.ended_at,
        state = CASE WHEN state = 'PENDING' OR NEW.result = 'SKIPPED' THEN 'SKIPPED'
                     WHEN NEW.result IN ('OK', 'PARTIAL') THEN 'DONE' ELSE 'FAILED' END
    WHERE run_id = NEW.id AND state IN ('PENDING', 'RUNNING');
END;
