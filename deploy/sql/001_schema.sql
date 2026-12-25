-- Break Tracker schema. Applied idempotently by the collector at start.
-- Data rule (HR): only associate name-or-ID, scan timestamp, reader name.
-- bt_break rows are derived from bt_scan (start/end/status/shift), nothing new about the person.
CREATE TABLE IF NOT EXISTS bt_scan (
    associate  text        NOT NULL,
    ts         timestamptz NOT NULL,
    reader     text        NOT NULL,
    PRIMARY KEY (associate, ts, reader)
);
CREATE INDEX IF NOT EXISTS bt_scan_ts_idx ON bt_scan (ts);

CREATE TABLE IF NOT EXISTS bt_break (
    id          bigserial   PRIMARY KEY,
    associate   text        NOT NULL,
    reader      text        NOT NULL,
    start_ts    timestamptz NOT NULL,
    end_ts      timestamptz,
    status      text        NOT NULL CHECK (status IN ('open', 'completed', 'no_return')),
    duration_s  integer,
    shift_name  text        NOT NULL,
    shift_date  date        NOT NULL,
    UNIQUE (associate, start_ts)
);
CREATE INDEX IF NOT EXISTS bt_break_start_idx ON bt_break (start_ts);
CREATE INDEX IF NOT EXISTS bt_break_shift_idx ON bt_break (shift_date, shift_name);
CREATE INDEX IF NOT EXISTS bt_break_open_idx  ON bt_break (status) WHERE status = 'open';

-- collector bookkeeping only (poll cursor, schema version); no personal data
CREATE TABLE IF NOT EXISTS bt_meta (
    key   text PRIMARY KEY,
    value text NOT NULL
);
INSERT INTO bt_meta (key, value) VALUES ('schema_version', '1') ON CONFLICT (key) DO NOTHING;

-- Grafana's read-only role sees bt_break only (role is created by 000_roles.sql).
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bt_grafana') THEN
        GRANT USAGE ON SCHEMA public TO bt_grafana;
        GRANT SELECT ON bt_break TO bt_grafana;
    END IF;
END $$;
