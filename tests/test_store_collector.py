from datetime import datetime, timedelta, timezone

import psycopg
from prometheus_client import generate_latest

from breaktracker.collector import Collector
from breaktracker.metrics import Metrics
from breaktracker.models import Scan
from breaktracker.pairing import pair_scans
from breaktracker.shifts import ShiftCalendar
from breaktracker.sources.mock import MockSource
from breaktracker.store import Store

NOW = datetime(2026, 11, 20, 0, 30, tzinfo=timezone.utc)   # 19:30 ET, first break wave


def test_schema_idempotent_and_grafana_grants(dsn):
    owner, ro = dsn
    st = Store(owner); st.apply_schema(); st.apply_schema()
    tables = {r[0] for r in st.conn.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")}
    assert tables == {"bt_scan", "bt_break", "bt_meta", "bt_associate", "bt_user", "bt_lockout", "bt_event", "bt_audit",
                      "bt_scan_window", "bt_scan_pending"}
    cols = [r[0] for r in st.conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name='bt_scan' ORDER BY ordinal_position")]
    # HR data rule: name/ID, time, station; + roster link and manual-entry audit (IT 11-20)
    assert cols == ["associate", "ts", "reader", "associate_id", "method", "entered_by", "confirmed_at"]   # + B16 confirm time
    g = {t: st.conn.execute("SELECT has_table_privilege('bt_grafana', %s, 'SELECT')", (t,)).fetchone()[0]
         for t in ("bt_break", "bt_scan", "bt_meta", "bt_associate", "bt_user", "bt_lockout", "bt_event", "bt_audit",
                   "bt_scan_window", "bt_scan_pending")}
    assert g == {"bt_break": True, "bt_scan": False, "bt_meta": False, "bt_associate": False, "bt_user": False,
                 "bt_lockout": False, "bt_event": False, "bt_audit": False, "bt_scan_window": False, "bt_scan_pending": False}
    with psycopg.connect(ro) as c:
        try:
            c.execute("DELETE FROM bt_break"); raise AssertionError("bt_grafana could write")
        except psycopg.Error:
            pass


def test_insert_dedupe_and_purge(dsn):
    st = Store(dsn[0]); st.apply_schema()
    a = Scan(NOW - timedelta(days=100), "x", "R"); b = Scan(NOW - timedelta(days=1), "x", "R")
    assert st.insert_scans([a, b]) == [a, b]
    assert st.insert_scans([a, b]) == []
    cal = ShiftCalendar.from_config({"shift": [{"name": "night", "start": "16:00", "end": "03:00"}]})
    st.upsert_breaks(pair_scans([a, b], NOW, cal.assign)); st.commit()
    assert st.purge(90, NOW) == (1, 1)
    assert st.conn.execute("SELECT count(*) FROM bt_scan").fetchone()[0] == 1
    assert st.purge(90, NOW) == (0, 0)


def test_collector_incremental_matches_batch_and_metrics_have_no_names(dsn, cfg):
    st = Store(dsn[0]); src = MockSource(cfg["mock"]); m = Metrics()
    cfg["collector"]["initial_lookback_minutes"] = 180
    col = Collector(cfg, src, st, m)
    start = NOW - timedelta(hours=2)
    col.start(start)
    t = start
    while t <= NOW:                         # 2 h of 30 s polls
        assert col.cycle(t)["ok"]; t += timedelta(seconds=30)
    rows = st.conn.execute("SELECT associate, start_ts, status, duration_s FROM bt_break ORDER BY 2, 1").fetchall()
    cal = ShiftCalendar.from_config(cfg["shifts"])
    scans = src.fetch(start - timedelta(minutes=180 + 2), t - timedelta(seconds=30))
    batch = pair_scans(scans, t - timedelta(seconds=30), cal.assign)
    assert [(b.associate, b.start_ts, b.status, b.duration_s) for b in batch] == rows
    on_db = st.conn.execute("SELECT count(*) FROM bt_break WHERE status='open'").fetchone()[0]
    text = generate_latest(m.registry).decode()
    print("\n" + "\n".join(l for l in text.splitlines() if l.startswith("breaktracker_") and "bucket" not in l))
    assert f'breaktracker_on_break_now{{reader="DRY Break Room"}} {float(on_db)}' in text
    for name in ("breaktracker_breaks_total", "breaktracker_breaks_over_limit_total",
                 "breaktracker_break_duration_seconds_bucket", "breaktracker_no_return_total"):
        assert name in text
    for who in src.roster:
        assert who not in text and who.split()[0] not in text, who


def test_restart_restores_state_without_double_counting(dsn, cfg):
    src = MockSource(cfg["mock"])
    c1 = Collector(cfg, src, Store(dsn[0]), Metrics()); c1.start(NOW); c1.cycle(NOW - timedelta(minutes=20))
    c2 = Collector(cfg, src, Store(dsn[0]), Metrics()); c2.start(NOW)
    assert set(c2.pairer.open) == set(c1.pairer.open)
    r = c2.cycle(NOW)
    st = Store(dsn[0])
    dup = st.conn.execute("SELECT count(*) FROM (SELECT associate, start_ts FROM bt_break GROUP BY 1,2 HAVING count(*)>1) x").fetchone()[0]
    assert r["ok"] and dup == 0
