INSERT INTO setting (key, value) VALUES ('schedule_enabled', '0')
ON CONFLICT (key) DO NOTHING;
