-- 2026-11-20: leads can add a new associate from the scan page ("Can't scan?" + PIN). In place, keeps data.
ALTER TABLE bt_associate ADD COLUMN IF NOT EXISTS created_by integer;          -- bt_user.id (NULL for old rows)
ALTER TABLE bt_associate ADD COLUMN IF NOT EXISTS created_via text NOT NULL DEFAULT 'admin';
ALTER TABLE bt_associate ADD COLUMN IF NOT EXISTS badge_printed_at timestamptz; -- set when an admin prints the sheet
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'bt_associate_created_via_chk') THEN
        ALTER TABLE bt_associate ADD CONSTRAINT bt_associate_created_via_chk
            CHECK (created_via IN ('admin', 'import', 'kiosk', 'cli'));
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS bt_associate_kiosk_idx ON bt_associate (created_via, created_by, created_at);
INSERT INTO bt_meta (key, value) VALUES ('schema_version', '4')
    ON CONFLICT (key) DO UPDATE SET value = '4';
