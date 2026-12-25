"""B15 (IT 2026-11-20): max 2 breaks per WORKDAY (3rd refused, nothing recorded) + warn on the 2nd break when the
1st lasted > 11 min."""
from datetime import datetime, timedelta, timezone

from breaktracker.web import service as svc
from test_batch import batch, session
from test_live_view import live
from test_web import T0, env, kpost, login, scan  # noqa: F401

ET_OFF = timedelta(hours=5)          # Nov: ET = UTC-5


def et(day, h, m=0):
    return datetime(2026, 11, day, h, m, tzinfo=timezone.utc) + ET_OFF


def brk(e, aid, start, minutes, method="scan"):
    rules = e.app.extensions["bt_rules"]
    by = e.lead if method == "manual" else None
    a = svc.record(e.c, rules, aid, start, method, entered_by=by)
    b = svc.record(e.c, rules, aid, start + timedelta(minutes=minutes, seconds=0), method, entered_by=by)
    return a, b


def counts(e):
    return (e.c.execute("SELECT count(*) AS n FROM bt_scan").fetchone()["n"],
            e.c.execute("SELECT count(*) AS n FROM bt_break").fetchone()["n"])


def test_third_break_scan_refused_nothing_recorded_back_in_still_works(env):
    tok = env.token(env.ana)
    for start in (T0, T0 + timedelta(hours=1)):
        env.clock.t = start; scan(env, tok)
        env.clock.add(minutes=8); scan(env, tok)
    before = counts(env)
    env.clock.t = T0 + timedelta(hours=3)
    cl = env.app.test_client()
    r = cl.post("/api/scan", json={"code": tok}, headers={"X-BT": "1", "X-BT-Version": "2"}, environ_base={"REMOTE_ADDR": "10.0.70.50"}).get_json()
    assert (r["result"], r["breaks_taken"], r["no_return"], r["name"]) == ("blocked", 2, 0, "Ana Ramos (test)")
    assert counts(env) == before                                              # nothing recorded
    assert env.c.execute("SELECT kind, method FROM bt_event").fetchall() == [{"kind": "blocked_extra_break", "method": "scan"}]
    # an OLD page (no X-BT-Version) gets 'conflict' (rendered as NOT RECORDED), never a wrong ON BREAK
    env.clock.add(minutes=1)
    old = scan(env, tok).get_json()
    assert old["result"] == "conflict" and old["blocked"] is True
    m = env.app.test_client().get("/metrics").data.decode()
    assert 'breaktracker_blocked_extra_break_total{method="scan"} 2.0' in m and "Ana" not in m
    # someone ON break can always come back: Luis out, gets 2 breaks used... back-in is never blocked
    env.clock.t = T0
    scan(env, env.token(env.luis)); env.clock.add(minutes=9); scan(env, env.token(env.luis))
    env.clock.add(minutes=30); scan(env, env.token(env.luis))                 # 2nd break out
    env.clock.add(minutes=9)
    assert scan(env, env.token(env.luis)).get_json()["result"] == "in"


def test_no_return_counts_and_is_explained(env):
    rules = env.app.extensions["bt_rules"]
    svc.record(env.c, rules, env.ana, T0, "scan")
    svc.expire_open(env.c, rules, T0 + timedelta(minutes=61))                  # no return
    brk(env, env.ana, T0 + timedelta(hours=2), 9)
    r = svc.record(env.c, rules, env.ana, T0 + timedelta(hours=4), "scan")
    assert (r["result"], r["breaks_taken"], r["no_return"]) == ("blocked", 2, 1)


def test_stale_open_break_counts_too(env):
    rules = env.app.extensions["bt_rules"]
    brk(env, env.ana, T0, 9)
    svc.record(env.c, rules, env.ana, T0 + timedelta(hours=1), "scan")         # open, never closed, expiry not run yet
    r = svc.record(env.c, rules, env.ana, T0 + timedelta(hours=3), "scan")     # 2 h later: the open one is stale
    assert (r["result"], r["no_return"]) == ("blocked", 1)


def test_batch_with_people_who_used_both_breaks(env):
    rules = env.app.extensions["bt_rules"]
    for k in (0, 1):
        svc.record(env.c, rules, env.ana, T0 + timedelta(minutes=20 * k), "scan")
        svc.record(env.c, rules, env.ana, T0 + timedelta(minutes=20 * k + 5), "scan")
    zoe = svc.add_associate(env.c, "Zoe", "Alvarez")
    env.clock.t = T0 + timedelta(hours=1)
    s = session(env)
    j = batch(env, s, "out", [env.ana, env.luis, zoe]).get_json()
    by = {r["associate_id"]: r for r in j["results"]}
    assert (by[env.ana]["result"], by[env.ana]["blocked"], by[env.ana]["reason"]) == ("skipped", True, "no breaks left (2 taken)")
    assert by[env.luis]["result"] == "out" and by[zoe]["result"] == "out" and j["recorded"] == 2
    assert "undo_id" not in by[env.ana] and "undo_id" in by[env.luis]
    ev = env.c.execute("SELECT method, entered_by FROM bt_event").fetchall()
    assert ev == [{"method": "manual", "entered_by": env.lead}]
    # single manual (old flow) is blocked as well
    tok = kpost(env, "/api/kiosk/pin", {"pin": "246810"}).get_json()["token"]
    r = env.app.test_client().post("/api/kiosk/manual", json={"associate_id": env.ana, "expect": "out"},
                                   headers={"X-BT": "1", "X-Manual-Token": tok, "X-BT-Version": "2"},
                                   environ_base={"REMOTE_ADDR": "10.0.70.50"}).get_json()
    assert r["result"] == "blocked"


def test_limit_is_per_workday_across_shift_names(env):
    rules = env.app.extensions["bt_rules"]
    _, _ = brk(env, env.ana, et(20, 14, 0), 9)             # 14:00 ET = morning
    o2, _ = brk(env, env.ana, et(20, 15, 30), 9)           # 15:30 ET = afternoon, same workday
    assert o2["break_no"] == 2
    r = svc.record(env.c, rules, env.ana, et(20, 17, 0), "scan")
    assert r["result"] == "blocked"                         # 3rd of the DAY, even though it is the afternoon's 2nd
    late = svc.record(env.c, rules, env.luis, et(21, 0, 30) - timedelta(days=0), "scan")   # 00:30 ET on the 21st
    assert late["break_no"] == 1
    row = env.c.execute("SELECT shift_name, shift_date FROM bt_break WHERE associate_id=%s", (env.luis,)).fetchone()
    assert row == {"shift_name": "afternoon", "shift_date": et(20, 12).date()}   # counts for the previous workday
    o_next, _ = brk(env, env.ana, et(21, 9, 0), 9)          # next day starts fresh
    assert (o_next["result"], o_next["break_no"]) == ("out", 1)


def test_first_break_alert_on_the_second_break(env):
    o1, i1 = brk(env, env.ana, T0, 11.5)                    # 11:30 > 11 -> warning on the 2nd
    o2 = svc.record(env.c, env.app.extensions["bt_rules"], env.ana, T0 + timedelta(hours=1), "scan")
    assert o2["break_no"] == 2 and o2["first_break_alert"] == {"duration_s": 690, "over_s": 90}
    env.clock.t = T0 + timedelta(hours=1, minutes=3)
    p = live(env).get_json()["people"][0]
    assert (p["break_no"], p["first_over"]) == (2, True)
    cl, _, _ = login(env)
    txt = cl.get("/sup/export.csv?date=2026-11-20").data.decode()
    assert "1st break over 11" in txt and ",yes," in txt


def test_first_break_10_30_no_warning_but_over_10(env):
    _, i1 = brk(env, env.luis, T0, 10.5)
    assert i1["over_s"] == 30 and i1["over_limit"] is True    # still red (> 10) during/after the break
    o2 = svc.record(env.c, env.app.extensions["bt_rules"], env.luis, T0 + timedelta(hours=1), "scan")
    assert "first_break_alert" not in o2
    env.clock.t = T0 + timedelta(hours=1, minutes=1)
    assert live(env).get_json()["people"][0]["first_over"] is False


def test_first_break_alert_in_a_batch_and_manual_counts_same(env):
    brk(env, env.ana, T0, 13 + 1 / 3, method="manual")       # 13:20 by a lead
    env.clock.t = T0 + timedelta(hours=1)
    s = session(env)
    r = batch(env, s, "out", [env.ana]).get_json()["results"][0]
    assert r["first_break_alert"] == {"duration_s": 800, "over_s": 200}


def test_supervisor_flags_blocked_attempts(env):
    rules = env.app.extensions["bt_rules"]
    brk(env, env.ana, T0, 5); brk(env, env.ana, T0 + timedelta(hours=1), 5)
    svc.record(env.c, rules, env.ana, T0 + timedelta(hours=2), "scan")
    svc.record(env.c, rules, env.ana, T0 + timedelta(hours=3), "scan")
    env.clock.t = T0 + timedelta(hours=4)
    cl, _, _ = login(env)
    page = cl.get("/sup?date=2026-11-20&shift=all").data.decode()
    assert "2 blocked break attempts" in page


def test_migration_005_on_v4_database_with_data(env):
    import psycopg
    from breaktracker.store import SQL_DIR, Store
    owner = env.dsn[0]
    with psycopg.connect(owner, autocommit=True) as c:
        c.execute("DROP TABLE bt_scan, bt_break, bt_meta, bt_associate, bt_user, bt_lockout, bt_event, bt_audit")
        for f in ("001_schema.sql", "002_web.sql", "003_sessions.sql", "004_kiosk_add.sql"):
            c.execute((SQL_DIR / f).read_text())
        c.execute("INSERT INTO bt_associate (first_name, last_name, badge_token, created_via) VALUES ('Old', 'Row', 'BTAAAAAAAAAAAAAAAB', 'kiosk')")
        c.execute("INSERT INTO bt_break (associate, reader, start_ts, status, shift_name, shift_date) "
                  "VALUES ('Old Row', 'R', now(), 'open', 'afternoon', current_date)")
    Store(owner).apply_schema(); Store(owner).apply_schema()
    with psycopg.connect(owner) as c:
        assert c.execute("SELECT value FROM bt_meta WHERE key='schema_version'").fetchone()[0] == "6"
        assert c.execute("SELECT count(*) FROM bt_associate").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM bt_break").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM bt_event").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM bt_audit").fetchone()[0] == 0
