-- Break Tracker web/kiosk (QR badges). Idempotent; applied after 001_schema.sql.
-- Roster of badge holders. The QR holds ONLY badge_token, never the name.
CREATE TABLE IF NOT EXISTS bt_associate (
    id             serial      PRIMARY KEY,
    first_name     text        NOT NULL,
    last_name      text        NOT NULL,
    employee_id    text        UNIQUE,
    badge_token    text        NOT NULL UNIQUE,
    active         boolean     NOT NULL DEFAULT true,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    deactivated_at timestamptz
);
CREATE INDEX IF NOT EXISTS bt_associate_name_idx ON bt_associate (lower(last_name), lower(first_name));

-- Supervisor / admin logins. Passwords and kiosk PINs are hashed (werkzeug scrypt).
CREATE TABLE IF NOT EXISTS bt_user (
    id          serial      PRIMARY KEY,
    username    text        NOT NULL UNIQUE,
    full_name   text        NOT NULL DEFAULT '',
    role        text        NOT NULL CHECK (role IN ('admin', 'supervisor')),
    pw_hash     text        NOT NULL,
    pin_hash    text,
    active      boolean     NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now(),
    last_login  timestamptz
);

-- Failed login / PIN counters (lockouts survive restarts).
CREATE TABLE IF NOT EXISTS bt_lockout (
    scope        text PRIMARY KEY,
    fails        integer     NOT NULL DEFAULT 0,
    locked_until timestamptz
);

-- Link scans/breaks to the roster + manual-entry audit.
ALTER TABLE bt_scan  ADD COLUMN IF NOT EXISTS associate_id integer;
ALTER TABLE bt_scan  ADD COLUMN IF NOT EXISTS method text NOT NULL DEFAULT 'scan';
ALTER TABLE bt_scan  ADD COLUMN IF NOT EXISTS entered_by integer;      -- bt_user.id for manual entries
ALTER TABLE bt_break ADD COLUMN IF NOT EXISTS associate_id integer;
ALTER TABLE bt_break ADD COLUMN IF NOT EXISTS out_method text NOT NULL DEFAULT 'scan';
ALTER TABLE bt_break ADD COLUMN IF NOT EXISTS in_method text;          -- NULL while open / no return
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'bt_scan_method_chk') THEN
        ALTER TABLE bt_scan ADD CONSTRAINT bt_scan_method_chk CHECK (method IN ('scan', 'manual'));
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS bt_scan_assoc_idx  ON bt_scan (associate_id, ts);
CREATE INDEX IF NOT EXISTS bt_break_assoc_idx ON bt_break (associate_id, start_ts);

-- Grafana (bt_grafana) keeps SELECT on bt_break only: roster, tokens, users stay invisible.
INSERT INTO bt_meta (key, value) VALUES ('schema_version', '2')
    ON CONFLICT (key) DO UPDATE SET value = '2';
