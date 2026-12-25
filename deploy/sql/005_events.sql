-- 2026-11-20: blocked 3rd-break attempts. Nothing is recorded in bt_scan/bt_break for a blocked attempt;
-- this row only lets the supervisor page show "blocked attempts" per person. In place, keeps data.
CREATE TABLE IF NOT EXISTS bt_event (
    id           bigserial   PRIMARY KEY,
    ts           timestamptz NOT NULL,
    associate_id integer     NOT NULL,
    shift_name   text        NOT NULL,
    shift_date   date        NOT NULL,
    kind         text        NOT NULL CHECK (kind IN ('blocked_extra_break')),
    method       text        NOT NULL DEFAULT 'scan',
    entered_by   integer
);
CREATE INDEX IF NOT EXISTS bt_event_shift_idx ON bt_event (shift_date, shift_name, associate_id);
CREATE INDEX IF NOT EXISTS bt_event_ts_idx ON bt_event (ts);
-- Corrections audit (undo by a lead in the session, admin delete/edit/close). Rows that are undone or deleted are
-- removed from bt_scan/bt_break (so no report counts them), and their full previous values are kept HERE.
CREATE TABLE IF NOT EXISTS bt_audit (
    id           bigserial   PRIMARY KEY,
    ts           timestamptz NOT NULL,
    actor_id     integer     NOT NULL,                 -- bt_user.id (lead or admin)
    action       text        NOT NULL CHECK (action IN ('undo', 'undo_add_associate', 'delete_break', 'edit_break', 'close_break')),
    associate_id integer     NOT NULL,
    break_id     bigint,
    shift_date   date,
    reason       text,
    old          jsonb,
    new          jsonb
);
CREATE INDEX IF NOT EXISTS bt_audit_assoc_idx ON bt_audit (associate_id, shift_date);
CREATE INDEX IF NOT EXISTS bt_audit_day_idx ON bt_audit (shift_date, action);
INSERT INTO bt_meta (key, value) VALUES ('schema_version', '5')
    ON CONFLICT (key) DO UPDATE SET value = '5';
