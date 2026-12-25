-- 2026-11-20 (B16, IT): a badge scan opens a confirmation window on the scan page; "Yes, send" records the people
-- in it, each with the time of THEIR scan. Additive and in place: keeps every existing row.
-- Data rule (HR): per row only the associate id, the scan time, the planned action and the station (reader).
CREATE TABLE IF NOT EXISTS bt_scan_window (
    id          bigserial   PRIMARY KEY,
    token       text        NOT NULL UNIQUE,          -- random, held by ONE browser tab (two screens = two windows)
    reader      text        NOT NULL,
    opened_at   timestamptz NOT NULL,
    shift_date  date        NOT NULL,                 -- workday of the first scan (pilot report)
    closed_at   timestamptz,
    outcome     text CHECK (outcome IN ('confirmed', 'cancelled', 'expired'))
);
CREATE INDEX IF NOT EXISTS bt_scan_window_open_idx ON bt_scan_window (opened_at) WHERE outcome IS NULL;
CREATE INDEX IF NOT EXISTS bt_scan_window_day_idx ON bt_scan_window (shift_date, outcome);

CREATE TABLE IF NOT EXISTS bt_scan_pending (
    id           bigserial   PRIMARY KEY,
    window_id    bigint      NOT NULL REFERENCES bt_scan_window (id) ON DELETE CASCADE,
    associate_id integer     NOT NULL,
    scan_ts      timestamptz NOT NULL,                -- becomes the break start / end when confirmed
    action       text        NOT NULL CHECK (action IN ('out', 'in')),
    status       text        NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'removed', 'recorded', 'skipped', 'cancelled', 'expired')),
    plan         jsonb,                               -- what the scan would do (break no., away time, warnings; no names)
    reason       text,
    closed_at    timestamptz,
    result       jsonb                                -- what confirm returned for this row (no names): idempotent replay
);
-- one pending row per person per window ("already in the list"); a removed person can be scanned in again
CREATE UNIQUE INDEX IF NOT EXISTS bt_scan_pending_one_idx ON bt_scan_pending (window_id, associate_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS bt_scan_pending_window_idx ON bt_scan_pending (window_id);

-- when the scan was confirmed in the window (NULL = instant scan, manual entry or rows from before B16)
ALTER TABLE bt_scan ADD COLUMN IF NOT EXISTS confirmed_at timestamptz;

INSERT INTO bt_meta (key, value) VALUES ('schema_version', '6')
    ON CONFLICT (key) DO UPDATE SET value = '6';
