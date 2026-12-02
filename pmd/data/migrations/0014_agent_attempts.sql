ALTER TABLE agent_action ADD COLUMN model_asked INTEGER NOT NULL DEFAULT 0;

UPDATE agent_action SET model_asked = 1 WHERE model_seconds > 0 OR model_cost > 0;
