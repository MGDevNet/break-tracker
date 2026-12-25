-- 2026-11-20: one active session per user. Bumped at every login, logout and password reset;
-- a session cookie carrying an older version is rejected.
ALTER TABLE bt_user ADD COLUMN IF NOT EXISTS session_version integer NOT NULL DEFAULT 0;
INSERT INTO bt_meta (key, value) VALUES ('schema_version', '3')
    ON CONFLICT (key) DO UPDATE SET value = '3';
