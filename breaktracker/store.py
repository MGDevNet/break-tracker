"""PostgreSQL store (dedicated database `breaktracker` on monitor-metrics)."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import psycopg

from .models import Break, Scan

SQL_DIR = Path(__file__).resolve().parent.parent / "deploy" / "sql"
SCHEMA_FILES = ("001_schema.sql", "002_web.sql", "003_sessions.sql", "004_kiosk_add.sql", "005_events.sql",
               "006_scan_confirm.sql")


def schema_sql() -> str:
    # installed layout: /opt/break-tracker/deploy/sql/*.sql next to the package
    return "\n".join((SQL_DIR / f).read_text() for f in SCHEMA_FILES)


class EncodingError(RuntimeError):
    pass


def check_encoding(conn) -> None:
    """Refuse to run on a non-UTF8 database. A SQL_ASCII cluster (LXC with LANG=C) makes psycopg
    return text as bytes, which broke every login on CT 106 (2026-11-20)."""
    def show(name):
        v = conn.execute(f"SHOW {name}").fetchone()
        v = v[name] if isinstance(v, dict) else v[0]
        return v.decode() if isinstance(v, bytes) else str(v)
    server, client = show("server_encoding"), show("client_encoding")
    if server.upper() != "UTF8" or client.upper() != "UTF8":
        raise EncodingError(
            f"database encoding is server={server} client={client}; Break Tracker needs UTF8. "
            "Recreate the database with: CREATE DATABASE breaktracker OWNER breaktracker ENCODING 'UTF8' "
            "LC_COLLATE 'C.UTF-8' LC_CTYPE 'C.UTF-8' TEMPLATE template0; (see RUNBOOK B9)")


class Store:
    def __init__(self, dsn: str):
        self.conn = psycopg.connect(dsn, autocommit=False)
        check_encoding(self.conn)
        self.conn.commit()

    def close(self):
        self.conn.close()

    def apply_schema(self) -> None:
        with self.conn.transaction():
            self.conn.execute(schema_sql())

    def insert_scans(self, scans: list[Scan]) -> list[Scan]:
        """Insert scans; return only those that were new (de-dup on overlap re-polls)."""
        new = []
        with self.conn.cursor() as cur:
            for s in scans:
                cur.execute("INSERT INTO bt_scan (associate, ts, reader) VALUES (%s, %s, %s) "
                            "ON CONFLICT DO NOTHING RETURNING 1", (s.associate, s.ts, s.reader))
                if cur.fetchone():
                    new.append(s)
        return new

    def upsert_breaks(self, breaks: list[Break]) -> None:
        with self.conn.cursor() as cur:
            for b in breaks:
                cur.execute(
                    "INSERT INTO bt_break (associate, reader, start_ts, end_ts, status, duration_s, shift_name, shift_date) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (associate, start_ts) DO UPDATE SET "
                    "end_ts = EXCLUDED.end_ts, status = EXCLUDED.status, duration_s = EXCLUDED.duration_s",
                    (b.associate, b.reader, b.start_ts, b.end_ts, b.status, b.duration_s, b.shift_name, b.shift_date))

    def load_state(self, now: datetime, window: timedelta) -> tuple[list[Break], dict[str, datetime]]:
        with self.conn.cursor() as cur:
            cur.execute("SELECT associate, reader, start_ts, shift_name, shift_date FROM bt_break WHERE status = 'open'")
            opens = [Break(associate=a, reader=r, start_ts=s, shift_name=sn, shift_date=sd)
                     for a, r, s, sn, sd in cur.fetchall()]
            cur.execute("SELECT associate, max(ts) FROM bt_scan WHERE ts > %s GROUP BY associate", (now - window,))
            last = dict(cur.fetchall())
        self.conn.commit()
        return opens, last

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM bt_meta WHERE key = %s", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT INTO bt_meta (key, value) VALUES (%s, %s) "
                          "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key, value))

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def purge(self, days: int, now: datetime) -> tuple[int, int]:
        cutoff = now - timedelta(days=days)
        with self.conn.transaction():
            s = self.conn.execute("DELETE FROM bt_scan WHERE ts < %s", (cutoff,)).rowcount
            b = self.conn.execute("DELETE FROM bt_break WHERE start_ts < %s", (cutoff,)).rowcount
            if self.conn.execute("SELECT to_regclass('bt_event') IS NOT NULL").fetchone()[0]:
                self.conn.execute("DELETE FROM bt_event WHERE ts < %s", (cutoff,))
                self.conn.execute("DELETE FROM bt_audit WHERE ts < %s", (cutoff,))
            if self.conn.execute("SELECT to_regclass('bt_scan_window') IS NOT NULL").fetchone()[0]:
                self.conn.execute("DELETE FROM bt_scan_window WHERE opened_at < %s", (cutoff,))   # rows cascade
            self.set_meta("last_purge", now.isoformat())
        return s, b
