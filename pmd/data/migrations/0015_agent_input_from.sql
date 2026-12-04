ALTER TABLE source_agent ADD COLUMN input_from TEXT NOT NULL DEFAULT 'TEAM' CHECK (input_from IN ('TEAM', 'ANYONE'));
